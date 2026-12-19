"""Exercise evaluation controller contracts with persisted runs and upload files."""

import json
from collections.abc import Callable
from datetime import datetime
from inspect import unwrap
from uuid import UUID, uuid4

import pytest
from flask import Flask
from sqlalchemy import event
from sqlalchemy.orm import Session, sessionmaker
from werkzeug.exceptions import BadRequest, Forbidden, NotFound

from configs import dify_config
from controllers.console import evaluation as controller
from controllers.console import evaluation_dataset as dataset_controller
from controllers.console.error import (
    EvaluationConfigInvalidHTTPError,
    EvaluationDatasetInvalidHTTPError,
    EvaluationFrameworkNotConfiguredHTTPError,
    EvaluationMaxConcurrentRunsHTTPError,
)
from domain.evaluation.config_entity import EvaluationFrameworkEnum
from domain.evaluation.evaluation_entity import DefaultMetric, NodeInfo
from domain.evaluation.exceptions import EvaluationErrorCode, new_public_evaluation_error
from extensions.ext_application_services import ApplicationServices
from extensions.ext_storage import storage
from machinery.context import RequestContext
from models.agent import AgentSource
from models.evaluation import (
    EvaluationConfiguration,
    EvaluationRun,
    EvaluationRunItem,
    EvaluationRunItemStatus,
    EvaluationRunStatus,
    EvaluationTargetType,
)
from models.model import App, AppMode
from models.snippet import CustomizedSnippet
from models.workflow import Workflow, WorkflowKind
from services.errors.base import NoPermissionError
from services.errors.evaluation import (
    EvaluationDatasetInvalidError,
    EvaluationFrameworkNotConfiguredError,
    EvaluationMaxConcurrentRunsError,
    EvaluationNotFoundError,
)
from services.evaluation.console import EvaluationTarget, TargetKind
from services.evaluation_service import EvaluationService
from services.knowledge.dataset_access import DatasetAccessDeniedError, DatasetNotFoundError
from services.knowledge.entities.resource_scope import DatasetRef
from services.rbac.contracts import MyPermissionsResponse, ResourceWhitelistResources
from tests.helpers.unit.agent_model_factories import make_test_agent
from tests.helpers.unit.model_factories import make_account, make_app, make_dataset, make_upload_file, make_workflow


class DatasetAccess:
    def __init__(self) -> None:
        self.calls: list[tuple[RequestContext, str]] = []
        self.error: Exception | None = None

    def require_accessible(self, context: RequestContext, dataset_id: str) -> DatasetRef:
        self.calls.append((context, dataset_id))
        if self.error is not None:
            raise self.error
        return DatasetRef(context.active_workspace_id, dataset_id)


@pytest.fixture(autouse=True)
def knowledge_datasets(
    monkeypatch: pytest.MonkeyPatch, account_application_services: ApplicationServices
) -> DatasetAccess:
    datasets = DatasetAccess()
    monkeypatch.setattr(
        type(account_application_services.knowledge.datasets),
        "require_accessible",
        lambda _self, context, dataset_id: datasets.require_accessible(context, dataset_id),
    )
    monkeypatch.setattr(controller, "application_services", lambda: account_application_services)
    monkeypatch.setattr(dataset_controller, "application_services", lambda: account_application_services)
    return datasets


_CONTEXT = RequestContext("request", None, "account-1", "tenant-1")


def _evaluation_run(
    session: Session,
    *,
    run_id: str = "run-1",
    target_id: str = "target-1",
    target_type: EvaluationTargetType = EvaluationTargetType.APPS,
    status: EvaluationRunStatus = EvaluationRunStatus.PENDING,
    dataset_file_id: str | None = None,
) -> EvaluationRun:
    """Persist a scoped run for controller response and error tests."""
    config = EvaluationConfiguration(
        id="config-1",
        tenant_id="tenant-1",
        target_type=target_type,
        target_id=target_id,
        metrics_config=json.dumps({"default_metrics": [], "customized_metrics": None}),
        created_by="account-1",
        updated_by="account-1",
    )
    run = EvaluationRun(
        id=run_id,
        tenant_id="tenant-1",
        target_type=target_type,
        target_id=target_id,
        evaluation_config_id=config.id,
        config_snapshot="{}",
        status=status,
        dataset_file_id=dataset_file_id,
        total_items=1,
        created_by="account-1",
    )
    session.add_all([config, run])
    session.commit()
    return run


def test_config_response_returns_defaults_and_saved_framework(sqlite_session: Session) -> None:
    empty = dataset_controller._config_response(None, target_type="apps")
    assert empty["evaluation_framework"] == "ragas"
    assert empty["default_metrics"] is None

    _evaluation_run(sqlite_session)
    config = sqlite_session.get(EvaluationConfiguration, "config-1")
    assert config is not None
    config.evaluation_framework = EvaluationFrameworkEnum.DEEPEVAL
    config.evaluation_model_provider = "provider"
    config.evaluation_model = "model"
    sqlite_session.commit()

    response = dataset_controller._config_response(config, target_type="knowledge_base")
    assert response["evaluation_framework"] == "deepeval"
    assert response["evaluation_model_provider"] == "provider"
    assert response["default_metrics"] == []


@pytest.mark.parametrize("content", [b"index,query\n1,hello\n", b""])
def test_load_evaluation_dataset_uses_scoped_upload_file(
    sqlite_session: Session, monkeypatch: pytest.MonkeyPatch, content: bytes
) -> None:
    upload = make_upload_file(file_id="file-1", name="dataset.csv")
    sqlite_session.add(upload)
    sqlite_session.flush()
    loaded_keys: list[str] = []

    def load_once(key: str) -> bytes:
        loaded_keys.append(key)
        return content

    monkeypatch.setattr(storage, "load_once", load_once)
    if content:
        assert dataset_controller._load_evaluation_dataset(
            session=sqlite_session, tenant_id="tenant-1", file_id=upload.id
        ) == (
            content,
            "dataset.csv",
        )
    else:
        with pytest.raises(BadRequest, match="empty"):
            dataset_controller._load_evaluation_dataset(session=sqlite_session, tenant_id="tenant-1", file_id=upload.id)
    assert loaded_keys == [upload.key]


def test_load_evaluation_dataset_rejects_missing_and_unreadable_files(
    sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(NotFound, match="not found"):
        dataset_controller._load_evaluation_dataset(session=sqlite_session, tenant_id="tenant-1", file_id="missing")

    upload = make_upload_file(file_id="file-1")
    sqlite_session.add(upload)
    sqlite_session.flush()

    def fail_load(_key: str) -> bytes:
        raise OSError("storage unavailable")

    monkeypatch.setattr(storage, "load_once", fail_load)
    with pytest.raises(BadRequest, match="Failed to read"):
        dataset_controller._load_evaluation_dataset(session=sqlite_session, tenant_id="tenant-1", file_id=upload.id)


@pytest.mark.parametrize(
    ("error", "http_error"),
    [
        (EvaluationFrameworkNotConfiguredError(), EvaluationFrameworkNotConfiguredHTTPError),
        (EvaluationDatasetInvalidError(), EvaluationDatasetInvalidHTTPError),
        (EvaluationNotFoundError(), NotFound),
        (EvaluationMaxConcurrentRunsError(), EvaluationMaxConcurrentRunsHTTPError),
        (NoPermissionError("denied"), Forbidden),
        (ValueError("invalid target"), EvaluationConfigInvalidHTTPError),
    ],
)
def test_start_run_maps_service_errors_to_http_status(
    sqlite_session: Session, monkeypatch: pytest.MonkeyPatch, error: Exception, http_error: type[Exception]
) -> None:
    upload = make_upload_file(file_id="file-1", name="dataset.csv")
    sqlite_session.add(upload)
    sqlite_session.commit()
    monkeypatch.setattr(storage, "load_once", lambda _key: b"index,query\n1,hello\n")

    def fail_run(**_kwargs: object) -> EvaluationRun:
        raise error

    monkeypatch.setattr(EvaluationService, "start_evaluation_run", fail_run)
    target = EvaluationTarget(_CONTEXT, TargetKind.APPS, "target-1")
    with Flask(__name__).test_request_context("/", json={"file_id": upload.id}), pytest.raises(http_error):
        unwrap(controller.EvaluationRunApi.post)(controller.EvaluationRunApi(), target)


def test_start_run_keeps_the_dataset_reason_under_its_own_code(
    sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    upload = make_upload_file(file_id="file-1", name="dataset.csv")
    sqlite_session.add(upload)
    sqlite_session.flush()
    monkeypatch.setattr(storage, "load_once", lambda _key: b"index,query\n1,hello\n")
    reason = "Dataset input 'temperature' must be a number; invalid row: 7."

    def fail_run(**_kwargs: object) -> EvaluationRun:
        raise EvaluationDatasetInvalidError(reason)

    monkeypatch.setattr(EvaluationService, "start_evaluation_run", fail_run)

    with pytest.raises(EvaluationDatasetInvalidHTTPError) as raised:
        dataset_controller._start_run(
            session=sqlite_session,
            tenant_id="tenant-1",
            target_type="apps",
            target_id="target-1",
            account_id="account-1",
            payload=controller.EvaluationRunPayload(file_id=upload.id),
        )

    assert raised.value.data == {"code": "evaluation_dataset_invalid", "message": reason, "status": 400}


def test_start_run_reports_the_concurrent_run_limit(sqlite_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    upload = make_upload_file(file_id="file-1", name="dataset.csv")
    sqlite_session.add(upload)
    sqlite_session.flush()
    monkeypatch.setattr(storage, "load_once", lambda _key: b"index,query\n1,hello\n")

    def fail_run(**_kwargs: object) -> EvaluationRun:
        raise EvaluationMaxConcurrentRunsError("Maximum concurrent runs (3) reached.", limit=3)

    monkeypatch.setattr(EvaluationService, "start_evaluation_run", fail_run)

    with pytest.raises(EvaluationMaxConcurrentRunsHTTPError) as raised:
        dataset_controller._start_run(
            session=sqlite_session,
            tenant_id="tenant-1",
            target_type="apps",
            target_id="target-1",
            account_id="account-1",
            payload=controller.EvaluationRunPayload(file_id=upload.id),
        )

    assert raised.value.code == 429
    assert raised.value.data == {
        "code": "evaluation_max_concurrent_runs",
        "message": "Maximum concurrent runs (3) reached.",
        "status": 429,
        "details": {"limit": 3},
    }


def test_run_detail_and_cancel_use_persisted_scoped_run(sqlite_session: Session) -> None:
    run = _evaluation_run(sqlite_session, target_type=EvaluationTargetType.KNOWLEDGE_BASE)
    run.config_snapshot = json.dumps({"evaluation_model_provider": "provider-1", "evaluation_model": "run-model"})
    config = sqlite_session.get(EvaluationConfiguration, run.evaluation_config_id)
    assert config is not None
    config.evaluation_model_provider = "provider-2"
    config.evaluation_model = "current-model"
    item = EvaluationRunItem(
        evaluation_run_id=run.id,
        item_index=1,
        status=EvaluationRunItemStatus.COMPLETED,
        inputs='{"query": "hello"}',
        judgment="{}",
    )
    sqlite_session.add(item)
    sqlite_session.commit()

    detail = dataset_controller._run_detail(
        session=sqlite_session,
        tenant_id="tenant-1",
        target_type="knowledge_base",
        target_id="target-1",
        run_id=run.id,
        query=controller.EvaluationRunDetailQuery(),
    )
    assert detail["run"]["id"] == run.id
    assert detail["run"]["evaluation_model_provider"] == "provider-1"
    assert detail["run"]["evaluation_model"] == "run-model"
    assert detail["items"]["data"][0]["inputs"] == {"query": "hello"}

    cancelled = dataset_controller._cancel_run(
        session=sqlite_session,
        tenant_id="tenant-1",
        target_type="knowledge_base",
        target_id="target-1",
        run_id=run.id,
    )
    assert cancelled["status"] == "cancelled"
    assert run.completed_at is not None


def test_run_detail_and_cancel_reject_other_tenant(sqlite_session: Session) -> None:
    run = _evaluation_run(sqlite_session)
    with pytest.raises(NotFound):
        dataset_controller._run_detail(
            session=sqlite_session,
            tenant_id="another-tenant",
            target_type="apps",
            target_id="target-1",
            run_id=run.id,
            query=controller.EvaluationRunDetailQuery(),
        )
    with pytest.raises(NotFound):
        dataset_controller._cancel_run(
            session=sqlite_session,
            tenant_id="another-tenant",
            target_type="apps",
            target_id="target-1",
            run_id=run.id,
        )


def test_xlsx_response_sets_attachment_headers() -> None:
    response = controller._xlsx_response(b"file data", "报告 1.xlsx")
    assert response.data == b"file data"
    assert response.mimetype == controller.XLSX_MIME_TYPE
    assert "filename*=UTF-8''" in response.headers["Content-Disposition"]
    assert response.headers["Content-Length"] == "9"


def test_run_response_accepts_database_timestamps(sqlite_session: Session) -> None:
    run = _evaluation_run(sqlite_session)
    run.started_at = datetime(2026, 1, 1)
    sqlite_session.flush()
    response = controller.EvaluationRunResponse.model_validate(run)
    assert response.started_at is not None


def test_run_detail_response_masks_legacy_exception_text(sqlite_session: Session) -> None:
    run = _evaluation_run(sqlite_session)
    raw_error = "PluginInvokeError: {'args': 'provider-response-secret'}"
    run.error = raw_error
    item = EvaluationRunItem(
        evaluation_run_id=run.id,
        item_index=1,
        error=raw_error,
        judgment=json.dumps({"condition_results": [{"error": raw_error, "passed": False}]}),
    )

    run_response = controller.EvaluationRunResponse.model_validate(run)
    item_response = controller.EvaluationRunItemResponse.model_validate(item)

    assert run_response.error == "Evaluation failed. Please retry or contact support."
    assert item_response.error == run_response.error
    assert item_response.judgment["condition_results"][0]["error"] == run_response.error
    assert "provider-response-secret" not in str(item_response.model_dump())

    public_error = new_public_evaluation_error(EvaluationErrorCode.MODEL_REQUEST_FAILED)
    item.error = public_error.text
    assert controller.EvaluationRunItemResponse.model_validate(item).error == public_error.text
    item.error = f"{public_error.text} {raw_error}"
    assert controller.EvaluationRunItemResponse.model_validate(item).error == run_response.error


def test_available_workflow_response_requires_a_timestamp() -> None:
    with pytest.raises(ValueError, match="timestamp is required"):
        controller.AvailableEvaluationWorkflowResponse._normalize_timestamp(None)


def test_accessible_dataset_checks_tenant_and_permission(
    sqlite_session: Session,
    knowledge_datasets: DatasetAccess,
) -> None:
    dataset_id = str(uuid4())
    account = make_account()
    result = dataset_controller._get_accessible_dataset(sqlite_session, UUID(dataset_id), account, "tenant-1")
    assert result.id == dataset_id
    assert result.workspace_id == "tenant-1"
    context, requested_id = knowledge_datasets.calls[-1]
    assert requested_id == dataset_id
    assert context.account_id == account.id
    assert context.active_workspace_id == "tenant-1"

    knowledge_datasets.error = DatasetNotFoundError()
    with pytest.raises(NotFound):
        dataset_controller._get_accessible_dataset(sqlite_session, UUID(dataset_id), account, "other-tenant")

    knowledge_datasets.error = DatasetAccessDeniedError("access denied")
    with pytest.raises(Forbidden, match="access denied"):
        dataset_controller._get_accessible_dataset(sqlite_session, UUID(dataset_id), account, "tenant-1")


def test_evaluation_file_response_requires_a_scoped_run(
    sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    upload = make_upload_file(file_id="file-1", name="results.xlsx", extension="xlsx")
    sqlite_session.add(upload)
    _evaluation_run(sqlite_session, dataset_file_id=upload.id)
    monkeypatch.setattr(
        controller.file_helpers,
        "get_signed_file_url",
        lambda *, upload_file_id, as_attachment: f"/download/{upload_file_id}?attachment={as_attachment}",
    )

    response = dataset_controller._evaluation_file_response(
        session=sqlite_session,
        tenant_id="tenant-1",
        target_type="apps",
        target_id="target-1",
        file_id=upload.id,
    )
    assert response["name"] == "results.xlsx"
    assert response["download_url"] == "/download/file-1?attachment=True"

    with pytest.raises(NotFound):
        dataset_controller._evaluation_file_response(
            session=sqlite_session,
            tenant_id="tenant-1",
            target_type="apps",
            target_id="other-target",
            file_id=upload.id,
        )


def test_retry_run_reuses_owned_dataset_and_maps_errors(
    sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    upload = make_upload_file(file_id="file-1", name="dataset.csv")
    sqlite_session.add(upload)
    run = _evaluation_run(sqlite_session, status=EvaluationRunStatus.FAILED, dataset_file_id=upload.id)
    monkeypatch.setattr(storage, "load_once", lambda _key: b"index,query\n1,hello\n")
    retry_requests: list[dict[str, object]] = []

    def retry(**kwargs: object) -> EvaluationRun:
        retry_requests.append(kwargs)
        run.status = EvaluationRunStatus.PENDING
        return run

    monkeypatch.setattr(EvaluationService, "retry_evaluation_run", retry)
    response = dataset_controller._retry_run(
        session=sqlite_session,
        tenant_id="tenant-1",
        target_type="apps",
        target_id="target-1",
        run_id=run.id,
        account_id="account-1",
    )
    assert response["status"] == "pending"
    assert retry_requests[0]["dataset_file_content"] == b"index,query\n1,hello\n"
    assert retry_requests[0]["dataset_filename"] == "dataset.csv"
    assert retry_requests[0]["account_id"] == "account-1"

    with pytest.raises(NotFound):
        dataset_controller._retry_run(
            session=sqlite_session,
            tenant_id="other-tenant",
            target_type="apps",
            target_id="target-1",
            run_id=run.id,
            account_id="account-1",
        )


def test_retry_run_rejects_missing_dataset_file(sqlite_session: Session) -> None:
    run = _evaluation_run(sqlite_session, status=EvaluationRunStatus.FAILED)
    with pytest.raises(BadRequest, match="no dataset file"):
        dataset_controller._retry_run(
            session=sqlite_session,
            tenant_id="tenant-1",
            target_type="apps",
            target_id="target-1",
            run_id=run.id,
            account_id="account-1",
        )


@pytest.mark.parametrize(
    ("error", "http_error"),
    [
        (EvaluationFrameworkNotConfiguredError(), EvaluationFrameworkNotConfiguredHTTPError),
        (EvaluationDatasetInvalidError(), EvaluationDatasetInvalidHTTPError),
        (EvaluationMaxConcurrentRunsError(), EvaluationMaxConcurrentRunsHTTPError),
        (NoPermissionError("denied"), Forbidden),
        (ValueError("invalid target"), EvaluationConfigInvalidHTTPError),
    ],
)
def test_retry_run_maps_service_errors(
    sqlite_session: Session, monkeypatch: pytest.MonkeyPatch, error: Exception, http_error: type[Exception]
) -> None:
    upload = make_upload_file(file_id="file-1", name="dataset.csv")
    sqlite_session.add(upload)
    run = _evaluation_run(
        sqlite_session, run_id=str(uuid4()), status=EvaluationRunStatus.FAILED, dataset_file_id=upload.id
    )
    monkeypatch.setattr(storage, "load_once", lambda _key: b"index,query\n1,hello\n")

    def fail_retry(**_kwargs: object) -> EvaluationRun:
        raise error

    monkeypatch.setattr(EvaluationService, "retry_evaluation_run", fail_retry)
    with pytest.raises(http_error):
        unwrap(controller.EvaluationRunRetryApi.post)(
            controller.EvaluationRunRetryApi(), EvaluationTarget(_CONTEXT, TargetKind.APPS, "target-1"), UUID(run.id)
        )


def test_cancel_run_maps_invalid_transition(sqlite_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_cancel(*_args: object) -> EvaluationRun:
        raise ValueError("completed runs cannot be cancelled")

    monkeypatch.setattr(EvaluationService, "cancel_evaluation_run", fail_cancel)
    with pytest.raises(BadRequest, match="completed runs cannot be cancelled"):
        dataset_controller._cancel_run(
            session=sqlite_session,
            tenant_id="tenant-1",
            target_type="apps",
            target_id="target-1",
            run_id="run-1",
        )


def test_target_decorator_resolves_scoped_workflow_app(
    sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = make_app(app_id=str(uuid4()), mode=AppMode.WORKFLOW)
    sqlite_session.add(app)
    sqlite_session.commit()
    checks: list[dict[str, object]] = []
    monkeypatch.setattr(controller, "enforce_rbac_checks", lambda **kwargs: checks.append(kwargs))

    @controller.evaluation_target_required(app_permission=controller.RBACPermission.APP_VIEW_LAYOUT)
    def view(_resource: object, target: EvaluationTarget) -> EvaluationTarget:
        return target

    def admit(kind: str, target_id: str) -> EvaluationTarget:
        return view(None, _CONTEXT, evaluate_target_type=kind, evaluate_target_id=UUID(target_id))

    assert admit("apps", app.id) == EvaluationTarget(_CONTEXT, TargetKind.APPS, app.id)
    assert checks[0]["tenant_id"] == "tenant-1"
    assert checks[0]["path_args"] == {"evaluate_target_id": app.id}
    with pytest.raises(NotFound):
        admit("apps", str(uuid4()))
    with pytest.raises(NotFound):
        admit("knowledge_base", app.id)
    assert len(checks) == 2
    app.mode = AppMode.CHAT
    sqlite_session.commit()
    with pytest.raises(BadRequest, match="workflow apps"):
        admit("apps", app.id)


def test_app_read_routes_use_persisted_config_and_run(sqlite_session: Session) -> None:
    app = make_app(app_id="target-1", mode=AppMode.WORKFLOW)
    sqlite_session.add(app)
    run = _evaluation_run(sqlite_session, run_id=str(uuid4()))
    flask_app = Flask(__name__)

    with flask_app.test_request_context("/?page=1&page_size=10"):
        config = unwrap(controller.EvaluationDetailApi.get)(
            controller.EvaluationDetailApi(), EvaluationTarget(_CONTEXT, TargetKind.APPS, app.id)
        )
        logs = unwrap(controller.EvaluationLogsApi.get)(
            controller.EvaluationLogsApi(), EvaluationTarget(_CONTEXT, TargetKind.APPS, app.id)
        )
        detail = unwrap(controller.EvaluationRunDetailApi.get)(
            controller.EvaluationRunDetailApi(), EvaluationTarget(_CONTEXT, TargetKind.APPS, app.id), UUID(run.id)
        )

    assert config["evaluation_framework"] == "ragas"
    assert logs["total"] == 1
    assert logs["data"][0]["id"] == run.id
    assert detail["run"]["id"] == run.id


def test_app_cancel_retry_and_file_routes_scope_the_run(
    sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = make_app(app_id="target-1", mode=AppMode.WORKFLOW)
    upload = make_upload_file(file_id=str(uuid4()), name="dataset.csv")
    sqlite_session.add_all([app, upload])
    run = _evaluation_run(
        sqlite_session, run_id=str(uuid4()), status=EvaluationRunStatus.RUNNING, dataset_file_id=upload.id
    )
    monkeypatch.setattr(storage, "load_once", lambda _key: b"index,query\n1,hello\n")
    monkeypatch.setattr(
        controller.file_helpers,
        "get_signed_file_url",
        lambda *, upload_file_id, as_attachment: f"/download/{upload_file_id}?attachment={as_attachment}",
    )

    def retry(**_kwargs: object) -> EvaluationRun:
        run.status = EvaluationRunStatus.PENDING
        return run

    monkeypatch.setattr(EvaluationService, "retry_evaluation_run", retry)
    cancelled = unwrap(controller.EvaluationRunCancelApi.post)(
        controller.EvaluationRunCancelApi(), EvaluationTarget(_CONTEXT, TargetKind.APPS, app.id), UUID(run.id)
    )
    retried = unwrap(controller.EvaluationRunRetryApi.post)(
        controller.EvaluationRunRetryApi(), EvaluationTarget(_CONTEXT, TargetKind.APPS, app.id), UUID(run.id)
    )
    file_response = unwrap(controller.EvaluationFileDownloadApi.get)(
        controller.EvaluationFileDownloadApi(), EvaluationTarget(_CONTEXT, TargetKind.APPS, app.id), UUID(upload.id)
    )

    assert cancelled["status"] == "cancelled"
    assert retried["status"] == "pending"
    assert file_response["id"] == upload.id


def test_available_metrics_route_uses_selected_framework() -> None:
    flask_app = Flask(__name__)
    with flask_app.test_request_context("/?evaluation_framework=ragas"):
        response = unwrap(controller.EvaluationAvailableMetricsApi.get)(
            controller.EvaluationAvailableMetricsApi(), _CONTEXT
        )
    assert "faithfulness" in response["metrics"]


@pytest.mark.parametrize(
    ("requested_locale", "cookie_locale", "expected_locale"),
    [
        ("en-US", None, "en-US"),
        ("en-US", "zh-Hans", "en-US"),
        ("unsupported", "zh-Hans", "zh-Hans"),
        (None, "zh-Hans", "zh-Hans"),
        (None, "unsupported", "ko-KR"),
        (None, None, "ko-KR"),
    ],
)
def test_template_language_prefers_the_requested_console_locale(
    requested_locale: str | None, cookie_locale: str | None, expected_locale: str
) -> None:
    """Resolve the workbook language for both new and legacy console requests."""
    account = make_account(interface_language="ko-KR")
    flask_app = Flask(__name__)
    with flask_app.test_request_context(
        "/",
        query_string={"locale": requested_locale} if requested_locale is not None else None,
        headers={"Cookie": f"locale={cookie_locale}"} if cookie_locale is not None else None,
    ):
        assert controller._evaluation_template_language(account) == expected_locale


def test_app_configuration_and_metadata_routes_use_service_contracts(
    sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = make_account(interface_language="fr-FR")
    app = make_app(app_id="target-1", mode=AppMode.WORKFLOW)
    upload = make_upload_file(file_id=str(uuid4()), name="dataset.csv")
    sqlite_session.add_all([app, upload])
    run = _evaluation_run(sqlite_session)
    config = sqlite_session.get(EvaluationConfiguration, run.evaluation_config_id)
    assert config is not None
    monkeypatch.setattr(controller, "current_account_with_tenant", lambda: (account, "tenant-1"))
    monkeypatch.setattr(dataset_controller, "current_account_with_tenant", lambda: (account, "tenant-1"))
    monkeypatch.setattr(storage, "load_once", lambda _key: b"index,query\n1,hello\n")
    template_languages: list[str] = []

    def generate_template(*_args: object, language: str) -> tuple[bytes, str]:
        template_languages.append(language)
        return b"template", "template.xlsx"

    monkeypatch.setattr(EvaluationService, "generate_dataset_template", generate_template)
    monkeypatch.setattr(
        EvaluationService,
        "get_dataset_column_names",
        lambda *_args: [{"name": "query", "type": "string"}],
    )
    monkeypatch.setattr(EvaluationService, "save_evaluation_config", lambda *_args: config)
    monkeypatch.setattr(EvaluationService, "start_evaluation_run", lambda **_kwargs: run)
    node = NodeInfo(node_id="llm-1", type="llm", title="Answer")
    monkeypatch.setattr(
        EvaluationService,
        "get_default_metrics_with_nodes_for_published_target",
        lambda *_args: [DefaultMetric(metric="answer_relevancy", node_info_list=[node])],
    )
    monkeypatch.setattr(EvaluationService, "get_nodes_for_metrics", lambda *_args: {"llm": [node]})
    flask_app = Flask(__name__)

    with flask_app.test_request_context(
        "/?evaluation_framework=ragas&locale=en-US", json={"file_id": upload.id}, headers={"Cookie": "locale=ja-JP"}
    ):
        template = unwrap(controller.EvaluationDatasetTemplateDownloadApi.post)(
            controller.EvaluationDatasetTemplateDownloadApi(), EvaluationTarget(_CONTEXT, TargetKind.APPS, app.id)
        )
        saved_config = unwrap(controller.EvaluationDetailApi.put)(
            controller.EvaluationDetailApi(), EvaluationTarget(_CONTEXT, TargetKind.APPS, app.id)
        )
        columns = unwrap(controller.EvaluationTemplateColumnsApi.post)(
            controller.EvaluationTemplateColumnsApi(), EvaluationTarget(_CONTEXT, TargetKind.APPS, app.id)
        )
        started = unwrap(controller.EvaluationRunApi.post)(
            controller.EvaluationRunApi(), EvaluationTarget(_CONTEXT, TargetKind.APPS, app.id)
        )
        metrics = unwrap(controller.EvaluationMetricsApi.get)(
            controller.EvaluationMetricsApi(), EvaluationTarget(_CONTEXT, TargetKind.APPS, app.id)
        )
        defaults = unwrap(controller.EvaluationDefaultMetricsApi.get)(
            controller.EvaluationDefaultMetricsApi(), EvaluationTarget(_CONTEXT, TargetKind.APPS, app.id)
        )
        nodes = unwrap(controller.EvaluationNodeInfoApi.post)(
            controller.EvaluationNodeInfoApi(), EvaluationTarget(_CONTEXT, TargetKind.APPS, app.id)
        )

    assert template.data == b"template"
    assert template_languages == ["en-US"]
    assert saved_config["evaluation_framework"] == "ragas"
    assert columns["columns"] == [{"name": "query", "type": "string"}]
    assert started["id"] == run.id
    assert "llm" in metrics["metrics"]
    assert defaults["default_metrics"][0]["metric"] == "answer_relevancy"
    assert nodes["llm"][0]["node_id"] == "llm-1"


def test_evaluation_configuration_routes_report_invalid_target_configuration(
    sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = make_account()
    app = make_app(app_id="target-1", mode=AppMode.WORKFLOW)
    dataset = make_dataset(dataset_id=str(uuid4()))
    sqlite_session.add_all([app, dataset])
    sqlite_session.commit()
    monkeypatch.setattr(controller, "current_account_with_tenant", lambda: (account, "tenant-1"))
    monkeypatch.setattr(dataset_controller, "current_account_with_tenant", lambda: (account, "tenant-1"))
    monkeypatch.setattr(dify_config, "RBAC_ENABLED", False)

    def invalid_config(*_args: object, **_kwargs: object) -> None:
        raise ValueError("invalid evaluation configuration")

    monkeypatch.setattr(EvaluationService, "generate_dataset_template", invalid_config)
    monkeypatch.setattr(EvaluationService, "save_evaluation_config", invalid_config)
    monkeypatch.setattr(EvaluationService, "get_dataset_column_names", invalid_config)
    flask_app = Flask(__name__)
    with flask_app.test_request_context("/", json={}):
        for route, http_error in (
            (
                lambda: unwrap(controller.EvaluationDatasetTemplateDownloadApi.post)(
                    controller.EvaluationDatasetTemplateDownloadApi(),
                    EvaluationTarget(_CONTEXT, TargetKind.APPS, app.id),
                ),
                EvaluationDatasetInvalidHTTPError,
            ),
            (
                lambda: unwrap(controller.EvaluationDetailApi.put)(
                    controller.EvaluationDetailApi(), EvaluationTarget(_CONTEXT, TargetKind.APPS, app.id)
                ),
                EvaluationConfigInvalidHTTPError,
            ),
            (
                lambda: unwrap(controller.EvaluationTemplateColumnsApi.post)(
                    controller.EvaluationTemplateColumnsApi(), EvaluationTarget(_CONTEXT, TargetKind.APPS, app.id)
                ),
                EvaluationDatasetInvalidHTTPError,
            ),
            (
                lambda: unwrap(dataset_controller.DatasetEvaluationDetailApi.put)(
                    dataset_controller.DatasetEvaluationDetailApi(), sqlite_session, UUID(dataset.id)
                ),
                EvaluationConfigInvalidHTTPError,
            ),
        ):
            with pytest.raises(http_error, match="invalid evaluation configuration"):
                route()


def test_saving_an_invalid_configuration_keeps_its_reason_under_its_own_code(
    sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = make_app(app_id="target-1", mode=AppMode.WORKFLOW)
    sqlite_session.add(app)
    sqlite_session.commit()
    reason = "answer_relevancy needs a default embedding model."

    def invalid_config(*_args: object, **_kwargs: object) -> None:
        raise ValueError(reason)

    monkeypatch.setattr(EvaluationService, "save_evaluation_config", invalid_config)
    with Flask(__name__).test_request_context("/", json={}):
        with pytest.raises(EvaluationConfigInvalidHTTPError) as raised:
            unwrap(controller.EvaluationDetailApi.put)(
                controller.EvaluationDetailApi(), EvaluationTarget(_CONTEXT, TargetKind.APPS, app.id)
            )

    assert raised.value.data == {"code": "evaluation_config_invalid", "message": reason, "status": 400}


def test_dataset_routes_scope_config_runs_and_files_to_the_dataset(
    sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = make_account(interface_language="fr-FR")
    dataset = make_dataset(dataset_id=str(uuid4()))
    upload = make_upload_file(file_id=str(uuid4()), name="dataset.csv")
    sqlite_session.add_all([dataset, upload])
    run = _evaluation_run(
        sqlite_session,
        run_id=str(uuid4()),
        target_id=dataset.id,
        target_type=EvaluationTargetType.KNOWLEDGE_BASE,
        status=EvaluationRunStatus.RUNNING,
        dataset_file_id=upload.id,
    )
    config = sqlite_session.get(EvaluationConfiguration, run.evaluation_config_id)
    assert config is not None
    monkeypatch.setattr(dataset_controller, "current_account_with_tenant", lambda: (account, "tenant-1"))
    monkeypatch.setattr(dify_config, "RBAC_ENABLED", False)
    monkeypatch.setattr(storage, "load_once", lambda _key: b"index,query\n1,hello\n")
    template_languages: list[str] = []

    def generate_retrieval_template(*, language: str) -> tuple[bytes, str]:
        template_languages.append(language)
        return b"template", "dataset.xlsx"

    monkeypatch.setattr(EvaluationService, "generate_retrieval_dataset_template", generate_retrieval_template)
    monkeypatch.setattr(EvaluationService, "save_evaluation_config", lambda *_args: config)
    monkeypatch.setattr(EvaluationService, "start_evaluation_run", lambda **_kwargs: run)
    monkeypatch.setattr(EvaluationService, "retry_evaluation_run", lambda **_kwargs: run)
    monkeypatch.setattr(
        controller.file_helpers,
        "get_signed_file_url",
        lambda *, upload_file_id, as_attachment: f"/download/{upload_file_id}?attachment={as_attachment}",
    )
    flask_app = Flask(__name__)

    with flask_app.test_request_context("/?page=1&page_size=10&locale=zh-Hans", json={"file_id": upload.id}):
        template = unwrap(dataset_controller.DatasetEvaluationTemplateDownloadApi.post)(
            dataset_controller.DatasetEvaluationTemplateDownloadApi(), sqlite_session, UUID(dataset.id)
        )
        detail = unwrap(dataset_controller.DatasetEvaluationDetailApi.get)(
            dataset_controller.DatasetEvaluationDetailApi(), sqlite_session, UUID(dataset.id)
        )
        saved = unwrap(dataset_controller.DatasetEvaluationDetailApi.put)(
            dataset_controller.DatasetEvaluationDetailApi(), sqlite_session, UUID(dataset.id)
        )
        logs = unwrap(dataset_controller.DatasetEvaluationLogsApi.get)(
            dataset_controller.DatasetEvaluationLogsApi(), sqlite_session, UUID(dataset.id)
        )
        started = unwrap(dataset_controller.DatasetEvaluationRunApi.post)(
            dataset_controller.DatasetEvaluationRunApi(), sqlite_session, UUID(dataset.id)
        )
        run_detail = unwrap(dataset_controller.DatasetEvaluationRunDetailApi.get)(
            dataset_controller.DatasetEvaluationRunDetailApi(), sqlite_session, UUID(dataset.id), UUID(run.id)
        )
        cancelled = unwrap(dataset_controller.DatasetEvaluationRunCancelApi.post)(
            dataset_controller.DatasetEvaluationRunCancelApi(), sqlite_session, UUID(dataset.id), UUID(run.id)
        )
        retried = unwrap(dataset_controller.DatasetEvaluationRunRetryApi.post)(
            dataset_controller.DatasetEvaluationRunRetryApi(), sqlite_session, UUID(dataset.id), UUID(run.id)
        )
        metrics = unwrap(dataset_controller.DatasetEvaluationMetricsApi.get)(
            dataset_controller.DatasetEvaluationMetricsApi(), sqlite_session, UUID(dataset.id)
        )
        file_response = unwrap(dataset_controller.DatasetEvaluationFileDownloadApi.get)(
            dataset_controller.DatasetEvaluationFileDownloadApi(), sqlite_session, UUID(dataset.id), UUID(upload.id)
        )

    assert template.data == b"template"
    assert template_languages == ["zh-Hans"]
    assert detail["evaluation_framework"] == "ragas"
    assert saved["evaluation_framework"] == "ragas"
    assert logs["data"][0]["id"] == run.id
    assert started["id"] == run.id
    assert run_detail["run"]["id"] == run.id
    assert cancelled["status"] == "cancelled"
    assert retried["id"] == run.id
    assert "faithfulness" not in metrics["metrics"]
    assert file_response["id"] == upload.id


def test_evaluator_workflow_routes_list_versions_and_associated_apps(sqlite_session: Session) -> None:
    account = make_account()
    app = make_app(app_id=str(uuid4()), mode=AppMode.WORKFLOW, created_by=account.id)
    workflow = make_workflow(
        workflow_id=str(uuid4()),
        app_id=app.id,
        version="1",
        marked_name="Judge",
        kind=WorkflowKind.EVALUATION,
        created_by=account.id,
    )
    app.workflow_id = workflow.id
    sqlite_session.add_all([account, app, workflow])
    run = _evaluation_run(sqlite_session, target_id=app.id)
    config = sqlite_session.get(EvaluationConfiguration, run.evaluation_config_id)
    assert config is not None
    config.evaluator_app_id = app.id
    sqlite_session.commit()
    flask_app = Flask(__name__)

    with flask_app.test_request_context("/?page=1&limit=5&named_only=true&keyword=judge"):
        listed = unwrap(controller.AvailableEvaluationWorkflowsApi.get)(
            controller.AvailableEvaluationWorkflowsApi(), _CONTEXT
        )
        associated = unwrap(controller.EvaluationWorkflowAssociatedTargetsApi.get)(
            controller.EvaluationWorkflowAssociatedTargetsApi(), _CONTEXT, UUID(app.id)
        )

    assert listed["items"][0]["app_name"] == app.name
    assert listed["items"][0]["kind"] == "evaluation"
    assert listed["has_more"] is False
    assert associated["items"] == [{"target_type": "apps", "target_id": app.id, "target_name": app.name}]

    with flask_app.test_request_context("/?user_id=another-account"), pytest.raises(Forbidden):
        unwrap(controller.AvailableEvaluationWorkflowsApi.get)(controller.AvailableEvaluationWorkflowsApi(), _CONTEXT)

    workflow.version = Workflow.VERSION_DRAFT
    sqlite_session.commit()
    with pytest.raises(NotFound):
        unwrap(controller.EvaluationWorkflowAssociatedTargetsApi.get)(
            controller.EvaluationWorkflowAssociatedTargetsApi(), _CONTEXT, UUID(app.id)
        )

    workflow.version = "1"
    app.workflow_id = None
    sqlite_session.commit()
    with pytest.raises(NotFound):
        unwrap(controller.EvaluationWorkflowAssociatedTargetsApi.get)(
            controller.EvaluationWorkflowAssociatedTargetsApi(), _CONTEXT, UUID(app.id)
        )


def test_available_evaluation_workflows_excludes_apps_without_run_permission(
    sqlite_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    config_overrides: Callable[..., None],
) -> None:
    config_overrides(RBAC_ENABLED=True)
    account = make_account()
    apps: list[App] = []
    workflows = []
    for name in ("Allowed evaluator", "Denied evaluator"):
        app_id = str(uuid4())
        workflow_id = str(uuid4())
        apps.append(make_app(app_id=app_id, name=name, mode=AppMode.WORKFLOW, workflow_id=workflow_id))
        workflows.append(
            make_workflow(
                workflow_id=workflow_id,
                app_id=app_id,
                kind=WorkflowKind.EVALUATION,
                version="1",
                created_by=account.id,
            )
        )
    sqlite_session.add_all([account, *apps, *workflows])
    sqlite_session.commit()
    monkeypatch.setattr(
        "services.app.access.enterprise_rbac_service.RBACService.MyPermissions.get",
        lambda *_args: MyPermissionsResponse.model_validate(
            {
                "app": {
                    "overrides": [
                        {"resource_id": apps[0].id, "permission_keys": ["app.acl.test_and_run"]},
                        {"resource_id": apps[1].id, "permission_keys": ["app.acl.preview"]},
                    ]
                }
            }
        ),
    )
    monkeypatch.setattr(
        "services.app.access.enterprise_rbac_service.RBACService.AppAccess.whitelist_resources",
        lambda *_args: ResourceWhitelistResources(unrestricted=True),
    )

    with Flask(__name__).test_request_context("/?page=1&limit=1"):
        listed = unwrap(controller.AvailableEvaluationWorkflowsApi.get)(
            controller.AvailableEvaluationWorkflowsApi(), _CONTEXT
        )

        associated = unwrap(controller.EvaluationWorkflowAssociatedTargetsApi.get)
        assert associated(controller.EvaluationWorkflowAssociatedTargetsApi(), _CONTEXT, UUID(apps[0].id)) == {
            "items": []
        }
        with pytest.raises(NotFound):
            associated(controller.EvaluationWorkflowAssociatedTargetsApi(), _CONTEXT, UUID(apps[1].id))

    assert [item["app_id"] for item in listed["items"]] == [apps[0].id]
    assert listed["has_more"] is False


@pytest.mark.parametrize("kind", [TargetKind.AGENTS, TargetKind.SNIPPETS])
def test_target_admission_limits_agent_and_snippet_to_workspace(
    sqlite_session: Session, account_application_services: ApplicationServices, kind: TargetKind
) -> None:
    target_id = str(uuid4())
    if kind == TargetKind.AGENTS:
        sqlite_session.add(make_test_agent(agent_id=target_id, app_id=str(uuid4()), source=AgentSource.AGENT_APP))
    else:
        sqlite_session.add(CustomizedSnippet(id=target_id, tenant_id="tenant-1", name="Target"))
    sqlite_session.commit()
    runs = account_application_services.evaluations.runs
    assert runs.admit(_CONTEXT, kind, target_id) == EvaluationTarget(_CONTEXT, kind, target_id)
    with pytest.raises(EvaluationNotFoundError):
        runs.admit(_CONTEXT._replace(active_workspace_id="other"), kind, target_id)


def test_retry_closes_scoped_readers_before_storage_and_rejects_foreign_run(
    sqlite_session: Session, sqlite_session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    upload = make_upload_file(file_id=str(uuid4()), name="dataset.csv")
    sqlite_session.add(upload)
    run_id = str(uuid4())
    _evaluation_run(sqlite_session, run_id=run_id, status=EvaluationRunStatus.FAILED, dataset_file_id=upload.id)
    readers: list[Session] = []
    loaded: list[str] = []

    def track_reader(session: Session, *_args: object) -> None:
        readers.append(session)

    def load(key: str) -> bytes:
        loaded.append(key)
        assert len(readers) == 2
        assert all(not session.in_transaction() for session in readers)
        return b""

    monkeypatch.setattr(storage, "load_once", load)
    retry = unwrap(controller.EvaluationRunRetryApi.post)
    event.listen(sqlite_session_factory, "after_begin", track_reader)
    try:
        target = EvaluationTarget(_CONTEXT, TargetKind.APPS, "target-1")
        with pytest.raises(BadRequest, match="dataset file is empty"):
            retry(controller.EvaluationRunRetryApi(), target, UUID(run_id))
        with pytest.raises(NotFound, match="run not found"):
            retry(
                controller.EvaluationRunRetryApi(), EvaluationTarget(_CONTEXT, TargetKind.APPS, "foreign"), UUID(run_id)
            )
    finally:
        event.remove(sqlite_session_factory, "after_begin", track_reader)
    assert loaded == [upload.key]
    assert sqlite_session.get_one(EvaluationRun, run_id).status == EvaluationRunStatus.FAILED


def test_target_rbac_denial_precedes_target_and_payload_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    def deny(**_kwargs: object) -> None:
        raise Forbidden("denied")

    monkeypatch.setattr(controller, "enforce_rbac_checks", deny)

    @controller.evaluation_target_required(app_permission=controller.RBACPermission.APP_TEST_AND_RUN)
    def view(_resource: object, _target: EvaluationTarget) -> None:
        pytest.fail("A denied target must not reach the payload parser")

    with pytest.raises(Forbidden, match="denied"):
        view(None, _CONTEXT, evaluate_target_type="apps", evaluate_target_id=uuid4())


def test_target_admission_hides_non_app_backed_agents(
    sqlite_session: Session,
    account_application_services: ApplicationServices,
) -> None:
    agent_id = str(uuid4())
    sqlite_session.add(make_test_agent(agent_id=agent_id, app_id=str(uuid4()), source=AgentSource.ROSTER))
    sqlite_session.commit()
    with pytest.raises(EvaluationNotFoundError):
        account_application_services.evaluations.runs.admit(_CONTEXT, TargetKind.AGENTS, agent_id)

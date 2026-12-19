import json
from collections.abc import Callable, Sequence
from datetime import datetime
from io import BytesIO
from typing import Protocol, cast, runtime_checkable

import pytest
from blinker import Signal
from flask import Flask
from pydantic import ValidationError
from sqlalchemy import event, select
from sqlalchemy.orm import ORMExecuteState, Session, sessionmaker
from werkzeug.datastructures import FileStorage
from werkzeug.exceptions import BadRequest, HTTPException, NotFound

from adapters.workflow.authoring import WorkflowDraftOperations
from constants import HIDDEN_VALUE
from controllers.common.errors import PaidPlanRequiredError
from controllers.openapi import app_release, app_workflow
from controllers.openapi._errors import (
    DraftChanged,
    DraftNotFound,
    EndUserAuthInTriggerWorkflow,
    EndUserAuthInWorkflowTool,
    EnvVariableNotFound,
    NodeNotFound,
    OpenApiError,
    RunNotFound,
    SecretMaskNotSecret,
    SecretMaskUnknownId,
    TestCredentialsNotReady,
    VersionNotFound,
)
from controllers.openapi._hints import cursor_after, next_page_hint
from controllers.openapi._models import (
    AdvancedChatNodeRunPayload,
    EnvVariableListResponse,
    EnvVariableSetPayload,
    NodeRunPayload,
    PublishPayload,
    PublishResponse,
    RestoreResponse,
    RunListQuery,
    VersionListQuery,
    VersionListResponse,
)
from controllers.openapi._upload import UploadParts, file_fields
from controllers.openapi.app_release import AppVersionListApi, AppVersionRestoreApi
from controllers.openapi.app_workflow import (
    AppEnvItemApi,
    AppEnvListApi,
    AppPublishApi,
    AppRunNodeListApi,
    run_draft_node,
)
from controllers.openapi.auth.admission import AppCallerContext
from core.helper import encrypter
from enums.account import TenantAccountRole
from enums.creator import CreatorUserRole
from events.app_event import app_draft_workflow_was_synced
from extensions.ext_application_services import ApplicationServices
from graphon.enums import WorkflowNodeExecutionStatus
from graphon.variables import SecretVariable, StringVariable, VariableBase
from machinery.context import RequestContext
from models.account import Account, TenantAccountJoin
from models.enums import AppStatus
from models.model import App, AppMode, IconType
from models.workflow import Workflow, WorkflowNodeExecutionModel, WorkflowNodeExecutionTriggeredFrom, WorkflowType
from repositories.workflow.app_versions import read_dsl_revision
from services.entities.upload_file import FileUploadActor, FileUploadContext
from services.errors.evaluation import EvaluationDisabledError, EvaluationPlanRequiredError
from services.workflow.tool_credentials import (
    WorkflowToolEndUserAuthError,
    WorkflowTriggerEndUserAuthError,
)
from services.workflow_service import WorkflowService
from services.workflow_test_credentials import (
    TestCredentialNotReadyError,
    TestCredentialReadiness,
    TestCredentialState,
    TestCredentialStatus,
)
from tests.helpers.unit.model_factories import make_tenant
from tests.unit_tests.controllers.openapi.conftest import openapi_endpoint_spec

WORKSPACE_ID = "00000000-0000-4000-8000-000000000001"
APP_ID = "00000000-0000-4000-8000-000000000002"
ACCOUNT_ID = "00000000-0000-4000-8000-000000000003"
VERSION_ID = "00000000-0000-4000-8000-000000000004"


@runtime_checkable
class _EndpointView(Protocol):
    """Structural stand-in for a `view` carrying the attributes `@endpoint` attaches."""

    __handler__: Callable[..., object]


@pytest.fixture(autouse=True)
def _identity_secret_encryption(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep secret variables readable without the workspace key provider."""
    monkeypatch.setattr(encrypter, "encrypt_token", lambda **kwargs: kwargs["token"])
    monkeypatch.setattr(encrypter, "decrypt_token", lambda **kwargs: kwargs["token"])


@pytest.fixture(autouse=True)
def _services(monkeypatch: pytest.MonkeyPatch, application_service_graph: ApplicationServices) -> None:
    monkeypatch.setattr(app_workflow, "application_services", lambda: application_service_graph)
    monkeypatch.setattr(app_release, "application_services", lambda: application_service_graph)


@pytest.fixture
def service(application_service_graph: ApplicationServices) -> WorkflowService:
    drafts = application_service_graph.workflow_authoring.drafts
    assert isinstance(drafts, WorkflowDraftOperations)
    return drafts.workflow


@pytest.fixture
def ctx(sqlite_session: Session) -> AppCallerContext:
    app = App(
        id=APP_ID,
        tenant_id=WORKSPACE_ID,
        name="a",
        description="",
        mode=AppMode.WORKFLOW,
        icon_type=IconType.EMOJI,
        icon="robot",
        icon_background="#FFFFFF",
        status=AppStatus.NORMAL,
        enable_site=True,
        enable_api=True,
    )
    actor = Account(name="tester", email="tester@example.com")
    actor.id = ACCOUNT_ID
    membership = TenantAccountJoin(tenant_id=WORKSPACE_ID, account_id=ACCOUNT_ID, role=TenantAccountRole.EDITOR)
    sqlite_session.add_all([app, actor, make_tenant(tenant_id=WORKSPACE_ID), membership])
    sqlite_session.commit()
    return AppCallerContext(
        tenant_id=WORKSPACE_ID,
        app_id=APP_ID,
        caller_id=ACCOUNT_ID,
        caller_role=CreatorUserRole.ACCOUNT,
        mode=AppMode.WORKFLOW,
    )


def _workflow(
    *, version: str = Workflow.VERSION_DRAFT, graph: str = "{}", environment_variables: Sequence[VariableBase] = ()
) -> Workflow:
    return Workflow.new(
        tenant_id=WORKSPACE_ID,
        app_id=APP_ID,
        type=WorkflowType.WORKFLOW,
        version=version,
        graph=graph,
        features="{}",
        created_by=ACCOUNT_ID,
        environment_variables=environment_variables,
        conversation_variables=[],
        rag_pipeline_variables=[],
    )


def _add_draft(session: Session, *, graph: str = "{}", environment_variables: Sequence[VariableBase] = ()) -> Workflow:
    draft = _workflow(graph=graph, environment_variables=environment_variables)
    session.add(draft)
    session.commit()
    return draft


def _env(session: Session, draft: Workflow) -> list[tuple[str, object, type]]:
    session.refresh(draft)
    return [(variable.id, variable.value, type(variable)) for variable in draft.environment_variables]


def test_env_variable_view_masks_only_secrets_that_have_a_value(ctx: AppCallerContext, sqlite_session: Session) -> None:
    """An empty secret reads back empty, not masked: masking it would claim a value that is not there."""
    secret = SecretVariable(id="s", name="KEY", value="plain", selector=["env", "KEY"])
    empty_secret = SecretVariable(id="e", name="BLANK", value="", selector=["env", "BLANK"])
    plain = StringVariable(id="p", name="URL", value="https://x", selector=["env", "URL"])
    _add_draft(sqlite_session, environment_variables=[secret, empty_secret, plain])
    api = AppEnvListApi()
    rows = cast(EnvVariableListResponse, cast(_EndpointView, api.get).__handler__(api, ctx, APP_ID)).data
    assert [row.value for row in rows] == [encrypter.full_mask_token(), "", "https://x"]


def test_run_list_hints_the_next_cursor() -> None:
    [hint] = next_page_hint(
        op="get.run",
        path_args={"app_id": "app-1"},
        query=RunListQuery(limit=1),
        page=cursor_after(last_id="run-1", has_more=True),
    )
    assert hint.input == {"app_id": "app-1", "limit": 1, "triggered_from": "debugging", "last_id": "run-1"}


@pytest.mark.parametrize("mask", [encrypter.full_mask_token(), HIDDEN_VALUE])
def test_set_env_rejects_mask_for_unknown_id(
    mask: str,
    app: Flask,
    ctx: AppCallerContext,
    sqlite_session: Session,
) -> None:
    """Sending the mask for an id that is not a stored secret must not encrypt the
    literal mask into the draft (the bug: it silently succeeded, storing `[__HIDDEN__]`)."""
    draft = _add_draft(sqlite_session)

    body = EnvVariableSetPayload(name="KEY", value_type="secret", value=mask)
    api = AppEnvItemApi()
    with app.test_request_context("/openapi/v1/apps/app-1/env/unknown-id", method="PUT"):
        with pytest.raises(SecretMaskUnknownId):
            cast(_EndpointView, api.put).__handler__(api, ctx, "app-1", "unknown-id", body=body)

    assert _env(sqlite_session, draft) == []


@pytest.mark.parametrize("mask", [encrypter.full_mask_token(), HIDDEN_VALUE])
def test_set_env_accepts_mask_for_a_stored_secret(
    mask: str,
    app: Flask,
    ctx: AppCallerContext,
    sqlite_session: Session,
) -> None:
    """The same mask for an id that *is* a stored secret keeps the existing flow working."""
    stored = SecretVariable(id="s-1", name="KEY", value="plain", selector=["env", "KEY"])
    draft = _add_draft(sqlite_session, environment_variables=[stored])

    body = EnvVariableSetPayload(name="KEY", value_type="secret", value=mask)
    api = AppEnvItemApi()
    with app.test_request_context("/openapi/v1/apps/app-1/env/s-1", method="PUT"):
        cast(_EndpointView, api.put).__handler__(api, ctx, "app-1", "s-1", body=body)

    assert _env(sqlite_session, draft) == [("s-1", "plain", SecretVariable)]
    assert draft.updated_by == ACCOUNT_ID


def test_new_secret_is_encrypted_under_the_draft_lock_and_preserves_other_variables(
    ctx: AppCallerContext,
    sqlite_session: Session,
    sqlite_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = StringVariable(id="existing", name="URL", value="https://x", selector=["env", "URL"])
    draft = _add_draft(sqlite_session, environment_variables=[original])
    actions: list[str] = []

    def prepare(tenant_id: str) -> Callable[[str], str]:
        assert tenant_id == WORKSPACE_ID
        actions.append("prepare")

        def encrypt(value: str) -> str:
            assert value == "private"
            actions.append("encrypt")
            return "ciphertext"

        return encrypt

    def capture_lock(state: ORMExecuteState) -> None:
        if "FOR UPDATE" in str(state.statement):
            actions.append("lock")

    monkeypatch.setattr("adapters.workflow.authoring.prepare_token_encryption", prepare)
    event.listen(sqlite_session_factory, "do_orm_execute", capture_lock)
    try:
        body = EnvVariableSetPayload(name="KEY", value_type="secret", value="private")
        api = AppEnvItemApi()
        cast(_EndpointView, api.put).__handler__(api, ctx, APP_ID, "secret-id", body=body)
    finally:
        event.remove(sqlite_session_factory, "do_orm_execute", capture_lock)

    assert actions == ["prepare", "lock", "encrypt"]
    sqlite_session.refresh(draft)
    values = json.loads(draft._environment_variables)
    assert [(name, item["value"]) for name, item in values.items()] == [("URL", "https://x"), ("KEY", "ciphertext")]


@pytest.mark.parametrize("invalid_name", ["", "EXISTING"])
def test_invalid_variable_rolls_back_without_replacing_the_existing_value(
    ctx: AppCallerContext,
    sqlite_session: Session,
    invalid_name: str,
) -> None:
    original = StringVariable(id="existing", name="EXISTING", value="old", selector=["env", "EXISTING"])
    draft = _add_draft(sqlite_session, environment_variables=[original])
    body = EnvVariableSetPayload(name=invalid_name, value_type="string", value="new")
    api = AppEnvItemApi()
    with pytest.raises(BadRequest):
        cast(_EndpointView, api.put).__handler__(api, ctx, APP_ID, "other", body=body)
    assert _env(sqlite_session, draft) == [("existing", "old", StringVariable)]


@pytest.mark.parametrize("mask", [encrypter.full_mask_token(), HIDDEN_VALUE])
def test_set_env_rejects_the_mask_as_a_plain_value(
    mask: str,
    app: Flask,
    ctx: AppCallerContext,
    sqlite_session: Session,
) -> None:
    """Re-typing a stored secret as a string while sending the mask would store the mask text
    and destroy the secret."""
    stored = SecretVariable(id="s-1", name="KEY", value="plain", selector=["env", "KEY"])
    draft = _add_draft(sqlite_session, environment_variables=[stored])

    body = EnvVariableSetPayload(name="KEY", value_type="string", value=mask)
    api = AppEnvItemApi()
    with app.test_request_context("/openapi/v1/apps/app-1/env/s-1", method="PUT"):
        with pytest.raises(SecretMaskNotSecret):
            cast(_EndpointView, api.put).__handler__(api, ctx, "app-1", "s-1", body=body)

    assert _env(sqlite_session, draft) == [("s-1", "plain", SecretVariable)]


def test_set_env_without_a_draft_is_not_found(
    app: Flask,
    ctx: AppCallerContext,
    sqlite_session: Session,
) -> None:
    body = EnvVariableSetPayload(name="KEY", value_type="string", value="v")
    api = AppEnvItemApi()
    with app.test_request_context("/openapi/v1/apps/app-1/env/e-1", method="PUT"):
        with pytest.raises(DraftNotFound):
            cast(_EndpointView, api.put).__handler__(api, ctx, "app-1", "e-1", body=body)

    assert sqlite_session.scalars(select(Workflow)).all() == []


def test_delete_env_without_a_draft_is_not_found(
    app: Flask,
    ctx: AppCallerContext,
    sqlite_session: Session,
) -> None:
    api = AppEnvItemApi()
    with app.test_request_context("/openapi/v1/apps/app-1/env/e-1", method="DELETE"):
        with pytest.raises(DraftNotFound):
            cast(_EndpointView, api.delete).__handler__(api, ctx, "app-1", "e-1")

    assert sqlite_session.scalars(select(Workflow)).all() == []


def test_delete_env_with_an_unknown_id_is_not_found(
    app: Flask,
    ctx: AppCallerContext,
    sqlite_session: Session,
) -> None:
    """An unknown id must not report success while deleting nothing."""
    stored = StringVariable(id="e-1", name="KEY", value="v", selector=["env", "KEY"])
    draft = _add_draft(sqlite_session, environment_variables=[stored])

    api = AppEnvItemApi()
    with app.test_request_context("/openapi/v1/apps/app-1/env/typo", method="DELETE"):
        with pytest.raises(EnvVariableNotFound):
            cast(_EndpointView, api.delete).__handler__(api, ctx, "app-1", "typo")

    assert _env(sqlite_session, draft) == [("e-1", "v", StringVariable)]


def test_delete_env_removes_a_stored_variable(
    app: Flask,
    ctx: AppCallerContext,
    sqlite_session: Session,
) -> None:
    stored = StringVariable(id="e-1", name="KEY", value="v", selector=["env", "KEY"])
    kept = StringVariable(id="e-2", name="URL", value="https://x", selector=["env", "URL"])
    draft = _add_draft(sqlite_session, environment_variables=[stored, kept])

    api = AppEnvItemApi()
    with app.test_request_context("/openapi/v1/apps/app-1/env/e-1", method="DELETE"):
        cast(_EndpointView, api.delete).__handler__(api, ctx, "app-1", "e-1")

    assert _env(sqlite_session, draft) == [("e-2", "https://x", StringVariable)]


def test_set_env_payload_rejects_a_value_type_the_console_does_not_allow() -> None:
    with pytest.raises(ValidationError):
        EnvVariableSetPayload(name="KEY", value_type="boolean", value=True)


def test_restore_rejects_a_garbage_version_id(ctx: AppCallerContext) -> None:
    api = AppVersionRestoreApi()
    with pytest.raises(VersionNotFound):
        cast(_EndpointView, api.post).__handler__(api, ctx, APP_ID, "not-a-uuid")


def test_version_list_excludes_the_draft(ctx: AppCallerContext, sqlite_session: Session) -> None:
    _add_draft(sqlite_session)
    published = _workflow(version=Workflow.version_from_datetime(datetime(2026, 10, 1, 12, 0, 0)))
    sqlite_session.add(published)
    owner = sqlite_session.get(App, APP_ID)
    assert owner
    owner.workflow_id = published.id
    sqlite_session.commit()

    api = AppVersionListApi()
    response = cast(_EndpointView, api.get).__handler__(api, ctx, APP_ID, query=VersionListQuery())
    assert [(row.id, row.current) for row in cast(VersionListResponse, response).data] == [(published.id, True)]


def test_restore_returns_the_hash_an_import_checks(ctx: AppCallerContext, sqlite_session: Session) -> None:
    source = _workflow(version="v1", graph=_branch_skipping_graph())
    source.id = VERSION_ID
    sqlite_session.add(source)
    sqlite_session.commit()

    api = AppVersionRestoreApi()
    with app_draft_workflow_was_synced.muted():
        response = cast(_EndpointView, api.post).__handler__(api, ctx, APP_ID, VERSION_ID)
    restored = sqlite_session.scalar(select(Workflow).where(Workflow.version == Workflow.VERSION_DRAFT))
    assert restored is not None
    assert restored.created_by == ACCOUNT_ID
    assert cast(RestoreResponse, response).draft_hash == read_dsl_revision(restored).token


def test_run_node_list_is_not_found_for_a_run_of_another_app(
    app: Flask,
    monkeypatch: pytest.MonkeyPatch,
    application_service_graph: ApplicationServices,
) -> None:
    """Match describe: an unknown run is a 404, not an empty step list."""
    step_reads: list[object] = []
    monkeypatch.setattr(
        application_service_graph.workflow_runs,
        "get_workflow_run_node_executions",
        lambda *args, **kwargs: step_reads.append((args, kwargs)),
    )
    run_id = "11111111-1111-4111-8111-111111111111"
    ctx = RequestContext("r", None, ACCOUNT_ID, WORKSPACE_ID)

    api = AppRunNodeListApi()
    with app.test_request_context(f"/openapi/v1/apps/app-1/runs/{run_id}/nodes"):
        with pytest.raises(RunNotFound):
            cast(_EndpointView, api.get).__handler__(api, ctx, APP_ID, run_id)

    assert step_reads == []


@pytest.mark.parametrize("payload_cls", [NodeRunPayload, AdvancedChatNodeRunPayload])
def test_node_run_payload_accepts_files_and_forbids_attachments(payload_cls: type[NodeRunPayload]) -> None:
    assert payload_cls.model_validate({"inputs": {}, "files": None}).files is None
    with pytest.raises(ValidationError):
        payload_cls.model_validate({"attachments": []})


def _code_node_graph(node_id: str) -> str:
    return json.dumps({"nodes": [{"id": node_id, "data": {"type": "code"}}], "edges": []})


def _upload_part() -> FileStorage:
    return FileStorage(stream=BytesIO(b"doc"), filename="doc.txt", content_type="text/plain")


def test_run_draft_node_merges_local_files_into_the_inputs(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_session: Session,
    ctx: AppCallerContext,
    service: WorkflowService,
    application_service_graph: ApplicationServices,
) -> None:
    _add_draft(sqlite_session, graph=_code_node_graph("n1"))
    merges: list[tuple[object, ...]] = []

    def merge_files(
        inputs: object,
        files: object,
        *,
        uploader: FileUploadContext,
    ) -> dict[str, object]:
        merges.append((inputs, files, uploader.actor, uploader.tenant_id))
        return {"x": 1, "doc": {"id": "file-1"}}

    node_runs: list[dict[str, object]] = []
    monkeypatch.setattr(app_workflow, "merge_files", merge_files)

    def run(**kwargs: object) -> WorkflowNodeExecutionModel:
        node_runs.append(kwargs)
        execution = WorkflowNodeExecutionModel(
            id="e-1",
            app_id=APP_ID,
            tenant_id=WORKSPACE_ID,
            workflow_id="draft",
            triggered_from=WorkflowNodeExecutionTriggeredFrom.SINGLE_STEP,
            node_id="n1",
            node_type="code",
            inputs=json.dumps(kwargs["user_inputs"]),
            outputs='{"done":true}',
            process_data="{}",
            created_by=ACCOUNT_ID,
            created_by_role=CreatorUserRole.ACCOUNT,
            status=WorkflowNodeExecutionStatus.SUCCEEDED,
        )
        execution.created_at = datetime(2026, 1, 1)
        return execution

    monkeypatch.setattr(service, "run_draft_workflow_node", run)
    parts: UploadParts = {"doc": _upload_part()}

    response = run_draft_node(ctx, "n1", inputs={"x": 1}, query="", files=parts)
    assert response.outputs == {"done": True}
    assert response.created_by_account
    assert response.created_by_account.id == ACCOUNT_ID

    assert merges == [
        (
            {"x": 1},
            parts,
            FileUploadActor(id=ctx.caller_id, creator_role=ctx.caller_role),
            ctx.tenant_id,
        )
    ]
    assert [run["user_inputs"] for run in node_runs] == [{"x": 1, "doc": {"id": "file-1"}}]
    assert node_runs[0]["knowledge_retrieval"] is application_service_graph.knowledge.retrieval
    assert node_runs[0]["reject_unread_inputs"] is True


def test_run_draft_node_lists_unready_test_credentials(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_session: Session,
    ctx: AppCallerContext,
    service: WorkflowService,
) -> None:
    _add_draft(sqlite_session, graph=_code_node_graph("n1"))
    readiness = TestCredentialReadiness(
        credentials=(
            TestCredentialState(
                node_id="n1", node_ids=("n1",), credential_id=None, check=None, status=TestCredentialStatus.DISCONNECTED
            ),
        )
    )

    def run(**_kwargs: object) -> None:
        raise TestCredentialNotReadyError(readiness)

    monkeypatch.setattr(service, "run_draft_workflow_node", run)

    with pytest.raises(TestCredentialsNotReady) as exc:
        run_draft_node(ctx, "n1", inputs={}, query="")

    assert [(detail.type, detail.loc) for detail in exc.value.details or []] == [
        ("disconnected", ["credentials", "n1"])
    ]


def test_node_run_payloads_take_files_as_multipart_parts() -> None:
    assert file_fields(NodeRunPayload) == {"files"}
    assert file_fields(AdvancedChatNodeRunPayload) == {"files"}


def test_revoked_member_cannot_upload_node_files(
    monkeypatch: pytest.MonkeyPatch, sqlite_session: Session, ctx: AppCallerContext
) -> None:
    """Membership can disappear between app admission and preparation of the draft."""
    _add_draft(sqlite_session, graph=_code_node_graph("n1"))
    sqlite_session.delete(sqlite_session.scalars(select(TenantAccountJoin)).one())
    sqlite_session.commit()

    def unexpected_upload(*_args: object, **_kwargs: object) -> None:
        pytest.fail("file upload after membership was revoked")

    monkeypatch.setattr(app_workflow, "merge_files", unexpected_upload)
    with pytest.raises(NotFound, match="account not found"):
        run_draft_node(ctx, "n1", inputs={}, query="", files={"doc": _upload_part()})


@pytest.mark.parametrize("with_files", [True, False])
def test_run_draft_node_closes_read_before_consuming_inputs(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_session: Session,
    sqlite_session_factory: sessionmaker[Session],
    ctx: AppCallerContext,
    with_files: bool,
) -> None:
    _add_draft(sqlite_session, graph=_code_node_graph("n1"))
    readers: list[Session] = []

    def record_reader(session: Session, *_args: object) -> None:
        readers.append(session)

    def merge_files(*_args: object, **_kwargs: object) -> None:
        assert readers
        assert not any(reader.in_transaction() for reader in readers)
        raise RuntimeError("stop before execution")

    monkeypatch.setattr(app_workflow, "merge_files", merge_files)
    event.listen(sqlite_session_factory, "after_begin", record_reader)
    try:
        with pytest.raises(RuntimeError, match="stop before execution"):
            run_draft_node(ctx, "n1", inputs={}, query="", files={"doc": _upload_part()} if with_files else None)
    finally:
        event.remove(sqlite_session_factory, "after_begin", record_reader)


@pytest.mark.parametrize("node_type", ["loop", "iteration", "missing"])
def test_invalid_target_never_uploads_files(
    ctx: AppCallerContext,
    sqlite_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    node_type: str,
) -> None:
    _add_draft(sqlite_session, graph=_code_node_graph("n1").replace("code", node_type))
    monkeypatch.setattr(app_workflow, "merge_files", lambda *_args, **_kwargs: pytest.fail("unexpected upload"))
    with pytest.raises(NodeNotFound if node_type == "missing" else BadRequest):
        run_draft_node(
            ctx, "missing" if node_type == "missing" else "n1", inputs={}, query="", files={"doc": _upload_part()}
        )


def test_workflow_routes_use_stable_contexts() -> None:
    for view in (app_workflow.AppRunListApi.get, app_workflow.AppRunDescribeApi.get, AppRunNodeListApi.get):
        assert openapi_endpoint_spec(view).context == "workspace"
    assert openapi_endpoint_spec(AppEnvListApi.get).context == "app"
    for view in (
        AppPublishApi.post,
        AppEnvItemApi.put,
        AppEnvItemApi.delete,
        app_workflow.WorkflowDraftNodeRunApi.post,
        app_workflow.AdvancedChatDraftNodeRunApi.post,
    ):
        assert openapi_endpoint_spec(view).context == "app_caller"


def _branch_skipping_graph() -> str:
    return json.dumps(
        {
            "nodes": [
                {"id": "start", "data": {"type": "start"}},
                {"id": "branch", "data": {"type": "if-else"}},
                {"id": "producer", "data": {"type": "code", "title": "Producer"}},
                {"id": "consumer", "data": {"type": "answer", "title": "Consumer", "answer": "{{#producer.text#}}"}},
            ],
            "edges": [
                {"source": "start", "target": "branch"},
                {"source": "branch", "target": "producer", "sourceHandle": "true"},
                {"source": "branch", "target": "consumer", "sourceHandle": "false"},
            ],
        }
    )


@pytest.fixture
def publication(
    sqlite_session: Session,
    service: WorkflowService,
    monkeypatch: pytest.MonkeyPatch,
) -> WorkflowService:
    """Use a real publishable draft and isolate only the external receivers."""
    graph: dict[str, object] = {
        "nodes": [{"id": "end", "data": {"type": "end", "outputs": [{"variable": "score"}]}}],
        "edges": [],
    }
    _add_draft(sqlite_session, graph=json.dumps(graph))
    monkeypatch.setattr("services.workflow_service.app_published_workflow_was_updated", Signal())
    return service


def test_publish_preflight_closes_reads_before_credentials(
    app: Flask,
    ctx: AppCallerContext,
    publication: WorkflowService,
    monkeypatch: pytest.MonkeyPatch,
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    """Return the ID and metadata of the version activated by this request."""
    readers: list[Session] = []
    checked: list[str] = []

    def record_reader(session: Session, *_args: object) -> None:
        readers.append(session)

    def validate(draft: Workflow) -> None:
        assert readers
        assert not any(reader.in_transaction() for reader in readers)
        checked.append(draft.app_id)

    monkeypatch.setattr(publication, "_validate_publish_tool_credentials", validate)
    event.listen(sqlite_session_factory, "after_begin", record_reader)
    api = AppPublishApi()
    try:
        with app.test_request_context("/openapi/v1/apps/app-1:publish", method="POST"):
            body = PublishPayload(marked_name="v2", marked_comment="Note")
            response = cast(PublishResponse, cast(_EndpointView, api.post).__handler__(api, ctx, APP_ID, body=body))
    finally:
        event.remove(sqlite_session_factory, "after_begin", record_reader)
    assert checked == [APP_ID]
    with sqlite_session_factory() as session:
        owner = session.get(App, APP_ID)
        version = session.get(Workflow, response.version_id)
        assert owner is not None
        assert version is not None
        assert owner.workflow_id == version.id
        assert (version.marked_name, version.marked_comment, version.created_by) == ("v2", "Note", ACCOUNT_ID)
        assert version.version_number == 1


def test_publication_conflict_does_not_activate_a_stale_draft(
    app: Flask,
    ctx: AppCallerContext,
    publication: WorkflowService,
    monkeypatch: pytest.MonkeyPatch,
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    """Concurrent edits must end in a retryable conflict without publishing unchecked inputs."""
    revisions = iter(range(1, 5))

    def edit(draft: Workflow) -> None:
        with sqlite_session_factory.begin() as writer:
            current = writer.scalars(select(Workflow)).one()
            current.graph = json.dumps({**draft.graph_dict, "revision": next(revisions)})

    monkeypatch.setattr(publication, "_validate_publish_tool_credentials", edit)
    api = AppPublishApi()
    with app.test_request_context("/openapi/v1/apps/app-1:publish", method="POST"):
        with pytest.raises(DraftChanged) as conflict:
            cast(_EndpointView, api.post).__handler__(api, ctx, APP_ID, body=PublishPayload())
    assert conflict.value.code == 409
    assert conflict.value.error_code == "draft_changed"
    with sqlite_session_factory() as reader:
        owner = reader.get(App, APP_ID)
        assert owner is not None
        assert owner.workflow_id is None
        assert reader.scalars(select(Workflow)).one().version == Workflow.VERSION_DRAFT


def test_publish_rechecks_membership_after_credentials(
    app: Flask,
    ctx: AppCallerContext,
    publication: WorkflowService,
    monkeypatch: pytest.MonkeyPatch,
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    """A revocation committed during preflight must prevent both version creation and activation."""

    def revoke(_draft: Workflow) -> None:
        with sqlite_session_factory.begin() as writer:
            writer.delete(writer.scalars(select(TenantAccountJoin)).one())

    monkeypatch.setattr(publication, "_validate_publish_tool_credentials", revoke)
    api = AppPublishApi()
    with app.test_request_context("/openapi/v1/apps/app-1:publish", method="POST"):
        with pytest.raises(NotFound, match="account not found"):
            cast(_EndpointView, api.post).__handler__(api, ctx, APP_ID, body=PublishPayload())
    with sqlite_session_factory() as session:
        owner = session.get(App, APP_ID)
        assert owner is not None
        assert owner.workflow_id is None
        assert session.scalars(select(Workflow)).one().version == Workflow.VERSION_DRAFT


def _published_version(graph: str) -> Workflow:
    version = _workflow(version=Workflow.version_from_datetime(datetime(2026, 10, 1, 12, 0, 0)), graph=graph)
    version.id = VERSION_ID
    version.created_at = datetime(2026, 10, 1, 12, 0, 0)
    return version


@pytest.mark.parametrize("graph", ["{}", "{", ""], ids=["clean", "invalid-json", "empty"])
def test_publish_points_the_app_at_the_new_version(
    app: Flask,
    monkeypatch: pytest.MonkeyPatch,
    sqlite_session: Session,
    ctx: AppCallerContext,
    publication: WorkflowService,
    graph: str,
) -> None:
    publishes: list[dict[str, object]] = []

    def stage_publication(**kwargs: object) -> Workflow:
        publishes.append(kwargs)
        return _published_version(graph)

    monkeypatch.setattr(publication, "stage_publication", stage_publication)

    api = AppPublishApi()
    with app.test_request_context("/openapi/v1/apps/app-1:publish", method="POST"):
        response = cast(_EndpointView, api.post).__handler__(api, ctx, "app-1", body=PublishPayload(marked_name="v2"))

    stored_app = sqlite_session.get(App, APP_ID)
    assert stored_app is not None
    assert [publish["marked_name"] for publish in publishes] == ["v2"]
    assert (stored_app.workflow_id, stored_app.updated_by) == (VERSION_ID, ACCOUNT_ID)
    assert stored_app.updated_at is not None
    assert cast(PublishResponse, response).version_id == VERSION_ID
    assert cast(PublishResponse, response).warning is None


def test_publish_warns_about_references_to_a_skipped_branch(
    app: Flask,
    monkeypatch: pytest.MonkeyPatch,
    ctx: AppCallerContext,
    publication: WorkflowService,
) -> None:
    monkeypatch.setattr(
        publication, "stage_publication", lambda **_kwargs: _published_version(_branch_skipping_graph())
    )

    api = AppPublishApi()
    with app.test_request_context("/openapi/v1/apps/app-1:publish", method="POST"):
        response = cast(_EndpointView, api.post).__handler__(api, ctx, "app-1", body=PublishPayload())

    warning = cast(PublishResponse, response).warning
    assert warning is not None
    assert "Consumer" in warning
    assert "Producer" in warning


def test_publish_refusal_is_a_bad_request(
    app: Flask,
    monkeypatch: pytest.MonkeyPatch,
    sqlite_session: Session,
    ctx: AppCallerContext,
    publication: WorkflowService,
) -> None:

    def stage_publication(**_kwargs: object) -> Workflow:
        raise ValueError("Node l (llm): Missing provider or model configuration")

    monkeypatch.setattr(publication, "stage_publication", stage_publication)

    api = AppPublishApi()
    with app.test_request_context("/openapi/v1/apps/app-1:publish", method="POST"):
        with pytest.raises(BadRequest, match="Missing provider"):
            cast(_EndpointView, api.post).__handler__(api, ctx, "app-1", body=PublishPayload())

    stored_app = sqlite_session.get(App, APP_ID)
    assert stored_app is not None
    assert stored_app.workflow_id is None


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (WorkflowTriggerEndUserAuthError("node-a"), EndUserAuthInTriggerWorkflow),
        (WorkflowToolEndUserAuthError("node-a"), EndUserAuthInWorkflowTool),
    ],
)
def test_publish_refusal_names_the_end_user_auth_mutual_exclusion(
    app: Flask,
    monkeypatch: pytest.MonkeyPatch,
    ctx: AppCallerContext,
    publication: WorkflowService,
    raised: ValueError,
    expected: type[OpenApiError],
) -> None:
    """Both publish-time EndUser restrictions answer with their own code and a way out."""

    def stage_publication(**_kwargs: object) -> Workflow:
        raise raised

    monkeypatch.setattr(publication, "stage_publication", stage_publication)
    api = AppPublishApi()

    endpoint_view: object = type(api).post
    assert isinstance(endpoint_view, _EndpointView)
    with app.test_request_context("/openapi/v1/apps/app-1:publish", method="POST"):
        with pytest.raises(expected) as exc:
            endpoint_view.__handler__(api, ctx, "app-1", body=PublishPayload())

    assert str(raised) in str(exc.value.description)
    assert exc.value.hint is not None


@pytest.mark.parametrize(
    ("service_error", "http_error"),
    [(EvaluationPlanRequiredError, PaidPlanRequiredError), (EvaluationDisabledError, NotFound)],
)
def test_publish_evaluator_maps_evaluation_denial(
    app: Flask,
    monkeypatch: pytest.MonkeyPatch,
    ctx: AppCallerContext,
    publication: WorkflowService,
    service_error: type[Exception],
    http_error: type[HTTPException],
) -> None:

    def stage_publication(**_kwargs: object) -> Workflow:
        raise service_error()

    monkeypatch.setattr(publication, "stage_publication", stage_publication)
    api = AppPublishApi()

    endpoint_view: object = type(api).post
    assert isinstance(endpoint_view, _EndpointView)
    with app.test_request_context("/openapi/v1/apps/app-1:publish", method="POST"):
        with pytest.raises(http_error):
            endpoint_view.__handler__(api, ctx, "app-1", body=PublishPayload())

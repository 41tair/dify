from __future__ import annotations

from typing import Any
from uuid import UUID

from flask import Response, request
from sqlalchemy.orm import Session
from werkzeug.exceptions import BadRequest, Forbidden, NotFound

from controllers.common.fields import BinaryFileResponse
from controllers.common.rbac import DatasetId, RBACCheck
from controllers.common.schema import (
    query_params_from_model,
)
from controllers.common.session import with_session
from controllers.console import console_ns
from controllers.console.error import (
    EvaluationConfigInvalidHTTPError,
    EvaluationDatasetInvalidHTTPError,
    EvaluationFrameworkNotConfiguredHTTPError,
    EvaluationMaxConcurrentRunsHTTPError,
)
from controllers.console.evaluation import (
    XLSX_MIME_TYPE,
    EvaluationConfigPayload,
    EvaluationConfigResponse,
    EvaluationEditionResource,
    EvaluationFileResponse,
    EvaluationFrameworkQuery,
    EvaluationMetricsResponse,
    EvaluationRunDetailQuery,
    EvaluationRunDetailResponse,
    EvaluationRunListQuery,
    EvaluationRunPaginationResponse,
    EvaluationRunPayload,
    EvaluationRunResponse,
    EvaluationTemplateDownloadQuery,
    _evaluation_template_language,
    _xlsx_response,
)
from controllers.console.wraps import (
    RBACPermission,
    account_initialization_required,
    edit_permission_required,
    evaluation_paid_plan_required,
    rbac_permission_required,
    setup_required,
)
from domain.evaluation.evaluation_entity import (
    EvaluationCategory,
)
from extensions.ext_application_services import application_services
from extensions.ext_storage import storage
from graphon.file import helpers as file_helpers
from libs.external_api import error_responses
from libs.flask_restx_compat import BINARY_RESPONSE_MEDIA_TYPES_VENDOR_KEY
from libs.helper import dump_response
from libs.login import current_account_with_tenant, login_required
from machinery.context import RequestContext
from models import Account
from models.evaluation import EvaluationConfiguration, EvaluationRun, EvaluationTargetType
from services.errors.base import NoPermissionError
from services.errors.evaluation import (
    EvaluationDatasetInvalidError,
    EvaluationFrameworkNotConfiguredError,
    EvaluationMaxConcurrentRunsError,
    EvaluationNotFoundError,
)
from services.evaluation_service import EvaluationService
from services.knowledge.dataset_access import AccessibleDataset, DatasetAccessDeniedError, DatasetNotFoundError


def _get_accessible_dataset(
    session: Session,
    dataset_id: UUID,
    current_user: Account,
    tenant_id: str,
) -> AccessibleDataset:
    """Authorize the admitted account and return a tenant-scoped dataset identity.

    The existing evaluation transaction stays caller-owned. Knowledge admission
    uses its configured application service and raises the native HTTP errors.
    """
    try:
        ref = application_services().knowledge.datasets.require_accessible(
            RequestContext("", None, current_user.id, tenant_id), str(dataset_id)
        )
    except DatasetNotFoundError as exc:
        raise NotFound("Dataset not found.") from exc
    except DatasetAccessDeniedError as exc:
        raise Forbidden(str(exc)) from exc
    return AccessibleDataset(ref.dataset_id, ref.tenant_id)


def _config_response(config: EvaluationConfiguration | None, *, target_type: str) -> dict[str, Any]:
    if config is None:
        return dump_response(EvaluationConfigResponse, {})

    default_metrics = config.default_metrics_list
    if target_type != EvaluationTargetType.KNOWLEDGE_BASE.value:
        default_metrics = EvaluationService.serialize_console_default_metrics(default_metrics)

    return dump_response(
        EvaluationConfigResponse,
        {
            "evaluation_framework": config.evaluation_framework,
            "evaluation_model": config.evaluation_model,
            "evaluation_model_provider": config.evaluation_model_provider,
            "default_metrics": default_metrics,
            "customized_metrics": config.customized_metrics_dict,
            "judgment_config": EvaluationService.serialize_console_judgment_config(config.judgment_config_dict),
        },
    )


def _load_evaluation_dataset(
    *,
    session: Session,
    tenant_id: str,
    file_id: str,
) -> tuple[bytes, str]:
    upload_file = EvaluationService.get_dataset_upload_file(session, tenant_id, file_id)
    if upload_file is None:
        raise NotFound("Evaluation dataset file not found.")
    try:
        content = storage.load_once(upload_file.key)
    except Exception as exc:
        raise BadRequest("Failed to read evaluation dataset file.") from exc
    if not content:
        raise BadRequest("Evaluation dataset file is empty.")
    return content, upload_file.name


def _start_run(
    *,
    session: Session,
    tenant_id: str,
    target_type: str,
    target_id: str,
    account_id: str,
    payload: EvaluationRunPayload,
) -> EvaluationRun:
    """Admit a target run for the caller and map service denials to HTTP 403 without dispatching."""
    dataset_content, dataset_filename = _load_evaluation_dataset(
        session=session,
        tenant_id=tenant_id,
        file_id=payload.file_id,
    )
    try:
        return EvaluationService.start_evaluation_run(
            session=session,
            tenant_id=tenant_id,
            target_type=target_type,
            target_id=target_id,
            account_id=account_id,
            dataset_file_content=dataset_content,
            dataset_filename=dataset_filename,
            run_request=payload,
        )
    except EvaluationFrameworkNotConfiguredError as exc:
        raise EvaluationFrameworkNotConfiguredHTTPError(exc.description) from exc
    except EvaluationDatasetInvalidError as exc:
        raise EvaluationDatasetInvalidHTTPError(exc.description) from exc
    except EvaluationNotFoundError as exc:
        raise NotFound(exc.description) from exc
    except EvaluationMaxConcurrentRunsError as exc:
        raise EvaluationMaxConcurrentRunsHTTPError(exc.description, limit=exc.limit) from exc
    except NoPermissionError as exc:
        raise Forbidden(str(exc)) from exc
    except ValueError as exc:
        # Starting a run saves its configuration, whose validation names the field or model.
        raise EvaluationConfigInvalidHTTPError(str(exc)) from exc


def _run_detail(
    *,
    session: Session,
    tenant_id: str,
    target_type: str,
    target_id: str,
    run_id: str,
    query: EvaluationRunDetailQuery,
) -> dict[str, Any]:
    try:
        run = EvaluationService.get_evaluation_run_detail(
            session,
            tenant_id,
            target_type,
            target_id,
            run_id,
        )
        items, total = EvaluationService.get_evaluation_run_items(
            session,
            tenant_id,
            target_type,
            target_id,
            run_id,
            query.page,
            query.page_size,
        )
    except EvaluationNotFoundError as exc:
        raise NotFound(exc.description) from exc

    return dump_response(
        EvaluationRunDetailResponse,
        {
            "run": run,
            "items": {
                "data": items,
                "total": total,
                "page": query.page,
                "page_size": query.page_size,
            },
        },
    )


def _cancel_run(
    *,
    session: Session,
    tenant_id: str,
    target_type: str,
    target_id: str,
    run_id: str,
) -> dict[str, Any]:
    try:
        run = EvaluationService.cancel_evaluation_run(
            session,
            tenant_id,
            target_type,
            target_id,
            run_id,
        )
    except EvaluationNotFoundError as exc:
        raise NotFound(exc.description) from exc
    except ValueError as exc:
        raise BadRequest(str(exc)) from exc
    return dump_response(EvaluationRunResponse, run)


def _retry_run(
    *,
    session: Session,
    tenant_id: str,
    target_type: str,
    target_id: str,
    run_id: str,
    account_id: str,
) -> dict[str, Any]:
    """Retry a scoped run for the caller; permission denial leaves the failed run unchanged."""
    try:
        existing_run = EvaluationService.get_evaluation_run_detail(
            session,
            tenant_id,
            target_type,
            target_id,
            run_id,
        )
        if not existing_run.dataset_file_id:
            raise BadRequest("Evaluation run has no dataset file to retry.")
        dataset_content, dataset_filename = _load_evaluation_dataset(
            session=session,
            tenant_id=tenant_id,
            file_id=existing_run.dataset_file_id,
        )
        run = EvaluationService.retry_evaluation_run(
            session=session,
            tenant_id=tenant_id,
            target_type=target_type,
            target_id=target_id,
            run_id=run_id,
            account_id=account_id,
            dataset_file_content=dataset_content,
            dataset_filename=dataset_filename,
        )
    except EvaluationFrameworkNotConfiguredError as exc:
        raise EvaluationFrameworkNotConfiguredHTTPError(exc.description) from exc
    except EvaluationDatasetInvalidError as exc:
        raise EvaluationDatasetInvalidHTTPError(exc.description) from exc
    except EvaluationNotFoundError as exc:
        raise NotFound(exc.description) from exc
    except EvaluationMaxConcurrentRunsError as exc:
        raise EvaluationMaxConcurrentRunsHTTPError(exc.description, limit=exc.limit) from exc
    except NoPermissionError as exc:
        raise Forbidden(str(exc)) from exc
    except ValueError as exc:
        # Starting a run saves its configuration, whose validation names the field or model.
        raise EvaluationConfigInvalidHTTPError(str(exc)) from exc
    return dump_response(EvaluationRunResponse, run)


def _evaluation_file_response(
    *,
    session: Session,
    tenant_id: str,
    target_type: str,
    target_id: str,
    file_id: str,
) -> dict[str, Any]:
    try:
        upload_file = EvaluationService.get_evaluation_file(
            session=session,
            tenant_id=tenant_id,
            target_type=target_type,
            target_id=target_id,
            file_id=file_id,
        )
    except EvaluationNotFoundError as exc:
        raise NotFound(exc.description) from exc
    return dump_response(
        EvaluationFileResponse,
        {
            "id": upload_file.id,
            "name": upload_file.name,
            "size": upload_file.size,
            "extension": upload_file.extension,
            "mime_type": upload_file.mime_type,
            "created_at": upload_file.created_at,
            "download_url": file_helpers.get_signed_file_url(upload_file_id=upload_file.id, as_attachment=True),
        },
    )


@console_ns.route("/datasets/<uuid:dataset_id>/evaluation/template/download")
class DatasetEvaluationTemplateDownloadApi(EvaluationEditionResource):
    @console_ns.doc(
        params=query_params_from_model(EvaluationTemplateDownloadQuery),
        produces=[XLSX_MIME_TYPE],
        vendor={BINARY_RESPONSE_MEDIA_TYPES_VENDOR_KEY: [XLSX_MIME_TYPE]},
    )
    @console_ns.response(
        200,
        "Knowledge base evaluation template",
        console_ns.models[BinaryFileResponse.__name__],
    )
    @setup_required
    @login_required
    @account_initialization_required
    @evaluation_paid_plan_required
    @rbac_permission_required(RBACCheck(RBACPermission.DATASET_PIPELINE_TEST, DatasetId()))
    @with_session(write=False)
    def post(self, session: Session, dataset_id: UUID) -> Response:
        current_user, tenant_id = current_account_with_tenant()
        _get_accessible_dataset(session, dataset_id, current_user, tenant_id)
        content, filename = EvaluationService.generate_retrieval_dataset_template(
            language=_evaluation_template_language(current_user)
        )
        return _xlsx_response(content, filename)


@console_ns.route("/datasets/<uuid:dataset_id>/evaluation")
class DatasetEvaluationDetailApi(EvaluationEditionResource):
    @console_ns.response(200, "Evaluation configuration", console_ns.models[EvaluationConfigResponse.__name__])
    @setup_required
    @login_required
    @account_initialization_required
    @evaluation_paid_plan_required
    @rbac_permission_required(RBACCheck(RBACPermission.DATASET_PIPELINE_TEST, DatasetId()))
    @with_session(write=False)
    def get(self, session: Session, dataset_id: UUID) -> dict[str, Any]:
        current_user, tenant_id = current_account_with_tenant()
        dataset = _get_accessible_dataset(session, dataset_id, current_user, tenant_id)
        config = EvaluationService.get_evaluation_config(
            session,
            tenant_id,
            EvaluationTargetType.KNOWLEDGE_BASE.value,
            dataset.id,
        )
        return _config_response(config, target_type=EvaluationTargetType.KNOWLEDGE_BASE.value)

    @console_ns.expect(console_ns.models[EvaluationConfigPayload.__name__])
    @console_ns.response(200, "Evaluation configuration saved", console_ns.models[EvaluationConfigResponse.__name__])
    @error_responses(EvaluationConfigInvalidHTTPError)
    @setup_required
    @login_required
    @account_initialization_required
    @evaluation_paid_plan_required
    @edit_permission_required
    @rbac_permission_required(RBACCheck(RBACPermission.DATASET_EDIT, DatasetId()))
    @with_session
    def put(self, session: Session, dataset_id: UUID) -> dict[str, Any]:
        current_user, tenant_id = current_account_with_tenant()
        dataset = _get_accessible_dataset(session, dataset_id, current_user, tenant_id)
        payload = EvaluationConfigPayload.model_validate(console_ns.payload or {})
        try:
            config = EvaluationService.save_evaluation_config(
                session,
                tenant_id,
                EvaluationTargetType.KNOWLEDGE_BASE.value,
                dataset.id,
                current_user.id,
                payload,
            )
        except ValueError as exc:
            raise EvaluationConfigInvalidHTTPError(str(exc)) from exc
        return _config_response(config, target_type=EvaluationTargetType.KNOWLEDGE_BASE.value)


@console_ns.route("/datasets/<uuid:dataset_id>/evaluation/run")
class DatasetEvaluationRunApi(EvaluationEditionResource):
    @console_ns.expect(console_ns.models[EvaluationRunPayload.__name__])
    @console_ns.response(200, "Evaluation run started", console_ns.models[EvaluationRunResponse.__name__])
    @error_responses(
        EvaluationConfigInvalidHTTPError,
        EvaluationDatasetInvalidHTTPError,
        EvaluationFrameworkNotConfiguredHTTPError,
        EvaluationMaxConcurrentRunsHTTPError,
    )
    @setup_required
    @login_required
    @account_initialization_required
    @evaluation_paid_plan_required
    @edit_permission_required
    @rbac_permission_required(RBACCheck(RBACPermission.DATASET_PIPELINE_TEST, DatasetId()))
    @with_session
    def post(self, session: Session, dataset_id: UUID) -> dict[str, Any]:
        current_user, tenant_id = current_account_with_tenant()
        dataset = _get_accessible_dataset(session, dataset_id, current_user, tenant_id)
        payload = EvaluationRunPayload.model_validate(console_ns.payload or {})
        run = _start_run(
            session=session,
            tenant_id=tenant_id,
            target_type=EvaluationTargetType.KNOWLEDGE_BASE.value,
            target_id=dataset.id,
            account_id=current_user.id,
            payload=payload,
        )
        return dump_response(EvaluationRunResponse, run)


@console_ns.route("/datasets/<uuid:dataset_id>/evaluation/logs")
class DatasetEvaluationLogsApi(EvaluationEditionResource):
    @console_ns.doc(params=query_params_from_model(EvaluationRunListQuery))
    @console_ns.response(200, "Evaluation runs", console_ns.models[EvaluationRunPaginationResponse.__name__])
    @setup_required
    @login_required
    @account_initialization_required
    @evaluation_paid_plan_required
    @rbac_permission_required(RBACCheck(RBACPermission.DATASET_PIPELINE_TEST, DatasetId()))
    @with_session(write=False)
    def get(self, session: Session, dataset_id: UUID) -> dict[str, Any]:
        current_user, tenant_id = current_account_with_tenant()
        dataset = _get_accessible_dataset(session, dataset_id, current_user, tenant_id)
        query = EvaluationRunListQuery.model_validate(request.args.to_dict(flat=True))
        runs, total = EvaluationService.get_evaluation_runs(
            session,
            tenant_id,
            EvaluationTargetType.KNOWLEDGE_BASE.value,
            dataset.id,
            query.page,
            query.page_size,
        )
        return dump_response(
            EvaluationRunPaginationResponse,
            {"data": runs, "total": total, "page": query.page, "page_size": query.page_size},
        )


@console_ns.route("/datasets/<uuid:dataset_id>/evaluation/runs/<uuid:run_id>")
class DatasetEvaluationRunDetailApi(EvaluationEditionResource):
    @console_ns.doc(params=query_params_from_model(EvaluationRunDetailQuery))
    @console_ns.response(200, "Evaluation run detail", console_ns.models[EvaluationRunDetailResponse.__name__])
    @setup_required
    @login_required
    @account_initialization_required
    @evaluation_paid_plan_required
    @rbac_permission_required(RBACCheck(RBACPermission.DATASET_PIPELINE_TEST, DatasetId()))
    @with_session(write=False)
    def get(self, session: Session, dataset_id: UUID, run_id: UUID) -> dict[str, Any]:
        current_user, tenant_id = current_account_with_tenant()
        dataset = _get_accessible_dataset(session, dataset_id, current_user, tenant_id)
        query = EvaluationRunDetailQuery.model_validate(request.args.to_dict(flat=True))
        return _run_detail(
            session=session,
            tenant_id=tenant_id,
            target_type=EvaluationTargetType.KNOWLEDGE_BASE.value,
            target_id=dataset.id,
            run_id=str(run_id),
            query=query,
        )


@console_ns.route("/datasets/<uuid:dataset_id>/evaluation/runs/<uuid:run_id>/cancel")
class DatasetEvaluationRunCancelApi(EvaluationEditionResource):
    @console_ns.response(200, "Evaluation run cancelled", console_ns.models[EvaluationRunResponse.__name__])
    @setup_required
    @login_required
    @account_initialization_required
    @evaluation_paid_plan_required
    @edit_permission_required
    @rbac_permission_required(RBACCheck(RBACPermission.DATASET_PIPELINE_TEST, DatasetId()))
    @with_session
    def post(self, session: Session, dataset_id: UUID, run_id: UUID) -> dict[str, Any]:
        current_user, tenant_id = current_account_with_tenant()
        dataset = _get_accessible_dataset(session, dataset_id, current_user, tenant_id)
        return _cancel_run(
            session=session,
            tenant_id=tenant_id,
            target_type=EvaluationTargetType.KNOWLEDGE_BASE.value,
            target_id=dataset.id,
            run_id=str(run_id),
        )


@console_ns.route("/datasets/<uuid:dataset_id>/evaluation/runs/<uuid:run_id>/retry")
class DatasetEvaluationRunRetryApi(EvaluationEditionResource):
    @console_ns.response(200, "Evaluation run retry scheduled", console_ns.models[EvaluationRunResponse.__name__])
    @error_responses(
        EvaluationConfigInvalidHTTPError,
        EvaluationDatasetInvalidHTTPError,
        EvaluationFrameworkNotConfiguredHTTPError,
        EvaluationMaxConcurrentRunsHTTPError,
    )
    @setup_required
    @login_required
    @account_initialization_required
    @evaluation_paid_plan_required
    @edit_permission_required
    @rbac_permission_required(RBACCheck(RBACPermission.DATASET_PIPELINE_TEST, DatasetId()))
    @with_session
    def post(self, session: Session, dataset_id: UUID, run_id: UUID) -> dict[str, Any]:
        """Retry a scoped dataset evaluation using the current caller identity."""
        current_user, tenant_id = current_account_with_tenant()
        dataset = _get_accessible_dataset(session, dataset_id, current_user, tenant_id)
        return _retry_run(
            session=session,
            tenant_id=tenant_id,
            target_type=EvaluationTargetType.KNOWLEDGE_BASE.value,
            target_id=dataset.id,
            run_id=str(run_id),
            account_id=current_user.id,
        )


@console_ns.route("/datasets/<uuid:dataset_id>/evaluation/metrics")
class DatasetEvaluationMetricsApi(EvaluationEditionResource):
    @console_ns.doc(params=query_params_from_model(EvaluationFrameworkQuery))
    @console_ns.response(200, "Retrieval evaluation metrics", console_ns.models[EvaluationMetricsResponse.__name__])
    @setup_required
    @login_required
    @account_initialization_required
    @evaluation_paid_plan_required
    @rbac_permission_required(RBACCheck(RBACPermission.DATASET_PIPELINE_TEST, DatasetId()))
    @with_session(write=False)
    def get(self, session: Session, dataset_id: UUID) -> dict[str, Any]:
        current_user, tenant_id = current_account_with_tenant()
        _get_accessible_dataset(session, dataset_id, current_user, tenant_id)
        query = EvaluationFrameworkQuery.model_validate(request.args.to_dict(flat=True))
        return dump_response(
            EvaluationMetricsResponse,
            {
                "metrics": EvaluationService.get_console_supported_metrics(
                    EvaluationCategory.RETRIEVAL, query.evaluation_framework
                )
            },
        )


@console_ns.route("/datasets/<uuid:dataset_id>/evaluation/files/<uuid:file_id>")
class DatasetEvaluationFileDownloadApi(EvaluationEditionResource):
    @console_ns.response(200, "Evaluation file", console_ns.models[EvaluationFileResponse.__name__])
    @setup_required
    @login_required
    @account_initialization_required
    @evaluation_paid_plan_required
    @rbac_permission_required(RBACCheck(RBACPermission.DATASET_PIPELINE_TEST, DatasetId()))
    @with_session(write=False)
    def get(self, session: Session, dataset_id: UUID, file_id: UUID) -> dict[str, Any]:
        current_user, tenant_id = current_account_with_tenant()
        dataset = _get_accessible_dataset(session, dataset_id, current_user, tenant_id)
        return _evaluation_file_response(
            session=session,
            tenant_id=tenant_id,
            target_type=EvaluationTargetType.KNOWLEDGE_BASE.value,
            target_id=dataset.id,
            file_id=str(file_id),
        )

from __future__ import annotations

from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from datetime import datetime
from functools import wraps
from typing import Any, Protocol
from urllib.parse import quote
from uuid import UUID

from flask import Response, request
from flask_restx import Resource
from pydantic import AliasChoices, AliasPath, BaseModel, Field, RootModel, field_validator
from werkzeug.exceptions import BadRequest, Forbidden, NotFound

from constants.languages import get_valid_language, languages
from controllers.common.fields import BinaryFileResponse
from controllers.common.rbac import AgentId, PlainApp, RBACCheck, Workspace, enforce_rbac_checks
from controllers.common.schema import (
    query_params_from_model,
    register_response_schema_models,
    register_schema_models,
)
from controllers.console import console_ns
from controllers.console.error import (
    EvaluationConfigInvalidHTTPError,
    EvaluationDatasetInvalidHTTPError,
    EvaluationFrameworkNotConfiguredHTTPError,
    EvaluationMaxConcurrentRunsHTTPError,
)
from controllers.console.flask_admission import console_account_admission
from controllers.console.wraps import (
    RBACPermission,
    edit_permission_required,
    evaluation_edition_required,
    evaluation_paid_plan_required,
)
from domain.evaluation.config_entity import EvaluationFrameworkEnum, SelectableEvaluationFramework
from domain.evaluation.evaluation_entity import (
    CustomizedMetrics,
    DefaultMetric,
    EvaluationConfigData,
    EvaluationMetric,
    EvaluationRunRequest,
    NodeInfo,
)
from domain.evaluation.exceptions import safe_evaluation_error_text
from domain.evaluation.judgment_entity import JudgmentConfig
from extensions.ext_application_services import application_services
from fields.base import ResponseModel
from fields.member_fields import SimpleAccount
from graphon.file import helpers as file_helpers
from libs.external_api import error_responses
from libs.flask_restx_compat import BINARY_RESPONSE_MEDIA_TYPES_VENDOR_KEY
from libs.helper import dump_response, to_timestamp
from libs.login import current_account_with_tenant
from machinery.context import RequestContext
from services.errors.base import NoPermissionError
from services.errors.evaluation import (
    EvaluationDatasetInvalidError,
    EvaluationFrameworkNotConfiguredError,
    EvaluationMaxConcurrentRunsError,
    EvaluationNotFoundError,
)
from services.evaluation.console import (
    EvaluationTarget,
    EvaluationUploadError,
    InvalidEvaluationTargetError,
    TargetKind,
)

XLSX_MIME_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class EvaluationEditionResource(Resource):
    method_decorators = [evaluation_edition_required]


class EvaluationConfigPayload(EvaluationConfigData):
    pass


class EvaluationRunPayload(EvaluationRunRequest):
    pass


class EvaluationFrameworkQuery(BaseModel):
    evaluation_framework: SelectableEvaluationFramework = EvaluationFrameworkEnum.RAGAS


class EvaluationTemplateDownloadQuery(BaseModel):
    locale: str | None = Field(default=None, description="Console display locale for the template help row.")


class EvaluationNodeInfoPayload(BaseModel):
    metrics: list[str] = Field(default_factory=list)


class EvaluationRunListQuery(BaseModel):
    page: int = Field(default=1, ge=1, le=99999)
    page_size: int = Field(default=20, ge=1, le=100)


class EvaluationRunDetailQuery(BaseModel):
    page: int = Field(default=1, ge=1, le=99999)
    page_size: int = Field(default=50, ge=1, le=100)


class AvailableEvaluationWorkflowQuery(BaseModel):
    page: int = Field(default=1, ge=1, le=99999)
    limit: int = Field(default=10, ge=1, le=100)
    user_id: str | None = None
    named_only: bool = False
    keyword: str | None = Field(default=None, max_length=255)


class EvaluationConfigResponse(ResponseModel):
    evaluation_framework: SelectableEvaluationFramework = EvaluationFrameworkEnum.RAGAS
    evaluation_model: str | None = None
    evaluation_model_provider: str | None = None
    default_metrics: list[DefaultMetric] | None = None
    customized_metrics: CustomizedMetrics | None = None
    judgment_config: JudgmentConfig | None = None


class EvaluationTemplateColumnResponse(ResponseModel):
    name: str
    type: str


class EvaluationTemplateColumnsResponse(ResponseModel):
    columns: list[EvaluationTemplateColumnResponse]


class EvaluationRunResponse(ResponseModel):
    """Expose the model pinned in the run snapshot, independent of later config edits."""

    id: str
    tenant_id: str
    target_type: str
    target_id: str
    target_workflow_version_id: str | None = None
    target_agent_config_snapshot_id: str | None = None
    evaluation_config_id: str
    evaluation_model: str | None = Field(
        default=None,
        validation_alias=AliasChoices("evaluation_model", AliasPath("config_snapshot_dict", "evaluation_model")),
    )
    evaluation_model_provider: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "evaluation_model_provider", AliasPath("config_snapshot_dict", "evaluation_model_provider")
        ),
    )
    status: str
    dataset_file_id: str | None = None
    result_file_id: str | None = None
    total_items: int
    completed_items: int
    failed_items: int
    progress: float
    metrics_summary: dict[str, Any] = Field(
        default_factory=dict,
        validation_alias=AliasChoices("metrics_summary_dict", "metrics_summary"),
    )
    error: str | None = None
    created_by: str
    started_at: int | None = None
    completed_at: int | None = None
    created_at: int | None = None

    @field_validator("error", mode="before")
    @classmethod
    def _safe_error(cls, value: str | None) -> str | None:
        """Keep only approved diagnostics in run API responses.

        Precondition: value comes from a persisted run and may contain legacy text.
        Postcondition: the response never returns an unapproved raw exception.
        """
        return safe_evaluation_error_text(value)

    @field_validator("started_at", "completed_at", "created_at", mode="before")
    @classmethod
    def _normalize_timestamp(cls, value: datetime | int | None) -> int | None:
        return to_timestamp(value)


class EvaluationRunItemResponse(ResponseModel):
    id: str
    item_index: int
    workflow_run_id: str | None = None
    inputs: dict[str, Any] = Field(default_factory=dict, validation_alias=AliasChoices("inputs_dict", "inputs"))
    expected_output: str | None = None
    actual_output: str | None = None
    metrics: list[EvaluationMetric] = Field(
        default_factory=list,
        validation_alias=AliasChoices("metrics_list", "metrics"),
    )
    judgment: dict[str, Any] = Field(
        default_factory=dict,
        validation_alias=AliasChoices("judgment_dict", "judgment"),
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        validation_alias=AliasChoices("metadata_dict", "metadata"),
    )
    error: str | None = None
    overall_score: float | None = None

    @field_validator("error", mode="before")
    @classmethod
    def _safe_error(cls, value: str | None) -> str | None:
        """Keep only approved diagnostics in item API responses.

        Precondition: value comes from a persisted row and may contain legacy text.
        Postcondition: the response never returns an unapproved raw exception.
        """
        return safe_evaluation_error_text(value)

    @field_validator("judgment", mode="before")
    @classmethod
    def _safe_judgment_errors(cls, value: dict[str, Any]) -> dict[str, Any]:
        """Mask legacy exception text in nested condition diagnostics.

        Precondition: ``value`` is a decoded judgment object from a run item.
        Postcondition: condition errors contain only approved public text and
        all other judgment fields retain their original values.
        """
        conditions = value.get("condition_results")
        if not isinstance(conditions, list):
            return value
        return {
            **value,
            "condition_results": [
                {**condition, "error": safe_evaluation_error_text(condition.get("error"))}
                if isinstance(condition, Mapping)
                else condition
                for condition in conditions
            ],
        }


class EvaluationRunPaginationResponse(ResponseModel):
    data: list[EvaluationRunResponse]
    total: int
    page: int
    page_size: int


class EvaluationRunItemPaginationResponse(ResponseModel):
    data: list[EvaluationRunItemResponse]
    total: int
    page: int
    page_size: int


class EvaluationRunDetailResponse(ResponseModel):
    run: EvaluationRunResponse
    items: EvaluationRunItemPaginationResponse


class EvaluationMetricsResponse(ResponseModel):
    metrics: dict[str, list[str]] | list[str]


class EvaluationDefaultMetricsResponse(ResponseModel):
    default_metrics: list[DefaultMetric]


class EvaluationAvailableMetricsResponse(ResponseModel):
    metrics: list[str]


class EvaluationNodeInfoResponse(RootModel[dict[str, list[NodeInfo]]]):
    pass


class EvaluationFileResponse(ResponseModel):
    id: str
    name: str
    size: int
    extension: str
    mime_type: str
    created_at: int | None = None
    download_url: str

    @field_validator("created_at", mode="before")
    @classmethod
    def _normalize_timestamp(cls, value: datetime | int | None) -> int | None:
        return to_timestamp(value)


class AvailableEvaluationWorkflowResponse(ResponseModel):
    id: str
    app_id: str
    app_name: str
    type: str
    kind: str
    version: str
    marked_name: str
    marked_comment: str
    hash: str
    created_by: SimpleAccount | None = None
    created_at: int
    updated_by: SimpleAccount | None = None
    updated_at: int

    @field_validator("created_at", "updated_at", mode="before")
    @classmethod
    def _normalize_timestamp(cls, value: datetime | int | None) -> int:
        timestamp = to_timestamp(value)
        if timestamp is None:
            raise ValueError("timestamp is required")
        return timestamp


class AvailableEvaluationWorkflowPaginationResponse(ResponseModel):
    items: list[AvailableEvaluationWorkflowResponse]
    page: int
    limit: int
    has_more: bool


class EvaluationAssociatedTargetResponse(ResponseModel):
    target_type: str
    target_id: str
    target_name: str


class EvaluationAssociatedTargetListResponse(ResponseModel):
    items: list[EvaluationAssociatedTargetResponse]


register_schema_models(
    console_ns,
    EvaluationConfigPayload,
    EvaluationRunPayload,
    EvaluationFrameworkQuery,
    EvaluationNodeInfoPayload,
    EvaluationRunListQuery,
    EvaluationRunDetailQuery,
    AvailableEvaluationWorkflowQuery,
)
register_response_schema_models(
    console_ns,
    EvaluationConfigResponse,
    EvaluationTemplateColumnsResponse,
    EvaluationRunResponse,
    EvaluationRunPaginationResponse,
    EvaluationRunDetailResponse,
    EvaluationMetricsResponse,
    EvaluationDefaultMetricsResponse,
    EvaluationAvailableMetricsResponse,
    EvaluationNodeInfoResponse,
    EvaluationFileResponse,
    AvailableEvaluationWorkflowPaginationResponse,
    EvaluationAssociatedTargetListResponse,
    BinaryFileResponse,
)


class AccountLanguage(Protocol):
    @property
    def interface_language(self) -> str | None: ...


def evaluation_target_required(
    *,
    app_permission: RBACPermission,
    snippet_permission: RBACPermission = RBACPermission.SNIPPETS_CREATE_AND_MODIFY,
    agent_permission: RBACPermission = RBACPermission.AGENT_TEST_AND_RUN,
) -> Callable:
    """After account and plan checks, authorize the path before admitting or parsing the target."""

    def decorator(view: Callable) -> Callable:
        @wraps(view)
        def wrapper(
            self: object, context: RequestContext, *, evaluate_target_type: str, evaluate_target_id: UUID, **kwargs: Any
        ) -> Any:
            try:
                kind = TargetKind(evaluate_target_type)
            except ValueError as exc:
                raise NotFound("Evaluation target not found.") from exc
            target_id = str(evaluate_target_id)
            checks = {
                TargetKind.APPS: RBACCheck(app_permission, PlainApp("evaluate_target_id")),
                TargetKind.SNIPPETS: RBACCheck(snippet_permission, Workspace()),
                TargetKind.AGENTS: RBACCheck(agent_permission, AgentId("evaluate_target_id")),
            }
            enforce_rbac_checks(
                tenant_id=context.active_workspace_id,
                account_id=context.account_id,
                checks=[checks[kind]],
                path_args={"evaluate_target_id": target_id} if kind != TargetKind.SNIPPETS else None,
            )
            try:
                target = application_services().evaluations.runs.admit(context, kind, target_id)
                return view(self, target, **kwargs)
            except EvaluationNotFoundError as exc:
                raise NotFound(exc.description) from exc
            except InvalidEvaluationTargetError as exc:
                raise BadRequest(str(exc)) from exc

        return wrapper

    return decorator


@contextmanager
def _run_errors() -> Generator[None]:
    """Translate start and retry failures without exposing storage or provider diagnostics."""
    try:
        yield
    except EvaluationUploadError as exc:
        raise BadRequest(str(exc)) from exc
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


def _xlsx_response(content: bytes, filename: str) -> Response:
    response = Response(
        content,
        mimetype=XLSX_MIME_TYPE,
    )
    response.headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(filename)}"
    response.headers["Content-Length"] = str(len(content))
    return response


def _evaluation_template_language(account: AccountLanguage) -> str:
    """Resolve a supported language for the active request and its authenticated account.

    Prefer a supported locale from the page, then a supported cookie locale, and
    finally the account language or its default.
    """
    query = EvaluationTemplateDownloadQuery.model_validate(request.args.to_dict(flat=True))
    for locale in (query.locale, request.cookies.get("locale")):
        if locale and locale in languages:
            return locale
    return get_valid_language(account.interface_language)


@console_ns.route("/<string:evaluate_target_type>/<uuid:evaluate_target_id>/dataset-template/download")
class EvaluationDatasetTemplateDownloadApi(EvaluationEditionResource):
    @console_ns.expect(console_ns.models[EvaluationConfigPayload.__name__])
    @console_ns.doc(
        params=query_params_from_model(EvaluationTemplateDownloadQuery),
        produces=[XLSX_MIME_TYPE],
        vendor={BINARY_RESPONSE_MEDIA_TYPES_VENDOR_KEY: [XLSX_MIME_TYPE]},
    )
    @console_ns.response(
        200,
        "Evaluation dataset template",
        console_ns.models[BinaryFileResponse.__name__],
    )
    @error_responses(EvaluationDatasetInvalidHTTPError)
    @console_account_admission()
    @evaluation_paid_plan_required
    @edit_permission_required
    @evaluation_target_required(
        app_permission=RBACPermission.APP_VIEW_LAYOUT,
        snippet_permission=RBACPermission.SNIPPETS_CREATE_AND_MODIFY,
    )
    def post(self, target: EvaluationTarget) -> Response:
        current_user, _ = current_account_with_tenant()
        payload = EvaluationConfigPayload.model_validate(console_ns.payload or {})
        try:
            content, filename = application_services().evaluations.operations.template(
                target, payload, _evaluation_template_language(current_user)
            )
        except ValueError as exc:
            raise EvaluationDatasetInvalidHTTPError(str(exc)) from exc
        return _xlsx_response(content, filename)


@console_ns.route("/<string:evaluate_target_type>/<uuid:evaluate_target_id>/evaluation")
class EvaluationDetailApi(EvaluationEditionResource):
    @console_ns.response(200, "Evaluation configuration", console_ns.models[EvaluationConfigResponse.__name__])
    @console_account_admission()
    @evaluation_paid_plan_required
    @evaluation_target_required(app_permission=RBACPermission.APP_VIEW_LAYOUT)
    def get(self, target: EvaluationTarget) -> dict[str, Any]:
        return dump_response(EvaluationConfigResponse, application_services().evaluations.operations.config(target))

    @console_ns.expect(console_ns.models[EvaluationConfigPayload.__name__])
    @console_ns.response(200, "Evaluation configuration saved", console_ns.models[EvaluationConfigResponse.__name__])
    @error_responses(EvaluationConfigInvalidHTTPError)
    @console_account_admission()
    @evaluation_paid_plan_required
    @edit_permission_required
    @evaluation_target_required(
        app_permission=RBACPermission.APP_EDIT,
        snippet_permission=RBACPermission.SNIPPETS_CREATE_AND_MODIFY,
    )
    def put(self, target: EvaluationTarget) -> dict[str, Any]:
        payload = EvaluationConfigPayload.model_validate(console_ns.payload or {})
        try:
            config = application_services().evaluations.operations.config(target, payload)
        except ValueError as exc:
            raise EvaluationConfigInvalidHTTPError(str(exc)) from exc
        return dump_response(EvaluationConfigResponse, config)


@console_ns.route("/<string:evaluate_target_type>/<uuid:evaluate_target_id>/evaluation/template-columns")
class EvaluationTemplateColumnsApi(EvaluationEditionResource):
    @console_ns.expect(console_ns.models[EvaluationConfigPayload.__name__])
    @console_ns.response(
        200,
        "Evaluation template columns",
        console_ns.models[EvaluationTemplateColumnsResponse.__name__],
    )
    @error_responses(EvaluationDatasetInvalidHTTPError)
    @console_account_admission()
    @evaluation_paid_plan_required
    @evaluation_target_required(app_permission=RBACPermission.APP_VIEW_LAYOUT)
    def post(self, target: EvaluationTarget) -> dict[str, Any]:
        payload = EvaluationConfigPayload.model_validate(console_ns.payload or {})
        try:
            columns = application_services().evaluations.operations.columns(target, payload)
        except ValueError as exc:
            raise EvaluationDatasetInvalidHTTPError(str(exc)) from exc
        return dump_response(EvaluationTemplateColumnsResponse, {"columns": columns})


@console_ns.route("/<string:evaluate_target_type>/<uuid:evaluate_target_id>/evaluation/logs")
class EvaluationLogsApi(EvaluationEditionResource):
    @console_ns.doc(params=query_params_from_model(EvaluationRunListQuery))
    @console_ns.response(200, "Evaluation runs", console_ns.models[EvaluationRunPaginationResponse.__name__])
    @console_account_admission()
    @evaluation_paid_plan_required
    @evaluation_target_required(app_permission=RBACPermission.APP_VIEW_LAYOUT)
    def get(self, target: EvaluationTarget) -> dict[str, Any]:
        query = EvaluationRunListQuery.model_validate(request.args.to_dict(flat=True))
        runs, total = application_services().evaluations.operations.logs(target, query.page, query.page_size)
        return dump_response(
            EvaluationRunPaginationResponse,
            {"data": runs, "total": total, "page": query.page, "page_size": query.page_size},
        )


@console_ns.route("/<string:evaluate_target_type>/<uuid:evaluate_target_id>/evaluation/run")
class EvaluationRunApi(EvaluationEditionResource):
    @console_ns.expect(console_ns.models[EvaluationRunPayload.__name__])
    @console_ns.response(200, "Evaluation run started", console_ns.models[EvaluationRunResponse.__name__])
    @error_responses(
        EvaluationConfigInvalidHTTPError,
        EvaluationDatasetInvalidHTTPError,
        EvaluationFrameworkNotConfiguredHTTPError,
        EvaluationMaxConcurrentRunsHTTPError,
    )
    @console_account_admission()
    @evaluation_paid_plan_required
    @edit_permission_required
    @evaluation_target_required(
        app_permission=RBACPermission.APP_TEST_AND_RUN,
        snippet_permission=RBACPermission.SNIPPETS_CREATE_AND_MODIFY,
    )
    def post(self, target: EvaluationTarget) -> dict[str, Any]:
        payload = EvaluationRunPayload.model_validate(console_ns.payload or {})
        with _run_errors():
            run = application_services().evaluations.runs.start(target, payload)
        return dump_response(EvaluationRunResponse, run)


@console_ns.route("/<string:evaluate_target_type>/<uuid:evaluate_target_id>/evaluation/runs/<uuid:run_id>")
class EvaluationRunDetailApi(EvaluationEditionResource):
    @console_ns.doc(params=query_params_from_model(EvaluationRunDetailQuery))
    @console_ns.response(200, "Evaluation run detail", console_ns.models[EvaluationRunDetailResponse.__name__])
    @console_account_admission()
    @evaluation_paid_plan_required
    @evaluation_target_required(app_permission=RBACPermission.APP_VIEW_LAYOUT)
    def get(self, target: EvaluationTarget, run_id: UUID) -> dict[str, Any]:
        query = EvaluationRunDetailQuery.model_validate(request.args.to_dict(flat=True))
        detail = application_services().evaluations.operations.detail(target, str(run_id), query.page, query.page_size)
        return dump_response(EvaluationRunDetailResponse, detail)


@console_ns.route("/<string:evaluate_target_type>/<uuid:evaluate_target_id>/evaluation/runs/<uuid:run_id>/cancel")
class EvaluationRunCancelApi(EvaluationEditionResource):
    @console_ns.response(200, "Evaluation run cancelled", console_ns.models[EvaluationRunResponse.__name__])
    @console_account_admission()
    @evaluation_paid_plan_required
    @edit_permission_required
    @evaluation_target_required(
        app_permission=RBACPermission.APP_TEST_AND_RUN,
        snippet_permission=RBACPermission.SNIPPETS_CREATE_AND_MODIFY,
    )
    def post(self, target: EvaluationTarget, run_id: UUID) -> dict[str, Any]:
        try:
            run = application_services().evaluations.operations.cancel(target, str(run_id))
        except EvaluationNotFoundError as exc:
            raise NotFound(exc.description) from exc
        except ValueError as exc:
            raise BadRequest(str(exc)) from exc
        return dump_response(EvaluationRunResponse, run)


@console_ns.route("/<string:evaluate_target_type>/<uuid:evaluate_target_id>/evaluation/runs/<uuid:run_id>/retry")
class EvaluationRunRetryApi(EvaluationEditionResource):
    @console_ns.response(200, "Evaluation run retry scheduled", console_ns.models[EvaluationRunResponse.__name__])
    @error_responses(
        EvaluationConfigInvalidHTTPError,
        EvaluationDatasetInvalidHTTPError,
        EvaluationFrameworkNotConfiguredHTTPError,
        EvaluationMaxConcurrentRunsHTTPError,
    )
    @console_account_admission()
    @evaluation_paid_plan_required
    @edit_permission_required
    @evaluation_target_required(
        app_permission=RBACPermission.APP_TEST_AND_RUN,
        snippet_permission=RBACPermission.SNIPPETS_CREATE_AND_MODIFY,
    )
    def post(self, target: EvaluationTarget, run_id: UUID) -> dict[str, Any]:
        """Admit a retry using the current caller and target permissions."""
        with _run_errors():
            run = application_services().evaluations.runs.retry(target, str(run_id))
        return dump_response(EvaluationRunResponse, run)


@console_ns.route("/<string:evaluate_target_type>/<uuid:evaluate_target_id>/evaluation/metrics")
class EvaluationMetricsApi(EvaluationEditionResource):
    @console_ns.doc(params=query_params_from_model(EvaluationFrameworkQuery))
    @console_ns.response(200, "Evaluation metrics", console_ns.models[EvaluationMetricsResponse.__name__])
    @console_account_admission()
    @evaluation_paid_plan_required
    @evaluation_target_required(app_permission=RBACPermission.APP_VIEW_LAYOUT)
    def get(self, target: EvaluationTarget) -> dict[str, Any]:
        query = EvaluationFrameworkQuery.model_validate(request.args.to_dict(flat=True))
        metrics = application_services().evaluations.operations.metrics(query.evaluation_framework)
        return dump_response(EvaluationMetricsResponse, {"metrics": metrics})


@console_ns.route("/<string:evaluate_target_type>/<uuid:evaluate_target_id>/evaluation/default-metrics")
class EvaluationDefaultMetricsApi(EvaluationEditionResource):
    @console_ns.doc(params=query_params_from_model(EvaluationFrameworkQuery))
    @console_ns.response(200, "Default metrics", console_ns.models[EvaluationDefaultMetricsResponse.__name__])
    @console_account_admission()
    @evaluation_paid_plan_required
    @evaluation_target_required(app_permission=RBACPermission.APP_VIEW_LAYOUT)
    def get(self, target: EvaluationTarget) -> dict[str, Any]:
        query = EvaluationFrameworkQuery.model_validate(request.args.to_dict(flat=True))
        metrics = application_services().evaluations.operations.defaults(target, query.evaluation_framework)
        return dump_response(EvaluationDefaultMetricsResponse, {"default_metrics": metrics})


@console_ns.route("/<string:evaluate_target_type>/<uuid:evaluate_target_id>/evaluation/node-info")
class EvaluationNodeInfoApi(EvaluationEditionResource):
    @console_ns.expect(console_ns.models[EvaluationNodeInfoPayload.__name__])
    @console_ns.response(200, "Evaluation node info", console_ns.models[EvaluationNodeInfoResponse.__name__])
    @console_account_admission()
    @evaluation_paid_plan_required
    @evaluation_target_required(app_permission=RBACPermission.APP_VIEW_LAYOUT)
    def post(self, target: EvaluationTarget) -> dict[str, Any]:
        payload = EvaluationNodeInfoPayload.model_validate(console_ns.payload or {})
        nodes = application_services().evaluations.operations.nodes(target, payload.metrics)
        return EvaluationNodeInfoResponse.model_validate(nodes).model_dump(mode="json")


@console_ns.route("/evaluation/available-metrics")
class EvaluationAvailableMetricsApi(EvaluationEditionResource):
    @console_ns.doc(params=query_params_from_model(EvaluationFrameworkQuery))
    @console_ns.response(
        200,
        "Available evaluation metrics",
        console_ns.models[EvaluationAvailableMetricsResponse.__name__],
    )
    @console_account_admission()
    @evaluation_paid_plan_required
    def get(self, context: RequestContext) -> dict[str, Any]:
        query = EvaluationFrameworkQuery.model_validate(request.args.to_dict(flat=True))
        metrics = application_services().evaluations.operations.available_metrics(query.evaluation_framework)
        return dump_response(EvaluationAvailableMetricsResponse, {"metrics": metrics})


@console_ns.route("/<string:evaluate_target_type>/<uuid:evaluate_target_id>/evaluation/files/<uuid:file_id>")
class EvaluationFileDownloadApi(EvaluationEditionResource):
    @console_ns.response(200, "Evaluation file", console_ns.models[EvaluationFileResponse.__name__])
    @console_account_admission()
    @evaluation_paid_plan_required
    @evaluation_target_required(app_permission=RBACPermission.APP_VIEW_LAYOUT)
    def get(self, target: EvaluationTarget, file_id: UUID) -> dict[str, Any]:
        data = application_services().evaluations.operations.file(target, str(file_id))
        data["download_url"] = file_helpers.get_signed_file_url(upload_file_id=data["id"], as_attachment=True)
        return dump_response(EvaluationFileResponse, data)


@console_ns.route("/workspaces/current/available-evaluation-workflows")
class AvailableEvaluationWorkflowsApi(EvaluationEditionResource):
    @console_ns.doc(params=query_params_from_model(AvailableEvaluationWorkflowQuery))
    @console_ns.response(
        200,
        "Available evaluation workflows",
        console_ns.models[AvailableEvaluationWorkflowPaginationResponse.__name__],
    )
    @console_account_admission()
    @evaluation_paid_plan_required
    @edit_permission_required
    def get(self, context: RequestContext) -> dict[str, Any]:
        """Return only evaluator Apps this caller may run, with filtered pagination."""
        query = AvailableEvaluationWorkflowQuery.model_validate(request.args.to_dict(flat=True))
        try:
            items, has_more = application_services().evaluations.operations.workflows(
                context,
                page=query.page,
                limit=query.limit,
                user_id=query.user_id,
                named_only=query.named_only,
                keyword=query.keyword,
            )
        except NoPermissionError as exc:
            raise Forbidden() from exc
        return dump_response(
            AvailableEvaluationWorkflowPaginationResponse,
            {"items": items, "page": query.page, "limit": query.limit, "has_more": has_more},
        )


@console_ns.route("/workspaces/current/evaluation-workflows/<uuid:workflow_id>/associated-targets")
class EvaluationWorkflowAssociatedTargetsApi(EvaluationEditionResource):
    @console_ns.response(
        200,
        "Associated evaluation targets",
        console_ns.models[EvaluationAssociatedTargetListResponse.__name__],
    )
    @console_account_admission()
    @evaluation_paid_plan_required
    @edit_permission_required
    def get(self, context: RequestContext, workflow_id: UUID) -> dict[str, Any]:
        try:
            items = application_services().evaluations.runs.associated_targets(context, str(workflow_id))
        except EvaluationNotFoundError as exc:
            raise NotFound(exc.description) from exc
        return dump_response(EvaluationAssociatedTargetListResponse, {"items": items})

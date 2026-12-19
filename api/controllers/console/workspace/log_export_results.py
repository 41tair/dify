"""Recover and consume the current account's log-export results across Console pages."""

from dataclasses import asdict
from datetime import datetime
from enum import StrEnum
from http import HTTPStatus
from uuid import UUID

from flask_restx import Resource
from pydantic import BaseModel, Field, ValidationError
from werkzeug.exceptions import ServiceUnavailable

from controllers.common.errors import ForbiddenError, InvalidArgumentError, PaidPlanRequiredError
from controllers.common.schema import (
    query_params_from_model,
    query_params_from_request,
    register_response_schema_models,
)
from controllers.console import console_ns
from controllers.console.app.error import AppNotFoundError, LogExportLimitReachedHTTPError
from controllers.console.app.log_export_response import export_role, log_export_errors
from controllers.console.flask_admission import console_account_admission
from extensions.ext_application_services import application_services
from fields.base import ResponseModel
from fields.log_export_fields import LogExportProgressResponse, LogExportTaskResponse
from libs.exception import BaseHTTPException
from libs.external_api import error_responses
from libs.helper import dump_response
from machinery.context import RequestContext
from services.agent.errors import AgentNotFoundError
from services.retention.log_export_access import require_result_scope
from services.retention.log_export_task import (
    LogExportKind,
    LogExportLeaseBusyError,
    LogExportLimitReachedError,
    LogExportStatus,
    LogExportTaskNotFoundError,
)


class LogExportResultScopeQuery(BaseModel):
    """Bind a browser query to the identity it was issued for, even during workspace changes."""

    workspace_id: UUID
    account_id: UUID


class LogExportResultsQuery(LogExportResultScopeQuery):
    offset: int = Field(default=0, ge=0, le=2_147_483_647)


class LogExportResultStatus(StrEnum):
    """Only ready and failed task states are exposed as result notifications."""

    READY = LogExportStatus.READY.value
    FAILED = LogExportStatus.FAILED.value


class LogExportResultResponse(ResponseModel):
    kind: LogExportKind
    app_id: str
    app_name: str
    task_id: str
    status: LogExportResultStatus
    expires_at: datetime
    start: datetime | None
    end: datetime | None


class LogExportResultsResponse(ResponseModel):
    results: list[LogExportResultResponse]
    has_active: bool
    next_offset: int | None = Field(description="Offset of the next candidate page, or null at the end.")


class LogExportRetryResponse(LogExportTaskResponse):
    status: LogExportStatus
    progress: LogExportProgressResponse | None = None


class LogExportResultNotFoundHTTPError(BaseHTTPException):
    error_code = "log_export_result_not_found"
    description = "The failed log export is no longer available."
    code = HTTPStatus.NOT_FOUND


register_response_schema_models(console_ns, LogExportResultsResponse, LogExportRetryResponse)


def _verify_scope[QueryT: LogExportResultScopeQuery](context: RequestContext, query_type: type[QueryT]) -> QueryT:
    try:
        query = query_params_from_request(query_type)
    except ValidationError as exc:
        raise InvalidArgumentError("Invalid log export result scope.") from exc
    with log_export_errors():
        require_result_scope(context, workspace_id=str(query.workspace_id), account_id=str(query.account_id))
    return query


@console_ns.route("/workspaces/current/log-exports/results")
class LogExportResultsApi(Resource):
    @error_responses(ForbiddenError, InvalidArgumentError)
    @console_ns.doc(
        "list_log_export_results",
        description="Recover the current account's active exports and undismissed results in its active workspace",
        params=query_params_from_model(LogExportResultsQuery),
    )
    @console_ns.response(HTTPStatus.OK, "Export results", console_ns.models[LogExportResultsResponse.__name__])
    @console_account_admission()
    def get(self, context: RequestContext) -> tuple[dict[str, object], HTTPStatus, dict[str, str]]:
        query = _verify_scope(context, LogExportResultsQuery)
        try:
            with log_export_errors():
                page = application_services().log_export_results.list_page(context, export_role(), query.offset)
        except LogExportLeaseBusyError as exc:
            raise ServiceUnavailable("Log exports are temporarily unavailable.") from exc
        response = {
            "results": [dict[str, object](asdict(result), app_name=name) for result, name in page.results],
            "has_active": page.has_active,
            "next_offset": page.next_offset,
        }
        return dump_response(LogExportResultsResponse, response), HTTPStatus.OK, {"Cache-Control": "no-store"}


@console_ns.route("/workspaces/current/log-exports/results/<string:export_kind>/<uuid:target_id>/<uuid:task_id>")
class LogExportResultApi(Resource):
    @error_responses(AppNotFoundError, AgentNotFoundError, ForbiddenError, PaidPlanRequiredError, InvalidArgumentError)
    @console_ns.doc("dismiss_log_export_result", params=query_params_from_model(LogExportResultScopeQuery))
    @console_ns.response(HTTPStatus.NO_CONTENT, "Export result dismissed")
    @console_account_admission()
    def delete(
        self, context: RequestContext, export_kind: str, target_id: UUID, task_id: UUID
    ) -> tuple[str, HTTPStatus]:
        """Consume the caller's terminal result, without deleting the export."""
        _verify_scope(context, LogExportResultScopeQuery)
        try:
            with log_export_errors():
                application_services().log_export_results.dismiss(
                    context, export_role(), export_kind, str(target_id), str(task_id)
                )
        except LogExportLeaseBusyError as exc:
            raise ServiceUnavailable("Log exports are temporarily unavailable.") from exc
        return "", HTTPStatus.NO_CONTENT

    @error_responses(
        AppNotFoundError,
        AgentNotFoundError,
        ForbiddenError,
        PaidPlanRequiredError,
        InvalidArgumentError,
        LogExportResultNotFoundHTTPError,
        LogExportLimitReachedHTTPError,
    )
    @console_ns.doc("retry_log_export_result", params=query_params_from_model(LogExportResultScopeQuery))
    @console_ns.response(
        HTTPStatus.ACCEPTED, "Export retry accepted", console_ns.models[LogExportRetryResponse.__name__]
    )
    @console_account_admission()
    def post(
        self, context: RequestContext, export_kind: str, target_id: UUID, task_id: UUID
    ) -> tuple[dict[str, object], HTTPStatus, dict[str, str]]:
        """Start a new attempt for the exact failed task, retaining its normalized filters."""
        _verify_scope(context, LogExportResultScopeQuery)
        try:
            with log_export_errors():
                task = application_services().log_export_results.retry(
                    context, export_role(), export_kind, str(target_id), str(task_id)
                )
        except LogExportTaskNotFoundError as exc:
            raise LogExportResultNotFoundHTTPError() from exc
        except LogExportLimitReachedError as exc:
            raise LogExportLimitReachedHTTPError() from exc
        except LogExportLeaseBusyError as exc:
            raise ServiceUnavailable("Log exports are temporarily unavailable.") from exc
        return dump_response(LogExportRetryResponse, task), HTTPStatus.ACCEPTED, {"Cache-Control": "no-store"}

"""Shared Console admission and responses for CSV exports."""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from functools import wraps
from http import HTTPStatus
from itertools import chain
from typing import Concatenate
from uuid import UUID

from flask import Response
from pydantic import BaseModel, Field, ValidationError
from werkzeug.exceptions import Forbidden, NotFound, ServiceUnavailable

from controllers.common.errors import ForbiddenError, InvalidArgumentError, PaidPlanRequiredError, UnauthorizedError
from controllers.common.rbac import RBAC_CHECKS_ATTR, RBACCheck, enforce_rbac_checks
from controllers.common.schema import query_params_from_request
from controllers.console.app.error import AppNotFoundError
from controllers.console.flask_admission import console_account_admission
from enums.account import TenantAccountRole
from extensions.ext_application_services import application_services
from libs.login import current_account_with_tenant
from machinery.context import RequestContext
from services.agent.errors import AgentNotFoundError
from services.agent.observability_contracts import AgentObservabilityNotFoundError
from services.errors.app import ConsoleAppNotFoundError
from services.errors.base import NoPermissionError
from services.errors.billing import BillingError
from services.retention.log_export_access import LogExportForbiddenError, LogExportPlanRequiredError, download_workspace
from services.retention.log_export_preferences import LogExportMailUnavailableError
from services.retention.log_export_results import (
    InvalidLogExportKindError,
    LogExportTargetDeniedError,
    LogExportTargetMissingError,
)
from services.retention.log_export_task import (
    LogExportDownload,
    LogExportKind,
    LogExportTask,
)


class LogExportFileQuery(BaseModel):
    workspace_id: UUID | None = Field(
        default=None, description="Workspace of the export. Defaults to the active workspace."
    )


def log_export_file_admission[T, **P, R](
    *, rbac_checks: tuple[RBACCheck, ...]
) -> Callable[
    [Callable[Concatenate[T, RequestContext, TenantAccountRole | None, P], R]],
    Callable[Concatenate[T, P], R | Response],
]:
    """Admit a signed-in Console account to the export workspace for this request only.

    Supply its verified membership role, or None to use the active workspace role.
    RBAC checks use the same workspace as the export query.
    """

    def decorate(
        view: Callable[Concatenate[T, RequestContext, TenantAccountRole | None, P], R],
    ) -> Callable[Concatenate[T, P], R | Response]:
        @wraps(view)
        def scoped(self: T, context: RequestContext, /, *args: P.args, **kwargs: P.kwargs) -> R:
            try:
                query = query_params_from_request(LogExportFileQuery)
            except ValidationError as exc:
                raise InvalidArgumentError("Invalid workspace ID.") from exc

            role = None
            if query.workspace_id is not None:
                with log_export_errors():
                    context, role = download_workspace(
                        context, str(query.workspace_id), application_services().workspaces.management.find_membership
                    )

            enforce_rbac_checks(
                tenant_id=context.active_workspace_id,
                account_id=context.account_id,
                checks=rbac_checks,
                path_args=kwargs,
            )
            return view(self, context, role, *args, **kwargs)

        setattr(scoped, RBAC_CHECKS_ATTR, rbac_checks)
        return console_account_admission()(scoped)

    return decorate


def log_export_file_response(download: LogExportDownload, *, filename: str) -> Response:
    """Redirect to a signed URL or attach the CSV and close its stream with the response."""
    if isinstance(download, str):
        response = Response(status=HTTPStatus.FOUND, headers={"Location": download})
    else:
        first_chunk, stream = download
        response = Response(chain((first_chunk,), stream), mimetype="text/csv")
        response.headers.set("Content-Disposition", "attachment", filename=filename)
        response.call_on_close(stream.close)
    response.cache_control.no_store = True
    return response


def export_role(role: TenantAccountRole | None = None) -> TenantAccountRole | None:
    """Read the active Console role only when download admission did not supply a target role."""
    return role if role is not None else current_account_with_tenant().account.role


@contextmanager
def log_export_errors() -> Generator[None]:
    """Translate access failures while keeping workspace, RBAC and missing-resource responses distinct."""
    try:
        yield
    except LogExportForbiddenError as exc:
        raise ForbiddenError() from exc
    except LogExportPlanRequiredError as exc:
        raise PaidPlanRequiredError() from exc
    except BillingError as exc:
        raise ServiceUnavailable("Billing entitlement is temporarily unavailable.") from exc
    except ConsoleAppNotFoundError as exc:
        raise AppNotFoundError(str(exc)) from exc
    except AgentObservabilityNotFoundError as exc:
        raise AgentNotFoundError from exc
    except NoPermissionError as exc:
        raise UnauthorizedError(str(exc)) from exc
    except InvalidLogExportKindError as exc:
        raise InvalidArgumentError("Invalid log export kind.") from exc
    except LogExportTargetDeniedError as exc:
        raise Forbidden() from exc
    except LogExportTargetMissingError as exc:
        raise NotFound() from exc


def log_export_status_email_preference[FiltersT](
    task: LogExportTask[FiltersT], *, account_id: str, export_kind: LogExportKind
) -> dict[str, object]:
    """Expose the private preference only to the requester when mail is configured."""
    state = application_services().log_export_preferences.read(task, account_id, export_kind)
    return {} if state is None else {"email_notification": state.value}


def update_log_export_email_preference[FiltersT](
    task: LogExportTask[FiltersT], *, account_id: str, export_kind: LogExportKind, enabled: bool
) -> tuple[dict[str, object], HTTPStatus, dict[str, str]]:
    """Update the admitted requester's preference and queue mail if the file is ready."""
    try:
        state = application_services().log_export_preferences.update(task, account_id, export_kind, enabled=enabled)
    except LogExportMailUnavailableError as exc:
        raise ForbiddenError("Email notifications are not available.") from exc
    return {"email_notification": state.value}, HTTPStatus.OK, {"Cache-Control": "no-store"}

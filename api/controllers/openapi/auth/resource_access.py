"""Adapt machine credential authorization to OpenAPI admission."""

from typing import override

from flask import request
from werkzeug.exceptions import Forbidden

from controllers.common.resource_access_token_errors import resource_access_token_errors
from controllers.openapi.auth.admission import Admission
from controllers.openapi.auth.requirements import Rank, Requirement
from extensions.ext_application_services import application_services
from services.errors.app import ConsoleAppNotFoundError
from services.errors.workspace import WorkspaceNotFoundError


class CheckResourceAccess(Requirement):
    """Load detached scope only after the service has authorized live bindings."""

    rank = Rank.FIRST

    @override
    def run(self, ctx: Admission) -> None:
        app_id = ctx.view_args.get("app_id")
        with resource_access_token_errors():
            grant = application_services().resource_access_tokens.authorize_openapi(
                token_id=str(ctx.subject.token_id),
                workspace_id=ctx.view_args.get("workspace_id") or request.args.get("workspace_id"),
                app_id=app_id,
            )
        admission = application_services().openapi_admission
        try:
            ctx._workspace = admission.workspace(grant.tenant_id)
        except WorkspaceNotFoundError as error:
            raise Forbidden("workspace unavailable") from error
        ctx.resource_app_ids = grant.app_ids
        if app_id:
            try:
                ctx._app = admission.app(app_id, tenant_id=grant.tenant_id)
            except ConsoleAppNotFoundError as error:
                raise Forbidden("resource_not_authorized") from error

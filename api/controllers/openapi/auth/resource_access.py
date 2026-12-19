"""Adapt machine credential authorization to OpenAPI admission."""

from typing import override

from flask import request
from sqlalchemy.orm import Session
from werkzeug.exceptions import Forbidden, Unauthorized

from controllers.openapi.auth.bearer import INVALID_BEARER
from controllers.openapi.auth.context import Context
from controllers.openapi.auth.requirements import Rank, Requirement
from controllers.openapi.auth.subjects import Subject
from extensions.ext_application_services import application_services
from models.account import TenantStatus
from models.enums import AppStatus
from services.app_service import AppService
from services.auth.resource_access_token_contracts import (
    ResourceAccessTokenForbiddenError,
    ResourceAccessTokenInvalidError,
)


class CheckResourceAccess(Requirement):
    """Load ORM context only after the service has authorized live bindings."""

    rank = Rank.FIRST

    @override
    def run(self, subject: Subject, ctx: Context, session: Session) -> None:
        app_id = ctx.view_args.get("app_id")
        try:
            grant = application_services().resource_access_tokens.authorize_openapi(
                token_id=str(subject.token_id),
                workspace_id=ctx.view_args.get("workspace_id") or request.args.get("workspace_id"),
                app_id=app_id,
            )
        except ResourceAccessTokenInvalidError:
            # A revocation after initial verification must produce the same public rejection.
            raise Unauthorized(INVALID_BEARER) from None
        except ResourceAccessTokenForbiddenError as error:
            raise Forbidden(str(error)) from error
        # The current OpenAPI pipeline still needs ORM context. Reconstruct it
        # within admission's session using the authorized owner chain.
        tenant = application_services().workspaces.identity.get_workspace(grant.tenant_id)
        if tenant is None or tenant.status != TenantStatus.NORMAL:
            raise Forbidden("workspace unavailable")
        ctx._workspace = tenant
        ctx.resource_app_ids = grant.app_ids
        if app_id:
            app = AppService.get_app_in_workspace(tenant_id=grant.tenant_id, app_id=app_id, session=session)
            if app is None or app.status != AppStatus.NORMAL or not app.enable_api:
                raise Forbidden("resource_not_authorized")
            ctx._app = app

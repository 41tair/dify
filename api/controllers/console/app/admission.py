"""Bind a Console App at the route-specific permission boundary before validating request data."""

from collections.abc import Callable, Sequence
from functools import wraps
from typing import Concatenate

from controllers.common.rbac import RBAC_CHECKS_ATTR, RBACCheck, enforce_rbac_checks
from controllers.console.app.error import AppNotFoundError
from controllers.console.flask_admission import require_workspace_role
from enums.account import TenantAccountRole
from enums.app import AppMode
from extensions.ext_application_services import application_services
from libs.external_api import document_errors
from machinery.context import AppRequestContext, RequestContext
from services.errors.app import ConsoleAppNotFoundError


def console_app_admission[T, **P, R](
    *,
    modes: tuple[AppMode, ...] | None = None,
    allowed_roles: frozenset[TenantAccountRole] | None = None,
    rbac_checks: Sequence[RBACCheck] | None = None,
) -> Callable[
    [Callable[Concatenate[T, RequestContext, AppRequestContext, P], R]],
    Callable[Concatenate[T, RequestContext, P], R],
]:
    """Bind an app after account admission, hiding an absent or unsupported app with a Console 404.

    Declare checks here only when visibility must precede the permission decision. Earlier checks
    belong on console_account_admission. Both stages run before request body validation.
    """

    def decorator(
        view: Callable[Concatenate[T, RequestContext, AppRequestContext, P], R],
    ) -> Callable[Concatenate[T, RequestContext, P], R]:
        @wraps(view)
        def admit(self: T, context: RequestContext, /, *args: P.args, **kwargs: P.kwargs) -> R:
            """Keep the path available to upstream RBAC and pass only stable identities to the handler."""
            app_id = kwargs.pop("app_id", None)
            if not app_id:
                raise ValueError("missing app_id in path parameters")
            try:
                app = application_services().apps.admission.require_app(context, str(app_id), modes=modes)
                if allowed_roles is not None:
                    require_workspace_role(allowed_roles)
                if rbac_checks is not None:
                    enforce_rbac_checks(
                        tenant_id=app.tenant_id,
                        account_id=context.account_id,
                        checks=rbac_checks,
                        path_args={**kwargs, "app_id": app_id},
                    )
                return view(self, context, app, *args, **kwargs)
            except ConsoleAppNotFoundError as error:
                raise AppNotFoundError(str(error)) from error

        if rbac_checks is not None:
            setattr(admit, RBAC_CHECKS_ATTR, rbac_checks)
        return document_errors(admit, AppNotFoundError)

    return decorator

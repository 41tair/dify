"""Bind a Console App after route permissions and before validating the request payload."""

from collections.abc import Callable
from functools import wraps
from typing import Concatenate

from controllers.console.app.error import AppNotFoundError
from enums.app import AppMode
from extensions.ext_application_services import application_services
from libs.external_api import document_errors
from machinery.context import AppRequestContext, RequestContext
from services.errors.app import ConsoleAppNotFoundError


def console_app_admission[T, **P, R](
    *, modes: tuple[AppMode, ...] | None = None
) -> Callable[
    [Callable[Concatenate[T, RequestContext, AppRequestContext, P], R]],
    Callable[Concatenate[T, RequestContext, P], R],
]:
    """Consume app_id after console_account_admission and inject the admitted App scope or return the Console 404."""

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
                return view(self, context, app, *args, **kwargs)
            except ConsoleAppNotFoundError as error:
                raise AppNotFoundError(str(error)) from error

        return document_errors(admit, AppNotFoundError)

    return decorator

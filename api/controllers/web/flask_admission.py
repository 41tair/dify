"""Flask adapter for unauthenticated Web API admission."""

from collections.abc import Callable
from functools import wraps
from typing import Concatenate

from flask import Response, abort, request

from controllers.console.wraps import (
    email_code_login_enabled,
    email_password_login_enabled,
    enterprise_license_required,
    setup_required,
)
from libs.helper import extract_remote_ip
from machinery.context import RequestContext
from machinery.logging_context import get_request_id, get_trace_id
from services.system_feature_service import SystemFeatureService


def web_anonymous_admission[T, **P, R](
    *,
    require_email_password_login: bool = False,
    require_email_code_login: bool = False,
    require_valid_enterprise_license: bool = False,
) -> Callable[
    [Callable[Concatenate[T, RequestContext, P], R]],
    Callable[Concatenate[T, P], R | Response],
]:
    """Hide unavailable Web login methods before setup. Only admitted calls receive anonymous metadata."""

    def decorator(
        view: Callable[Concatenate[T, RequestContext, P], R],
    ) -> Callable[Concatenate[T, P], R | Response]:
        """Wrap a resource method without losing its response documentation or guard order."""

        @wraps(view)
        def inject_request_context(self: T, /, *args: P.args, **kwargs: P.kwargs) -> R:
            """For an admitted Flask request, inject trace and client metadata without account privileges."""
            context = RequestContext(
                request_id=get_request_id(),
                trace_id=get_trace_id() or request.headers.get("X-Trace-Id"),
                account_id="",
                active_workspace_id="",
                remote_ip=extract_remote_ip(request),
            )
            return view(self, context, *args, **kwargs)

        admitted: Callable[Concatenate[T, P], R | Response] = inject_request_context
        if require_valid_enterprise_license:
            admitted = enterprise_license_required(admitted)
        if require_email_password_login:
            admitted = email_password_login_enabled(admitted)
        if require_email_code_login:
            admitted = email_code_login_enabled(admitted)
        admitted = setup_required(admitted)

        if not (require_email_password_login or require_email_code_login):
            return admitted

        @wraps(admitted)
        def require_web_login(self: T, /, *args: P.args, **kwargs: P.kwargs) -> R | Response:
            """Hide unsupported Web login methods before setup and per-method checks."""
            if not SystemFeatureService.is_webapp_auth_enabled():
                abort(404)
            return admitted(self, *args, **kwargs)

        return require_web_login

    return decorator

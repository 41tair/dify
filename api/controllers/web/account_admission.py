"""Cookie-only Account admission shared by personal WebApp endpoints."""

from flask import request
from werkzeug.exceptions import Forbidden, Unauthorized

from extensions.ext_application_services import application_services
from libs.token import extract_webapp_cookie_token
from machinery.context import AccountRequestContext
from machinery.logging_context import get_request_id, get_trace_id
from services.consumer_service import ConsumerIdentity
from services.web_identity_service import WebIdentityError
from services.web_passport_service import WebPassportUnauthorizedError


def require_web_account_origin() -> None:
    """Require a trusted Origin on mutations and check any supplied Origin before cookie authentication."""
    origin = request.headers.get("Origin")
    if origin is None and request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    if not origin or not application_services().web_login_handoff.allows_account_origin(
        origin, host_url=request.host_url
    ):
        raise Forbidden("WebApp request origin is not allowed.")


def web_account_identity() -> ConsumerIdentity:
    """Admit only a valid same-origin WebApp Account cookie, without App or workspace scope.

    Missing, expired, foreign-purpose or unavailable identities return 401.
    """
    require_web_account_origin()
    try:
        return application_services().consumer.authenticate(extract_webapp_cookie_token(request))
    except (WebIdentityError, WebPassportUnauthorizedError):
        raise Unauthorized("WebApp Account login required.") from None


def web_account_context() -> AccountRequestContext:
    """Convert admitted cookie identity to Account-only metadata; never select a workspace."""
    try:
        identity = web_account_identity()
    except Unauthorized as error:
        raise Unauthorized("Account login required.") from error
    return AccountRequestContext(request_id=get_request_id(), trace_id=get_trace_id(), account_id=identity.account_id)

"""Pre-dispatch admission shared by OpenAPI operations and the MCP handshake."""

from collections.abc import Callable, Mapping
from typing import Final

from flask import request
from werkzeug.exceptions import Forbidden, Unauthorized

from constants.oauth_bearer import TokenType
from controllers.common.bearer_rate_limit import enforce_bearer_rate_limit
from controllers.common.wraps import assert_bearer_feature_enabled
from controllers.openapi.auth.data import AuthContext
from controllers.openapi.auth.grant_access import authenticate_oauth_token
from controllers.openapi.auth.personal_access import authenticate_personal_token
from controllers.openapi.auth.resource_access import authenticate_resource_token
from extensions.ext_application_services import application_services
from libs.token import extract_bearer_token
from services.authorization_server.contracts import InvalidToken

# One answer for every rejection reason - unknown prefix, no live row, expired, another server's
# token - so a caller cannot probe which one it hit. Same reasoning as the 404-not-403 elsewhere
# on this surface.
INVALID_BEARER: Final = "invalid bearer"

_AUTHENTICATORS: Final[Mapping[TokenType, Callable[[str], AuthContext]]] = {
    TokenType.PERSONAL_ACCESS: authenticate_personal_token,
    TokenType.RESOURCE_ACCESS: authenticate_resource_token,
    TokenType.OAUTH_ACCOUNT: authenticate_oauth_token,
    TokenType.OAUTH_EXTERNAL_SSO: authenticate_oauth_token,
}


def admit_bearer() -> AuthContext:
    """Authenticate a visible operation or MCP handshake inside a Flask request.

    Reject a dead license (403) and a disabled feature (503) before reading the header.
    Missing or unknown credentials fail with 401 without spending a rate-limit slot.
    Count known prefixes before verification, raising 429 above the limit. Return the
    verified identity without opening the handler's admission session.
    """
    if not application_services().feature_queries.allows_openapi_bearer():
        raise Forbidden("license_invalid")
    assert_bearer_feature_enabled()

    token = extract_bearer_token(request)
    if not token:
        raise Unauthorized("bearer required")
    token_type = TokenType.for_token(token)
    if token_type is None:
        raise Unauthorized(INVALID_BEARER)
    # Counted before verification, so a flood of bad tokens of a known kind is throttled too.
    enforce_bearer_rate_limit(token)
    try:
        return _AUTHENTICATORS[token_type](token)
    except InvalidToken as caught_error:
        raise Unauthorized(INVALID_BEARER) from caught_error

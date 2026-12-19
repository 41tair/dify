"""Pre-dispatch admission shared by OpenAPI operations and the MCP handshake."""

from typing import Final

from flask import request
from werkzeug.exceptions import Forbidden, ServiceUnavailable, Unauthorized

from constants.oauth_bearer import TokenType
from controllers.common.bearer_rate_limit import enforce_bearer_rate_limit
from controllers.common.wraps import assert_bearer_feature_enabled
from extensions.ext_application_services import application_services
from libs.token import extract_bearer_token
from services.auth.personal_access_token_contracts import (
    PersonalAccessTokenInvalidError,
    PersonalAccessTokenSigningKeyUnavailableError,
)
from services.auth.resource_access_token_contracts import ResourceAccessTokenInvalidError
from services.authorization_server.contracts import InvalidToken
from services.openapi.identity import AuthContext

# Hide the reason for rejection within each credential family.
INVALID_BEARER: Final = "invalid bearer"


def admit_bearer() -> AuthContext:
    """Authenticate a visible operation or MCP handshake inside a Flask request.

    Reject a dead license (403) and a disabled feature (503) before reading the header.
    Missing or unknown credentials fail with 401 without spending a rate-limit slot.
    Count known prefixes before verification, raising 429 above the limit. Return the
    verified identity without opening the handler's admission session.
    """
    services = application_services()
    if not services.feature_queries.allows_openapi_bearer():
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
        return services.openapi_authentication.authenticate(token_type, token)
    except PersonalAccessTokenInvalidError:
        raise Unauthorized(INVALID_BEARER) from None
    except PersonalAccessTokenSigningKeyUnavailableError:
        raise ServiceUnavailable("Personal access token signing key is unavailable.") from None
    except ResourceAccessTokenInvalidError as error:
        # The resource-token surface historically uses an underscore in this message.
        raise Unauthorized("invalid_bearer") from error
    except InvalidToken as caught_error:
        raise Unauthorized(INVALID_BEARER) from caught_error

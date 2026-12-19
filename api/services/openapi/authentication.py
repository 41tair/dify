"""Verify an OpenAPI credential through its issuing service before any operation-specific loading."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import assert_never
from uuid import UUID

from constants.oauth_bearer import TokenType
from services.auth.personal_access_token_contracts import AuthenticatedPersonalToken
from services.auth.resource_access_token_contracts import ResourceAccessTokenAccess
from services.authorization_server.contracts import BearerVerifier
from services.openapi.identity import AuthContext
from services.openapi_resource.profile import OPENAPI_RESOURCE


@dataclass(frozen=True, slots=True, kw_only=True)
class OpenApiAuthentication:
    """Use existing credential owners for verification, expiry, revocation and usage accounting.

    PAT verification records use. Resource tokens record use later, after live binding authorization.
    OAuth verification checks the protected resource and records token and grant use.
    """

    personal: Callable[[str], AuthenticatedPersonalToken]
    resource: Callable[[str], ResourceAccessTokenAccess]
    oauth: BearerVerifier

    def authenticate(self, token_type: TokenType, token: str) -> AuthContext:
        """Verify one rate-limited token of the recognized kind, propagating verifier errors.

        Return only the detached identity. Route grants and caller provisioning remain deferred.
        """
        match token_type:
            case TokenType.PERSONAL_ACCESS:
                personal = self.personal(token)
                return AuthContext(
                    token_type=token_type,
                    account_id=UUID(personal.account_id),
                    token_id=UUID(personal.token_id),
                    expires_at=personal.expires_at,
                    subject_email=None,
                    subject_issuer=None,
                    client_id=None,
                )
            case TokenType.RESOURCE_ACCESS:
                resource = self.resource(token)
                return AuthContext(
                    token_type=token_type,
                    token_id=UUID(resource.token_id),
                    account_id=None,
                    expires_at=None,
                    subject_email=None,
                    subject_issuer=None,
                    client_id=None,
                )
            case TokenType.OAUTH_ACCOUNT | TokenType.OAUTH_EXTERNAL_SSO:
                verified = self.oauth.verify(token, resource=OPENAPI_RESOURCE.path)
                return AuthContext(
                    token_type=verified.token_type,
                    account_id=UUID(verified.account_id) if verified.account_id else None,
                    token_id=UUID(verified.token_id),
                    subject_email=verified.subject_email,
                    subject_issuer=verified.subject_issuer,
                    client_id=verified.client_id,
                    expires_at=verified.expires_at,
                    grant=verified.grant,
                )
            case unexpected:
                assert_never(unexpected)

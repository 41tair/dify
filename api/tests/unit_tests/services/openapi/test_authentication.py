"""Credential verification yields only the identity required by OpenAPI and MCP."""

from datetime import UTC, datetime
from uuid import UUID

import pytest

from constants.oauth_bearer import Scope, TokenType
from services.auth.personal_access_token_contracts import AuthenticatedPersonalToken
from services.auth.resource_access_token_contracts import ResourceAccessTokenAccess
from services.authorization_server.contracts import StoredGrant, VerifiedBearer
from services.openapi.authentication import OpenApiAuthentication
from services.openapi_resource.profile import OPENAPI_RESOURCE

_TOKEN = UUID(int=1)
_ACCOUNT = UUID(int=2)
_EXPIRES = datetime(2040, 1, 1, tzinfo=UTC)


class _OAuth:
    def verify(self, token: str, *, resource: str) -> VerifiedBearer:
        assert resource == OPENAPI_RESOURCE.path
        kind = TokenType.for_token(token)
        assert kind in (TokenType.OAUTH_ACCOUNT, TokenType.OAUTH_EXTERNAL_SSO)
        account = kind is TokenType.OAUTH_ACCOUNT
        return VerifiedBearer(
            token_type=kind,
            token_id=str(_TOKEN),
            account_id=str(_ACCOUNT) if account else None,
            subject_email="User@example.org",
            subject_issuer="issuer",
            client_id="client",
            expires_at=_EXPIRES,
            grant=StoredGrant("grant", resource, frozenset({"openapi:read"}), "workspace") if account else None,
        )


def _personal(token: str) -> AuthenticatedPersonalToken:
    assert token == "dpat_test"
    return AuthenticatedPersonalToken(account_id=str(_ACCOUNT), token_id=str(_TOKEN), expires_at=_EXPIRES)


def _resource(token: str) -> ResourceAccessTokenAccess:
    assert token == "sk-test"
    return ResourceAccessTokenAccess(token_id=str(_TOKEN), tenant_id="workspace", workspace_active=True, resources=())


_authentication = OpenApiAuthentication(personal=_personal, resource=_resource, oauth=_OAuth())


# spec: openapi-auth/credential-kinds-are-fixed-by-prefix
def test_pat_is_an_account_without_implicit_scopes() -> None:
    identity = _authentication.authenticate(TokenType.PERSONAL_ACCESS, "dpat_test")

    assert identity.account_id == _ACCOUNT
    assert identity.token_id == _TOKEN
    assert identity.expires_at == _EXPIRES
    assert identity.end_user_key is None
    assert identity.scopes == frozenset()


# spec: openapi-auth/credential-kinds-are-fixed-by-prefix
def test_resource_user_key_depends_only_on_verified_token_id() -> None:
    identity = _authentication.authenticate(TokenType.RESOURCE_ACCESS, "sk-test")

    assert identity.account_id is None
    assert identity.end_user_key == f"resource-token:{_TOKEN}"
    assert identity.expires_at is None
    assert identity.grant is None


@pytest.mark.parametrize("prefix", TokenType.OAUTH_ACCOUNT.prefixes)
# spec: openapi-auth/credential-kinds-are-fixed-by-prefix
def test_grant_bound_oauth_keeps_the_workspace_and_never_carries_full_scope(prefix: str) -> None:
    identity = _authentication.authenticate(TokenType.OAUTH_ACCOUNT, f"{prefix}test")

    assert identity.account_id == _ACCOUNT
    assert identity.end_user_key is None
    assert identity.grant is not None
    assert identity.grant.tenant_id == "workspace"
    assert Scope.FULL not in identity.scopes


# spec: openapi-auth/credential-kinds-are-fixed-by-prefix
def test_external_sso_uses_the_asserted_email_verbatim() -> None:
    identity = _authentication.authenticate(TokenType.OAUTH_EXTERNAL_SSO, "dfoe_test")

    assert identity.account_id is None
    assert identity.end_user_key == "User@example.org"
    assert identity.subject_issuer == "issuer"
    assert identity.client_id == "client"
    assert identity.expires_at == _EXPIRES
    assert identity.grant is None

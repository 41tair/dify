import pytest

from constants.oauth_bearer import TokenType
from controllers.openapi.auth.subjects import (
    AccountSubject,
    ExternalSsoSubject,
    ResourceAccessSubject,
    Subject,
    subject_from_auth,
)
from tests.helpers.unit.controllers.openapi.auth._world import make_auth


@pytest.mark.parametrize(
    ("kind", "expected", "mounts_without_app"),
    [
        (TokenType.OAUTH_ACCOUNT, AccountSubject, True),
        (TokenType.PERSONAL_ACCESS, AccountSubject, True),
        (TokenType.OAUTH_EXTERNAL_SSO, ExternalSsoSubject, False),
        (TokenType.RESOURCE_ACCESS, ResourceAccessSubject, False),
    ],
)
# spec: openapi-auth/credential-kinds-are-fixed-by-prefix
def test_caller_mounting_depends_only_on_subject_and_route(
    kind: TokenType, expected: type[Subject], mounts_without_app: bool
) -> None:
    auth = make_auth(kind)
    subject = subject_from_auth(auth)

    assert isinstance(subject, expected)
    assert subject.auth is auth
    assert subject.mounts_caller(app_scoped=False) is mounts_without_app
    assert subject.mounts_caller(app_scoped=True)

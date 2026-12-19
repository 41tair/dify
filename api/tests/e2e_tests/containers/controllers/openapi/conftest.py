from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from unittest.mock import patch

import pytest
from faker import Faker
from flask import Flask
from sqlalchemy.orm import Session

from constants.oauth_bearer import TokenType
from controllers.openapi.auth.admission import Admission
from controllers.openapi.auth.context import Context, orm_context
from controllers.openapi.auth.data import AuthContext
from controllers.openapi.auth.loaders import PathParam, load_app
from controllers.openapi.auth.requirements import Requirement, ResolveCaller
from controllers.openapi.auth.subjects import subject_from_auth
from models import Account, Tenant
from tests.e2e_tests.containers.helpers import accounts as account_fixtures
from tests.e2e_tests.containers.helpers import generate_valid_password

_CLIENT_ID = "integration-cli"


@pytest.fixture
def app(flask_app_with_containers: Flask) -> Flask:
    return flask_app_with_containers


@pytest.fixture
def make_account(db_session_with_containers: Session) -> Callable[..., Account]:
    """Factory that registers a real Account and gives it an owner workspace.

    System feature gates are stubbed (registration / workspace creation
    allowed) exactly like the AppDslService integration tests, so this stays a
    pure account+tenant setup helper.
    """

    # Depend on db_session_with_containers so the app context / DB session is
    # active for the composed account and workspace services below.
    assert db_session_with_containers is not None

    def _make(*, with_owner_tenant: bool = True) -> Account:
        fake = Faker()
        with patch("services.account.login_adapters.SystemFeatureService") as mock_feature_service:
            mock_feature_service.is_registration_allowed.return_value = True
            account = account_fixtures.create_account(
                email=fake.email(),
                name=fake.name(),
                interface_language="en-US",
                password=generate_valid_password(fake),
                session=db_session_with_containers,
            )
            if with_owner_tenant:
                account_fixtures.create_owner_workspace(
                    account, name=fake.company(), session=db_session_with_containers
                )
        return account

    return _make


def add_tenant_for_account(
    account: Account, *, session: Session, role: str = "normal", name: str = "Second WS"
) -> Tenant:
    """Create an additional tenant and join ``account`` to it (real service calls)."""
    with patch("services.account.login_adapters.SystemFeatureService") as mock_feature_service:
        mock_feature_service.is_workspace_creation_allowed.return_value = True
        tenant = account_fixtures.create_workspace(name=name, session=session)
    account_fixtures.join_workspace(tenant, account, session, role=role)
    return tenant


def _account_auth(
    account: Account,
    *,
    token_id: uuid.UUID | None = None,
    client_id: str = _CLIENT_ID,
) -> AuthContext:
    """The ``AuthContext`` a live ``dfoa_`` token for ``account`` would carry."""
    return AuthContext(
        subject_email=account.email,
        subject_issuer=None,
        account_id=uuid.UUID(str(account.id)),
        client_id=client_id,
        token_id=token_id or uuid.uuid4(),
        token_type=TokenType.OAUTH_ACCOUNT,
        expires_at=None,
    )


def admission_for(
    account: Account,
    *,
    view_args: dict[str, str] | None = None,
    token_id: uuid.UUID | None = None,
    requirements: Sequence[Requirement] = (),
) -> Admission:
    """Resolve the same detached admission as the real route. Only declared requirements load resources."""
    ctx = Admission(
        subject_from_auth(_account_auth(account, token_id=token_id)), view_args or {}, grant_scopes=frozenset()
    )
    if PathParam.APP_ID in ctx.view_args:
        load_app(ctx)
    for requirement in sorted((*requirements, ResolveCaller()), key=lambda item: item.rank):
        requirement.run(ctx)
    return ctx


def context_for(
    account: Account,
    *,
    session: Session,
    view_args: dict[str, str] | None = None,
    token_id: uuid.UUID | None = None,
    requirements: Sequence[Requirement] = (),
) -> Context:
    """Build a legacy handler context in the test transaction after the normal admission checks."""
    admitted = admission_for(account, view_args=view_args, token_id=token_id, requirements=requirements)
    return orm_context(admitted, session)

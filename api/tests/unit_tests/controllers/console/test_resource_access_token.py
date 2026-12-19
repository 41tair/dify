from __future__ import annotations

from dataclasses import dataclass
from uuid import uuid4

import pytest
from flask import Flask
from flask.testing import FlaskClient
from flask_restx import Api
from sqlalchemy.orm import Session, sessionmaker

from controllers.console import flask_admission, wraps
from controllers.console import resource_access_token as controller
from enums import DeploymentEdition
from extensions.application_services.resource_access_token import build_resource_access_token_service
from libs.login import AccountWithTenant
from models.account import TenantAccountRole
from services.resource_access_token_service import ResourceAccessTokenService
from tests.helpers.unit.config_override import apply_config_overrides
from tests.helpers.unit.model_factories import make_account, make_app


@dataclass(frozen=True)
class _Services:
    resource_access_tokens: ResourceAccessTokenService


def _admit_as(monkeypatch: pytest.MonkeyPatch, role: TenantAccountRole) -> None:
    account = make_account(name="Test User", email="user@example.com", role=role)
    account.id = "account-1"
    monkeypatch.setattr(
        flask_admission,
        "current_account_with_tenant",
        lambda: AccountWithTenant(account=account, tenant_id="tenant-1"),
    )
    monkeypatch.setattr(wraps, "current_account_with_tenant", flask_admission.current_account_with_tenant)


@pytest.fixture
def token_client(monkeypatch: pytest.MonkeyPatch) -> FlaskClient:
    """Exercise the actual Console decorators with the signed-in identity supplied by each test."""
    apply_config_overrides(monkeypatch, LOGIN_DISABLED=True, DEPLOYMENT_EDITION=DeploymentEdition.CLOUD)
    app = Flask(__name__)
    api = Api(app)
    api.add_resource(controller.ResourceAccessTokenListApi, "/tokens")
    api.add_resource(controller.ResourceAccessTokenApi, "/tokens/<uuid:token_id>")
    api.add_resource(controller.ResourceAccessTokenRelationApi, "/tokens/<uuid:token_id>/relations/<uuid:relation_id>")
    return app.test_client()


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("method", ["GET", "POST", "PATCH", "DELETE"])
@pytest.mark.parametrize("role", [TenantAccountRole.ADMIN, TenantAccountRole.EDITOR, TenantAccountRole.NORMAL])
def test_machine_credentials_are_never_delegated(
    token_client: FlaskClient, monkeypatch: pytest.MonkeyPatch, enabled: bool, method: str, role: TenantAccountRole
) -> None:
    _admit_as(monkeypatch, role)
    apply_config_overrides(monkeypatch, RBAC_ENABLED=enabled)
    url = "/tokens"
    if method in ("PATCH", "DELETE"):
        url += f"/{uuid4()}"
    if method == "DELETE":
        url += f"/relations/{uuid4()}"
    response = token_client.open(url, method=method, json={"name": "CI", "resources": [{"type": "app", "id": "one"}]})
    assert response.status_code == 403
    if enabled:
        assert response.get_json()["message"] == "Only workspace owners may manage resource access tokens."


@pytest.mark.parametrize(("enabled", "expected"), [(False, 403), (True, 422)])
def test_non_owner_validation_order(
    token_client: FlaskClient, monkeypatch: pytest.MonkeyPatch, enabled: bool, expected: int
) -> None:
    _admit_as(monkeypatch, TenantAccountRole.ADMIN)
    apply_config_overrides(monkeypatch, RBAC_ENABLED=enabled)
    assert token_client.post("/tokens", json={}).status_code == expected


@pytest.mark.parametrize("enabled", [False, True])
def test_owner_manages_workspace_token_and_only_creation_exposes_secret(
    token_client: FlaskClient,
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    """Use the admitted workspace and verify the wire format through actual persistence."""
    _admit_as(monkeypatch, TenantAccountRole.OWNER)
    apply_config_overrides(monkeypatch, RBAC_ENABLED=enabled)
    with sqlite_session_factory.begin() as session:
        session.add(make_app(app_id="one", tenant_id="tenant-1"))
    services = _Services(build_resource_access_token_service(database_client=sqlite_session_factory))
    monkeypatch.setattr(controller, "application_services", lambda: services)
    payload = {"name": "CI", "resources": [{"type": "app", "id": "one"}]}
    response = token_client.post("/tokens", json=payload)
    assert response.status_code == 201, response.get_json()
    created = response.get_json()
    row = created["data"][0]
    assert row["token"] == created["token"]
    listing = token_client.get("/tokens?limit=1&keyword=CI").get_json()
    assert listing == {"page": 1, "limit": 1, "total": 1, "has_more": False, "data": [{**row, "token": None}]}
    url = f"/tokens/{row['token_id']}"
    updated = token_client.patch(url, json={**payload, "name": "Renamed"}).get_json()
    assert updated["data"][0]["name"] == "Renamed"
    assert updated["data"][0]["token"] is None
    revoked = token_client.delete(f"{url}/relations/{row['relation_id']}")
    assert revoked.status_code == 204
    assert revoked.data == b""
    assert token_client.get("/tokens").get_json()["total"] == 0


@pytest.mark.parametrize(
    ("error", "status"),
    [
        ("input", 400),
        ("forbidden", 403),
        ("missing", 404),
        ("invalid", 401),
    ],
)
def test_service_failures_keep_the_http_error_contract(error: str, status: int) -> None:
    from werkzeug.exceptions import HTTPException

    from controllers.common.resource_access_token_errors import resource_access_token_errors
    from services.auth.resource_access_token_contracts import (
        ResourceAccessTokenForbiddenError,
        ResourceAccessTokenInputError,
        ResourceAccessTokenInvalidError,
        ResourceAccessTokenNotFoundError,
    )

    errors = {
        "input": ResourceAccessTokenInputError,
        "forbidden": ResourceAccessTokenForbiddenError,
        "missing": ResourceAccessTokenNotFoundError,
        "invalid": ResourceAccessTokenInvalidError,
    }
    with pytest.raises(HTTPException) as raised:
        with resource_access_token_errors():
            raise errors[error]("original message")
    assert raised.value.code == status
    assert raised.value.description == "original message"

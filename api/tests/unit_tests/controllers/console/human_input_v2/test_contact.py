"""HTTP authorization for Human Input Contact management and editor options."""

from typing import Never

import pytest
from flask import Flask, g
from flask.testing import FlaskClient
from flask_login import LoginManager
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from configs import dify_config
from controllers.console import bp as console_bp
from controllers.console.human_input_v2 import contact as controller
from enums import DeploymentEdition
from extensions.ext_application_services import ApplicationServices
from models.account import Account, AccountStatus, Tenant, TenantAccountRole
from models.human_input_v2 import HumanInputExternalContactProfile

_BASE_URL = "/console/api/workspaces/current/human-input/v2"
_CONTACT_ID = "00000000-0000-0000-0000-000000000123"
_MANAGEMENT_REQUESTS = (
    ("GET", "/contacts"),
    ("GET", f"/contacts/{_CONTACT_ID}"),
    ("GET", f"/contacts/batch?contact_ids={_CONTACT_ID}"),
    ("GET", "/organization-candidates"),
    ("POST", "/contacts/platform"),
    ("POST", "/contacts/external"),
    ("PATCH", f"/contacts/external/{_CONTACT_ID}"),
    ("POST", "/contacts/remove"),
    ("POST", "/im-sync-runs"),
    ("GET", "/im-sync-runs/latest"),
    ("GET", "/im-sync-runs/latest/results"),
    ("GET", "/im-identities"),
    ("PUT", f"/contacts/{_CONTACT_ID}/im-override"),
    ("DELETE", f"/contacts/{_CONTACT_ID}/im-override"),
    ("PUT", f"/contacts/{_CONTACT_ID}/im-bindings"),
    ("DELETE", f"/contacts/{_CONTACT_ID}/im-bindings"),
)


@pytest.fixture
def current_account(sqlite_session_factory: sessionmaker[Session]) -> Account:
    with sqlite_session_factory.begin() as session:
        tenant = Tenant(name="Contact authorization test")
        session.add(tenant)

    account = Account(name="Reviewer", email="reviewer@example.com", status=AccountStatus.ACTIVE)
    account.role = TenantAccountRole.OWNER
    account._current_tenant = tenant
    return account


@pytest.fixture(scope="module")
def console_app() -> Flask:
    """One app with the whole console blueprint, which takes a few hundred milliseconds to register.

    Each request logs in the account the running test stored under ``extensions["test_login_user"]``.
    """
    app = Flask(__name__)
    LoginManager().init_app(app)
    app.register_blueprint(console_bp)

    @app.before_request
    def authenticate() -> None:
        g._login_user = app.extensions["test_login_user"]

    return app


@pytest.fixture(params=[False, True], ids=["legacy-roles", "rbac"])
def client(
    application_service_graph: ApplicationServices,
    console_app: Flask,
    current_account: Account,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> FlaskClient:
    monkeypatch.setattr(dify_config, "DEPLOYMENT_EDITION", DeploymentEdition.CLOUD)
    monkeypatch.setattr(dify_config, "LOGIN_DISABLED", True)
    monkeypatch.setattr(dify_config, "RBAC_ENABLED", request.param)
    monkeypatch.setitem(console_app.extensions, "test_login_user", current_account)
    monkeypatch.setitem(console_app.extensions, "application_services", application_service_graph)
    return console_app.test_client()


@pytest.mark.parametrize(
    "role", [TenantAccountRole.EDITOR, TenantAccountRole.NORMAL, TenantAccountRole.DATASET_OPERATOR]
)
@pytest.mark.parametrize(("method", "path"), _MANAGEMENT_REQUESTS)
def test_management_rejects_non_administrators_before_business_work(
    client: FlaskClient,
    current_account: Account,
    monkeypatch: pytest.MonkeyPatch,
    role: TenantAccountRole,
    method: str,
    path: str,
) -> None:
    current_account.role = role

    def reject_business_work(*_args: object, **_kwargs: object) -> Never:
        raise AssertionError("Unauthorized requests must not enter Contact management")

    monkeypatch.setattr(controller, "application_services", reject_business_work)

    response = client.open(f"{_BASE_URL}{path}", method=method, json={})

    assert response.status_code == 403, response.get_json()


@pytest.mark.parametrize("role", [TenantAccountRole.OWNER, TenantAccountRole.ADMIN])
def test_administrators_can_read_create_edit_and_remove_contacts(
    client: FlaskClient,
    current_account: Account,
    sqlite_session_factory: sessionmaker[Session],
    role: TenantAccountRole,
) -> None:
    current_account.role = role

    created = client.post(f"{_BASE_URL}/contacts/external", json={"name": "Reviewer", "email": "contact@example.com"})
    assert created.status_code == 200
    contact_id = created.get_json()["contact"]["id"]

    listed = client.get(f"{_BASE_URL}/contacts")
    assert listed.status_code == 200
    assert [contact["id"] for contact in listed.get_json()["data"]] == [contact_id]

    details = client.get(f"{_BASE_URL}/contacts/{contact_id}")
    assert details.status_code == 200
    assert details.get_json()["contact"]["id"] == contact_id

    edited = client.patch(f"{_BASE_URL}/contacts/external/{contact_id}", json={"name": "Updated reviewer"})
    assert edited.status_code == 200
    assert edited.get_json()["contact"]["name"] == "Updated reviewer"
    with sqlite_session_factory() as session:
        stored = session.scalar(
            select(HumanInputExternalContactProfile).where(HumanInputExternalContactProfile.contact_id == contact_id)
        )
        assert stored is not None
        assert stored.name == "Updated reviewer"

    removed = client.post(f"{_BASE_URL}/contacts/remove", json={"contact_ids": [contact_id]})
    assert removed.status_code == 200
    assert removed.get_json()["removed_contact_ids"] == [contact_id]
    with sqlite_session_factory() as session:
        assert session.scalar(select(HumanInputExternalContactProfile)) is None


@pytest.mark.parametrize("role", [TenantAccountRole.OWNER, TenantAccountRole.ADMIN, TenantAccountRole.EDITOR])
def test_editing_roles_can_select_contacts(
    client: FlaskClient, current_account: Account, role: TenantAccountRole
) -> None:
    created = client.post(f"{_BASE_URL}/contacts/external", json={"name": "Reviewer", "email": "contact@example.com"})
    assert created.status_code == 200
    contact_id = created.get_json()["contact"]["id"]
    current_account.role = role

    options = client.get(f"{_BASE_URL}/contact-options")
    assert options.status_code == 200
    assert options.get_json()["data"] == [
        {
            "id": contact_id,
            "type": "external",
            "name": "Reviewer",
            "email": "contact@example.com",
            "avatar_url": None,
            "im_providers": [],
        }
    ]

    resolved = client.get(f"{_BASE_URL}/contact-options/batch", query_string={"contact_ids": contact_id})
    assert resolved.status_code == 200
    assert resolved.get_json()["data"] == options.get_json()["data"]
    if role == TenantAccountRole.EDITOR:
        assert client.get(f"{_BASE_URL}/contacts").status_code == 403


@pytest.mark.parametrize("role", [TenantAccountRole.NORMAL, TenantAccountRole.DATASET_OPERATOR])
@pytest.mark.parametrize("path", ["/contact-options", f"/contact-options/batch?contact_ids={_CONTACT_ID}"])
def test_contact_options_reject_non_editing_roles_before_query(
    client: FlaskClient,
    current_account: Account,
    monkeypatch: pytest.MonkeyPatch,
    role: TenantAccountRole,
    path: str,
) -> None:
    current_account.role = role

    def reject_contact_query(*_args: object, **_kwargs: object) -> Never:
        raise AssertionError("Unauthorized requests must not query Contact options")

    monkeypatch.setattr(controller, "application_services", reject_contact_query)

    response = client.get(f"{_BASE_URL}{path}")

    assert response.status_code == 403, response.get_json()


def test_contact_changes_are_isolated_to_the_admitted_workspace(
    client: FlaskClient, current_account: Account, sqlite_session_factory: sessionmaker[Session]
) -> None:
    """A foreign contact cannot be patched or removed, even by an owner of another workspace."""
    created = client.post(f"{_BASE_URL}/contacts/external", json={"name": "Original", "email": "first@example.com"})
    assert created.status_code == 200
    foreign_id = created.get_json()["contact"]["id"]
    with sqlite_session_factory.begin() as session:
        other = Tenant(name="Another workspace")
        session.add(other)
    current_account._current_tenant = other

    patched = client.patch(f"{_BASE_URL}/contacts/external/{foreign_id}", json={"name": "Forbidden"})
    assert patched.status_code == 404
    local = client.post(f"{_BASE_URL}/contacts/external", json={"name": "Local", "email": "local@example.com"})
    assert local.status_code == 200
    local_id = local.get_json()["contact"]["id"]
    removed = client.post(f"{_BASE_URL}/contacts/remove", json={"contact_ids": [local_id, foreign_id]})
    assert removed.status_code == 422
    with sqlite_session_factory() as session:
        profiles = session.scalars(select(HumanInputExternalContactProfile))
        assert {profile.contact_id: profile.name for profile in profiles} == {foreign_id: "Original", local_id: "Local"}

    retry = client.post(f"{_BASE_URL}/contacts/remove", json={"contact_ids": [local_id, local_id]})
    assert retry.status_code == 200
    assert retry.get_json()["removed_contact_ids"] == [local_id]


@pytest.mark.parametrize(("method", "path"), [("GET", "/organization-candidates"), ("POST", "/contacts/platform")])
def test_admin_sees_unavailable_organization_contacts_before_input_validation(
    client: FlaskClient, method: str, path: str
) -> None:
    """Unsupported Cloud operations return 404 after administrator admission, even with invalid inputs."""
    response = client.open(f"{_BASE_URL}{path}?page=invalid", method=method, json={})
    assert response.status_code == 404


def test_migration_preserves_rbac_handling_for_non_editors(client: FlaskClient, current_account: Account) -> None:
    """Only the legacy role policy requires editor status for node migration."""
    current_account.role = TenantAccountRole.NORMAL
    response = client.post(
        f"{_BASE_URL}/node-data-migration",
        json={"nodes": [{"node_id": "review", "node_data": {"delivery_methods": [{"type": "webapp"}]}}]},
    )
    if dify_config.RBAC_ENABLED:
        assert response.status_code == 200, response.get_json()
        assert response.get_json()["data"][0]["node_id"] == "review"
    else:
        assert response.status_code == 403, response.get_json()


def test_initialization_precedes_contact_role_and_capability_checks(
    client: FlaskClient, current_account: Account
) -> None:
    current_account.status = AccountStatus.UNINITIALIZED
    current_account.role = TenantAccountRole.NORMAL
    response = client.post(f"{_BASE_URL}/contacts/platform", json={})
    assert response.status_code == 400
    assert response.get_json()["code"] == "account_not_initialized"

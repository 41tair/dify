"""Exercise the admission ports against real scoped records."""

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from extensions.application_services.app import build_service_api_services
from extensions.application_services.resource_access_token import build_resource_access_token_service
from extensions.ext_application_services import ApplicationServices
from models.account import Tenant
from models.model import App, AppMode
from repositories.app_definition_query_repository import AppDefinitionQueryRepository
from services.app.service_api_admission import ServiceApiAdmission
from services.app.service_api_contracts import ServiceApiAppNotFoundError
from services.errors.app import AppAbnormalStatusError
from services.errors.workspace import WorkspaceOwnerNotFoundError


@pytest.fixture
def persisted_app_service(
    application_service_graph: ApplicationServices, sqlite_session_factory: sessionmaker[Session]
) -> ServiceApiAdmission:
    tenant = Tenant(name="App workspace")
    tenant.id = "tenant"
    with sqlite_session_factory.begin() as session:
        session.add_all(
            [
                tenant,
                App(id="app", tenant_id="tenant", name="App", mode=AppMode.CHAT, enable_site=False, enable_api=True),
            ]
        )
    return application_service_graph.service_api.admission


@pytest.mark.parametrize("tenant_id", [None, "tenant"])
def test_service_api_historical_key_derives_workspace_from_app(
    persisted_app_service: ServiceApiAdmission,
    tenant_id: str | None,
) -> None:
    app = persisted_app_service.get_service_api_app("app", tenant_id=tenant_id)

    assert app.app_id == "app"
    assert app.tenant_id == "tenant"


def test_service_api_provided_foreign_workspace_is_rejected(
    persisted_app_service: ServiceApiAdmission,
) -> None:
    with pytest.raises(ServiceApiAppNotFoundError, match="The app no longer exists"):
        persisted_app_service.get_service_api_app("app", tenant_id="other-tenant")


def test_service_api_orphaned_key_does_not_require_database(
    unbound_session_factory: sessionmaker[Session],
) -> None:
    service = build_service_api_services(
        definitions=AppDefinitionQueryRepository(session_factory=unbound_session_factory),
        grants=build_resource_access_token_service(database_client=unbound_session_factory),
    ).admission

    with pytest.raises(ServiceApiAppNotFoundError, match="The app no longer exists"):
        service.get_service_api_app(None)


def test_service_api_abnormal_persisted_status_reaches_access_policy(
    persisted_app_service: ServiceApiAdmission,
    sqlite_engine: Engine,
) -> None:
    with sqlite_engine.begin() as connection:
        connection.execute(text("UPDATE apps SET status = 'disabled' WHERE id = 'app'"))

    with pytest.raises(AppAbnormalStatusError, match="The app's status is abnormal"):
        persisted_app_service.get_service_api_app("app", tenant_id="tenant")


def test_missing_owner_does_not_block_end_user(persisted_app_service: ServiceApiAdmission) -> None:
    """An app can provision users without a workspace owner but cannot attribute account operations."""
    app = persisted_app_service.get_service_api_app("app", tenant_id="tenant", for_end_user=True)
    with pytest.raises(WorkspaceOwnerNotFoundError, match="Tenant owner account not found or tenant is not active"):
        persisted_app_service.require_owner(app.tenant_id)

"""Application dependencies shared by controller tests."""

from collections.abc import Iterator
from dataclasses import dataclass
from tempfile import TemporaryDirectory
from unittest.mock import create_autospec

import pytest
from flask import Flask, Response, request_finished
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from core.app.apps.pipeline.pipeline_generator import PipelineGenerator
from extensions.application_services.app import AppServices
from extensions.application_services.web_admission import build_webapp_access
from extensions.ext_application_services import ApplicationServices
from extensions.ext_key_provider import key_provider_manager
from extensions.ext_storage import storage
from models.account import Tenant
from models.engine import db
from repositories.webapp_access_query_repository import WebAppAccessQueryRepository
from services.app.console_service import ConsoleAppService
from services.app.export_service import AppExportService
from services.app.import_service import AppImportService
from services.app.query_service import AppDiscoveryService
from services.credentials.query import CredentialQuery
from services.data_source.provider_service import DatasourceProviderService
from services.tag_application_service import TagApplicationService
from services.webapp_access_query_service import WebAppAccessQueryService
from services.workflow.dsl_import import DslImportService
from tests.helpers.unit.config_override import config_overrides_context
from tests.helpers.unit.controllers.error_contract import check_response, track_external_apis
from tests.helpers.unit.controllers.mcp_providers import TENANT_ID as MCP_TENANT_ID

track_external_apis()


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "allow_error_contract_violations: the test serves contract-violating error responses on purpose",
    )


@pytest.fixture(autouse=True)
def error_response_contract(request: pytest.FixtureRequest) -> Iterator[None]:
    """Fail a test whose served error responses contradict the documented error contract."""
    if request.node.get_closest_marker("allow_error_contract_violations"):
        yield
        return
    violations: list[str] = []

    def receiver(sender: Flask, response: Response, **_: object) -> None:
        check_response(sender, response, violations)

    request_finished.connect(receiver)
    try:
        yield
    finally:
        request_finished.disconnect(receiver)
    if violations:
        pytest.fail("error responses contradict the documented contract:\n" + "\n".join(violations))


@dataclass(frozen=True)
class PipelineKnowledgeStub:
    pipeline_generator: PipelineGenerator


@dataclass(frozen=True)
class PipelineDataSourceStub:
    providers: DatasourceProviderService


@dataclass(frozen=True)
class PipelineApplicationStub:
    knowledge: PipelineKnowledgeStub
    credential_queries: CredentialQuery
    data_sources: PipelineDataSourceStub


@pytest.fixture
def pipeline_application(monkeypatch: pytest.MonkeyPatch) -> PipelineGenerator:
    from controllers.service_api.dataset.rag_pipeline import rag_pipeline_workflow as service_api_workflow

    generator = create_autospec(PipelineGenerator, instance=True, spec_set=True)
    registry = PipelineApplicationStub(
        knowledge=PipelineKnowledgeStub(pipeline_generator=generator),
        credential_queries=create_autospec(CredentialQuery, instance=True, spec_set=True),
        data_sources=PipelineDataSourceStub(
            providers=create_autospec(DatasourceProviderService, instance=True, spec_set=True)
        ),
    )
    monkeypatch.setattr(service_api_workflow, "application_services", lambda: registry)
    return generator


@dataclass
class AppQueryTestServices:
    console: ConsoleAppService
    imports: AppImportService
    exports: AppExportService
    dsl_imports: DslImportService
    discovery: AppDiscoveryService


@dataclass(frozen=True)
class ControllerTestServices:
    apps: AppQueryTestServices
    tags: TagApplicationService
    webapp_access: WebAppAccessQueryService


@pytest.fixture
def app_query_services(
    app_services: AppServices,
    application_tags: TagApplicationService,
    app: Flask,
    sqlite_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> ControllerTestServices:
    services = ControllerTestServices(
        tags=application_tags,
        apps=AppQueryTestServices(
            console=app_services.console,
            imports=app_services.imports,
            exports=app_services.exports,
            dsl_imports=app_services.dsl_imports,
            discovery=app_services.discovery,
        ),
        webapp_access=build_webapp_access(
            webapp_access_repository=WebAppAccessQueryRepository(session_factory=sqlite_session_factory),
            webapp_auth_enabled=True,
        ),
    )
    monkeypatch.setitem(app.extensions, "application_services", services)
    return services


@pytest.fixture
def workflow_event_services(
    app: Flask, application_service_graph: ApplicationServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bind production event admission and replay to the test's isolated SQLite database."""
    monkeypatch.setitem(app.extensions, "application_services", application_service_graph)


@pytest.fixture
def mcp_provider_app(
    application_service_graph: ApplicationServices,
    sqlite_engine: Engine,
    sqlite_session_factory: sessionmaker[Session],
) -> Iterator[Flask]:
    """Provision a real local RSA key pair for the test tenant on SQLite."""
    previous_storage = storage.__dict__.copy()
    previous_key_provider = key_provider_manager._provider
    with (
        TemporaryDirectory(prefix="mcp-provider-keys-") as storage_path,
        config_overrides_context(
            KEY_PROVIDER_TYPE="local",
            STORAGE_TYPE="local",
            STORAGE_LOCAL_PATH=storage_path,
        ),
    ):
        test_app = Flask(__name__)
        test_app.config.update(TESTING=True, SQLALCHEMY_DATABASE_URI=str(sqlite_engine.url))
        test_app.extensions["application_services"] = application_service_graph
        db.init_app(test_app)
        storage.init_app(test_app)
        key_provider_manager.init_app(test_app)

        with sqlite_session_factory.begin() as session:
            tenant = Tenant(name="MCP Workspace")
            tenant.id = MCP_TENANT_ID
            session.add(tenant)
            session.flush()
            tenant.encrypt_public_key = key_provider_manager.provider.generate_key_pair(tenant.id)

        try:
            with test_app.app_context():
                yield test_app
        finally:
            with test_app.app_context():
                db.session.remove()
                db.engine.dispose()
            storage.__dict__.clear()
            storage.__dict__.update(previous_storage)
            key_provider_manager._provider = previous_key_provider

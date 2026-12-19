from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final, Protocol, runtime_checkable

import pytest
from flask import Flask
from flask.testing import FlaskClient
from sqlalchemy.orm import Session, sessionmaker

from app_factory import create_flask_app_with_configs
from constants.oauth_bearer import TokenType
from controllers.openapi import _files
from controllers.openapi import bp as openapi_bp
from controllers.openapi._catalog import CATALOG_HEADER, catalog_for
from controllers.openapi.auth.data import AuthContext
from controllers.openapi.auth.spec import EndpointSpec
from enums import DeploymentEdition
from enums.creator import CreatorUserRole
from extensions.ext_application_services import ApplicationServices
from models import Account, App, Tenant, TenantAccountJoin
from models.account import AccountStatus, TenantAccountRole, TenantStatus
from models.enums import AppStatus
from models.model import AppMode, IconType
from services.entities.upload_file import FileUploadActor, UploadFileRecord
from tests.helpers.unit.controllers.openapi.auth._world import (
    MOUNT,
    admit_for_real,
    openapi_verifier,
    use_verifier,
)

# The bearer `admitted_bearer` seeds, fixed so tests that build their own Authorization header can name it.
ADMITTED_TOKEN: Final = "dfoa_admitted"


@runtime_checkable
class _DecoratedEndpoint(Protocol):
    """Metadata attached by the documented `@endpoint` test seam."""

    __handler__: Callable[..., object]
    __spec__: EndpointSpec


def openapi_handler(view: Callable[..., object]) -> Callable[..., object]:
    """Read the bare handler from the decorated function on the route class."""
    assert isinstance(view, _DecoratedEndpoint)
    handler = view.__handler__
    assert callable(handler)
    return handler


def openapi_endpoint_spec(view: Callable[..., object]) -> EndpointSpec:
    """Read the validated spec for route-wiring assertions."""
    assert isinstance(view, _DecoratedEndpoint)
    spec = view.__spec__
    assert isinstance(spec, EndpointSpec)
    return spec


@pytest.fixture
def openapi_app(monkeypatch: pytest.MonkeyPatch, sqlite_session_factory: sessionmaker[Session]) -> Flask:
    # the real factory: flask-restx wire behaviour (404 route suggestions) is app config
    use_verifier(monkeypatch, openapi_verifier(sqlite_session_factory))
    app = create_flask_app_with_configs()
    app.config["TESTING"] = True
    app.register_blueprint(openapi_bp)
    return app


@pytest.fixture
def app() -> Flask:
    a = Flask(__name__)
    a.config["TESTING"] = True
    return a


@dataclass(frozen=True, slots=True)
class AdmittedWorld:
    """The ids a request needs to address the world `admitted_bearer` built."""

    client: FlaskClient
    workspace_id: str
    app_id: str
    member_id: str
    headers: dict[str, str]


@pytest.fixture
def admitted_bearer(
    openapi_app: Flask,
    account_application_services: ApplicationServices,
    sqlite_session: Session,
    sqlite_session_factory: sessionmaker[Session],
    config_overrides: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> AdmittedWorld:
    """A caller every guarded route admits, so a request reaches `@accepts`.

    `@endpoint` stacks `@accepts` *inside* the guard, so a 422 is only observable
    on the wire once auth has passed. Everything here is world — one owner account
    in one workspace owning one API-enabled app — plus the two process seams the
    router already treats as pluggable: the shared bearer check, pointed at a real
    device token row, and the flask-login mount, which needs a real Flask login
    manager it has no reason to carry here.
    """
    config_overrides(DEPLOYMENT_EDITION=DeploymentEdition.COMMUNITY, RBAC_ENABLED=False)

    account_id, workspace_id, app_id = (str(uuid.uuid4()) for _ in range(3))
    account = Account(name="caller", email="caller@example.com", status=AccountStatus.ACTIVE)
    account.id = account_id
    workspace = Tenant(name="caller workspace", status=TenantStatus.NORMAL)
    workspace.id = workspace_id
    sqlite_session.add_all(
        [
            account,
            workspace,
            TenantAccountJoin(
                tenant_id=workspace_id,
                account_id=account_id,
                current=True,
                role=TenantAccountRole.OWNER,
            ),
            App(
                id=app_id,
                tenant_id=workspace_id,
                name="caller app",
                description="",
                mode=AppMode.WORKFLOW,
                icon_type=IconType.EMOJI,
                icon="robot",
                icon_background="#FFFFFF",
                status=AppStatus.NORMAL,
                enable_site=True,
                enable_api=True,
                max_active_requests=None,
            ),
        ]
    )
    sqlite_session.commit()

    auth = AuthContext(
        subject_email=account.email,
        subject_issuer="dify:account",
        account_id=uuid.UUID(account_id),
        client_id="difyctl",
        token_id=uuid.uuid4(),
        token_type=TokenType.OAUTH_ACCOUNT,
        expires_at=None,
    )
    token = admit_for_real(monkeypatch, sqlite_session_factory, auth, token=ADMITTED_TOKEN)
    monkeypatch.setattr(MOUNT, lambda _user: None)

    openapi_app.extensions["application_services"] = account_application_services
    return AdmittedWorld(
        client=openapi_app.test_client(),
        workspace_id=workspace_id,
        app_id=app_id,
        member_id=str(uuid.uuid4()),
        headers={"Authorization": f"Bearer {token}", CATALOG_HEADER: catalog_for(openapi_app)[1]},
    )


@pytest.fixture(autouse=True)
def _account_services(monkeypatch: pytest.MonkeyPatch, account_application_services: ApplicationServices) -> None:
    from controllers.openapi import skills, workspaces
    from controllers.openapi.auth import bearer, context, loaders, login, requirements

    for module in (
        skills,
        workspaces,
        bearer,
        context,
        loaders,
        login,
        requirements,
    ):
        monkeypatch.setattr(module, "application_services", lambda: account_application_services)


@dataclass
class RecordingFiles:
    """Record ordered upload calls and return detached metadata without writing to object storage."""

    received: list[tuple[str, bytes, str]] = field(default_factory=list)
    uploaders: list[tuple[str, CreatorUserRole, str]] = field(default_factory=list)
    error: ValueError | None = None

    def upload_file(
        self, *, filename: str, content: bytes, mimetype: str, actor: FileUploadActor, tenant_id: str
    ) -> UploadFileRecord:
        self.received.append((filename, content, mimetype))
        self.uploaders.append((actor.id, actor.creator_role, tenant_id))
        if self.error is not None:
            raise self.error
        return UploadFileRecord(
            id=str(uuid.UUID(int=len(self.received))),
            tenant_id=tenant_id,
            storage_type="local",
            key=f"upload_files/{tenant_id}/{filename}",
            name=filename,
            size=len(content),
            extension=filename.rpartition(".")[2],
            mime_type=mimetype,
            created_by_role=actor.creator_role,
            created_by=actor.id,
            created_at=datetime(2026, 11, 20),
            hash=None,
            source_url="",
        )


@dataclass(frozen=True)
class _FilesOnly:
    files: RecordingFiles


@pytest.fixture
def recording_files(monkeypatch: pytest.MonkeyPatch) -> RecordingFiles:
    files = RecordingFiles()
    monkeypatch.setattr(_files, "application_services", lambda: _FilesOnly(files=files))
    return files

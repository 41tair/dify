from collections.abc import Callable, Generator
from dataclasses import replace
from unittest.mock import patch
from uuid import uuid4

import pytest
from flask import Flask
from sqlalchemy import delete, select
from sqlalchemy.orm import Session
from werkzeug.exceptions import Forbidden, Unauthorized

from constants.oauth_bearer import Scope, TokenType
from controllers.openapi._catalog import CATALOG_HEADER, catalog_for
from controllers.openapi.auth.admission import Admission
from controllers.openapi.auth.bearer import admit_bearer
from controllers.openapi.auth.context import Context
from controllers.openapi.auth.requirements import CheckScope, CheckSubject
from controllers.openapi.auth.resource_access import CheckResourceAccess
from controllers.openapi.auth.router import subject_router
from controllers.openapi.auth.spec import CatalogMeta, EndpointSpec, Kind
from controllers.openapi.auth.subjects import AccountSubject, ResourceAccessSubject
from enums.creator import CreatorUserRole
from extensions.ext_application_services import ApplicationServices
from models.account import Tenant, TenantStatus
from models.enums import EndUserType
from models.model import App, AppMode, EndUser
from models.resource_access_token import (
    ResourceAccessToken,
    ResourceAccessTokenRelation,
    ResourceAccessTokenResourceType,
)
from runtime_contracts.generation import InvokeFrom
from services.run_job import JobOwner
from services.run_job.generation import RunAppUnavailableError, RunCallerMissingError
from tests.unit_tests.services.run_job.fakes import ClosableFrames


def _skipped(*_args: object, **_kwargs: object) -> None:
    return None


ResourceFixture = tuple[Flask, str, str, str]


@pytest.fixture
def resource_fixture(
    sqlite_session: Session,
    config_overrides: Callable[..., None],
    account_application_services: ApplicationServices,
) -> Generator[ResourceFixture]:
    config_overrides(ENABLE_OAUTH_BEARER=True)
    tenant = Tenant(name="Token workspace")
    tenant.id = str(uuid4())
    app = App(
        id=str(uuid4()), tenant_id=tenant.id, name="Bound app", mode=AppMode.CHAT, enable_api=True, enable_site=False
    )
    token = ResourceAccessToken(
        id=str(uuid4()), tenant_id=tenant.id, name="CLI", token="sk-test", track_id="test", created_by=str(uuid4())
    )
    relation = ResourceAccessTokenRelation(
        token_id=token.id, resource_type=ResourceAccessTokenResourceType.APP, app_id=app.id
    )
    sqlite_session.add_all([tenant, app, token, relation])
    sqlite_session.commit()
    flask_app = Flask(__name__)
    flask_app.extensions["application_services"] = account_application_services
    with (
        patch("controllers.openapi.auth.bearer.enforce_bearer_rate_limit", _skipped),
        patch("controllers.openapi.auth.pipelines._mount_flask_login", _skipped),
        patch("controllers.openapi.auth.requirements.emit_wrong_surface", _skipped),
    ):
        yield flask_app, app.id, token.id, tenant.id


def call(
    flask_app: Flask,
    app_id: str | None = None,
    workspace_id: str | None = None,
    scope: Scope = Scope.APPS_RUN,
    allowed: frozenset[TokenType] | None = None,
) -> Context:
    path = "/apps" + (f"/{app_id}" if app_id else "")
    if workspace_id:
        path += f"?workspace_id={workspace_id}"
    with flask_app.test_request_context(
        path, headers={"Authorization": "Bearer sk-test", CATALOG_HEADER: catalog_for(flask_app)[1]}
    ):
        from flask import request

        request.view_args = {"app_id": app_id} if app_id else {}

        @subject_router.guard(
            EndpointSpec(
                requirements=(
                    CheckSubject(allowed=(AccountSubject,) if allowed else (ResourceAccessSubject,)),
                    CheckScope(scope),
                ),
                catalog=CatalogMeta(op="test.resource", kind=Kind.OBJECT, summary="Resource token test"),
            )
        )
        def view(*, ctx: Context) -> Context:
            return ctx

        return view()


# spec: openapi-auth/run-an-app-inside-the-bindings
def test_bound_app_uses_machine_end_user_without_account(resource_fixture: ResourceFixture) -> None:
    flask_app, app_id, token_id, tenant_id = resource_fixture
    data = call(flask_app, app_id)
    assert data.subject.caller_role == CreatorUserRole.END_USER
    assert data.subject.account_id is None
    assert data.app.id == app_id
    assert isinstance(data.caller, EndUser)
    assert data.caller.type == EndUserType.OPENAPI
    assert data.caller.external_user_id == f"resource-token:{token_id}"
    assert data.caller.tenant_id == tenant_id
    assert data.caller.app_id == app_id


@pytest.mark.parametrize("change", ["none", "disabled", "another_app", "another_tenant"])
def test_launch_rechecks_resource_and_openapi_end_user(
    resource_fixture: ResourceFixture,
    account_application_services: ApplicationServices,
    sqlite_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    flask_app, app_id, _, tenant_id = resource_fixture
    end_user = call(flask_app, app_id).caller
    owner = JobOwner(
        tenant_id=tenant_id,
        app_id=app_id,
        caller_id=end_user.id,
        caller_role=CreatorUserRole.END_USER,
    )
    if change == "disabled":
        app = sqlite_session.get(App, app_id)
        assert app is not None
        app.enable_api = False
    if change in {"another_app", "another_tenant"}:
        user = sqlite_session.get(EndUser, end_user.id)
        assert user is not None
        if change == "another_app":
            user.app_id = str(uuid4())
        else:
            user.tenant_id = str(uuid4())
    sqlite_session.commit()
    users: list[object] = []
    frames = ClosableFrames()

    def generate(**kwargs: object) -> ClosableFrames:
        users.append(kwargs["user"])
        return frames

    monkeypatch.setattr(account_application_services.app_generation, "generate", generate)

    def launch() -> object:
        return account_application_services.openapi_runs.generate(
            owner=owner,
            mode=AppMode.CHAT,
            resource_access=True,
            args={},
            invoke_from=InvokeFrom.OPENAPI,
            plan=None,
        )

    if change == "none":
        assert launch() is frames
        (caller,) = users
        assert isinstance(caller, EndUser)
        assert caller.id == owner.caller_id
    else:
        with pytest.raises(RunAppUnavailableError if change == "disabled" else RunCallerMissingError):
            launch()
        assert users == []


# spec: openapi-auth/app-outside-the-bindings-or-not-runnable
def test_rejects_unbound_app_before_creating_caller(resource_fixture: ResourceFixture, sqlite_session: Session) -> None:
    flask_app, _, _, _ = resource_fixture
    with pytest.raises(Forbidden, match="resource_not_authorized"):
        call(flask_app, str(uuid4()))
    assert sqlite_session.scalar(select(EndUser.id)) is None


def test_rejects_other_workspace(resource_fixture: ResourceFixture) -> None:
    flask_app, _, _, _ = resource_fixture
    with pytest.raises(Forbidden, match="resource_not_authorized"):
        call(flask_app, workspace_id=str(uuid4()), scope=Scope.APPS_READ)


# spec: openapi-auth/revoked-binding-takes-effect-immediately
def test_binding_revocation_is_immediate(resource_fixture: ResourceFixture, sqlite_session: Session) -> None:
    flask_app, app_id, token_id, _ = resource_fixture
    call(flask_app, app_id)
    sqlite_session.execute(delete(ResourceAccessTokenRelation).where(ResourceAccessTokenRelation.token_id == token_id))
    sqlite_session.commit()
    with pytest.raises(Forbidden, match="resource_not_authorized"):
        call(flask_app, app_id)


def test_token_revocation_is_immediate(resource_fixture: ResourceFixture, sqlite_session: Session) -> None:
    flask_app, app_id, token_id, _ = resource_fixture
    call(flask_app, app_id)
    sqlite_session.execute(delete(ResourceAccessToken).where(ResourceAccessToken.id == token_id))
    sqlite_session.commit()
    with pytest.raises(Unauthorized):
        call(flask_app, app_id)


# spec: openapi-auth/one-rejection-for-every-invalid-credential
def test_resource_revoked_between_verification_and_live_authorization(
    resource_fixture: ResourceFixture, sqlite_session: Session
) -> None:
    """A deleted credential cannot expose internal errors or provision a caller after the initial lookup."""
    flask_app, app_id, token_id, _ = resource_fixture
    with flask_app.test_request_context("/apps", headers={"Authorization": "Bearer sk-test"}):
        ctx = Admission(ResourceAccessSubject(admit_bearer()), {"app_id": app_id}, grant_scopes=frozenset())
        sqlite_session.execute(delete(ResourceAccessToken).where(ResourceAccessToken.id == token_id))
        sqlite_session.commit()
        with pytest.raises(Unauthorized) as error:
            CheckResourceAccess().run(ctx)
        assert error.value.description == "invalid bearer"
        assert sqlite_session.scalar(select(EndUser.id)) is None


def test_disabled_app_is_rejected(resource_fixture: ResourceFixture, sqlite_session: Session) -> None:
    flask_app, app_id, _, _ = resource_fixture
    app = sqlite_session.get(App, app_id)
    assert app is not None
    app.enable_api = False
    sqlite_session.commit()
    with pytest.raises(Forbidden):
        call(flask_app, app_id)


def test_app_discovery_rejects_token_with_no_remaining_bindings(
    resource_fixture: ResourceFixture, sqlite_session: Session
) -> None:
    flask_app, _, token_id, tenant_id = resource_fixture
    sqlite_session.execute(delete(ResourceAccessTokenRelation).where(ResourceAccessTokenRelation.token_id == token_id))
    sqlite_session.commit()
    with pytest.raises(Forbidden, match="resource_not_authorized"):
        call(flask_app, workspace_id=tenant_id, scope=Scope.APPS_READ)


# spec: openapi-auth/account-only-operation
def test_account_only_routes_reject_resource_token(resource_fixture: ResourceFixture) -> None:
    flask_app, _, _, _ = resource_fixture
    with pytest.raises(Forbidden, match="unsupported_token_type"):
        call(flask_app, scope=Scope.WORKSPACE_WRITE, allowed=frozenset({TokenType.OAUTH_ACCOUNT}))


# spec: openapi-auth/bound-workspace-unavailable
def test_archived_workspace_is_rejected(resource_fixture: ResourceFixture, sqlite_session: Session) -> None:
    flask_app, app_id, _, tenant_id = resource_fixture
    tenant = sqlite_session.get(Tenant, tenant_id)
    assert tenant is not None
    tenant.status = TenantStatus.ARCHIVE
    sqlite_session.commit()
    with pytest.raises(Forbidden):
        call(flask_app, app_id)


# spec: openapi-auth/credential-kinds-are-fixed-by-prefix
def test_resource_token_has_workspace_read_scope(resource_fixture: ResourceFixture) -> None:
    flask_app, _, _, tenant_id = resource_fixture
    with flask_app.test_request_context("/", headers={"Authorization": "Bearer sk-test"}):
        identity = admit_bearer()
    assert identity.scopes == frozenset({Scope.WORKSPACE_READ, Scope.APPS_READ, Scope.APPS_RUN})
    assert call(flask_app, scope=Scope.WORKSPACE_READ).workspace.id == tenant_id


def test_workspace_list_returns_only_token_tenant(resource_fixture: ResourceFixture, sqlite_session: Session) -> None:
    from controllers.openapi.workspaces import WorkspacesApi

    flask_app, _, _, tenant_id = resource_fixture
    other_tenant = Tenant(name="Other workspace")
    other_tenant.id = str(uuid4())
    sqlite_session.add(other_tenant)
    sqlite_session.commit()
    with flask_app.test_request_context(
        "/workspaces", headers={"Authorization": "Bearer sk-test", CATALOG_HEADER: catalog_for(flask_app)[1]}
    ):
        result, status = WorkspacesApi().get()
    assert status == 200
    assert len(result["data"]) == 1
    assert result["data"][0] == {
        "id": tenant_id,
        "name": "Token workspace",
        "role": "",
        "status": "normal",
    }


@pytest.mark.parametrize("endpoint", ["detail", "members"])
def test_other_workspace_endpoints_reject_resource_token(resource_fixture: ResourceFixture, endpoint: str) -> None:
    from controllers.openapi.workspaces import WorkspaceByIdApi, WorkspaceMembersApi

    flask_app, _, _, tenant_id = resource_fixture
    methods = {
        "detail": WorkspaceByIdApi().get,
        "members": WorkspaceMembersApi().get,
    }
    with flask_app.test_request_context(
        "/workspaces", headers={"Authorization": "Bearer sk-test", CATALOG_HEADER: catalog_for(flask_app)[1]}
    ):
        with pytest.raises(Forbidden, match="unsupported_token_type"):
            methods[endpoint](workspace_id=tenant_id)


def test_stop_task_rejects_other_token_owner(
    resource_fixture: ResourceFixture, account_application_services: ApplicationServices
) -> None:
    import inspect

    from werkzeug.exceptions import NotFound

    from controllers.openapi.app_run import AppTaskStopApi
    from controllers.openapi.auth.admission import AppCallerContext

    flask_app, app_id, _, _ = resource_fixture
    data = call(flask_app, app_id)
    caller = AppCallerContext(
        app_id=app_id,
        tenant_id=data.app.tenant_id,
        mode=data.app.mode,
        caller_role=data.subject.caller_role,
        caller_id=data.caller.id,
        resource_access=True,
    )
    from services.app_task_service import AppTaskControlService
    from tests.unit_tests.services.test_app_task_service import _AppTaskServiceStopredis as _StopRedis

    redis = _StopRedis(values={"generate_task_belong:task": b"end-user-other-user"})
    services = replace(account_application_services, app_tasks=AppTaskControlService(redis_client=redis))
    with patch("controllers.openapi.app_run.application_services", lambda: services):
        with pytest.raises(NotFound):
            inspect.unwrap(AppTaskStopApi.post)(AppTaskStopApi(), caller, app_id, "task")
        assert redis.operations == []
        redis.values["generate_task_belong:task"] = f"end-user-{data.caller.id}".encode()
        inspect.unwrap(AppTaskStopApi.post)(AppTaskStopApi(), caller, app_id, "task")
        assert redis.values["generate_task_stopped:task"] == b"1"


@pytest.mark.parametrize("search", ["implicit", "list", "bound", "unbound"])
def test_app_list_filters_unbound_apps_before_pagination(
    resource_fixture: ResourceFixture, sqlite_session: Session, search: str
) -> None:
    from controllers.openapi.apps import AppListApi

    flask_app, app_id, _, tenant_id = resource_fixture
    unbound = App(
        id=str(uuid4()), tenant_id=tenant_id, name="Unbound app", mode=AppMode.CHAT, enable_api=True, enable_site=False
    )
    sqlite_session.add(unbound)
    sqlite_session.commit()
    query = {} if search == "implicit" else {"workspace_id": tenant_id}
    if search in {"bound", "unbound"}:
        query["name"] = app_id if search == "bound" else unbound.id
    with flask_app.test_request_context(
        "/apps",
        query_string=query,
        headers={"Authorization": "Bearer sk-test", CATALOG_HEADER: catalog_for(flask_app)[1]},
    ):
        result, status = AppListApi().get()
    expected_ids: list[str] = [] if search == "unbound" else [app_id]
    assert status == 200
    assert result["total"] == len(expected_ids)
    assert [app["id"] for app in result["data"]] == expected_ids

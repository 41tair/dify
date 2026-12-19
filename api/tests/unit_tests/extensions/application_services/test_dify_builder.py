import dataclasses
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import NamedTuple

import pytest
import pytest_mock
from sqlalchemy import Engine, create_engine, event, insert, select
from sqlalchemy.orm import Session, scoped_session, sessionmaker

from core.rbac import RBACPermission, RBACResourceScope
from domain.dify_builder.errors import NotFoundError
from domain.dify_builder.models import Actor
from extensions.application_services import dify_builder as wiring
from models import TenantAccountRole
from models.account import TenantAccountJoin
from models.agent import Agent, AgentScope, AgentSource, AgentStatus
from models.base import Base, TypeBase
from models.model import App, AppMode
from services.dify_builder.application.access import AppAccess, BuilderAccessDeniedError
from services.enterprise.rbac_service import RBACService
from services.entities.app_entities import AppAgentBinding
from services.rbac.resource_queries import ResourceQueryService
from tests.helpers.unit.config_override import apply_config_overrides
from tests.unit_tests.installed_spies import installed_mock


@dataclasses.dataclass(frozen=True)
class _WiringDatabase:
    session: scoped_session[Session]
    engine: Engine


def _rbac_queries(mocker: pytest_mock.MockerFixture) -> ResourceQueryService:
    queries = wiring.application_services().rbac.queries
    mocker.patch.object(queries, "get_app_agent_binding", return_value=None)
    mocker.patch.object(queries, "get_app_maintainer", return_value=None)
    return queries


class _AuthorizerDb(NamedTuple):
    registry: scoped_session[Session]
    factory: sessionmaker[Session]
    open_transactions: Callable[[], int]


@pytest.fixture
def authorizer_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[_AuthorizerDb]:
    """Real App/membership rows; ``wiring.db`` is a real request-scoped session over SQLite."""
    engine = create_engine(f"sqlite:///{tmp_path / 'authorizer.sqlite3'}")
    Base.metadata.create_all(engine)
    TypeBase.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    registry = scoped_session(factory)
    database = _WiringDatabase(session=registry, engine=engine)
    monkeypatch.setattr(wiring, "db", database)
    from configs import dify_config
    from extensions.ext_application_services import build_application_services
    from extensions.ext_redis import redis_client

    services = build_application_services(
        database_client=factory,
        deployment_edition=dify_config.DEPLOYMENT_EDITION,
        initialization_password="",
        redis=redis_client,
    )
    monkeypatch.setattr(wiring, "application_services", lambda: services)
    opened: list[int] = [0]

    def begin(_conn: object) -> None:
        opened[0] += 1

    def end(_conn: object) -> None:
        opened[0] = max(0, opened[0] - 1)

    event.listen(engine, "begin", begin)
    event.listen(engine, "commit", end)
    event.listen(engine, "rollback", end)
    try:
        yield _AuthorizerDb(registry, factory, lambda: opened[0])
    finally:
        registry.remove()
        engine.dispose()


def _seed_app(db: _AuthorizerDb, *, role: TenantAccountRole | None, app_tenant: str = "ten-1") -> None:
    with db.factory.begin() as session:
        session.add(
            App(
                id="app-1",
                tenant_id=app_tenant,
                mode=AppMode.WORKFLOW,
                name="Builder app",
                tracing=None,
                enable_site=False,
                enable_api=False,
            )
        )
        if role is not None:
            session.add(TenantAccountJoin(tenant_id="ten-1", account_id="acc-1", role=role))


def test_authorize_app_legacy_requires_tenant_editor_role(
    mocker: pytest_mock.MockerFixture, monkeypatch: pytest.MonkeyPatch, authorizer_db: _AuthorizerDb
) -> None:
    _seed_app(authorizer_db, role=TenantAccountRole.EDITOR)
    apply_config_overrides(monkeypatch, RBAC_ENABLED=False)
    check = mocker.patch.object(wiring, "check_builder_permissions")

    wiring.authorize_builder_app(Actor(account_id="acc-1", tenant_id="ten-1"), "app-1", AppAccess.EDIT)

    check.assert_not_called()


def test_authorize_app_legacy_rejects_non_editor(monkeypatch: pytest.MonkeyPatch, authorizer_db: _AuthorizerDb) -> None:
    _seed_app(authorizer_db, role=TenantAccountRole.NORMAL)
    apply_config_overrides(monkeypatch, RBAC_ENABLED=False)

    with pytest.raises(BuilderAccessDeniedError):
        wiring.authorize_builder_app(Actor(account_id="acc-1", tenant_id="ten-1"), "app-1", AppAccess.EDIT)


@pytest.mark.parametrize(
    ("access", "scenes"),
    [
        (AppAccess.EDIT, [RBACPermission.APP_EDIT]),
        (AppAccess.TEST_AND_RUN, [RBACPermission.APP_EDIT, RBACPermission.APP_TEST_AND_RUN]),
        (AppAccess.RELEASE, [RBACPermission.APP_EDIT, RBACPermission.APP_RELEASE_AND_VERSION]),
    ],
)
def test_authorize_app_rbac_enforces_base_and_operation_permission(
    mocker: pytest_mock.MockerFixture,
    monkeypatch: pytest.MonkeyPatch,
    authorizer_db: _AuthorizerDb,
    access: AppAccess,
    scenes: list[RBACPermission],
) -> None:
    _seed_app(authorizer_db, role=TenantAccountRole.NORMAL)
    apply_config_overrides(monkeypatch, RBAC_ENABLED=True)
    queries = _rbac_queries(mocker)
    check = mocker.patch.object(RBACService.CheckAccess, "check", return_value=True)

    wiring.authorize_builder_app(Actor(account_id="acc-1", tenant_id="ten-1"), "app-1", access)

    _installed_spy_1 = installed_mock(queries.get_app_agent_binding)
    _installed_spy_1.assert_called_once_with("ten-1", "app-1")
    _installed_spy_2 = installed_mock(queries.get_app_maintainer)
    _installed_spy_2.assert_called_once_with("ten-1", "app-1")
    assert [item.kwargs["scene"] for item in check.call_args_list] == scenes
    assert all(
        item.args == ("ten-1", "acc-1")
        and item.kwargs["resource_type"] == RBACResourceScope.APP
        and item.kwargs["resource_id"] == "app-1"
        for item in check.call_args_list
    )


@pytest.mark.parametrize("edit_allowed", [False, True])
def test_authorize_app_rbac_requires_both_edit_and_run(
    mocker: pytest_mock.MockerFixture, monkeypatch: pytest.MonkeyPatch, authorizer_db: _AuthorizerDb, edit_allowed: bool
) -> None:
    _seed_app(authorizer_db, role=TenantAccountRole.NORMAL)
    apply_config_overrides(monkeypatch, RBAC_ENABLED=True)
    _rbac_queries(mocker)
    check = mocker.patch.object(RBACService.CheckAccess, "check", side_effect=[edit_allowed, False])

    with pytest.raises(BuilderAccessDeniedError):
        wiring.authorize_builder_app(Actor(account_id="acc-1", tenant_id="ten-1"), "app-1", AppAccess.TEST_AND_RUN)

    assert check.call_count == (2 if edit_allowed else 1)


def test_authorize_app_rbac_recognizes_the_app_maintainer(
    mocker: pytest_mock.MockerFixture, monkeypatch: pytest.MonkeyPatch, authorizer_db: _AuthorizerDb
) -> None:
    _seed_app(authorizer_db, role=TenantAccountRole.NORMAL)
    apply_config_overrides(monkeypatch, RBAC_ENABLED=True)
    queries = _rbac_queries(mocker)
    _installed_spy_3 = installed_mock(queries.get_app_maintainer)
    _installed_spy_3.return_value = "acc-1"
    check = mocker.patch.object(RBACService.CheckAccess, "check")

    wiring.authorize_builder_app(Actor(account_id="acc-1", tenant_id="ten-1"), "app-1", AppAccess.RELEASE)

    check.assert_not_called()


def test_authorize_app_rbac_refuses_agent_backed_apps(
    mocker: pytest_mock.MockerFixture, monkeypatch: pytest.MonkeyPatch, authorizer_db: _AuthorizerDb
) -> None:
    _seed_app(authorizer_db, role=TenantAccountRole.NORMAL)
    apply_config_overrides(monkeypatch, RBAC_ENABLED=True)
    queries = _rbac_queries(mocker)
    _installed_spy_4 = installed_mock(queries.get_app_agent_binding)
    _installed_spy_4.return_value = AppAgentBinding(id="bound-agent", workflow_only=False)
    check = mocker.patch.object(RBACService.CheckAccess, "check")

    with pytest.raises(NotFoundError):
        wiring.authorize_builder_app(Actor(account_id="acc-1", tenant_id="ten-1"), "app-1", AppAccess.EDIT)

    _installed_spy_5 = installed_mock(queries.get_app_maintainer)
    _installed_spy_5.assert_not_called()
    check.assert_not_called()


@pytest.mark.parametrize("app_tenant", ["ten-1", "other-tenant"], ids=["missing", "foreign"])
def test_authorize_app_rejects_missing_or_foreign_app(authorizer_db: _AuthorizerDb, app_tenant: str) -> None:
    if app_tenant != "ten-1":
        _seed_app(authorizer_db, role=TenantAccountRole.EDITOR, app_tenant=app_tenant)

    with pytest.raises(NotFoundError, match="app not found"):
        wiring.authorize_builder_app(Actor(account_id="acc-1", tenant_id="ten-1"), "app-1", AppAccess.EDIT)
    assert authorizer_db.open_transactions() == 0


def test_authorize_app_rejects_account_outside_tenant(
    monkeypatch: pytest.MonkeyPatch, authorizer_db: _AuthorizerDb
) -> None:
    _seed_app(authorizer_db, role=None)
    apply_config_overrides(monkeypatch, RBAC_ENABLED=True)

    with pytest.raises(BuilderAccessDeniedError):
        wiring.authorize_builder_app(Actor(account_id="acc-1", tenant_id="ten-1"), "app-1", AppAccess.EDIT)
    assert authorizer_db.open_transactions() == 0


@pytest.mark.parametrize("rbac", [False, True], ids=["legacy", "rbac"])
def test_authorize_app_leaves_no_sql_open_for_the_callers_external_work(
    monkeypatch: pytest.MonkeyPatch, authorizer_db: _AuthorizerDb, rbac: bool
) -> None:
    """The production locator and evaluator leave no SQL for the caller's next phase."""
    _seed_app(authorizer_db, role=TenantAccountRole.EDITOR)
    apply_config_overrides(monkeypatch, RBAC_ENABLED=rbac)
    monkeypatch.setattr(RBACService.CheckAccess, "check", lambda *_args, **_kwargs: True)

    wiring.authorize_builder_app(Actor(account_id="acc-1", tenant_id="ten-1"), "app-1", AppAccess.TEST_AND_RUN)

    assert not authorizer_db.registry().in_transaction()
    assert authorizer_db.open_transactions() == 0


@pytest.mark.parametrize("write", ["orm_flushed", "core_dml", "orm_pending"])
def test_authorize_app_never_ends_a_callers_transaction(
    monkeypatch: pytest.MonkeyPatch, authorizer_db: _AuthorizerDb, write: str
) -> None:
    """A transaction the caller already holds (with its own flushed/Core write) is left exactly as it was."""
    _seed_app(authorizer_db, role=TenantAccountRole.EDITOR)
    scoped = authorizer_db.registry()
    if write == "orm_flushed":
        scoped.add(TenantAccountJoin(tenant_id="ten-2", account_id="acc-1", role=TenantAccountRole.EDITOR))
        scoped.flush()
    elif write == "core_dml":
        scoped.execute(
            insert(TenantAccountJoin).values(
                id="join-2", tenant_id="ten-2", account_id="acc-1", role=TenantAccountRole.EDITOR
            )
        )
    else:
        scoped.add(TenantAccountJoin(tenant_id="ten-2", account_id="acc-1", role=TenantAccountRole.EDITOR))
    apply_config_overrides(monkeypatch, RBAC_ENABLED=False)

    wiring.authorize_builder_app(Actor(account_id="acc-1", tenant_id="ten-1"), "app-1", AppAccess.EDIT)

    assert scoped.in_transaction()
    staged = select(TenantAccountJoin.id).where(TenantAccountJoin.tenant_id == "ten-2")
    assert scoped.scalar(staged) is not None
    with authorizer_db.factory() as other:
        assert other.scalar(staged) is None
    scoped.rollback()


@pytest.mark.parametrize(
    ("access", "scenes"),
    [
        (AppAccess.EDIT, [RBACPermission.APP_EDIT]),
        (AppAccess.TEST_AND_RUN, [RBACPermission.APP_EDIT, RBACPermission.APP_TEST_AND_RUN]),
        (AppAccess.RELEASE, [RBACPermission.APP_EDIT, RBACPermission.APP_RELEASE_AND_VERSION]),
    ],
)
def test_actual_enabled_rbac_checks_run_after_all_locator_sql_ends(
    monkeypatch: pytest.MonkeyPatch, authorizer_db: _AuthorizerDb, access: AppAccess, scenes: list[RBACPermission]
) -> None:
    """Closing SQL after enforcement is too late: witness the actual external permission call."""
    _seed_app(authorizer_db, role=TenantAccountRole.NORMAL)
    apply_config_overrides(monkeypatch, RBAC_ENABLED=True)
    checked: list[tuple[str, str, RBACPermission, object, str | None, bool, int]] = []

    def check(
        tenant_id: str, account_id: str, *, scene: RBACPermission, resource_type: object, resource_id: str | None
    ) -> bool:
        checked.append(
            (
                tenant_id,
                account_id,
                scene,
                resource_type,
                resource_id,
                authorizer_db.registry().in_transaction(),
                authorizer_db.open_transactions(),
            )
        )
        return True

    monkeypatch.setattr(RBACService.CheckAccess, "check", check)

    wiring.authorize_builder_app(Actor(account_id="acc-1", tenant_id="ten-1"), "app-1", access)

    assert [(tenant, account, scene, str(scope), app) for tenant, account, scene, scope, app, _, _ in checked] == [
        ("ten-1", "acc-1", scene, "app", "app-1") for scene in scenes
    ]
    assert [(scene, scoped, connections) for _, _, scene, _, _, scoped, connections in checked] == [
        (scene, False, 0) for scene in scenes
    ]
    assert not authorizer_db.registry().in_transaction()
    assert authorizer_db.open_transactions() == 0


@pytest.mark.parametrize(
    ("scope", "status", "eligible"),
    [
        (None, AgentStatus.ACTIVE, True),
        (AgentScope.ROSTER, AgentStatus.ACTIVE, False),
        (AgentScope.ROSTER, AgentStatus.ARCHIVED, False),
        (AgentScope.WORKFLOW_ONLY, AgentStatus.ACTIVE, False),
        (AgentScope.WORKFLOW_ONLY, AgentStatus.ARCHIVED, False),
    ],
    ids=["unbound-agent-mode", "roster", "archived-roster", "workflow-only", "archived-workflow-only"],
)
@pytest.mark.parametrize("rbac", [True, False], ids=["rbac", "workspace-editor"])
def test_builder_rejects_bound_agent_apps_before_external_permissions(
    monkeypatch: pytest.MonkeyPatch,
    authorizer_db: _AuthorizerDb,
    scope: AgentScope | None,
    status: AgentStatus,
    eligible: bool,
    rbac: bool,
) -> None:
    """Both authorization modes hide bound Agent apps, including archived runtime backing apps."""
    _seed_app(authorizer_db, role=TenantAccountRole.NORMAL if rbac else TenantAccountRole.EDITOR)
    with authorizer_db.factory.begin() as session:
        app = session.get(App, "app-1")
        assert app is not None
        app.mode = AppMode.AGENT
        if scope is not None:
            # Owning an Agent's backing App must not turn its PlainApp check into an owner bypass.
            app.maintainer = "acc-1"
            session.add(
                Agent(
                    tenant_id="ten-1",
                    name="bound agent",
                    scope=scope,
                    status=status,
                    source=AgentSource.AGENT_APP if scope is AgentScope.ROSTER else AgentSource.WORKFLOW,
                    app_id="app-1" if scope is AgentScope.ROSTER else None,
                    backing_app_id="app-1" if scope is AgentScope.WORKFLOW_ONLY else None,
                )
            )
    apply_config_overrides(monkeypatch, RBAC_ENABLED=rbac)
    checked: list[RBACPermission] = []

    def check(*_args: object, scene: RBACPermission, **_kwargs: object) -> bool:
        checked.append(scene)
        return True

    monkeypatch.setattr(RBACService.CheckAccess, "check", check)
    if eligible:
        wiring.authorize_builder_app(Actor(account_id="acc-1", tenant_id="ten-1"), "app-1", AppAccess.EDIT)
        assert checked == ([RBACPermission.APP_EDIT] if rbac else [])
    else:
        with pytest.raises(NotFoundError, match="app not found"):
            wiring.authorize_builder_app(Actor(account_id="acc-1", tenant_id="ten-1"), "app-1", AppAccess.EDIT)
        assert checked == []
    assert not authorizer_db.registry().in_transaction()
    assert authorizer_db.open_transactions() == 0

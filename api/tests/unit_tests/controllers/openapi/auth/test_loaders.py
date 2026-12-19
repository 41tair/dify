from __future__ import annotations

from collections.abc import Callable

import pytest
from flask import Flask
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from werkzeug.exceptions import Forbidden, NotFound, Unauthorized

from controllers.openapi.auth import loaders
from controllers.openapi.auth.context import Context
from controllers.openapi.auth.loaders import (
    load_app,
    load_end_user,
    load_workspace,
    load_workspace_role,
)
from models import Account, App, EndUser, TenantAccountJoin
from models.account import TenantAccountRole, TenantStatus
from models.enums import EndUserType
from services.app_service import AppService
from tests.helpers.unit.controllers.openapi.auth._world import (
    ACCOUNT_ID,
    APP_ID,
    OTHER_TENANT_ID,
    SSO_EMAIL,
    TENANT_ID,
    account_subject,
    make_account,
    make_app,
    make_ctx,
    make_membership,
    make_tenant,
    never_reached,
    persist,
    sso_subject,
)


def _archived_app() -> App:
    app = make_app()
    app.status = "archived"  # type: ignore[assignment]
    return app


class TestLoadApp:
    @pytest.mark.parametrize(
        ("app_id", "fetched"),
        [
            ("not-a-uuid", never_reached),
            (APP_ID, lambda: None),
            (APP_ID, _archived_app),
        ],
        ids=["malformed uuid", "missing", "not normal"],
    )
    def test_404s_when_the_app_cannot_be_served(
        self,
        sqlite_session: Session,
        monkeypatch: pytest.MonkeyPatch,
        app_id: str,
        fetched: Callable[[], App | None],
    ) -> None:
        monkeypatch.setattr(AppService, "get_app_by_id", lambda *_a, **_k: fetched())
        ctx = Context(account_subject(), sqlite_session, {"app_id": app_id}, grant_scopes=frozenset())

        with pytest.raises(NotFound, match="app not found"):
            load_app(ctx)

    def test_a_bare_hex_app_id_names_the_same_app(self, sqlite_session: Session) -> None:
        """The path parameter is whatever the caller typed; the row is keyed by the
        canonical dashed form. Normalising here is what lets one spelling of a UUID
        reach the app another spelling stored.
        """
        persist(sqlite_session, make_app())
        ctx = Context(account_subject(), sqlite_session, {"app_id": APP_ID.replace("-", "")}, grant_scopes=frozenset())

        assert load_app(ctx).id == APP_ID

    @pytest.mark.parametrize("persist_archived", [True, False])
    def test_forbidden_when_the_apps_tenant_is_missing_or_archived(
        self, sqlite_session: Session, persist_archived: bool
    ) -> None:
        models: list[object] = [make_app()]
        if persist_archived:
            models.append(make_tenant(status=TenantStatus.ARCHIVE))
        persist(sqlite_session, *models)
        ctx = Context(account_subject(), sqlite_session, {"app_id": APP_ID}, grant_scopes=frozenset())

        with pytest.raises(Forbidden, match="workspace unavailable"):
            load_workspace(ctx)


class TestWorkspaceFromRequest:
    @pytest.mark.parametrize(
        ("view_args", "persisted_status"),
        [
            ({}, None),
            ({"workspace_id": "not-a-uuid"}, None),
            ({"workspace_id": TENANT_ID}, None),
            ({"workspace_id": TENANT_ID}, TenantStatus.ARCHIVE),
        ],
        ids=["no workspace_id", "malformed workspace_id", "missing tenant", "archived tenant"],
    )
    def test_not_found_when_the_workspace_cannot_be_served(
        self,
        app: Flask,
        sqlite_session: Session,
        view_args: dict[str, str],
        persisted_status: TenantStatus | None,
    ) -> None:
        if persisted_status is not None:
            persist(sqlite_session, make_tenant(status=persisted_status))
        ctx = Context(account_subject(), sqlite_session, view_args, grant_scopes=frozenset())

        with app.test_request_context("/test"), pytest.raises(NotFound, match="workspace not found"):
            load_workspace(ctx)


class TestWorkspaceRuleSelection:
    def test_app_id_wins_the_tie_when_both_app_id_and_workspace_id_are_present(
        self, app: Flask, sqlite_session: Session
    ) -> None:
        """Both a nonexistent app tenant and an existing workspace_id tenant are
        present; `route_has_app` must select the app-derived rule (and its
        `Forbidden` status), never fall through to the request-derived `NotFound`
        rule.
        """
        persist(sqlite_session, make_app(), make_tenant(tenant_id=OTHER_TENANT_ID))
        ctx = Context(
            account_subject(),
            sqlite_session,
            {"app_id": APP_ID, "workspace_id": OTHER_TENANT_ID},
            grant_scopes=frozenset(),
        )

        with app.test_request_context("/test"), pytest.raises(Forbidden, match="workspace unavailable"):
            load_workspace(ctx)


class TestLoadWorkspaceRole:
    def test_the_role_is_read_once_per_request(self, sqlite_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
        """Membership and the RBAC role floor both call this; the request pays
        for one SELECT, not one each.
        """
        persist(sqlite_session, make_app(), make_tenant(), make_account(), make_membership(TenantAccountRole.ADMIN))
        calls: list[int] = []

        def _counted(*_args: object, **_kwargs: object) -> TenantAccountRole:
            calls.append(1)
            return TenantAccountRole.ADMIN

        monkeypatch.setattr(loaders.application_services().workspaces.members, "get_role", _counted)
        ctx = Context(account_subject(), sqlite_session, {"app_id": APP_ID}, grant_scopes=frozenset())

        assert load_workspace_role(ctx) is TenantAccountRole.ADMIN
        assert load_workspace_role(ctx) is TenantAccountRole.ADMIN
        assert len(calls) == 1

    def test_404s_a_caller_that_is_not_an_account(
        self, sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        persist(sqlite_session, make_app(), make_tenant(), make_membership(TenantAccountRole.ADMIN))
        monkeypatch.setattr(loaders.application_services().workspaces.members, "get_role", never_reached)
        ctx = Context(account_subject(), sqlite_session, {"app_id": APP_ID}, grant_scopes=frozenset())

        ctx._caller = EndUser(id="machine-user")
        with pytest.raises(NotFound, match="workspace not found"):
            load_workspace_role(ctx)

    def test_loads_the_workspace_before_the_caller(self, sqlite_session: Session) -> None:
        """A subject binds the account's current tenant while resolving it, so
        the workspace has to be there already — loading the caller first would
        leave the account mounted with no current tenant, silently.
        """
        persist(sqlite_session, make_app(), make_tenant(), make_account(), make_membership())
        ctx = Context(account_subject(), sqlite_session, {"app_id": APP_ID}, grant_scopes=frozenset())

        load_workspace_role(ctx)

        assert ctx.account.current_tenant_id == TENANT_ID


class TestNarrowingLoaders:
    def test_load_end_user_refuses_an_account(self, sqlite_session: Session) -> None:
        persist(sqlite_session, make_account())
        ctx = Context(account_subject(), sqlite_session, {}, grant_scopes=frozenset())

        with pytest.raises(Forbidden, match="unsupported_token_type"):
            load_end_user(ctx)


class TestAccountResolveCaller:
    def test_binds_the_current_tenant_to_the_workspace_the_route_resolved(self, sqlite_session: Session) -> None:
        """A loaded workspace is the whole signal. `app_id` in the path says one
        *can* be resolved, never that anything did — and binding on that would
        read a workspace no requirement asked for.
        """
        account = make_account()
        tenant = make_tenant()
        persist(
            sqlite_session,
            account,
            tenant,
            TenantAccountJoin(
                tenant_id=tenant.id,
                account_id=account.id,
                current=True,
                role=TenantAccountRole.ADMIN,
            ),
        )
        subject = account_subject()
        ctx = make_ctx(sqlite_session, subject, app_id=APP_ID)
        ctx._workspace = tenant

        caller = loaders.load_caller(ctx)

        assert isinstance(caller, Account)
        assert caller.current_tenant_id == TENANT_ID
        assert caller.role == TenantAccountRole.ADMIN

    def test_never_resolves_a_workspace_the_request_did_not_need(self, sqlite_session: Session) -> None:
        persist(sqlite_session, make_account())
        subject = account_subject()

        caller = loaders.load_caller(make_ctx(sqlite_session, subject, app_id=APP_ID))

        assert isinstance(caller, Account)
        assert caller.current_tenant_id is None


class TestExternalSsoResolveCaller:
    # spec: openapi-auth/external-identity-runs-a-signed-in-app
    def test_resolves_the_end_user_against_the_apps_workspace(
        self,
        sqlite_session: Session,
        sqlite_session_factory: sessionmaker[Session],
    ) -> None:
        """It loads both itself. Nothing before it on an SSO route needs a
        workspace, so a subject that expected one to be there already would
        resolve an end user against nothing.
        """
        persist(sqlite_session, make_app(), make_tenant())
        subject = sso_subject()
        ctx = make_ctx(sqlite_session, subject, app_id=APP_ID)
        caller = loaders.load_caller(ctx)

        assert isinstance(caller, EndUser)
        with sqlite_session_factory() as observer:
            persisted = observer.scalar(select(EndUser).where(EndUser.session_id == SSO_EMAIL))
        assert persisted is not None
        assert persisted.id == caller.id
        assert persisted.tenant_id == TENANT_ID
        assert persisted.app_id == APP_ID
        assert persisted.type == EndUserType.OPENAPI
        assert persisted.external_user_id == SSO_EMAIL

    def test_rejects_a_token_without_an_external_identity(self, sqlite_session: Session) -> None:
        subject = sso_subject(subject_email=None)
        ctx = make_ctx(sqlite_session, subject, app_id=APP_ID)

        with pytest.raises(Unauthorized, match="missing context for external user resolution"):
            loaders.load_caller(ctx)


class TestExternalSsoWebappUserId:
    def test_resolves_the_account_behind_the_sso_email(self, sqlite_session: Session) -> None:
        persist(sqlite_session, make_account(email=SSO_EMAIL))
        subject = sso_subject()

        assert loaders.webapp_user_id(subject) == ACCOUNT_ID

    def test_refuses_to_guess_when_the_email_matches_no_account(self) -> None:
        assert loaders.webapp_user_id(sso_subject()) is None

        identityless = sso_subject(subject_email=None)
        assert loaders.webapp_user_id(identityless) is None

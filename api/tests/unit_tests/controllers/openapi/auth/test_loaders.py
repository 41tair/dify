from __future__ import annotations

import pytest
from flask import Flask
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from werkzeug.exceptions import Forbidden, NotFound, Unauthorized

from controllers.openapi.auth import loaders
from controllers.openapi.auth.admission import Admission
from controllers.openapi.auth.loaders import (
    load_app,
    load_workspace,
    load_workspace_role,
)
from enums.creator import CreatorUserRole
from models import Account, EndUser, TenantAccountJoin
from models.account import TenantAccountRole, TenantStatus
from models.enums import EndUserType
from tests.helpers.unit.controllers.openapi.auth._world import (
    ACCOUNT_ID,
    APP_ID,
    OTHER_TENANT_ID,
    SSO_EMAIL,
    TENANT_ID,
    account_subject,
    make_account,
    make_admission,
    make_app,
    make_membership,
    make_tenant,
    never_reached,
    persist,
    sso_subject,
)


class TestLoadApp:
    @pytest.mark.parametrize("app_id", ["not-a-uuid", APP_ID])
    def test_404s_when_the_app_cannot_be_served(self, app_id: str) -> None:
        ctx = make_admission(account_subject(), app_id=app_id)
        with pytest.raises(NotFound, match="app not found"):
            load_app(ctx)

    def test_a_bare_hex_app_id_names_the_same_app(self, sqlite_session: Session) -> None:
        """The path parameter is whatever the caller typed; the row is keyed by the
        canonical dashed form. Normalising here is what lets one spelling of a UUID
        reach the app another spelling stored.
        """
        persist(sqlite_session, make_app())
        ctx = Admission(account_subject(), {"app_id": APP_ID.replace("-", "")}, grant_scopes=frozenset())

        assert load_app(ctx).app_id == APP_ID

    @pytest.mark.parametrize("persist_archived", [True, False])
    def test_forbidden_when_the_apps_tenant_is_missing_or_archived(
        self, sqlite_session: Session, persist_archived: bool
    ) -> None:
        models: list[object] = [make_app()]
        if persist_archived:
            models.append(make_tenant(status=TenantStatus.ARCHIVE))
        persist(sqlite_session, *models)
        ctx = Admission(account_subject(), {"app_id": APP_ID}, grant_scopes=frozenset())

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
        ctx = Admission(account_subject(), view_args, grant_scopes=frozenset())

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
        ctx = Admission(
            account_subject(),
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
        ctx = make_admission(account_subject(), app_id=APP_ID)
        assert load_workspace_role(ctx) is TenantAccountRole.ADMIN
        monkeypatch.setattr(loaders, "load_caller", never_reached)
        assert load_workspace_role(ctx) is TenantAccountRole.ADMIN

    def test_404s_a_caller_that_is_not_an_account(self, sqlite_session: Session) -> None:
        persist(sqlite_session, make_app(), make_tenant())
        ctx = make_admission(sso_subject(), app_id=APP_ID)
        ctx._caller = loaders.Login(EndUser(id="machine-user"))
        with pytest.raises(NotFound, match="workspace not found"):
            load_workspace_role(ctx)

    def test_loads_the_workspace_before_the_caller(self, sqlite_session: Session) -> None:
        """A subject binds the account's current tenant while resolving it, so
        the workspace has to be there already — loading the caller first would
        leave the account mounted with no current tenant, silently.
        """
        account = make_account()
        account.interface_language = "zh-Hans"
        persist(sqlite_session, make_app(), make_tenant(), account, make_membership())
        ctx = Admission(account_subject(), {"app_id": APP_ID}, grant_scopes=frozenset())

        load_workspace_role(ctx)

        caller = loaders.load_caller(ctx).user
        assert isinstance(caller, Account)
        assert caller.current_tenant_id == TENANT_ID
        assert ctx.request_context.interface_language == "zh-Hans"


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
            make_app(),
            TenantAccountJoin(
                tenant_id=tenant.id,
                account_id=account.id,
                current=True,
                role=TenantAccountRole.ADMIN,
            ),
        )
        subject = account_subject()
        ctx = make_admission(subject, app_id=APP_ID)
        load_workspace(ctx)

        caller = loaders.load_caller(ctx).user

        assert isinstance(caller, Account)
        assert caller.current_tenant_id == TENANT_ID
        assert caller.role == TenantAccountRole.ADMIN

    def test_never_resolves_a_workspace_the_request_did_not_need(self, sqlite_session: Session) -> None:
        persist(sqlite_session, make_account())
        subject = account_subject()

        caller = loaders.load_caller(make_admission(subject, app_id=APP_ID)).user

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
        ctx = make_admission(subject, app_id=APP_ID)
        caller = loaders.load_caller(ctx).user

        assert isinstance(caller, EndUser)
        with sqlite_session_factory() as observer:
            persisted = observer.scalar(select(EndUser).where(EndUser.session_id == SSO_EMAIL))
        assert persisted is not None
        assert persisted.id == caller.id
        assert persisted.tenant_id == TENANT_ID
        assert persisted.app_id == APP_ID
        assert persisted.type == EndUserType.OPENAPI
        assert persisted.external_user_id == SSO_EMAIL

        uploader = ctx.app_caller.uploader
        assert uploader.tenant_id == TENANT_ID
        assert uploader.actor.id == persisted.id != ctx.identity.caller_identity.account_id
        assert uploader.actor.creator_role == CreatorUserRole.END_USER

    def test_rejects_a_token_without_an_external_identity(self) -> None:
        subject = sso_subject(subject_email=None)
        ctx = make_admission(subject, app_id=APP_ID)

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

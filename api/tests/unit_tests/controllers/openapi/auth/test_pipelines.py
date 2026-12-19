from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from typing import override
from unittest.mock import patch
from uuid import uuid4

import pytest
from flask import Flask, g
from flask_login import user_logged_in
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, object_session
from werkzeug.exceptions import Forbidden, HTTPException, Unauthorized

from constants.oauth_bearer import TokenType
from constants.personal_access_token import PersonalAccessTokenPolicy
from controllers.openapi._catalog import CATALOG_HEADER, catalog_for
from controllers.openapi._errors import CatalogStale, ServiceApiDisabled
from controllers.openapi.auth import loaders
from controllers.openapi.auth.admission import Admission, AppCallerContext, IdentityContext
from controllers.openapi.auth.context import Context
from controllers.openapi.auth.data import AuthContext, get_auth_ctx
from controllers.openapi.auth.login import Login
from controllers.openapi.auth.personal_access import CheckPersonalAccess
from controllers.openapi.auth.pipelines import (
    _PIPELINES,
    AccountPipeline,
    ExternalSsoPipeline,
    Pipeline,
    _RequiresCurrentCatalog,
    mounted,
)
from controllers.openapi.auth.requirements import (
    CheckAppAccess,
    CheckAppApiEnabled,
    CheckSubject,
    CheckWorkspaceMember,
    Rank,
    Requirement,
)
from controllers.openapi.auth.spec import AdmissionContext, CatalogMeta, EndpointSpec, Kind
from controllers.openapi.auth.subjects import _SUBJECT_CLASSES, AccountSubject
from enums import DeploymentEdition
from extensions.ext_login import login_manager
from machinery.context import AppRequestContext, RequestContext
from machinery.logging_context import get_identity_context, set_identity_context
from machinery.scope import UNRESTRICTED
from services.enterprise.enterprise_service import WebAppAccessMode
from tests.helpers.unit.controllers.openapi.auth._world import (
    ACCOUNT_ID,
    APP_ID,
    TENANT_ID,
    account_subject,
    make_account,
    make_admission,
    make_app,
    make_auth,
    make_membership,
    make_tenant,
    never_reached,
    persist,
    sso_subject,
    system_features,
    webapp_settings,
)

MOUNT = "controllers.openapi.auth.pipelines._mount_flask_login"
FEATURES = "controllers.openapi.auth.requirements.SystemFeatureService.get_public_system_features"
ACCESS_MODE = "controllers.openapi.auth.requirements.EnterpriseService.WebAppAuth.get_app_access_mode_by_id"


def _published_auth() -> AuthContext | None:
    """The auth context the pipeline published for this request; None when nothing is published."""
    try:
        return get_auth_ctx()
    except LookupError:
        return None


class _Recorded(Requirement):
    """Shared plumbing for the ordering test doubles. Declares no rank of its
    own, so a bare instance proves `Requirement`'s default applies.
    """

    def __init__(self, log: list[str], name: str) -> None:
        self._log = log
        self._name = name

    @override
    def run(self, ctx: Admission) -> None:
        self._log.append(self._name)


class _AtFirst(_Recorded):
    rank = Rank.FIRST


class _AtEarly(_Recorded):
    rank = Rank.EARLY


class _NoFixed(Pipeline):
    pass


def _current_catalog(app: Flask) -> dict[str, str]:
    return {CATALOG_HEADER: catalog_for(app)[1]}


def _run(
    pipeline: Pipeline,
    ctx: Admission,
    *,
    requirements: tuple[Requirement, ...] = (),
    call: Callable[..., object] = lambda **_kwargs: None,
) -> object:
    return pipeline.run(
        spec=EndpointSpec(
            requirements=requirements, catalog=CatalogMeta(op="test.op", kind=Kind.OBJECT, summary="test")
        ),
        ctx=ctx,
        call=call,
    )


def test_requirements_run_in_rank_order() -> None:
    log: list[str] = []
    subject = sso_subject()
    requirements = (_Recorded(log, "normal"), _AtEarly(log, "early"), _AtFirst(log, "first"))

    _run(_NoFixed(), make_admission(subject), requirements=requirements)

    assert log == ["first", "early", "normal"]


def test_equal_ranks_keep_declared_order() -> None:
    """Endpoint-declared before pipeline-fixed at equal rank — the property
    that keeps `CheckSubject` ahead of `_RequiresEnterprise`, and the reason the sort
    has to stay stable.
    """
    log: list[str] = []

    class _FixedRecorders(Pipeline):
        fixed = (_Recorded(log, "fixed-a"), _Recorded(log, "fixed-b"))

    subject = sso_subject()
    requirements = (_Recorded(log, "spec-a"), _Recorded(log, "spec-b"))

    _run(_FixedRecorders(), make_admission(subject), requirements=requirements)

    assert log == ["spec-a", "spec-b", "fixed-a", "fixed-b"]


@pytest.mark.parametrize("view_raises", [False, True])
def test_auth_ctx_is_published_for_the_view_and_reset_after_it(
    view_raises: bool,
) -> None:
    subject = sso_subject()
    seen: list[AuthContext | None] = []

    def call(**_kwargs: object) -> None:
        seen.append(_published_auth())
        if view_raises:
            raise RuntimeError("boom")

    ctx = make_admission(subject)
    if view_raises:
        with pytest.raises(RuntimeError):
            _run(_NoFixed(), ctx, call=call)
    else:
        _run(_NoFixed(), ctx, call=call)

    assert seen == [subject.auth]
    assert _published_auth() is None


@pytest.mark.parametrize("handler_raises", [False, True])
def test_nested_mount_restores_outer_login_and_logging_identity(app: Flask, handler_raises: bool) -> None:
    """An inner account must not outlive its bearer, including when the handler fails."""
    login_manager.init_app(app)
    outer = make_admission(account_subject())
    account = make_account()
    account._current_tenant = make_tenant()
    outer._caller = Login(account)
    inner_id = uuid4()
    inner = make_admission(account_subject(account_id=inner_id))
    other = make_account()
    other.id = str(inner_id)
    inner._caller = Login(other)
    logins: list[object] = []

    def record_login(_app: Flask, *, user: object) -> None:
        logins.append(user)

    original = get_identity_context()
    try:
        with app.test_request_context(), user_logged_in.connected_to(record_login, app):
            with mounted(outer):
                assert g._login_user is account
                assert get_identity_context() == (TENANT_ID, ACCOUNT_ID, "account")
                with pytest.raises(RuntimeError, match="inner failed") if handler_raises else nullcontext():
                    with mounted(inner):
                        assert get_auth_ctx() is inner.subject.auth
                        assert g._login_user is other
                        assert get_identity_context() == ("", other.id, "account")
                        if handler_raises:
                            raise RuntimeError("inner failed")
                assert get_auth_ctx() is outer.subject.auth
                assert g._login_user is account
                assert get_identity_context() == (TENANT_ID, ACCOUNT_ID, "account")

            # The outermost login stays available to request logging after bearer dispatch.
            assert _published_auth() is None
            assert g._login_user is account
            assert get_identity_context() == (TENANT_ID, ACCOUNT_ID, "account")
            assert logins == [account, other]
    finally:
        set_identity_context(**original._asdict())


def test_nested_discovery_cannot_borrow_an_outer_account(app: Flask) -> None:
    """An operation without a local caller cannot execute or log as its parent."""
    login_manager.init_app(app)
    outer = make_admission(account_subject())
    account = make_account()
    outer._caller = Login(account)
    inner = make_admission(sso_subject())
    original = get_identity_context()
    try:
        with app.test_request_context(), mounted(outer):
            with mounted(inner):
                assert get_auth_ctx() is inner.subject.auth
                assert g._login_user is None
                assert get_identity_context() == ("", "", "")
            assert g._login_user is account
            assert get_identity_context() == ("", account.id, "account")
    finally:
        set_identity_context(**original._asdict())


@pytest.mark.parametrize("cached_anonymous", [False, True])
def test_nested_mount_preserves_absent_and_anonymous_flask_logins(app: Flask, cached_anonymous: bool) -> None:
    """A discovery operation without a mounted caller must retain its original Flask cache state."""
    login_manager.init_app(app)
    outer = make_admission(sso_subject())
    inner = make_admission(account_subject())
    inner._caller = Login(make_account())
    original = get_identity_context()
    try:
        with app.test_request_context(), mounted(outer):
            if cached_anonymous:
                g._login_user = None
            with mounted(inner):
                assert g._login_user is inner._caller.user
            assert get_auth_ctx() is outer.subject.auth
            assert ("_login_user" in g) is cached_anonymous
            assert g.get("_login_user") is None
            assert get_identity_context() == original
    finally:
        set_identity_context(**original._asdict())


def test_a_caller_that_cannot_be_resolved_leaves_the_auth_ctx_unset(
    app: Flask,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token outliving its account raises inside `ResolveCaller`, which is a
    requirement and so runs before `mounted`. Resolving after `set_auth_ctx`
    would strand the identity on the ContextVar that `libs/rate_limit` buckets
    on, with no reset to undo it.
    """
    monkeypatch.setattr(MOUNT, never_reached)
    subject = account_subject()

    with app.test_request_context("/openapi/v1/account", headers=_current_catalog(app)):
        with pytest.raises(Unauthorized, match="account not found"):
            _run(AccountPipeline(), make_admission(subject))

    assert _published_auth() is None


def test_the_requirements_that_share_a_datum_fetch_it_once(
    app: Flask,
    sqlite_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both declared requirements need the app — `CheckAppApiEnabled` directly,
    `CheckWorkspaceMember` through the workspace it hangs off — and the
    membership check and `ResolveCaller` both need the caller. Each is fetched once.
    """
    persist(sqlite_session, make_app(), make_tenant(), make_account(), make_membership())
    monkeypatch.setattr(MOUNT, lambda _user: None)
    subject = account_subject()

    queries = loaders.application_services().openapi_admission
    with (
        app.test_request_context(f"/openapi/v1/apps/{APP_ID}", headers=_current_catalog(app)),
        patch.object(queries.apps, "get_service_api_record", wraps=queries.apps.get_service_api_record) as app_fetch,
        patch.object(
            loaders,
            "load_workspace",
            wraps=loaders.load_workspace,
        ) as workspace_fetch,
        patch.object(
            loaders.application_services().accounts.identity,
            "get_account_by_id",
            wraps=loaders.application_services().accounts.identity.get_account_by_id,
        ) as caller_fetch,
    ):
        _run(
            AccountPipeline(),
            make_admission(subject, app_id=APP_ID),
            requirements=(CheckAppApiEnabled(), CheckWorkspaceMember()),
        )

    assert (app_fetch.call_count, workspace_fetch.call_count, caller_fetch.call_count) == (1, 1, 1)


@pytest.mark.parametrize(
    ("requirements", "enable_api", "webapp_auth", "message"),
    [
        ((CheckSubject(allowed=[AccountSubject]),), True, False, "unsupported_token_type"),
        ((CheckAppApiEnabled(),), False, False, ServiceApiDisabled.description),
        ((CheckAppAccess(),), True, True, "subject_not_allowed_for_access_mode"),
    ],
    ids=["wrong subject (FIRST)", "api disabled (EARLY)", "webapp acl (NORMAL)"],
)
def test_a_refused_sso_request_never_creates_an_end_user(
    app: Flask,
    sqlite_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    config_overrides: Callable[..., None],
    requirements: tuple[Requirement, ...],
    enable_api: bool,
    webapp_auth: bool,
    message: str,
) -> None:
    """`ResolveCaller` mints an `EndUser` row, so it has to run after every
    requirement that can refuse — one refusal per band, because a rank that
    moved it earlier would side-effect before the gate that exists to stop it.
    """
    config_overrides(DEPLOYMENT_EDITION=DeploymentEdition.ENTERPRISE)
    persist(sqlite_session, make_app(enable_api=enable_api), make_tenant())
    monkeypatch.setattr(MOUNT, never_reached)
    monkeypatch.setattr(
        loaders.application_services().app_scoped_end_users.commands, "get_or_create_end_user_by_type", never_reached
    )
    subject = sso_subject()
    ctx = make_admission(subject, app_id=APP_ID)

    with app.test_request_context(f"/openapi/v1/apps/{APP_ID}:run", headers=_current_catalog(app)):
        with patch(FEATURES, return_value=system_features(webapp_auth=webapp_auth)):
            with patch(ACCESS_MODE, return_value=webapp_settings(WebAppAccessMode.PRIVATE_ALL.value)):
                with pytest.raises(HTTPException, match=message):
                    _run(ExternalSsoPipeline(), ctx, requirements=requirements)

    assert ctx._caller is None


def test_every_registrable_subject_has_a_pipeline() -> None:
    assert set(_SUBJECT_CLASSES.values()) == set(_PIPELINES)


@pytest.mark.parametrize("handler_raises", [False, True])
@pytest.mark.parametrize("context_kind", ["orm", "workspace", "app", "identity", "app_caller", None])
def test_context_injection_and_admission_session_lifetime(
    app: Flask,
    sqlite_session: Session,
    sqlite_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    handler_raises: bool,
    context_kind: AdmissionContext | None,
) -> None:
    persist(sqlite_session, make_app(), make_tenant(), make_account(), make_membership())
    monkeypatch.setattr(MOUNT, lambda _user: None)
    if context_kind != "orm":
        monkeypatch.setattr("controllers.common.session.session_factory.create_session", never_reached)
    subject = account_subject()
    connections: set[object] = set()
    checkouts: list[object] = []

    def checkout(connection: object, *_args: object) -> None:
        connections.add(connection)
        checkouts.append(connection)

    def checkin(connection: object, *_args: object) -> None:
        connections.discard(connection)

    def call(**kwargs: object) -> str:
        ctx = kwargs.get("ctx")
        if context_kind == "orm":
            assert isinstance(ctx, Context)
            assert ctx.app.id == APP_ID
            assert ctx.session is not sqlite_session
            assert not ctx.session.in_transaction()
            assert object_session(ctx.app) is None
        elif context_kind == "identity":
            assert isinstance(ctx, IdentityContext)
            assert ctx.caller_identity.account_id == ACCOUNT_ID
            assert ctx.workspace is not None
            assert ctx.workspace.id == TENANT_ID
        elif context_kind == "workspace":
            assert isinstance(ctx, RequestContext)
            assert (ctx.account_id, ctx.active_workspace_id) == (ACCOUNT_ID, TENANT_ID)
            assert (ctx.request_id, ctx.trace_id) == ("admission-request", "admission-trace")
        elif context_kind == "app_caller":
            assert isinstance(ctx, AppCallerContext)
            assert (ctx.app_id, ctx.tenant_id, ctx.caller_id) == (APP_ID, TENANT_ID, ACCOUNT_ID)
        elif context_kind == "app":
            assert isinstance(ctx, AppRequestContext)
            assert (ctx.app_id, ctx.tenant_id) == (APP_ID, TENANT_ID)
        else:
            assert kwargs == {}
        assert checkouts
        assert not connections
        assert not sqlite_session.in_transaction()
        assert _published_auth() == subject.auth
        if handler_raises:
            raise RuntimeError("import failed")
        return "imported"

    event.listen(sqlite_engine, "checkout", checkout)
    event.listen(sqlite_engine, "checkin", checkin)

    def run() -> str:
        ctx = make_admission(subject, app_id=APP_ID)
        ctx.request_id = "admission-request"
        ctx.trace_id = "admission-trace"
        return AccountPipeline().run(
            spec=EndpointSpec(
                context=context_kind,
                requirements=(CheckAppApiEnabled(), CheckWorkspaceMember()),
                catalog=CatalogMeta(op="test.context_injection", kind=Kind.OBJECT, summary="test"),
            ),
            ctx=ctx,
            call=call,
        )

    try:
        with app.test_request_context(headers=_current_catalog(app)):
            if handler_raises:
                with pytest.raises(RuntimeError, match="import failed"):
                    run()
            else:
                assert run() == "imported"
        sqlite_session.close()
        assert not connections
        assert _published_auth() is None
    finally:
        event.remove(sqlite_engine, "checkout", checkout)
        event.remove(sqlite_engine, "checkin", checkin)


def test_every_pipeline_checks_the_catalog_before_anything_else() -> None:
    """Fixed first and in the first band, so nothing a route declares below
    `Rank.FIRST` - and nothing that mints a row - runs on a stale catalog.
    """
    assert all(isinstance(pipeline.fixed[0], _RequiresCurrentCatalog) for pipeline in _PIPELINES.values())
    assert _RequiresCurrentCatalog.rank is Rank.FIRST


@pytest.mark.parametrize("sent", ["not-the-current-catalog", ""], ids=["stale", "empty"])
def test_a_request_built_from_another_catalog_is_refused(
    app: Flask,
    sent: str,
) -> None:
    subject = account_subject()

    with app.test_request_context("/openapi/v1/account", headers={CATALOG_HEADER: sent}):
        with pytest.raises(CatalogStale):
            _RequiresCurrentCatalog().run(make_admission(subject))


def test_a_request_that_names_no_catalog_passes(app: Flask) -> None:
    subject = account_subject()

    with app.test_request_context("/openapi/v1/account"):
        _RequiresCurrentCatalog().run(make_admission(subject))


def test_a_request_built_from_the_current_catalog_passes(app: Flask) -> None:
    subject = account_subject()

    with app.test_request_context("/openapi/v1/account", headers=_current_catalog(app)):
        _RequiresCurrentCatalog().run(make_admission(subject))


@pytest.mark.parametrize("policy", [None, *PersonalAccessTokenPolicy])
def test_personal_access_check_skips_oauth_without_loading_resources(policy: PersonalAccessTokenPolicy | None) -> None:
    subject = account_subject()
    ctx = Admission(subject, {}, pat_policy=policy, grant_scopes=frozenset())

    # No Flask request, account, or resource is needed for a non-PAT credential.
    CheckPersonalAccess().run(ctx)

    assert ctx.personal_workspace_ids is UNRESTRICTED
    assert ctx.personal_app_ids is UNRESTRICTED


def test_account_pipeline_denies_pat_without_policy_before_loading_resources(app: Flask) -> None:
    subject = AccountSubject(make_auth(TokenType.PERSONAL_ACCESS))
    ctx = make_admission(subject)
    with app.test_request_context("/openapi/v1/account", headers=_current_catalog(app)):
        with pytest.raises(Forbidden, match="personal_access_token_not_supported"):
            _run(AccountPipeline(), ctx, call=never_reached)

    assert _published_auth() is None

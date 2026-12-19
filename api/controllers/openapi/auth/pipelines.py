from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager, nullcontext
from contextvars import Token
from typing import Any, ClassVar, assert_never, override

from flask import current_app, g, has_app_context, request
from flask.globals import app_ctx
from flask_login import user_logged_in
from werkzeug.exceptions import Forbidden

from controllers.openapi._catalog import CATALOG_HEADER, current_catalog
from controllers.openapi._errors import CatalogStale
from controllers.openapi.auth.admission import Admission
from controllers.openapi.auth.context import call_orm_handler
from controllers.openapi.auth.data import reset_auth_ctx, set_auth_ctx
from controllers.openapi.auth.grant_access import CheckGrantScope, CheckGrantWorkspace
from controllers.openapi.auth.loaders import load_caller, route_has_app
from controllers.openapi.auth.login import Caller
from controllers.openapi.auth.personal_access import CheckPersonalAccess
from controllers.openapi.auth.requirements import (
    Rank,
    Requirement,
    ResolveCaller,
)
from controllers.openapi.auth.resource_access import CheckResourceAccess
from controllers.openapi.auth.spec import EndpointSpec
from controllers.openapi.auth.subjects import AccountSubject, ExternalSsoSubject, ResourceAccessSubject, Subject
from machinery.context import AppRequestContext
from machinery.logging_context import get_identity_context, set_identity_context
from services.system_feature_service import SystemFeatureService

_PIPELINES: dict[type[Subject], Pipeline] = {}


class Pipeline:
    fixed: ClassVar[tuple[Requirement, ...]] = ()

    def __init_subclass__(cls, serves: type[Subject] | None = None, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        if serves is not None:
            _PIPELINES[serves] = cls()

    def run(
        self,
        *,
        spec: EndpointSpec,
        ctx: Admission,
        call: Callable[..., Any],
    ) -> Any:
        """Endpoint-declared requirements are merged ahead of the fixed ones,
        so a stable sort leaves them first at equal rank — which is what keeps
        `CheckSubject` ahead of `_RequiresEnterprise`.
        """
        requirements = spec.requirements + self.fixed
        for requirement in sorted(requirements, key=lambda item: item.rank):
            requirement.run(ctx)
        with mounted(ctx):
            match spec.context:
                case None:
                    return call()
                case "identity":
                    return call(ctx=ctx.identity)
                case "orm":
                    return call_orm_handler(ctx, call)
                case "workspace":
                    return call(ctx=ctx.request_context)
                case "app_caller":
                    return call(ctx=ctx.app_caller)
                case "app":
                    return call(ctx=AppRequestContext(tenant_id=ctx.app.tenant_id, app_id=ctx.app.app_id))
                case unexpected:
                    assert_never(unexpected)


def pipeline_for_subject(subject: Subject) -> Pipeline:
    return _PIPELINES[type(subject)]


class _RequiresCurrentCatalog(Requirement):
    """A client that names the catalog it built the request from (difyctl) is
    refused before a handler runs when that catalog is not the current one, so
    a tampered or stale local copy can never pick the route. A request that
    names none (an MCP client, a script, any other HTTP client) is not checked.
    Fixed on every pipeline rather than declared per route, so no endpoint can
    leave it out; `_catalog` and `_version` are unguarded and stay reachable
    to recover.
    """

    rank = Rank.FIRST

    @override
    def run(self, ctx: Admission) -> None:
        sent = request.headers.get(CATALOG_HEADER)
        if sent is None:
            return
        _, fingerprint = current_catalog()
        if sent != fingerprint:
            raise CatalogStale()


class AccountPipeline(Pipeline, serves=AccountSubject):
    fixed = (
        _RequiresCurrentCatalog(),
        CheckPersonalAccess(),
        CheckGrantWorkspace(),
        CheckGrantScope(),
        ResolveCaller(),
    )


class ResourceAccessPipeline(Pipeline, serves=ResourceAccessSubject):
    fixed = (_RequiresCurrentCatalog(), CheckResourceAccess(), ResolveCaller())


class _RequiresEnterprise(Requirement):
    """A gate on the token kind, not on a route, so no endpoint declares it.
    It runs after `authenticate` on purpose: a `dfoe_` string no row backs
    answers 401 like any bad bearer, so the edition cannot be probed. The
    licence is the router's, checked before any bearer is read.
    """

    rank = Rank.FIRST

    @override
    def run(self, ctx: Admission) -> None:
        """Reject authenticated external subjects with 403 when the deployment lacks external SSO."""
        if not SystemFeatureService.supports_openapi_external_sso():
            raise Forbidden("external_sso_requires_ee")


class ExternalSsoPipeline(Pipeline, serves=ExternalSsoSubject):
    fixed = (
        _RequiresCurrentCatalog(),
        _RequiresEnterprise(),
        ResolveCaller(),
    )


@contextmanager
def mounted(ctx: Admission) -> Generator[None]:
    """Publish the resolved bearer for this operation, restoring an outer caller even on failure.

    The outermost Flask login and log identity stay available through request teardown.
    """
    subject = ctx.subject
    user = load_caller(ctx).user if subject.mounts_caller(app_scoped=route_has_app(ctx)) else None
    reset_token = set_auth_ctx(subject.auth)
    try:
        nested = reset_token.old_value is not Token.MISSING
        with _preserve_outer_login() if nested and has_app_context() else nullcontext():
            if user is not None:
                _mount_flask_login(user)
            elif nested and has_app_context():
                # Discovery has no local actor. Prevent lazy loading of an outer operation's login.
                g._login_user = None
                set_identity_context()
            yield
    finally:
        reset_auth_ctx(reset_token)


@contextmanager
def _preserve_outer_login() -> Generator[None]:
    """Restore the active Flask context's login cache and logging snapshot without replaying login signals."""
    # An absent cache permits lazy login loading. A cached None means the lookup already ran.
    cached = "_login_user" in g
    previous_user = g.get("_login_user")
    identity = get_identity_context()
    try:
        yield
    finally:
        if cached:
            g._login_user = previous_user
        else:
            g.pop("_login_user", None)
        set_identity_context(tenant_id=identity.tenant_id, user_id=identity.user_id, user_type=identity.user_type)


def _mount_flask_login(user: Caller) -> None:
    """Install the detached framework user and emit the existing login signal exactly once."""
    current_app.login_manager._update_request_context_with_user(user)  # type: ignore[attr-defined]
    user_logged_in.send(app_ctx.app, user=user)

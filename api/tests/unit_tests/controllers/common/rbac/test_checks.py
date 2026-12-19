"""Guard against resource-scoped RBAC gates mounted on routes their locator can't read.

Every RBAC gate is declared as one or more explicit ``RBACCheck(scene, Locator(...))``
bundles, via ``rbac_permission_required(RBACCheck(...), ...)`` or
``console_account_admission(rbac_checks=[RBACCheck(...), ...])``. Each locator reads a
path parameter — its explicit ``param`` argument, or its class default (``PlainApp`` reads
``app_id``, ``DatasetId`` reads ``dataset_id``, etc.; ``Workspace`` reads none). A route
whose URL doesn't carry that parameter can never resolve the check.

This check runs against the registered namespaces rather than the source text: both
decorators record their checks on the view function under ``RBAC_CHECKS_ATTR``, and reading
them back at runtime also covers resources built by a factory (the RBAC access-permission
endpoints in ``controllers/console/workspace/rbac.py``), which no AST scan can see.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest
from flask import Flask, request
from werkzeug.exceptions import Forbidden, NotFound

import controllers.console  # noqa: F401  -- importing the package registers every console route
import controllers.openapi  # noqa: F401  -- same for the user-scoped OpenAPI routes
from controllers.common.errors import InvalidArgumentError
from controllers.common.rbac import (
    RBAC_CHECKS_ATTR,
    AgentBehindApp,
    AgentId,
    DatasetId,
    PlainApp,
    RBACCheck,
    RBACPermission,
    Workspace,
    enforce_rbac_checks,
    locators,
)
from controllers.common.rbac.checks import InvalidRBACCheckError
from controllers.console import console_ns
from controllers.openapi import openapi_ns
from tests.helpers.unit.rbac_fakes import RBACDomain

NAMESPACES = (console_ns, openapi_ns)

HTTP_METHODS = ("delete", "get", "head", "options", "patch", "post", "put")

KNOWN_VIOLATIONS: set[tuple[str, str]] = set()


def test_mismatched_permission_scope_is_a_configuration_error() -> None:
    with pytest.raises(InvalidRBACCheckError, match="locates dataset"):
        RBACCheck(RBACPermission.APP_DELETE, DatasetId())


# The generated access-permission endpoints, spelled out here so this guard fails loudly if
# the factory stops registering them (or renames a URL) rather than silently checking less.
RBAC_ACCESS_RESOURCE_PARTS = (("apps", "app_id"), ("datasets", "dataset_id"), ("agents", "agent_id"))


def _rbac_access_urls() -> set[str]:
    urls: set[str] = set()
    for segment, id_param in RBAC_ACCESS_RESOURCE_PARTS:
        resource = f"/workspaces/current/rbac/{segment}/<uuid:{id_param}>"
        workspace = f"/workspaces/current/rbac/workspace/{segment}"
        urls.update(
            {
                f"{resource}/access-policy",
                f"{resource}/whitelist",
                f"{resource}/whitelist_config",
                f"{resource}/user-access-policies",
                f"{resource}/users/<uuid:target_account_id>/access-policies",
                f"{resource}/access-policies/<uuid:policy_id>/role-bindings",
                f"{resource}/access-policies/<string:policy_id>/member-bindings",
                f"{workspace}/access-policy",
                f"{workspace}/access-policies/<uuid:policy_id>/role-bindings",
                f"{workspace}/access-policies/<uuid:policy_id>/bindings",
                f"{workspace}/access-policies/<uuid:policy_id>/member-bindings",
            }
        )
    return urls


def _class_attribute(resource: type, name: str) -> object | None:
    """Look up ``name`` on ``resource`` through the MRO without ``getattr``."""
    for klass in resource.__mro__:
        attributes = vars(klass)
        if name in attributes:
            return attributes[name]
    return None


def _declared_checks(view: object) -> list[RBACCheck]:
    """Collect the RBAC checks a decorator recorded anywhere in this view's wrapper chain.

    ``functools.wraps`` copies the recorded tuple onto every outer wrapper, so the same
    bundle shows up at several levels; identity tells the copies apart from a second gate.
    """
    checks: list[RBACCheck] = []
    seen: set[int] = set()
    current = view
    while current is not None:
        attributes = vars(current)
        recorded = attributes.get(RBAC_CHECKS_ATTR)
        if recorded and id(recorded) not in seen:
            seen.add(id(recorded))
            checks.extend(recorded)
        current = attributes.get("__wrapped__")
    return checks


def _path_args(route: str) -> set[str]:
    return {segment.split(">")[0].split(":")[-1] for segment in route.split("<")[1:]}


def _registered_methods() -> Iterator[tuple[type, str, object, tuple[str, ...]]]:
    """Yield ``(resource class, method name, view function, urls)`` for every routed method."""
    for namespace in NAMESPACES:
        for route in namespace.resources:
            for method_name in HTTP_METHODS:
                view = _class_attribute(route.resource, method_name)
                if view is None:
                    continue
                yield route.resource, method_name, view, tuple(route.urls)


def test_resource_scoped_rbac_gates_have_a_resource_id_in_the_route() -> None:
    violations = []

    for resource, method_name, view, urls in _registered_methods():
        if (resource.__name__, method_name) in KNOWN_VIOLATIONS:
            continue

        for check in _declared_checks(view):
            # Only ``_ParamLocator`` subclasses store a path parameter; ``Workspace`` reads none.
            required_param = vars(check.locator).get("param")
            if not isinstance(required_param, str):
                continue

            unscoped = [url for url in urls if required_param not in _path_args(url)]
            if unscoped:
                violations.append(
                    f"{resource.__name__}.{method_name} "
                    f"locator={type(check.locator).__name__}({required_param!r}) "
                    f"scene={check.scene} routes={unscoped}"
                )

    assert not violations, "RBACCheck locator on a route that doesn't carry its required path parameter:\n" + "\n".join(
        violations
    )


def test_guard_reaches_the_generated_rbac_access_endpoints() -> None:
    """The factory-built endpoints are the reason this guard is runtime-based; prove it sees them."""
    scanned_urls = {url for _, _, _, urls in _registered_methods() for url in urls}

    missing = sorted(_rbac_access_urls() - scanned_urls)

    assert not missing, "generated RBAC access routes are not reachable by this guard:\n" + "\n".join(missing)


@pytest.fixture
def admission(
    monkeypatch: pytest.MonkeyPatch, rbac_domain: RBACDomain, config_overrides: Callable[..., None]
) -> RBACDomain:
    """Use composed short-session resource reads and the recording Enterprise transport."""
    config_overrides(RBAC_ENABLED=True)
    monkeypatch.setattr(locators, "application_services", lambda: rbac_domain)
    return rbac_domain


# spec: workspace-rbac/legacy-workspace-roles-govern-access-when-rbac-is-disabled
def test_disabled_rbac_never_resolves_missing_parameters(
    admission: RBACDomain, config_overrides: Callable[..., None]
) -> None:
    """With RBAC off, a missing argument cannot trigger resolution or a remote check."""
    config_overrides(RBAC_ENABLED=False)
    enforce_rbac_checks(tenant_id="t", account_id="a", checks=[RBACCheck(RBACPermission.APP_EDIT, PlainApp())])
    assert not admission.transport.requests


def test_all_targets_are_located_before_permission_checks(admission: RBACDomain) -> None:
    """An invalid later path must be rejected before even a successful workspace check."""
    admission.transport.response = {"allowed": True}
    with pytest.raises(InvalidArgumentError, match="Missing source_id in request path"):
        enforce_rbac_checks(
            tenant_id="t",
            account_id="a",
            checks=[
                RBACCheck(RBACPermission.APP_EDIT, Workspace()),
                RBACCheck(RBACPermission.AGENT_EDIT, AgentId("source_id")),
            ],
        )
    assert not admission.transport.requests


def test_applicability_is_distinct_from_denial(app: Flask, admission: RBACDomain) -> None:
    """An unbound app has no Agent target, while denied applicable checks are forbidden."""
    admission.transport.response = {"allowed": False}
    with app.test_request_context():
        request.view_args = {"app_id": "wrong", "agent_id": "other"}
        agent = RBACCheck(RBACPermission.AGENT_EDIT, AgentBehindApp())
        with pytest.raises(NotFound):
            enforce_rbac_checks(tenant_id="t", account_id="a", checks=[agent])
        assert not admission.transport.requests
        with pytest.raises(Forbidden):
            enforce_rbac_checks(
                tenant_id="t",
                account_id="a",
                path_args={"app_id": "explicit"},
                checks=[
                    agent,
                    RBACCheck(RBACPermission.APP_EDIT, PlainApp()),
                    RBACCheck(RBACPermission.AGENT_EDIT, AgentId()),
                ],
            )
    assert [call.json for call in admission.transport.requests] == [
        {"tenant_id": "t", "account_id": "a", "scene": "app_edit", "resource_type": "app", "resource_id": "explicit"},
        {"tenant_id": "t", "account_id": "a", "scene": "agent_edit", "resource_type": "agent", "resource_id": "other"},
    ]

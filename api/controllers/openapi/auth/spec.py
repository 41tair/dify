"""`@endpoint` builds one at decoration time and attaches it as `view.__spec__`;
the router reads nothing else off the view. It lives in `auth/` so the
dependency runs `_contract.py` -> `auth/` and never back.

The catalog's view of the route rides along as `CatalogMeta`, so a route is
still described in one place while each reader has its own object.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel

from constants.oauth_bearer import Scope, TokenType
from constants.personal_access_token import PersonalAccessTokenPolicy
from controllers.openapi.auth.requirements import Requirement

type AdmissionContext = Literal["orm", "workspace", "app", "upload"]


class Kind(StrEnum):
    """Response body kinds. Frozen protocol names; the CLI has one handler per value."""

    OBJECT = "object"
    LIST = "list"
    SSE = "sse"
    TEXT = "text"
    FILE = "file"


class Effect(StrEnum):
    """What running an op does to the server. Frozen protocol names, published in the catalog.

    Each member owns the HTTP methods that imply it; an op overrides that default
    through `endpoint(effect=...)` when its method understates what it does.
    `scope` is the grant scope an MCP sign-in needs to run an op of this effect.
    """

    methods: frozenset[str]
    scope: Scope

    READ = ("read", frozenset({"GET", "HEAD"}), Scope.OPENAPI_READ)
    WRITE = ("write", frozenset({"POST", "PUT", "PATCH"}), Scope.OPENAPI_WRITE)
    DESTRUCTIVE = ("destructive", frozenset({"DELETE"}), Scope.OPENAPI_WRITE)

    def __new__(cls, value: str, methods: frozenset[str], scope: Scope) -> Effect:
        obj = str.__new__(cls, value)
        obj._value_ = value
        obj.methods = methods
        obj.scope = scope
        return obj

    @classmethod
    def for_method(cls, method: str) -> Effect:
        for effect in cls:
            if method.upper() in effect.methods:
                return effect
        raise ValueError(f"no effect for HTTP method {method!r}")


@dataclass(frozen=True, slots=True, kw_only=True)
class Example:
    """One complete input for an op, shown by the CLI next to the schema."""

    title: str
    input: Mapping[str, Any]


@dataclass(frozen=True, slots=True, kw_only=True)
class CatalogMeta:
    """What the catalog (`_catalog.py`) says about a route; the router reads only its effect.

    `internal` hides the op from the CLI's default listing; `deprecated` marks it
    as kept for compatibility only. `effect` overrides the effect the op's HTTP
    method implies; leave it unset when the method already says it. `examples`
    ride into the catalog as complete inputs; a catalog test checks each one against
    the op's input schema.
    """

    op: str
    kind: Kind
    summary: str
    query: type[BaseModel] | None = None
    body: type[BaseModel] | None = None
    internal: bool = False
    deprecated: bool = False
    effect: Effect | None = None
    examples: tuple[Example, ...] = ()

    def effect_for(self, method: str) -> Effect:
        """The effect of running the op with ``method``: the declared override, else what the method implies."""
        return self.effect or Effect.for_method(method)


@dataclass(frozen=True, slots=True, kw_only=True)
class EndpointSpec:
    """`visible_when` is a deployment capability shared by the catalog and the router.
    It must be stable for the lifetime of the catalog and independent of the
    caller and license. The external subject check runs separately after authentication.

    `mcp` is false for an operation the MCP tools must not offer: no token kind sees it there, while the
    catalog and difyctl still list it.

    `grant_scope` is a grant scope the op needs on top of its effect's: an op that returns a secret in
    usable form needs `openapi:write`, though its published effect stays read. It adds a requirement and
    never replaces one, so it can only raise what the op needs.

    `context` selects the handler's `ctx` argument and admission Session lifetime.
    `"orm"` keeps the Session open for the handler; all other values commit and
    close it before the handler runs. `"upload"` binds the resolved file creator and tenant,
    including an app-scoped EndUser for SSO. `None` omits the `ctx` argument; admission
    requirements still run for every endpoint.
    """

    requirements: tuple[Requirement, ...]
    catalog: CatalogMeta
    visible_when: Callable[[], bool] | None = None
    context: AdmissionContext | None = "orm"
    pat_policy: PersonalAccessTokenPolicy | None = None
    mcp: bool = True
    grant_scope: Scope | None = None

    def grant_scopes_for(self, method: str) -> frozenset[Scope]:
        """Every grant scope running the op with ``method`` needs: its effect's, plus the declared one."""
        needed = (self.catalog.effect_for(method).scope, self.grant_scope)
        return frozenset(scope for scope in needed if scope is not None)

    def is_visible(self) -> bool:
        """Evaluate the declared capability without request state. An omitted gate exposes the route everywhere."""
        return self.visible_when is None or self.visible_when()

    def admits(self, token_type: TokenType) -> bool:
        """Whether a token of this kind can ever reach the handler: the PAT policy admits it and so does every
        requirement. The MCP tools hide the ops this answers False for."""
        if token_type is TokenType.PERSONAL_ACCESS:
            if self.pat_policy is None:
                return False
        return all(requirement.admits(token_type) for requirement in self.requirements)


def spec_of(view: Any) -> EndpointSpec | None:
    """The spec `@endpoint` attached to `view`, or None for anything else."""
    spec = view.__spec__ if hasattr(view, "__spec__") else None
    return spec if isinstance(spec, EndpointSpec) else None

"""Publish the verified identity only for the lifetime of the admitted operation."""

from contextvars import ContextVar, Token

from services.openapi.identity import AuthContext

_auth_ctx_var: ContextVar[AuthContext] = ContextVar("openapi_auth_ctx")


def set_auth_ctx(ctx: AuthContext) -> Token[AuthContext]:
    return _auth_ctx_var.set(ctx)


def reset_auth_ctx(token: Token[AuthContext]) -> None:
    _auth_ctx_var.reset(token)


def get_auth_ctx() -> AuthContext:
    """The bearer identity of the current request; raises ``LookupError`` outside the auth pipeline."""
    return _auth_ctx_var.get()

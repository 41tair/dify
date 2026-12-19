"""Console model endpoints have distinct authorization and validation order requirements."""

from collections.abc import Callable
from functools import wraps
from typing import Concatenate

from werkzeug.exceptions import Forbidden

from enums.account import TenantAccountRole
from libs.login import current_account_with_tenant
from machinery.context import RequestContext

MODEL_ADMIN_ROLES = frozenset({TenantAccountRole.OWNER, TenantAccountRole.ADMIN})


def checkout_email[T, **P, R](
    view: Callable[Concatenate[T, RequestContext, str, P], R],
) -> Callable[Concatenate[T, RequestContext, P], R]:
    """Project just the admitted account's billing email after the checkout gates have succeeded."""

    @wraps(view)
    def inject(self: T, ctx: RequestContext, /, *args: P.args, **kwargs: P.kwargs) -> R:
        """Pass the authenticated billing email to the checkout handler without the account object."""
        return view(self, ctx, current_account_with_tenant().account.email, *args, **kwargs)

    return inject


def privileged_balancing_role[T, **P, R](view: Callable[Concatenate[T, P], R]) -> Callable[Concatenate[T, P], R]:
    """After payload validation require an actual owner or admin, including in RBAC-enabled workspaces."""

    @wraps(view)
    def check(self: T, /, *args: P.args, **kwargs: P.kwargs) -> R:
        """Deny a nonprivileged account before calling the validation service."""
        if not TenantAccountRole.is_privileged_role(current_account_with_tenant().account.role):
            raise Forbidden()
        return view(self, *args, **kwargs)

    return check

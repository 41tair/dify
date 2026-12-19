"""Builder App admission over scoped, detached membership facts."""

from collections.abc import Callable
from enum import StrEnum

from domain.dify_builder.errors import NotFoundError
from domain.dify_builder.models import Actor
from enums.account import TenantAccountRole
from runtime_contracts.builder.execution import BuilderExecutionPolicyError


class AppAccess(StrEnum):
    """App-scoped permission tier required by one Builder operation.

    Every tier includes the base app-edit check in the production authorizer;
    test/run and release additionally enforce their dedicated RBAC scenes.
    """

    EDIT = "edit"
    TEST_AND_RUN = "test_and_run"
    RELEASE = "release"


class BuilderAccessDeniedError(Exception):
    """An existing App cannot be used by this workspace member."""


def authorize_app(
    actor: Actor,
    app_id: str,
    access: AppAccess,
    *,
    membership: Callable[[Actor, str], tuple[str, TenantAccountRole | None]],
    rbac_enabled: bool,
    check_permissions: Callable[[Actor, str, AppAccess], None],
) -> None:
    """Require membership before remote permissions. Hide unavailable or Agent-backed Apps.

    The membership query must release SQL before returning the trusted App ID.
    Missing membership and denied permissions reject without changing state.
    """
    trusted_id, role = membership(actor, app_id)
    if role is None or (not rbac_enabled and not TenantAccountRole.is_editing_role(role)):
        raise BuilderAccessDeniedError()
    if rbac_enabled:
        try:
            check_permissions(actor, trusted_id, access)
        except BuilderExecutionPolicyError as error:
            if error.reason_code == "unsupported_workflow":
                raise NotFoundError("app not found") from None
            raise BuilderAccessDeniedError() from None

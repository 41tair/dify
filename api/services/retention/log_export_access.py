"""Admission rules shared by CSV downloads, export commands and result recovery."""

from collections.abc import Callable
from dataclasses import dataclass

from enums.account import TenantAccountRole
from machinery.context import RequestContext
from services.entities.conversation_entities import ConsoleConversationScope
from services.workflow_app_log_contracts import WorkflowLogScope
from services.workspace.contracts import WorkspaceSnapshot


class LogExportForbiddenError(Exception):
    """The caller cannot act for the requested workspace or account."""


class LogExportPlanRequiredError(Exception):
    """The workspace lacks the required export entitlement."""


def download_workspace(
    context: RequestContext, workspace_id: str, find_membership: Callable[[str, str], WorkspaceSnapshot | None]
) -> tuple[RequestContext, TenantAccountRole]:
    """Resolve an explicit download workspace before RBAC without changing the browser's active workspace.

    The membership must belong to the requested workspace, be active and carry a recognized role.
    Privileged access is checked separately, after RBAC, using this role.
    """
    membership = find_membership(context.account_id, workspace_id)
    if (
        membership is None
        or membership.id != workspace_id
        or membership.status != "normal"
        or membership.role is None
        or not TenantAccountRole.is_valid_role(membership.role)
    ):
        raise LogExportForbiddenError
    return context._replace(active_workspace_id=membership.id), TenantAccountRole(membership.role)


def require_result_scope(context: RequestContext, *, workspace_id: str, account_id: str) -> None:
    """Reject stale browser identities before role, plan, resource or result lookups."""
    if (workspace_id, account_id) != (context.active_workspace_id, context.account_id):
        raise LogExportForbiddenError


@dataclass(frozen=True, slots=True)
class LogExportAccess:
    """Require Owner or Admin even on deployments with resource RBAC."""

    entitled: Callable[[str], bool]

    @staticmethod
    def require_privileged(role: TenantAccountRole | None) -> None:
        """Check the admitted workspace role before any target or billing lookup."""
        if not TenantAccountRole.is_privileged_role(role):
            raise LogExportForbiddenError

    def require_plan(self, tenant_id: str) -> None:
        """Reject an unpaid workspace and propagate billing outages without granting access."""
        if not self.entitled(tenant_id):
            raise LogExportPlanRequiredError

    def require_access(self, context: RequestContext, role: TenantAccountRole | None) -> None:
        """Check role and plan before Agent filter validation or result mutation."""
        self.require_privileged(role)
        self.require_plan(context.active_workspace_id)

    def app_scope[T: ConsoleConversationScope | WorkflowLogScope](
        self,
        context: RequestContext,
        role: TenantAccountRole | None,
        app_id: str,
        resolve: Callable[[RequestContext, str], T],
    ) -> T:
        """Resolve an owned App after the role check and before consulting billing for its workspace."""
        self.require_privileged(role)
        scope = resolve(context, app_id)
        self.require_plan(scope.tenant_id)
        return scope

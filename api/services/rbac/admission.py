"""Ordered authorization shared by Console and OpenAPI after account admission."""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol

from domain.rbac.permissions import RBACPermission, RBACResourceScope
from services.rbac.contracts import AdmissionDecision, LocatedCheck
from services.rbac.ports import RBACSettings


class PermissionGateway(Protocol):
    def check(
        self,
        tenant_id: str,
        account_id: str,
        *,
        scene: RBACPermission,
        resource_type: RBACResourceScope | None,
        resource_id: str | None,
    ) -> bool:
        """Check one grant after owner reads close. Both resource fields are absent for workspace checks.

        A negative result permits trying the next check. Provider failures propagate.
        """
        ...


@dataclass(frozen=True, slots=True)
class RBACAdmission:
    """Resolve all targets before granting any access, then evaluate alternatives in declaration order."""

    settings: RBACSettings
    permissions: PermissionGateway

    @property
    def enabled(self) -> bool:
        """Read the deployment switch without loading a workspace or an account."""
        return self.settings.enabled

    def decide(self, tenant_id: str, account_id: str, checks: Iterable[LocatedCheck]) -> AdmissionDecision:
        """Evaluate a lazy sequence for one admitted member without persisting any state.

        Disabled RBAC skips resolution. Otherwise all targets must resolve before the first owner read.
        No applicable target is distinct from denied access. Lookup failures propagate unchanged.
        """
        if not self.enabled:
            return AdmissionDecision.ALLOWED

        applicable = [(check, check.identity) for check in checks if check.identity is not None]
        if not applicable:
            return AdmissionDecision.NO_TARGET

        for check, identity in applicable:
            workspace = identity.scope is RBACResourceScope.WORKSPACE
            owner = None if workspace else check.owner_id(tenant_id, identity)
            if owner is not None and owner == account_id:
                return AdmissionDecision.ALLOWED
            if self.permissions.check(
                tenant_id,
                account_id,
                scene=check.scene,
                resource_type=None if workspace else identity.scope,
                resource_id=None if workspace else identity.id,
            ):
                return AdmissionDecision.ALLOWED
        return AdmissionDecision.FORBIDDEN

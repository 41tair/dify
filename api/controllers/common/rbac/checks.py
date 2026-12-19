from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass

from flask import has_request_context, request
from werkzeug.exceptions import Forbidden, NotFound

from domain.rbac.permissions import RBACPermission, RBACResourceScope
from extensions.application_services.rbac import rbac_admission
from services.rbac.contracts import AdmissionDecision, LocatedCheck

from .locators import ResourceLocator, Workspace

__all__ = ["RBAC_CHECKS_ATTR", "InvalidRBACCheckError", "RBACCheck", "enforce_rbac_checks"]

RBAC_CHECKS_ATTR = "rbac_checks"


class InvalidRBACCheckError(RuntimeError):
    """A route declares a permission scene with an incompatible resource locator."""


@dataclass(frozen=True)
class RBACCheck:
    scene: RBACPermission
    locator: ResourceLocator

    def __post_init__(self) -> None:
        if isinstance(self.locator, Workspace) or self.scene.scope is RBACResourceScope.WORKSPACE:
            return
        if self.locator.scope is not self.scene.scope:
            raise InvalidRBACCheckError(
                f"{self.scene} is a {self.scene.scope} scene but {self.locator!r} locates {self.locator.scope}"
            )


def enforce_rbac_checks(
    *,
    tenant_id: str,
    account_id: str,
    checks: Sequence[RBACCheck],
    path_args: Mapping[str, object] | None = None,
) -> None:
    """Map explicit path values over Flask defaults and translate a member's admission decision.

    Unresolved targets remain hidden. Applicable denials remain forbidden. Locator errors pass through.
    """

    def targets() -> Iterator[LocatedCheck]:
        """Read Flask arguments only for enabled admission, preserving path and locator error order."""
        view_args = request.view_args if has_request_context() else None
        merged = {**(view_args or {}), **(path_args or {})}
        for check in checks:
            yield LocatedCheck(check.scene, check.locator.locate(tenant_id, merged), check.locator.owner_id)

    decision = rbac_admission.decide(tenant_id, account_id, targets())
    if decision is AdmissionDecision.NO_TARGET:
        raise NotFound()
    if decision is AdmissionDecision.FORBIDDEN:
        raise Forbidden()

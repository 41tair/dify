"""Ordered alternatives for member authorization."""

from collections.abc import Callable

import pytest

from domain.rbac.permissions import RBACPermission, RBACResourceScope, ResourceIdentity
from extensions.application_services.rbac import rbac_admission
from services.rbac.contracts import AdmissionDecision, LocatedCheck
from tests.helpers.unit.rbac_fakes import RBACDomain


# spec: workspace-rbac/ee-resource-owners-bypass-explicit-rbac-checks-while-other-members-require-permission
def test_denial_can_be_followed_by_an_owner_grant(
    rbac_domain: RBACDomain, config_overrides: Callable[..., None]
) -> None:
    """After denial, the next owner wins without another permission call or any later owner reads."""
    config_overrides(RBAC_ENABLED=True)
    transport = rbac_domain.transport
    transport.response = {"allowed": False}
    reads: list[tuple[str, str, int]] = []

    def owner(tenant: str, target: ResourceIdentity) -> str | None:
        reads.append((tenant, target.id, len(transport.requests)))
        return "member" if target.id == "mine" else None

    checks = [
        LocatedCheck(RBACPermission.AGENT_EDIT, ResourceIdentity(RBACResourceScope.AGENT, agent_id), owner)
        for agent_id in ("other", "mine", "unreached")
    ]
    assert rbac_admission.decide("tenant", "member", checks) is AdmissionDecision.ALLOWED
    assert reads == [("tenant", "other", 0), ("tenant", "mine", 1)]
    assert len(transport.requests) == 1


def test_permission_failure_does_not_fall_through_to_another_grant(
    rbac_domain: RBACDomain, config_overrides: Callable[..., None]
) -> None:
    """A workspace check never resolves an owner and a provider failure stops the sequence."""
    config_overrides(RBAC_ENABLED=True)
    rbac_domain.transport.failure = TimeoutError("provider unavailable")

    def owner(_tenant: str, _target: ResourceIdentity) -> str | None:
        raise AssertionError("unexpected owner lookup")

    check = LocatedCheck(
        RBACPermission.APP_CREATE_AND_MANAGEMENT, ResourceIdentity(RBACResourceScope.WORKSPACE, ""), owner
    )
    with pytest.raises(TimeoutError, match="provider unavailable"):
        rbac_admission.decide("tenant", "member", [check, check])
    assert len(rbac_domain.transport.requests) == 1


@pytest.mark.parametrize("invalid_grant", ["false", "true", 1, None])
def test_malformed_enterprise_grants_cannot_authorize_members(
    rbac_domain: RBACDomain, config_overrides: Callable[..., None], invalid_grant: str | int | None
) -> None:
    """Only a boolean grant can authorize a member without resource ownership."""
    config_overrides(RBAC_ENABLED=True)
    rbac_domain.transport.response = {"allowed": invalid_grant}
    check = LocatedCheck(RBACPermission.AGENT_EDIT, ResourceIdentity(RBACResourceScope.AGENT, "other"), lambda *_: None)
    assert rbac_admission.decide("tenant", "member", [check]) is AdmissionDecision.FORBIDDEN
    assert len(rbac_domain.transport.requests) == 1

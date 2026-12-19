"""Exercise admission policy independently from HTTP and ORM behavior."""

import pytest

from services.entities.inner_api import InnerEndUser
from services.inner_api.admission import InnerApiAdmission


class _Users:
    def __init__(self) -> None:
        self.resolved: list[tuple[str, str | None]] = []

    def find_signed_user(self, user_id: str) -> InnerEndUser | None:
        assert user_id == "missing"
        return None

    def resolve(self, tenant_id: str, user_id: str | None) -> InnerEndUser:
        self.resolved.append((tenant_id, user_id))
        raise ValueError("user not found")


def test_failed_tenant_and_signed_lookup_never_provision() -> None:
    users = _Users()
    admission = InnerApiAdmission(tenant_id_for=lambda _: None, users=users)
    assert admission.signed_user("missing") is None
    with pytest.raises(ValueError, match="tenant_id is required"):
        admission.plugin_user("", "session")
    with pytest.raises(ValueError, match="tenant not found"):
        admission.plugin_user("missing", "session")
    assert users.resolved == []


def test_only_canonical_workspace_reaches_provisioning() -> None:
    users = _Users()
    admission = InnerApiAdmission(tenant_id_for=lambda _: "persisted", users=users)
    with pytest.raises(ValueError, match="user not found"):
        admission.plugin_user("wire-id", "")
    assert users.resolved == [("persisted", "")]

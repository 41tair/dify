from domain.dify_builder.models import Actor
from services.dify_builder.application.commands import action_command_id


def test_action_namespace_retains_session_actor_tenant_and_optional_id() -> None:
    actor = Actor(account_id="account-1", tenant_id="tenant-1")
    identifiers = {
        action_command_id("session-1", actor, "raw-id"),
        action_command_id("session-2", actor, "raw-id"),
        action_command_id("session-1", Actor(account_id="account-2", tenant_id="tenant-1"), "raw-id"),
        action_command_id("session-1", Actor(account_id="account-1", tenant_id="tenant-2"), "raw-id"),
    }
    assert len(identifiers) == 4
    assert "raw-id" not in identifiers
    assert action_command_id("session-1", actor, None) == ""

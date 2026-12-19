"""Permission scenes preserve workspace and resource scope boundaries."""

from domain.rbac.permissions import AppAgentBinding, RBACPermission, RBACResourceScope, ResourceIdentity, app_target


def test_agent_tag_management_checks_the_workspace_without_an_agent_id() -> None:
    """Given the tag-management scene, resolve workspace scope for pool-level checks."""
    assert RBACPermission.AGENT_TAG_MANAGE.value == "agent_tag_manage"
    assert RBACPermission.AGENT_TAG_MANAGE.scope is RBACResourceScope.WORKSPACE
    assert RBACPermission.AGENT_EDIT.scope is RBACResourceScope.AGENT


def test_app_and_agent_targets_are_mutually_exclusive() -> None:
    """A plain App uses its own ID. A standalone Agent uses its binding ID. A hidden workflow exposes neither."""
    app = RBACResourceScope.APP
    agent = RBACResourceScope.AGENT
    standalone = AppAgentBinding("agent", workflow_only=False)
    workflow = AppAgentBinding("hidden", workflow_only=True)

    assert app_target("app", None, app) == ResourceIdentity(app, "app")
    assert app_target("app", None, agent) is None
    assert app_target("app", standalone, app) is None
    assert app_target("app", standalone, agent) == ResourceIdentity(agent, "agent")
    assert app_target("app", workflow, app) is None
    assert app_target("app", workflow, agent) is None

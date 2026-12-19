"""Unit tests for Agent resource-list RBAC filtering."""

from __future__ import annotations

from dataclasses import dataclass, field

from machinery.context import RequestContext
from services.rbac.agent_list_visibility import (
    AGENT_LIST_PERMISSION_KEYS,
    AgentAccess,
    has_agent_list_permission,
    visible_agent_ids,
)
from services.rbac.contracts import (
    MyPermissionsResponse,
    ResourcePermissionKeys,
    ResourcePermissionSnapshot,
    ResourceWhitelistResources,
    WorkspacePermissionSnapshot,
)


def _permissions(
    *,
    workspace_keys: list[str] | None = None,
    agent_default_keys: list[str] | None = None,
    agent_overrides: list[ResourcePermissionKeys] | None = None,
) -> MyPermissionsResponse:
    return MyPermissionsResponse(
        workspace=WorkspacePermissionSnapshot(permission_keys=workspace_keys or []),
        agent=ResourcePermissionSnapshot(
            default_permission_keys=agent_default_keys or [],
            overrides=agent_overrides or [],
        ),
    )


class TestHasAgentListPermission:
    def test_matches_preview_permission(self) -> None:
        for key in AGENT_LIST_PERMISSION_KEYS:
            assert has_agent_list_permission([key])

    def test_rejects_non_preview_permissions(self) -> None:
        assert not has_agent_list_permission(["agent.acl.edit", "agent.acl.delete"])
        assert not has_agent_list_permission([])


def test_visible_agent_ids_preserves_preview_and_whitelist_rules() -> None:
    default_preview = _permissions(agent_default_keys=["agent.acl.preview"])
    unrestricted = ResourceWhitelistResources(unrestricted=True)
    assert visible_agent_ids(default_preview, unrestricted) is None
    overrides = _permissions(
        agent_overrides=[
            ResourcePermissionKeys(resource_id="visible", permission_keys=["agent.acl.preview"]),
            ResourcePermissionKeys(resource_id="hidden", permission_keys=["agent.acl.edit"]),
        ]
    )
    assert visible_agent_ids(overrides, unrestricted) == {"visible"}
    restricted = ResourceWhitelistResources(unrestricted=False, resource_ids=["whitelisted"])
    assert visible_agent_ids(overrides, restricted) == {"whitelisted"}


@dataclass
class _AccessQueries:
    enabled: bool
    billing_enabled: bool = False
    dataset_operator_enabled: bool = False
    calls: list[tuple[str, str, str, str | None]] = field(default_factory=list)

    def permissions(self, workspace_id: str, account_id: str, *, agent_id: str | None = None) -> MyPermissionsResponse:
        self.calls.append(("permissions", workspace_id, account_id, agent_id))
        return _permissions(
            agent_default_keys=["agent.acl.preview"],
            agent_overrides=[ResourcePermissionKeys(resource_id="source", permission_keys=["agent.acl.edit"])],
        )

    def whitelist(self, workspace_id: str, account_id: str) -> ResourceWhitelistResources:
        self.calls.append(("whitelist", workspace_id, account_id, None))
        return ResourceWhitelistResources(unrestricted=False, resource_ids=["listed"])


# spec: workspace-rbac/legacy-workspace-roles-govern-access-when-rbac-is-disabled
def test_disabled_invites_skip_reads_while_roster_retains_builtin_keys() -> None:
    queries = _AccessQueries(enabled=False)
    access = AgentAccess(members=queries, settings=queries, whitelist=queries.whitelist)
    context = RequestContext("request", None, "member", "tenant")
    assert access.visible_ids(context) is None
    assert queries.calls == []
    ids, snapshot = access.permissions(context)
    assert ids is None
    assert snapshot.default_permission_keys == ["agent.acl.preview"]
    assert queries.calls == [("permissions", "tenant", "member", None)]


# spec: workspace-rbac/ee-list-visibility-enforces-per-resource-member-access-lists-and-preview-permissions
def test_invites_and_roster_share_scope_but_detail_uses_its_own_agent_keys() -> None:
    queries = _AccessQueries(enabled=True)
    access = AgentAccess(members=queries, settings=queries, whitelist=queries.whitelist)
    context = RequestContext("request", None, "member", "tenant")
    assert access.visible_ids(context) == {"listed"}
    assert access.permissions(context)[0] == {"listed"}
    assert access.permission_keys(context, "source") == ["agent.acl.edit"]
    assert queries.calls == [
        ("permissions", "tenant", "member", None),
        ("whitelist", "tenant", "member", None),
        ("permissions", "tenant", "member", None),
        ("whitelist", "tenant", "member", None),
        ("permissions", "tenant", "member", "source"),
    ]

"""Schedule existing resource deletion lifecycles for an enterprise workspace.

This service does not delete the Tenant or its memberships, and does not claim
that publishing child tasks means their physical cleanup has completed.
"""

import logging
from collections.abc import Callable
from typing import Protocol

from services.knowledge.entities.datasets import DatasetCleanupRecord
from services.knowledge.entities.resource_scope import DatasetRef
from services.workspace.contracts import ArchivedAgents, RetiredAgentWorkspaces

logger = logging.getLogger(__name__)


class _WorkspaceDatasets(Protocol):
    def list_workspace_dataset_ids(self, tenant_id: str) -> list[str]: ...

    def delete_with_relations(self, dataset_ref: DatasetRef) -> DatasetCleanupRecord | None: ...


class _WorkspaceAgents(Protocol):
    def archive_agents(self, tenant_id: str) -> ArchivedAgents: ...

    def retire_agent_workspaces(self, tenant_id: str) -> RetiredAgentWorkspaces: ...

    def delete_agent_bindings(self, tenant_id: str) -> None: ...


class _CollectAgentResources(Protocol):
    def __call__(
        self,
        *,
        tenant_id: str,
        binding_ids: list[str],
        workspace_ids: list[str],
        home_snapshot_ids: list[str],
        purge_agent_ids: list[str],
    ) -> None: ...


class WorkspaceResourceCleanupService:
    def __init__(
        self,
        *,
        list_app_ids: Callable[[str], list[str]],
        delete_app: Callable[[str, str], None],
        datasets: _WorkspaceDatasets,
        dispatch_dataset_cleanup: Callable[[DatasetCleanupRecord], None],
        agent_resources: _WorkspaceAgents,
        dispatch_app_cleanup: Callable[[str, str], None],
        collect_agent_resources: _CollectAgentResources,
        external_cleanup: Callable[[str], None] | None = None,
    ) -> None:
        """Bind workspace-scoped operations and post-commit dispatchers without performing I/O."""
        self._list_app_ids = list_app_ids
        self._delete_app = delete_app
        self._datasets = datasets
        self._dispatch_dataset_cleanup = dispatch_dataset_cleanup
        self._agent_resources = agent_resources
        self._dispatch_app_cleanup = dispatch_app_cleanup
        self._collect_agent_resources = collect_agent_resources
        self._external_cleanup = external_cleanup

    def cleanup(self, workspace_id: str) -> None:
        """Clean an admitted workspace without deleting its tenant or memberships.

        Fence external use before listing resources. Once listed, isolated deletion
        failures do not skip other groups and are reported together for retry.
        """
        if self._external_cleanup is not None:
            self._external_cleanup(workspace_id)
        failures: list[str] = []
        app_ids = self._list_app_ids(workspace_id)
        dataset_ids = self._datasets.list_workspace_dataset_ids(workspace_id)

        for app_id in app_ids:
            try:
                self._delete_app(workspace_id, app_id)
            except Exception:
                logger.exception("Workspace App deletion failed: %s:%s", workspace_id, app_id)
                failures.append(f"app:{app_id}")

        for dataset_id in dataset_ids:
            try:
                self._delete_dataset(workspace_id, dataset_id)
            except Exception:
                logger.exception("Workspace Dataset deletion failed: %s:%s", workspace_id, dataset_id)
                failures.append(f"dataset:{dataset_id}")

        try:
            self._retire_agents(workspace_id)
        except Exception:
            logger.exception("Workspace Agent retirement failed: %s", workspace_id)
            failures.append("agents")
        if failures:
            raise RuntimeError(f"Workspace resource deletion failed for {workspace_id}: {', '.join(failures)}")

    def _delete_dataset(self, workspace_id: str, dataset_id: str) -> None:
        # Inner-API authentication authorizes the whole tenant. No member actor
        # is available here; reuse the member deletion path with the tenant predicate.
        cleanup = self._datasets.delete_with_relations(DatasetRef(workspace_id, dataset_id))
        if cleanup is not None:
            self._dispatch_dataset_cleanup(cleanup)

    def _retire_agents(self, workspace_id: str) -> None:
        """Schedule collection only after all retirement writes for this tenant commit.

        Retry archived, workflow-only and backing-App-less Agents independently of App deletion.
        """
        archived = self._agent_resources.archive_agents(workspace_id)
        retired = self._agent_resources.retire_agent_workspaces(workspace_id)
        self._agent_resources.delete_agent_bindings(workspace_id)

        # Backing App records can already be gone. Re-publish idempotent cleanup before collection.
        for app_id in archived.backing_app_ids:
            self._dispatch_app_cleanup(workspace_id, app_id)
        self._collect_agent_resources(
            tenant_id=workspace_id,
            binding_ids=retired.binding_ids,
            workspace_ids=retired.workspace_ids,
            home_snapshot_ids=retired.home_snapshot_ids,
            purge_agent_ids=archived.agent_ids,
        )

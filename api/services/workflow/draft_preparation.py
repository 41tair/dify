"""Convert wire variables and authorize External Agents before taking any draft locks."""

from collections.abc import Mapping
from typing import Any

from factories import variable_factory
from machinery.context import AppRequestContext
from models.workflow import Workflow
from services.workflow.draft_contracts import DraftChanges, DraftSync


def check_draft_agent_access(tenant_id: str, account_id: str, graph: dict[str, Any]) -> None:
    """Check each bound External Agent before the caller begins its write transaction."""
    from domain.rbac.permissions import RBACPermission, RBACResourceScope
    from services.enterprise.rbac_service import RBACService
    from services.external_agents.workflow_portability import iter_external_nodes

    for _node_id, data in iter_external_nodes(graph):
        binding = data.get("agent_binding") or {}
        identifier = binding.get("agent_id") if isinstance(binding, Mapping) else None
        if identifier and not RBACService.CheckAccess.check(
            tenant_id,
            account_id,
            scene=RBACPermission.AGENT_PREVIEW,
            resource_type=RBACResourceScope.AGENT,
            resource_id=identifier,
        ):
            raise ValueError("The selected External Agent is not accessible.")


def prepare_draft(app: AppRequestContext, account_id: str, command: DraftSync) -> DraftChanges:
    """Keep missing patches distinct from explicit deletions, and validate variables before checking access."""
    upserts = None
    if command.environment_variable_upserts is not None:
        mappings = Workflow.normalize_environment_variable_mappings(command.environment_variable_upserts)
        upserts = [variable_factory.build_environment_variable_from_mapping(item) for item in mappings]
    variables = [
        variable_factory.build_conversation_variable_from_mapping(item) for item in command.conversation_variables
    ]
    check_draft_agent_access(app.tenant_id, account_id, command.graph)
    return DraftChanges(
        graph=command.graph,
        features=command.features,
        unique_hash=command.unique_hash,
        graph_only=command.graph_only,
        conversation_variables=variables,
        environment_variable_upserts=upserts,
        deleted_environment_variable_ids=command.deleted_environment_variable_ids,
    )

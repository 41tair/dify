"""Resolve Agent output declarations and tenant-authorized file links for the inspector."""

import logging
from collections.abc import Mapping
from typing import Any

from adapters.files.access import DatabaseFileAccessController
from factories.file_factory.builders import build_from_mapping
from graphon.file import helpers as file_helpers
from models.agent_config_entities import WorkflowNodeJobConfig, effective_declared_outputs
from repositories.agent.workflow_binding import WorkflowAgentBindingError, WorkflowAgentBindingResolver
from services.workflow.node_output_inspector_service import OutputDeclaration

logger = logging.getLogger(__name__)


def resolve_preview_url(value: Mapping[str, Any], tenant_id: str) -> str | None:
    """Resolve one canonical file mapping into its preview/download URL.

    Agent v2 output files now use the same ``transfer_method`` +
    ``reference``/``url`` mapping contract as the back-proxy download request,
    so the Inspector rebuilds a graphon ``File`` through the standard factory
    path instead of trying to special-case upload/tool file ids itself.
    """
    file = build_from_mapping(
        mapping=value,
        tenant_id=tenant_id,
        access_controller=DatabaseFileAccessController(),
    )
    return file_helpers.resolve_file_url(file)


def declared_outputs(
    resolver: WorkflowAgentBindingResolver, tenant_id: str, app_id: str, workflow_id: str, node_id: str
) -> list[OutputDeclaration] | None:
    """Read current scoped declarations. Missing or malformed bindings fall back to the inline payload."""
    try:
        bundle = resolver.resolve(tenant_id=tenant_id, app_id=app_id, workflow_id=workflow_id, node_id=node_id)
    except WorkflowAgentBindingError:
        return None
    try:
        job = WorkflowNodeJobConfig.model_validate(bundle.binding.node_job_config_dict)
    except Exception:
        logger.warning(
            "NodeOutputInspector: malformed node_job_config for binding %s", bundle.binding.id, exc_info=True
        )
        return None
    return [
        OutputDeclaration(
            name=item.name,
            declared_type=item.type,
            array_item_type=item.array_item.type if item.array_item is not None else None,
            inferred=False,
        )
        for item in effective_declared_outputs(job.declared_outputs, job.output_routes)
    ]

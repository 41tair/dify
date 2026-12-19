"""Bind detached workflow tool definitions to runtime and public catalog entities."""

from sqlalchemy.orm import Session, sessionmaker

from adapters.tools.workflow_provider import WorkflowToolProviderController
from adapters.tools.workflow_tool import WorkflowTool
from core.tools.entities.tool_entities import emoji_icon_adapter
from core.tools.errors import ToolProviderNotFoundError
from repositories.tools.workflow_providers import read_workflow_icon, read_workflow_providers
from runtime_contracts.tools.api import ToolApiEntity
from runtime_contracts.tools.labels import EmojiIconDict
from runtime_contracts.tools.providers import ToolProviderApiEntity
from services.tools.tools_transform_service import ToolTransformService
from services.tools.workflow_contracts import WorkflowProviderRecord


class WorkflowToolRuntime:
    @staticmethod
    def validate(provider: WorkflowProviderRecord) -> None:
        """Build only the given pinned definition. No persistence or invocation is performed."""
        WorkflowToolProviderController.from_record(provider)

    @staticmethod
    def tool(provider: WorkflowProviderRecord) -> ToolApiEntity:
        """Render parameters and output schema from the captured workflow."""
        controller = WorkflowToolProviderController.from_record(provider)
        return ToolTransformService.convert_tool_entity_to_api_entity(
            controller.get_tools(provider.tenant_id)[0], tenant_id=provider.tenant_id, labels=list(provider.labels)
        )

    @staticmethod
    def summary(provider: WorkflowProviderRecord, *, include_tool: bool) -> ToolProviderApiEntity:
        """Materialize the mixed catalog entry or the expanded workspace workflow listing."""
        controller = WorkflowToolProviderController.from_record(provider)
        result = ToolTransformService.workflow_provider_to_user_provider(
            controller, list(provider.labels), provider.app_id if include_tool else None
        )
        if include_tool:
            ToolTransformService.repack_provider(provider.tenant_id, result)
            result.tools = [
                ToolTransformService.convert_tool_entity_to_api_entity(
                    controller.get_tools(provider.tenant_id)[0],
                    tenant_id=provider.tenant_id,
                    labels=list(provider.labels),
                )
            ]
        return result


def load_workflow_tool(sessions: sessionmaker[Session], tenant_id: str, provider_id: str) -> WorkflowTool:
    """Resolve one scoped tool for execution or agent selection and release the session before runtime work."""
    with sessions() as session:
        records = read_workflow_providers(session, tenant_id, tool_id=provider_id)
    if not records:
        raise ToolProviderNotFoundError(f"workflow provider {provider_id} not found")
    return WorkflowToolProviderController.from_record(records[0]).get_tools(tenant_id)[0]


def workflow_tool_icon(sessions: sessionmaker[Session], tenant_id: str, provider_id: str) -> EmojiIconDict:
    """Return the stored icon, falling back to the default for missing or unreadable providers."""
    fallback: EmojiIconDict = {"background": "#252525", "content": "😁"}
    try:
        icon = read_workflow_icon(sessions, tenant_id, provider_id)
        if icon is not None:
            return emoji_icon_adapter.validate_json(icon)
    except Exception:
        return fallback
    return fallback

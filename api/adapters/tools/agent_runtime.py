"""Prepare Agent tools for configuration, preview and generation using the shared provider resolver."""

from __future__ import annotations

from typing import TYPE_CHECKING

from adapters.tools.parameters import ToolParameterConfigurationManager
from adapters.tools.runtime_parameters import convert_tool_parameters
from core.tools.__base.tool import Tool
from core.tools.entities.tool_entities import ToolInvokeFrom
from core.tools.tool_manager import ToolManager
from graphon.runtime import VariablePool
from runtime_contracts.agent_tool import AgentToolEntity
from runtime_contracts.generation import InvokeFrom

if TYPE_CHECKING:
    from core.app.apps.workflow_app_runner import WorkflowRunDriver
    from services.knowledge.retrieval.retrieval import KnowledgeRetriever


def get_agent_tool_runtime(
    tenant_id: str,
    app_id: str,
    agent_tool: AgentToolEntity,
    user_id: str | None = None,
    invoke_from: InvokeFrom = InvokeFrom.DEBUGGER,
    variable_pool: VariablePool | None = None,
    allow_file_parameters: bool = False,
    use_default_for_missing_form_parameters: bool = False,
    execution_driver: WorkflowRunDriver | None = None,
    knowledge_retrieval: KnowledgeRetriever | None = None,
) -> Tool:
    """Bind the selected credential and restore the Agent's scoped runtime parameters.

    A missing runtime fails before the caller can execute a tool or use its credential configuration.
    """
    tool_entity = ToolManager.get_tool_runtime(
        provider_type=agent_tool.provider_type,
        provider_id=agent_tool.provider_id,
        tool_name=agent_tool.tool_name,
        tenant_id=tenant_id,
        user_id=user_id,
        invoke_from=invoke_from,
        tool_invoke_from=ToolInvokeFrom.AGENT,
        credential_id=agent_tool.credential_id,
        execution_driver=execution_driver,
        knowledge_retrieval=knowledge_retrieval,
    )
    parameters = tool_entity.get_merged_runtime_parameters()
    runtime_parameters = convert_tool_parameters(
        parameters,
        variable_pool,
        agent_tool.tool_parameters,
        typ="agent",
        allow_file_parameters=allow_file_parameters,
        use_default_for_missing_form_parameters=use_default_for_missing_form_parameters,
    )
    # decrypt runtime parameters
    encryption_manager = ToolParameterConfigurationManager(
        tenant_id=tenant_id,
        tool_runtime=tool_entity,
        provider_name=agent_tool.provider_id,
        provider_type=agent_tool.provider_type,
        identity_id=f"AGENT.{app_id}",
    )
    runtime_parameters = encryption_manager.decrypt_tool_parameters(runtime_parameters)
    if tool_entity.runtime is None or tool_entity.runtime.runtime_parameters is None:
        raise ValueError("runtime not found or runtime parameters not found")

    tool_entity.runtime.runtime_parameters.update(runtime_parameters)
    return tool_entity

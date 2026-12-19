"""Execute plugin callbacks into API-owned tools."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from sqlalchemy.orm import Session, sessionmaker

from core.callback_handler.workflow_tool_callback_handler import DifyWorkflowCallbackHandler
from core.tools.entities.tool_entities import ToolInvokeFrom, ToolInvokeMessage
from core.tools.tool_engine import ToolEngine
from core.tools.tool_manager import ToolManager
from core.tools.utils.message_transformer import ToolFileMessageTransformer
from enums.tool import ToolProviderType
from runtime_contracts.generation import InvokeFrom
from runtime_contracts.tools.parameters import ToolParameter
from services.knowledge.retrieval.retrieval import KnowledgeRetriever

if TYPE_CHECKING:
    from core.app.apps.workflow_app_runner import WorkflowRunDriver


class PluginToolInvocationService:
    """Invoke tools with execution dependencies bound by the composition root."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        execution_driver: WorkflowRunDriver,
        knowledge_retrieval: KnowledgeRetriever,
    ) -> None:
        """Bind the runtime and its session factory without opening a transaction."""
        self._sessions = session_factory
        self._execution_driver = execution_driver
        self._knowledge_retrieval = knowledge_retrieval

    @contextmanager
    def invoke_tool(
        self,
        *,
        tenant_id: str,
        user_id: str,
        tool_type: str,
        provider: str,
        tool_name: str,
        tool_parameters: dict[str, Any],
        credential_id: str | None = None,
    ) -> Generator[Generator[ToolInvokeMessage]]:
        """Prepare a tenant-bound invocation, committing after framing and closing before streaming.

        The runtime may commit intermediate work. A failed invocation or response
        setup rolls back outstanding changes when the session closes.
        """
        tool_runtime = ToolManager.get_tool_runtime(
            provider_type=ToolProviderType.value_of(tool_type),
            tenant_id=tenant_id,
            provider_id=provider,
            tool_name=tool_name,
            user_id=user_id,
            invoke_from=InvokeFrom.SERVICE_API,
            tool_invoke_from=ToolInvokeFrom.PLUGIN,
            credential_id=credential_id,
            execution_driver=self._execution_driver,
            knowledge_retrieval=self._knowledge_retrieval,
        )
        # Only FORM parameters belong to the tool's persistent runtime configuration.
        tool_runtime.runtime.runtime_parameters.update(
            {
                parameter.name: parameter.init_frontend_parameter(tool_parameters.get(parameter.name))
                for parameter in tool_runtime.get_merged_runtime_parameters()
                if parameter.form == ToolParameter.ToolParameterForm.FORM
            }
        )
        with self._sessions() as session:
            response = ToolEngine.generic_invoke(
                session, tool_runtime, tool_parameters, user_id, DifyWorkflowCallbackHandler(), workflow_call_depth=1
            )
            yield ToolFileMessageTransformer.transform_tool_invoke_messages(
                response, user_id=user_id, tenant_id=tenant_id
            )
            session.commit()

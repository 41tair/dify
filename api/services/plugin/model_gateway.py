"""Bind callback identities to the model runtime and short-lived usage log transactions."""

import tempfile
from collections.abc import Generator, Mapping

from sqlalchemy.orm import Session, sessionmaker

from core.credit_usage import CreditUsageCreatedBy
from core.entities.model_entities import ModelWithProviderEntity
from core.llm_generator.output_parser.structured_output import invoke_llm_with_structured_output
from core.model_context import get_credit_usage_metadata, with_credit_usage_created_by
from core.model_manager import ModelInstance, ModelManager
from core.plugin.impl.model_runtime_factory import create_plugin_provider_manager
from core.plugin.impl.plugin import PluginInstaller
from core.tools.entities.tool_entities import ToolProviderType
from core.tools.utils.model_invocation_utils import ModelInvocationUtils
from graphon.model_runtime.entities.llm_entities import (
    LLMResult,
    LLMResultChunkWithStructuredOutput,
    LLMResultWithStructuredOutput,
)
from graphon.model_runtime.entities.message_entities import PromptMessage
from graphon.model_runtime.entities.model_entities import ModelType
from models.provider_ids import ModelProviderID
from services.plugin.invocation_contracts import RequestInvokeLLMWithStructuredOutput


class PluginModelGateway:
    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        """Retain a session factory only. The model log writer opens its own short transactions."""
        self._sessions = session_factory

    @staticmethod
    def active_models(tenant_id: str, user_id: str, model_type: ModelType) -> list[ModelWithProviderEntity]:
        """Read active models for the admitted caller without fetching individual schemas."""
        manager = create_plugin_provider_manager(tenant_id=tenant_id, user_id=user_id)
        return manager.get_configurations(tenant_id).get_models(model_type=model_type, only_active=True)

    @staticmethod
    def installed_plugins(tenant_id: str) -> list[tuple[str, str]]:
        """Read installed package identities in the requested workspace."""
        return [(item.plugin_id, item.plugin_unique_identifier) for item in PluginInstaller().list_plugins(tenant_id)]

    @staticmethod
    def provider_id(value: str) -> str:
        """Canonicalize a requested or installed model provider using the runtime alias rules."""
        return str(ModelProviderID(value))

    @staticmethod
    def structured_output(
        model_instance: ModelInstance, payload: RequestInvokeLLMWithStructuredOutput
    ) -> LLMResultWithStructuredOutput | Generator[LLMResultChunkWithStructuredOutput]:
        """Resolve a schema before structured generation, raising for unsupported models."""
        model_schema = model_instance.model_type_instance.get_model_schema(payload.model, model_instance.credentials)

        if not model_schema:
            raise ValueError(f"Model schema not found for {payload.model}")

        return invoke_llm_with_structured_output(
            provider=payload.provider,
            model_schema=model_schema,
            model_instance=model_instance,
            prompt_messages=payload.prompt_messages,
            json_schema=payload.structured_output_schema,
            tools=payload.tools,
            stop=payload.stop,
            stream=True if payload.stream is None else payload.stream,
            model_parameters=payload.completion_params,
        )

    @staticmethod
    @with_credit_usage_created_by(CreditUsageCreatedBy.PLUGIN_API)
    def bind_model(
        *,
        tenant_id: str,
        user_id: str,
        provider: str,
        model_type: ModelType,
        model: str,
        request_metadata: Mapping[str, object] | None = None,
    ) -> ModelInstance:
        """Bind model and credit origin before deferred stream consumption."""
        # Bind explicit caller attribution before the decorator exits. Streaming
        # invocations settle quota later, outside this context manager's lifetime.
        metadata = {**(get_credit_usage_metadata() or {}), **(request_metadata or {})}
        return ModelManager.for_tenant(
            tenant_id=tenant_id, user_id=user_id, request_metadata=metadata
        ).get_model_instance(
            tenant_id=tenant_id,
            provider=provider,
            model_type=model_type,
            model=model,
        )

    @staticmethod
    def transcribe(model_instance: ModelInstance, audio: bytes) -> str:
        """Supply the provider a named MP3 and remove it on success or failure."""
        with tempfile.NamedTemporaryFile(suffix=".mp3", mode="wb", delete=True) as temp:
            temp.write(audio)
            temp.flush()
            temp.seek(0)
            return model_instance.invoke_speech2text(file=temp)

    @staticmethod
    def get_system_model_max_tokens(tenant_id: str, user_id: str) -> int:
        """Read the context limit for the admitted caller’s default model."""
        return ModelInvocationUtils.get_max_llm_context_tokens(tenant_id=tenant_id, user_id=user_id)

    @staticmethod
    def get_prompt_tokens(tenant_id: str, prompt_messages: list[PromptMessage], user_id: str) -> int:
        """Count the supplied messages against the same default model used for summaries."""
        return ModelInvocationUtils.calculate_tokens(
            tenant_id=tenant_id,
            prompt_messages=prompt_messages,
            user_id=user_id,
        )

    def invoke_system_model(
        self,
        user_id: str,
        tenant_id: str,
        prompt_messages: list[PromptMessage],
    ) -> LLMResult:
        """Invoke the tenant default with plugin attribution and record usage for the caller."""
        return ModelInvocationUtils.invoke(
            user_id=user_id,
            tenant_id=tenant_id,
            tool_type=ToolProviderType.PLUGIN,
            tool_name="plugin",
            prompt_messages=prompt_messages,
            caller_user_id=user_id,
            session_maker=self._sessions,
        )

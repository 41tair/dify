"""Plugin model selection, usage attribution, streaming and summary policy."""

from __future__ import annotations

from binascii import unhexlify
from collections.abc import Generator, Mapping
from contextlib import closing
from enum import Enum
from operator import itemgetter
from typing import TYPE_CHECKING, Any, Protocol

from pydantic import BaseModel

if TYPE_CHECKING:
    from core.model_manager import ModelInstance
    from runtime_contracts.model_entities import ModelWithProviderEntity

from graphon.model_runtime.entities.llm_entities import (
    LLMResult,
    LLMResultChunk,
    LLMResultChunkDelta,
    LLMResultChunkWithStructuredOutput,
    LLMResultWithStructuredOutput,
)
from graphon.model_runtime.entities.message_entities import (
    PromptMessage,
    SystemPromptMessage,
    UserPromptMessage,
)
from graphon.model_runtime.entities.model_entities import ModelPropertyKey, ModelType
from graphon.model_runtime.entities.rerank_entities import RerankResult
from graphon.model_runtime.entities.text_embedding_entities import EmbeddingResult
from runtime_contracts.audio_mime import get_model_audio_mime_type, inspect_audio_stream
from services.plugin.invocation_contracts import (
    BaseRequestInvokeModel,
    InvokableModelCatalogItem,
    InvokableModelCatalogPage,
    InvokableModelTokenLimits,
    RequestInvokeLLM,
    RequestInvokeLLMWithStructuredOutput,
    RequestInvokeModeration,
    RequestInvokeMultimodalEmbedding,
    RequestInvokeRerank,
    RequestInvokeSpeech2Text,
    RequestInvokeSummary,
    RequestInvokeTextEmbedding,
    RequestInvokeTTS,
    RequestListModels,
)


def _json_compatible(value: Any) -> Any:
    """Convert model-runtime metadata into stable JSON-compatible values."""
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return {str(_json_compatible(key)): _json_compatible(child) for key, child in value.items()}
    if isinstance(value, list | tuple | set):
        return [_json_compatible(child) for child in value]
    return value


def _stream_chunks[Chunk: LLMResultChunk](response: Generator[Chunk]) -> Generator[Chunk]:
    """Omit prompt history on each chunk and close the provider on exhaustion, error or cancellation."""
    with closing(response):
        for chunk in response:
            chunk.prompt_messages = []
            yield chunk


class PluginModelRuntime(Protocol):
    """Resolve models and package metadata under the admitted tenant, without retaining a transaction."""

    def bind_model(
        self,
        *,
        tenant_id: str,
        user_id: str,
        provider: str,
        model_type: ModelType,
        model: str,
        request_metadata: Mapping[str, object] | None = None,
    ) -> ModelInstance: ...

    def active_models(self, tenant_id: str, user_id: str, model_type: ModelType) -> list[ModelWithProviderEntity]: ...
    def installed_plugins(self, tenant_id: str) -> list[tuple[str, str]]: ...
    def provider_id(self, value: str) -> str: ...
    def structured_output(
        self, model_instance: ModelInstance, payload: RequestInvokeLLMWithStructuredOutput
    ) -> LLMResultWithStructuredOutput | Generator[LLMResultChunkWithStructuredOutput]: ...
    def transcribe(self, model_instance: ModelInstance, audio: bytes) -> str: ...
    def get_system_model_max_tokens(self, tenant_id: str, user_id: str) -> int: ...
    def get_prompt_tokens(self, tenant_id: str, prompt_messages: list[PromptMessage], user_id: str) -> int: ...
    def invoke_system_model(self, user_id: str, tenant_id: str, prompt_messages: list[PromptMessage]) -> LLMResult: ...


class PluginModelInvocationService:
    """Keep model selection, usage attribution and streaming scoped to the admitted caller."""

    def __init__(self, runtime: PluginModelRuntime) -> None:
        """Receive a stateless runtime and bind each model only for its own request."""
        self._runtime = runtime

    def _bind_model(self, user_id: str, tenant_id: str, payload: BaseRequestInvokeModel) -> ModelInstance:
        """Bind only the admitted principal and the validated credit attributes to this invocation."""
        return self._runtime.bind_model(
            tenant_id=tenant_id,
            user_id=user_id,
            provider=payload.provider,
            model_type=payload.model_type,
            model=payload.model,
            request_metadata=payload.credit_usage_metadata,
        )

    def _model_token_limits(
        self, *, tenant_id: str, user_id: str, provider: str, model: str
    ) -> InvokableModelTokenLimits | None:
        """Resolve the selected model only; listing a catalog must not cause N schema RPCs.

        Custom-model settings (including the configured max-token rule) are resolved by the same
        tenant-bound runtime as invocation. Never infer an output maximum from a rule's default.
        """
        instance = self._runtime.bind_model(
            tenant_id=tenant_id, user_id=user_id, provider=provider, model_type=ModelType.LLM, model=model
        )
        schema = instance.get_model_schema()
        if schema is None:
            return None

        def positive_limit(value: Any) -> int | None:
            if isinstance(value, bool) or not isinstance(value, int | float):
                return None
            if not 0 < value <= 1_000_000_000 or value != int(value):
                return None
            return int(value)

        output_rules = [
            rule
            for rule in schema.parameter_rules
            if rule.name in {"max_tokens", "max_output_tokens", "max_completion_tokens", "maxtoken"}
            or rule.use_template == "max_tokens"
        ]
        bounded_rules = [(rule, positive_limit(rule.max)) for rule in output_rules]
        bounded_rules = [(rule, limit) for rule, limit in bounded_rules if limit is not None]
        # Multiple declared aliases must not let the caller bypass the tighter bound.
        selected = min(bounded_rules, key=itemgetter(1)) if bounded_rules else None
        return InvokableModelTokenLimits(
            context_tokens=positive_limit(schema.model_properties.get(ModelPropertyKey.CONTEXT_SIZE)),
            max_output_tokens=selected[1] if selected else None,
            output_parameter=selected[0].name if selected else None,
        )

    def invoke_llm(self, user_id: str, tenant_id: str, payload: RequestInvokeLLM) -> Generator[LLMResultChunk]:
        """Bind credit metadata eagerly and emit only response chunks, closing the upstream stream on exit."""
        model_instance = self._bind_model(user_id, tenant_id, payload)

        response = model_instance.invoke_llm(
            prompt_messages=payload.prompt_messages,
            model_parameters=payload.completion_params,
            tools=payload.tools,
            stop=payload.stop,
            stream=True if payload.stream is None else payload.stream,
        )

        if isinstance(response, Generator):
            return _stream_chunks(response)

        def handle_non_streaming(response: LLMResult) -> Generator[LLMResultChunk]:
            yield LLMResultChunk(
                model=response.model,
                prompt_messages=[],
                system_fingerprint=response.system_fingerprint,
                delta=LLMResultChunkDelta(
                    index=0,
                    message=response.message,
                    usage=response.usage,
                    finish_reason="",
                ),
            )

        return handle_non_streaming(response)

    def invoke_llm_with_structured_output(
        self, user_id: str, tenant_id: str, payload: RequestInvokeLLMWithStructuredOutput
    ) -> Generator[LLMResultChunkWithStructuredOutput]:
        """Keep structured fields when wrapping a single response or streaming chunks."""
        model_instance = self._bind_model(user_id, tenant_id, payload)

        response = self._runtime.structured_output(model_instance, payload)

        if isinstance(response, Generator):
            return _stream_chunks(response)

        def handle_non_streaming(
            response: LLMResultWithStructuredOutput,
        ) -> Generator[LLMResultChunkWithStructuredOutput]:
            yield LLMResultChunkWithStructuredOutput(
                model=response.model,
                prompt_messages=[],
                system_fingerprint=response.system_fingerprint,
                structured_output=response.structured_output,
                delta=LLMResultChunkDelta(
                    index=0,
                    message=response.message,
                    usage=response.usage,
                    finish_reason="",
                ),
            )

        return handle_non_streaming(response)

    def invoke_text_embedding(
        self, user_id: str, tenant_id: str, payload: RequestInvokeTextEmbedding
    ) -> EmbeddingResult:
        """Embed validated texts under the caller’s credit attribution."""
        model_instance = self._bind_model(user_id, tenant_id, payload)

        return model_instance.invoke_text_embedding(texts=payload.texts, input_type=payload.input_type)

    def invoke_multimodal_embedding(
        self,
        user_id: str,
        tenant_id: str,
        payload: RequestInvokeMultimodalEmbedding,
    ) -> EmbeddingResult:
        """Invoke multimodal embedding through the tenant-bound model instance."""
        model_instance = self._bind_model(user_id, tenant_id, payload)

        return model_instance.invoke_multimodal_embedding(
            multimodel_documents=[document.model_dump(exclude_none=True) for document in payload.documents],
            input_type=payload.input_type,
        )

    def invoke_rerank(self, user_id: str, tenant_id: str, payload: RequestInvokeRerank) -> RerankResult:
        """Pass optional ranking limits through unchanged."""
        model_instance = self._bind_model(user_id, tenant_id, payload)

        return model_instance.invoke_rerank(
            query=payload.query,
            docs=payload.docs,
            score_threshold=payload.score_threshold,
            top_n=payload.top_n,
        )

    def list_models(
        self,
        tenant_id: str,
        user_id: str,
        payload: RequestListModels,
    ) -> InvokableModelCatalogPage:
        """List only models that are active for the tenant's Dify configuration."""
        active_models = self._runtime.active_models(tenant_id, user_id, payload.model_type)
        installed_identities: dict[str, str] = {}
        for plugin_id, identifier in self._runtime.installed_plugins(tenant_id):
            existing = installed_identities.get(plugin_id)
            if existing is not None and existing != identifier:
                raise ValueError(f"Ambiguous installed identity for model plugin {plugin_id}")
            installed_identities[plugin_id] = identifier

        requested_provider = self._runtime.provider_id(payload.provider) if payload.provider else None
        matched_models = [
            model
            for model in active_models
            if (requested_provider is None or model.provider.provider == requested_provider)
            and (payload.model is None or model.model == payload.model)
        ]
        matched_models.sort(key=lambda model: (model.provider.provider, model.model))

        page_models = matched_models[payload.offset : payload.offset + payload.limit]
        items: list[InvokableModelCatalogItem] = []
        for model in page_models:
            plugin_id, provider_name = self._runtime.provider_id(model.provider.provider).rsplit("/", 1)
            unique_identifier = installed_identities.get(plugin_id)
            if unique_identifier is None:
                raise ValueError(f"Installed identity not found for active model plugin {plugin_id}")
            items.append(
                InvokableModelCatalogItem(
                    plugin_id=plugin_id,
                    plugin_unique_identifier=unique_identifier,
                    provider=provider_name,
                    model=model.model,
                    model_type=model.model_type,
                    capabilities={
                        "deprecated": model.deprecated,
                        "features": _json_compatible(model.features or []),
                        "fetchFrom": _json_compatible(model.fetch_from),
                        "modelProperties": _json_compatible(model.model_properties),
                        "modelType": model.model_type.value,
                        "status": _json_compatible(model.status),
                    },
                    token_limits=self._model_token_limits(
                        tenant_id=tenant_id,
                        user_id=user_id,
                        provider=model.provider.provider,
                        model=model.model,
                    )
                    if payload.model and model.model_type == ModelType.LLM
                    else None,
                )
            )

        next_offset = payload.offset + len(page_models)
        return InvokableModelCatalogPage(
            items=items,
            next_offset=next_offset if next_offset < len(matched_models) else None,
        )

    def invoke_tts(self, user_id: str, tenant_id: str, payload: RequestInvokeTTS) -> Generator[dict[str, str]]:
        """Defer audio generation and MIME verification until the stream is consumed."""
        model_instance = self._bind_model(user_id, tenant_id, payload)

        def handle() -> Generator[dict[str, str]]:
            response = model_instance.invoke_tts(content_text=payload.content_text, voice=payload.voice)
            audio_stream, mime_type = inspect_audio_stream(response, get_model_audio_mime_type(model_instance))
            with closing(audio_stream):
                for chunk in audio_stream:
                    yield {"result": chunk.hex(), "mime_type": mime_type}

        return handle()

    def invoke_speech2text(self, user_id: str, tenant_id: str, payload: RequestInvokeSpeech2Text) -> dict[str, str]:
        """Decode the inner hex payload before handing audio to the bound runtime."""
        model_instance = self._bind_model(user_id, tenant_id, payload)

        return {"result": self._runtime.transcribe(model_instance, unhexlify(payload.file))}

    def invoke_moderation(self, user_id: str, tenant_id: str, payload: RequestInvokeModeration) -> dict[str, bool]:
        """Return the bound model’s moderation decision in the daemon format."""
        model_instance = self._bind_model(user_id, tenant_id, payload)

        response = model_instance.invoke_moderation(text=payload.text)

        return {
            "result": response,
        }

    def invoke_summary(self, user_id: str, tenant_id: str, payload: RequestInvokeSummary) -> str:
        """Return short text unchanged or recursively summarize within the same caller's model budget."""
        max_tokens = self._runtime.get_system_model_max_tokens(tenant_id=tenant_id, user_id=user_id)
        content = payload.text

        summary_prompt = """You are a professional language researcher, you are interested in the language
and you can quickly aimed at the main point of an webpage and reproduce it in your own words but
retain the original meaning and keep the key points.
however, the text you got is too long, what you got is possible a part of the text.
Please summarize the text you got.

Here is the extra instruction you need to follow:
<extra_instruction>
{payload.instruction}
</extra_instruction>
"""

        if (
            self._runtime.get_prompt_tokens(
                tenant_id=tenant_id,
                prompt_messages=[UserPromptMessage(content=content)],
                user_id=user_id,
            )
            < max_tokens * 0.6
        ):
            return content

        def get_prompt_tokens(content: str) -> int:
            return self._runtime.get_prompt_tokens(
                tenant_id=tenant_id,
                prompt_messages=[
                    SystemPromptMessage(content=summary_prompt.replace("{payload.instruction}", payload.instruction)),
                    UserPromptMessage(content=content),
                ],
                user_id=user_id,
            )

        def summarize(content: str) -> str:
            summary = self._runtime.invoke_system_model(
                user_id=user_id,
                tenant_id=tenant_id,
                prompt_messages=[
                    SystemPromptMessage(content=summary_prompt.replace("{payload.instruction}", payload.instruction)),
                    UserPromptMessage(content=content),
                ],
            )

            assert isinstance(summary.message.content, str)
            return summary.message.content

        new_lines: list[str] = []
        for line in (part for part in content.split("\n") if part.strip()):
            if len(line) < max_tokens * 0.5:
                new_lines.append(line)
            elif get_prompt_tokens(line) > max_tokens * 0.7:
                while get_prompt_tokens(line) > max_tokens * 0.7:
                    new_lines.append(line[: int(max_tokens * 0.5)])
                    line = line[int(max_tokens * 0.5) :]
                new_lines.append(line)
            else:
                new_lines.append(line)

        # merge lines into messages with max tokens
        messages: list[str] = []
        for line in new_lines:
            if len(messages) == 0:
                messages.append(line)
            else:
                if len(messages[-1]) + len(line) < max_tokens * 0.5:
                    messages[-1] += line
                elif get_prompt_tokens(messages[-1] + line) > max_tokens * 0.7:
                    messages.append(line)
                else:
                    messages[-1] += line

        result = "\n".join(summarize(message) for message in messages)

        if (
            self._runtime.get_prompt_tokens(
                tenant_id=tenant_id,
                prompt_messages=[UserPromptMessage(content=result)],
                user_id=user_id,
            )
            > max_tokens * 0.7
        ):
            return self.invoke_summary(
                user_id=user_id,
                tenant_id=tenant_id,
                payload=RequestInvokeSummary(text=result, instruction=payload.instruction),
            )

        return result

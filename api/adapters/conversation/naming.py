"""Prepare a conversation-title model separately from its invocation."""

import json
from typing import override

import json_repair
from dify_trace_sdk.emitter import TraceScope
from dify_trace_sdk.events import ConversationNamed

from adapters.conversation.model_session import isolated_model_session, release_model_session
from core.app.entities.app_invoke_entities import get_credit_usage_app_type
from core.credit_usage import CreditUsageCreatedBy
from core.model_context import use_credit_usage_metadata, with_credit_usage_created_by
from core.model_manager import ModelInstance, ModelManager
from graphon.model_runtime.entities.llm_entities import LLMResult
from graphon.model_runtime.entities.message_entities import PromptMessage, UserPromptMessage
from graphon.model_runtime.entities.model_entities import ModelType
from libs.datetime_utils import measure_time
from services.conversation_name_service import ConversationNameGenerator
from services.tracing.scopes import UNCORRELATED, TraceScopes

CONVERSATION_TITLE_PROMPT = """You are asked to generate a concise chat title by decomposing the user’s input into two parts: “Intention” and “Subject”.

1. Detect Input Language
Automatically identify the language of the user’s input (e.g. English, Chinese, Italian, Español, Arabic, Japanese, French, and etc.).

2. Generate Title
- Combine Intention + Subject into a single, as-short-as-possible phrase.
- The title must be natural, friendly, and in the same language as the input.
- If the input is a direct question to the model, you may add an emoji at the end.

3. Output Format
Return **only** a valid JSON object with these exact keys and no additional text:
{
  "Language Type": "<Detected language>",
  "Your Reasoning": "<Brief explanation in that language>",
  "Your Output": "<Intention + Subject>"
}

User Input:
"""  # noqa: E501


@with_credit_usage_created_by(CreditUsageCreatedBy.CONVERSATION_NAME)
def generate_conversation_name(
    tenant_id: str,
    query: str,
    conversation_id: str | None = None,
    message_id: str | None = None,
    *,
    model_instance: ModelInstance | None = None,
    trace_scope: TraceScope | None,
) -> str:
    """Generate with a resolved model, or resolve it for legacy background callers.

    Passing a model lets the caller close its preparation session before invocation.
    ``None`` retains inline resolution for the first-message naming worker.
    """
    prompt = CONVERSATION_TITLE_PROMPT

    if len(query) > 2000:
        query = query[:300] + "...[TRUNCATED]..." + query[-300:]

    query = query.replace("\n", " ")

    prompt += query + "\n"

    if model_instance is None:
        model_manager = ModelManager.for_tenant(tenant_id=tenant_id)
        model_instance = model_manager.get_default_model_instance(
            tenant_id=tenant_id,
            model_type=ModelType.LLM,
        )
        release_model_session()
    prompts: list[PromptMessage] = [UserPromptMessage(content=prompt)]

    with measure_time() as timer:
        response: LLMResult = model_instance.invoke_llm(
            prompt_messages=list(prompts), model_parameters={"max_tokens": 500, "temperature": 1}, stream=False
        )
    answer = response.message.get_text_content()
    if not answer.strip():
        answer = query
    else:
        try:
            result_dict = json.loads(answer)
        except json.JSONDecodeError:
            result_dict = json_repair.loads(answer)

        if not isinstance(result_dict, dict):
            answer = query
        else:
            output = result_dict.get("Your Output")
            answer = output.strip() if isinstance(output, str) and output.strip() else query

    name = answer.strip()

    if len(name) > 75:
        name = name[:75] + "..."

    if trace_scope is not None:
        trace_scope.emit(
            ConversationNamed(
                conversation_id=conversation_id,
                message_id=message_id,
                inputs=prompt,
                name=name,
                started_at=timer.started_at,
                ended_at=timer.ended_at,
            )
        )

    return name


class DefaultModelConversationNameGenerator(ConversationNameGenerator):
    """Name conversations with the workspace's default model and report each naming to its app's trace."""

    def __init__(self, *, trace_scopes: TraceScopes) -> None:
        self._trace_scopes = trace_scopes

    @override
    def __call__(self, *, tenant_id: str, app_id: str, conversation_id: str, query: str, app_mode: str) -> str:
        """Release model-preparation sessions before LLM I/O, preserving the caller's session."""
        # Provider resolution may commit; own its scope so it cannot affect the caller.
        with (
            isolated_model_session(),
            use_credit_usage_metadata(
                {"app_type": get_credit_usage_app_type(app_mode), "created_by": CreditUsageCreatedBy.CONVERSATION_NAME}
            ),
        ):
            model = ModelManager.for_tenant(tenant_id=tenant_id).get_default_model_instance(
                tenant_id=tenant_id, model_type=ModelType.LLM
            )
            release_model_session()
            return generate_conversation_name(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                query=query,
                model_instance=model,
                trace_scope=self._trace_scopes.for_app(
                    tenant_id=tenant_id, app_id=app_id, user_id=None, correlation=UNCORRELATED
                ),
            )

import binascii

import pytest
from pydantic import ValidationError

from graphon.model_runtime.entities.message_entities import (
    AssistantPromptMessage,
    SystemPromptMessage,
    ToolPromptMessage,
    UserPromptMessage,
)
from services.plugin.invocation_contracts import RequestInvokeLLM, RequestInvokeSpeech2Text


def test_request_invoke_llm_converts_prompt_messages() -> None:
    payload = RequestInvokeLLM.model_validate(
        {
            "provider": "openai",
            "model": "gpt-4",
            "mode": "chat",
            "prompt_messages": [
                {"role": "user", "content": "u"},
                {"role": "assistant", "content": "a"},
                {"role": "system", "content": "s"},
                {"role": "tool", "content": "t", "tool_call_id": "call-1"},
            ],
        }
    )

    assert isinstance(payload.prompt_messages[0], UserPromptMessage)
    assert isinstance(payload.prompt_messages[1], AssistantPromptMessage)
    assert isinstance(payload.prompt_messages[2], SystemPromptMessage)
    assert isinstance(payload.prompt_messages[3], ToolPromptMessage)


def test_request_invoke_llm_prompt_messages_must_be_list() -> None:
    with pytest.raises(ValidationError):
        RequestInvokeLLM.model_validate(
            {"provider": "openai", "model": "gpt-4", "mode": "chat", "prompt_messages": "invalid"}
        )


def test_request_invoke_speech2text_hex_conversion_and_error() -> None:
    payload = RequestInvokeSpeech2Text.model_validate(
        {"provider": "openai", "model": "m", "file": binascii.hexlify(b"abc").decode()}
    )
    assert payload.file == b"abc"
    with pytest.raises(ValidationError):
        RequestInvokeSpeech2Text.model_validate({"provider": "openai", "model": "m", "file": b"abc"})

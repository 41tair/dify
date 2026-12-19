"""Dataset QA generation remains independent of Console creation."""

from unittest.mock import patch

import pytest

from core.llm_generator.llm_generator import LLMGenerator
from graphon.model_runtime.entities.llm_entities import LLMResult, LLMUsage
from graphon.model_runtime.entities.message_entities import AssistantPromptMessage


@pytest.mark.parametrize("valid", [True, False])
def test_generate_qa_document(valid: bool) -> None:
    """Accept only a blocking result and keep the generated document text."""
    with patch("core.llm_generator.llm_generator.ModelManager.for_tenant") as manager:
        model = manager.return_value.get_default_model_instance.return_value
        model.invoke_llm.return_value = (
            LLMResult(
                model="test-model",
                message=AssistantPromptMessage(content=" QA Document Content "),
                usage=LLMUsage.empty_usage(),
            )
            if valid
            else "bad"
        )
        if valid:
            assert LLMGenerator.generate_qa_document("tenant_id", "query", "English") == "QA Document Content"
        else:
            with pytest.raises(TypeError, match="Expected LLMResult when stream=False"):
                LLMGenerator.generate_qa_document("tenant_id", "query", "English")

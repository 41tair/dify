"""Workflow variable values preserve their model selection across editor and runtime boundaries."""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from graphon.nodes.llm.entities import LLMMode
from graphon.variables.variables import ObjectVariable


class LLMModelSelection(BaseModel):
    """The shared model configuration stored by an LLM environment variable."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    provider: str = Field(min_length=1)
    name: str = Field(min_length=1)
    mode: LLMMode
    completion_params: dict[str, Any] | None = None


class LLMEnvironmentVariable(ObjectVariable):
    """An object variable with a strictly validated LLM model-selection value."""

    @field_validator("value", mode="before")
    @classmethod
    def validate_model_selection(cls, value: object) -> dict[str, Any]:
        return LLMModelSelection.model_validate(value).model_dump(mode="json", exclude_none=True)

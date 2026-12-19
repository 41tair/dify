"""Tool API descriptions shared by Console, OpenAPI and provider catalogues."""

from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, Field

from runtime_contracts.i18n import I18nObject
from runtime_contracts.tools.parameters import ToolParameter


class ToolApiEntity(BaseModel):
    author: str
    name: str  # identifier
    label: I18nObject  # label
    description: I18nObject
    parameters: list[ToolParameter] | None = None
    labels: list[str] = Field(default_factory=list)
    output_schema: Mapping[str, object] = Field(default_factory=dict)


ToolProviderTypeApiLiteral = Literal["builtin", "api", "workflow", "mcp"] | None

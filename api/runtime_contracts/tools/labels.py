"""Localized labels and icon values used in tool listings and app configuration."""

from pydantic import BaseModel, Field, TypeAdapter
from typing_extensions import TypedDict

from runtime_contracts.i18n import I18nObject


class EmojiIconDict(TypedDict):
    background: str
    content: str


emoji_icon_adapter: TypeAdapter[EmojiIconDict] = TypeAdapter(EmojiIconDict)


class ToolLabel(BaseModel):
    """
    Tool label
    """

    name: str = Field(..., description="The name of the tool")
    label: I18nObject = Field(..., description="The label of the tool")
    icon: str = Field(..., description="The icon of the tool")

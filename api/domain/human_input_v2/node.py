import typing
from collections.abc import Sequence
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator

from domain.human_input.enums import TimeoutUnit
from domain.human_input.node import (
    FormInputConfig,
    UserActionConfig,
    extract_output_variable_names,
    validate_unique_action_ids,
    validate_unique_input_names,
)
from domain.human_input_v2.entities import DebugChannel
from domain.human_input_v2.recipients import RecipientConfig
from graphon.entities.base_node_data import BaseNodeData


class MessageTemplateConfig(BaseModel):
    subject: str
    body: str

    @classmethod
    def default_template(cls) -> Self:
        """Return a fresh standard template for node creation and legacy migration."""
        return cls(
            subject="Action required",
            body=(
                "A request is waiting for your review. Please review the details and submit your decision to continue. "
                "Review and respond: {{#url#}}"
            ),
        )


class DebugModeConfig(BaseModel):
    enabled: bool = False
    channels: Sequence[DebugChannel]


HUMAN_INPUT_NODE_TYPE: typing.Final[Literal["human-input"]] = "human-input"
HUMAN_INPUT_V2_VERSION: typing.Final = "2"


def _version_validator(version: str) -> str:
    if version != HUMAN_INPUT_V2_VERSION:
        raise ValueError(f"Human Input v2 requires version='{HUMAN_INPUT_V2_VERSION}'")
    return version


class HumanInputNodeData(BaseNodeData):
    """Human Input node data."""

    model_config = ConfigDict(extra="ignore", frozen=True, strict=True, validate_default=True)

    # BaseNodeData exposes the discriminator as a class variable, while the
    # concrete Pydantic model must validate and serialize an exact wire value.
    type: Literal["human-input"] = HUMAN_INPUT_NODE_TYPE  # pyrefly: ignore[bad-override]
    title: str = ""  # pyrefly: ignore[bad-override]
    version: Annotated[str, AfterValidator(_version_validator)] = HUMAN_INPUT_V2_VERSION  # pyrefly: ignore[bad-override]

    recipients_spec: list[RecipientConfig]

    message_template: MessageTemplateConfig
    debug_mode: DebugModeConfig

    form_content: str = ""
    inputs: list[FormInputConfig] = Field(default_factory=list[FormInputConfig])
    user_actions: list[UserActionConfig] = Field(default_factory=list[UserActionConfig])
    timeout: int = 36
    timeout_unit: TimeoutUnit = Field(default=TimeoutUnit.HOUR, strict=False)

    @field_validator("inputs")
    @classmethod
    def _validate_inputs(cls, inputs: list[FormInputConfig]) -> list[FormInputConfig]:
        validate_unique_input_names(inputs)
        return inputs

    @field_validator("user_actions")
    @classmethod
    def _validate_user_actions(cls, user_actions: list[UserActionConfig]) -> list[UserActionConfig]:
        validate_unique_action_ids(user_actions)
        return user_actions

    def output_variable_names(self) -> tuple[str, ...]:
        return extract_output_variable_names(self.form_content)

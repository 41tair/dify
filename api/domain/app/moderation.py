"""Normalize stored app moderation settings without loading a provider."""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter


class SensitiveWordAvoidanceEntity(BaseModel):
    """
    Sensitive Word Avoidance Entity.
    """

    type: str
    config: dict[str, Any] = Field(default_factory=dict)


class SensitiveWordAvoidanceDisabledConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: Literal[False] = False


class SensitiveWordAvoidanceKeywordsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: Literal[True] = True
    type: Literal["keywords"]
    config: dict[str, Any] = Field(default_factory=dict)


class SensitiveWordAvoidanceOpenAIConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: Literal[True] = True
    type: Literal["openai_moderation"]
    config: dict[str, Any] = Field(default_factory=dict)


class SensitiveWordAvoidanceAPIConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: Literal[True] = True
    type: Literal["api"]
    config: dict[str, Any] = Field(default_factory=dict)


EnabledSensitiveWordAvoidanceConfig = Annotated[
    SensitiveWordAvoidanceKeywordsConfig | SensitiveWordAvoidanceOpenAIConfig | SensitiveWordAvoidanceAPIConfig,
    Field(discriminator="type"),
]

SensitiveWordAvoidanceConfig = Annotated[
    SensitiveWordAvoidanceDisabledConfig | EnabledSensitiveWordAvoidanceConfig,
    Field(discriminator="enabled"),
]

_sensitive_word_avoidance_adapter: TypeAdapter[SensitiveWordAvoidanceConfig] = TypeAdapter(SensitiveWordAvoidanceConfig)


def _normalize_raw(raw: Any) -> Any:
    if isinstance(raw, dict):
        enabled = raw.get("enabled")
        if enabled is None:
            raw = {**raw, "enabled": False}
        elif enabled is True:
            if raw.get("config") is None:
                raw = {**raw, "config": {}}
        else:
            # enabled is False or any falsy value —
            # drop extra fields (type, config) so they don't
            # violate SensitiveWordAvoidanceDisabledConfig.extra="forbid"
            raw = {"enabled": False}
    return raw


def parse_moderation_config(raw: object) -> SensitiveWordAvoidanceConfig:
    """Accept legacy disabled values and validate the selected provider's configuration shape."""
    raw = raw or {"enabled": False}
    if not isinstance(raw, dict):
        raise ValueError("sensitive_word_avoidance must be of dict type")
    return _sensitive_word_avoidance_adapter.validate_python(_normalize_raw(raw))

"""Detached values for Classic Console model configuration."""

from dataclasses import dataclass, field

from enums.app import AppMode

MODEL_CONFIG_MODES = (AppMode.AGENT_CHAT, AppMode.CHAT, AppMode.COMPLETION)


@dataclass(frozen=True, slots=True)
class ModelConfigSource:
    """An original row may be missing. A stored row with no Agent settings has an empty object instead."""

    mode: AppMode
    config_id: str | None
    agent_mode: str | None = field(repr=False)

"""Resolve moderation validators for app settings and model invocations."""

from collections.abc import Mapping
from typing import Any, Protocol, cast

from domain.app.moderation import (
    SensitiveWordAvoidanceDisabledConfig,
    SensitiveWordAvoidanceEntity,
    parse_moderation_config,
)
from extensions.ext_code_based_extension import code_based_extension
from runtime_contracts.code_based_extension import ExtensionModule


class _ModerationProvider(Protocol):
    @classmethod
    def validate_config(cls, tenant_id: str, config: dict[str, Any]) -> None: ...


def validate_moderation_config(name: str, tenant_id: str, config: dict[str, Any]) -> None:
    """Validate the selected extension's settings for the active workspace."""
    provider = code_based_extension.extension_class(ExtensionModule.MODERATION, name)
    cast(type[_ModerationProvider], provider).validate_config(tenant_id, config)


class SensitiveWordAvoidanceConfigManager:
    @classmethod
    def convert(cls, config: Mapping[str, Any]) -> SensitiveWordAvoidanceEntity | None:
        sensitive_word_avoidance_dict = config.get("sensitive_word_avoidance")
        if not sensitive_word_avoidance_dict:
            return None

        if sensitive_word_avoidance_dict.get("enabled"):
            return SensitiveWordAvoidanceEntity(
                type=sensitive_word_avoidance_dict.get("type"),
                config=sensitive_word_avoidance_dict.get("config", {}),
            )
        else:
            return None

    @classmethod
    def validate_and_set_defaults(
        cls, tenant_id: str, config: dict[str, Any], only_structure_validate: bool = False
    ) -> tuple[dict[str, Any], list[str]]:
        validated = parse_moderation_config(config.get("sensitive_word_avoidance"))
        if not only_structure_validate and not isinstance(validated, SensitiveWordAvoidanceDisabledConfig):
            validate_moderation_config(name=validated.type, tenant_id=tenant_id, config=validated.config)
        config["sensitive_word_avoidance"] = validated.model_dump()
        return config, ["sensitive_word_avoidance"]

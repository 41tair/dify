"""Validation of published more-like-this settings, independent of generation and storage."""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class MoreLikeThisConfig(BaseModel):
    enabled: bool = False
    model_config = ConfigDict(extra="allow")


class AppConfigModel(BaseModel):
    more_like_this: MoreLikeThisConfig = Field(default_factory=MoreLikeThisConfig)
    model_config = ConfigDict(extra="allow")


class MoreLikeThisConfigManager:
    @classmethod
    def convert(cls, config: dict[str, Any]) -> bool:
        """Return the published feature flag after applying the same validation as configuration writes."""
        validated_config, _ = cls.validate_and_set_defaults(config)
        return AppConfigModel.model_validate(validated_config).more_like_this.enabled

    @classmethod
    def validate_and_set_defaults(cls, config: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        """Preserve unrelated settings, default a missing flag to disabled and reject malformed values."""
        try:
            return AppConfigModel.model_validate(config).model_dump(), ["more_like_this"]
        except ValidationError as caught_error:
            raise ValueError(
                "more_like_this must be of dict type and enabled in more_like_this must be of boolean type"
            ) from caught_error

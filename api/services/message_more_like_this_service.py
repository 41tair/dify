"""Regenerate an owned completion using its historical configuration.

HTTP callers admit the app and actor. This service checks the current feature
setting before loading the historical model configuration, then releases all
query sessions before the generator restores files or resolves a model.
"""

import json
from copy import deepcopy
from typing import Protocol

from pydantic import JsonValue

from services.entities.message_entities import MessageActor, MoreLikeThisResponse, MoreLikeThisSource
from services.errors.app import MoreLikeThisDisabledError
from services.errors.app_model_config import AppModelConfigBrokenError
from services.errors.message import MoreLikeThisConfigNotFoundError


class MoreLikeThisRepository(Protocol):
    def get_more_like_this_source(
        self,
        *,
        app_id: str,
        app_owner_tenant_id: str,
        actor: MessageActor,
        message_id: str,
    ) -> MoreLikeThisSource: ...

    def get_more_like_this_model_config(
        self, *, app_id: str, app_owner_tenant_id: str, model_config_id: str
    ) -> dict[str, JsonValue] | None:
        """Return the app-owned historical configuration, or None when unavailable."""
        ...


class MoreLikeThisGenerator(Protocol):
    def generate(
        self,
        *,
        source: MoreLikeThisSource,
        actor: MessageActor,
        model_config: dict[str, JsonValue],
        streaming: bool,
    ) -> MoreLikeThisResponse: ...


class MessageMoreLikeThisService:
    def __init__(self, *, repository: MoreLikeThisRepository, generator: MoreLikeThisGenerator) -> None:
        self._repository: MoreLikeThisRepository = repository
        self._generator: MoreLikeThisGenerator = generator

    def generate(
        self,
        *,
        app_id: str,
        app_owner_tenant_id: str,
        actor: MessageActor,
        message_id: str,
        streaming: bool,
    ) -> MoreLikeThisResponse:
        source = self._repository.get_more_like_this_source(
            app_id=app_id,
            app_owner_tenant_id=app_owner_tenant_id,
            actor=actor,
            message_id=message_id,
        )
        feature = source.current_feature_config
        if not feature:
            raise MoreLikeThisDisabledError()
        try:
            feature_config: JsonValue = json.loads(feature)
        except json.JSONDecodeError as error:
            raise AppModelConfigBrokenError(
                f"App {app_id}, message {message_id}: current more_like_this configuration is not valid JSON"
            ) from error
        if not isinstance(feature_config, dict):
            raise AppModelConfigBrokenError(
                f"App {app_id}, message {message_id}: current more_like_this configuration must be an object"
            )
        if feature_config.get("enabled", False) is False:
            raise MoreLikeThisDisabledError()

        if source.historical_model_config_id is None:
            raise MoreLikeThisConfigNotFoundError(f"Historical model configuration for message {message_id} is missing")
        model_config = self._repository.get_more_like_this_model_config(
            app_id=source.app_id,
            app_owner_tenant_id=source.tenant_id,
            model_config_id=source.historical_model_config_id,
        )
        if model_config is None:
            raise MoreLikeThisConfigNotFoundError(f"Historical model configuration for message {message_id} is missing")

        # Regeneration changes only sampling temperature, keeping the historical
        # model, prompt and inputs independent of the app's current configuration.
        model_config = deepcopy(model_config)
        model = model_config.get("model")
        if not isinstance(model, dict) or not model:
            raise AppModelConfigBrokenError(
                f"App {app_id}, message {message_id}, configuration {source.historical_model_config_id}: "
                "historical configuration must contain a model object"
            )
        parameters = model.get("completion_params", {})
        if not isinstance(parameters, dict):
            raise AppModelConfigBrokenError(
                f"App {app_id}, message {message_id}, configuration {source.historical_model_config_id}: "
                "historical model.completion_params must be an object"
            )
        parameters["temperature"] = 0.9
        model["completion_params"] = parameters
        return self._generator.generate(source=source, actor=actor, model_config=model_config, streaming=streaming)

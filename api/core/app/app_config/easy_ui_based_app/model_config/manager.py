from core.app.app_config.entities import ModelConfigEntity
from models.model import AppModelConfigDict


class ModelConfigManager:
    @classmethod
    def convert(cls, config: AppModelConfigDict) -> ModelConfigEntity:
        """
        Convert model config to model config

        :param config: model config args
        """
        # model config
        model_config = config.get("model")

        if not model_config:
            raise ValueError("model is required")

        completion_params = model_config.get("completion_params") or {}
        stop = []
        if "stop" in completion_params:
            stop = completion_params["stop"]
            del completion_params["stop"]

        # get model mode
        model_mode = model_config.get("mode")

        return ModelConfigEntity(
            provider=config["model"]["provider"],
            model=config["model"]["name"],
            mode=model_mode,
            parameters=completion_params,
            stop=stop,
        )

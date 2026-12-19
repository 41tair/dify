from adapters.app.features.file_upload import FileUploadConfigManager
from adapters.app_moderation import SensitiveWordAvoidanceConfigManager
from core.app.app_config.base_app_config_manager import BaseAppConfigManager
from core.app.app_config.entities import WorkflowUIBasedAppConfig
from core.app.app_config.workflow_ui_based_app.variables.manager import WorkflowVariablesConfigManager
from domain.app.features import TextToSpeechConfigManager
from models.model import App, AppMode
from models.workflow import Workflow


class WorkflowAppConfig(WorkflowUIBasedAppConfig):
    """
    Workflow App Config Entity.
    """

    pass


class WorkflowAppConfigManager(BaseAppConfigManager):
    @classmethod
    def get_app_config(cls, app_model: App, workflow: Workflow) -> WorkflowAppConfig:
        features_dict = workflow.features_dict

        app_mode = AppMode.value_of(app_model.mode)
        app_config = WorkflowAppConfig(
            tenant_id=app_model.tenant_id,
            app_id=app_model.id,
            app_mode=app_mode,
            workflow_id=workflow.id,
            sensitive_word_avoidance=SensitiveWordAvoidanceConfigManager.convert(config=features_dict),
            variables=WorkflowVariablesConfigManager.convert(workflow=workflow),
            additional_features=cls.convert_features(features_dict, app_mode),
        )

        return app_config

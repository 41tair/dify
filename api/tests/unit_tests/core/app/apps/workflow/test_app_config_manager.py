from unittest.mock import patch

from core.app.apps.workflow.app_config_manager import WorkflowAppConfigManager
from models.model import App, AppMode
from models.workflow import Workflow
from tests.helpers.unit.model_factories import make_app, make_workflow


def _app() -> App:
    return make_app(name="Workflow App", mode=AppMode.WORKFLOW, icon_type=None)


def _workflow() -> Workflow:
    return make_workflow(workflow_id="wf-1", graph="{}")


class TestWorkflowAppConfigManager:
    def test_get_app_config(self) -> None:
        app_model = _app()
        workflow = _workflow()

        with (
            patch(
                "core.app.apps.workflow.app_config_manager.SensitiveWordAvoidanceConfigManager.convert",
                return_value=None,
            ),
            patch(
                "core.app.apps.workflow.app_config_manager.WorkflowVariablesConfigManager.convert",
                return_value=[],
            ),
        ):
            app_config = WorkflowAppConfigManager.get_app_config(app_model, workflow)

        assert app_config.workflow_id == "wf-1"
        assert app_config.app_mode == AppMode.WORKFLOW

from collections.abc import Callable
from datetime import datetime
from unittest.mock import patch

import httpx
import pytest

from controllers.openapi._errors import MarketplaceUnavailable
from controllers.openapi.plugins import _plugin_errors
from extensions.ext_application_services import ApplicationServices
from runtime_contracts.plugin.installation import (
    PluginInstallTask,
    PluginInstallTaskStartResponse,
    PluginInstallTaskStatus,
)
from services.plugin.catalog_contracts import InstalledPlugin
from services.plugin.catalog_gateway import DaemonCatalog
from services.plugin.lifecycle import PluginLifecycleService
from tests.unit_tests.controllers.openapi.conftest import AdmittedWorld


def test_marketplace_network_failure_is_marketplace_unavailable() -> None:
    with pytest.raises(MarketplaceUnavailable):
        with _plugin_errors():
            raise httpx.ConnectError("marketplace unreachable")


TOOL = InstalledPlugin(
    plugin_id="org/example",
    installation_id="install",
    identifier="org/example:1",
    category="tool",
    label={"en_US": "Example"},
    version="1",
    source="marketplace",
    model_provider=None,
    tool_provider="org/example/tools",
)


@pytest.mark.parametrize("immediate", [False, True])
def test_install_hints_follow_completion(
    admitted_bearer: AdmittedWorld,
    application_service_graph: ApplicationServices,
    config_overrides: Callable[..., None],
    immediate: bool,
) -> None:
    world = admitted_bearer
    config_overrides(MARKETPLACE_ENABLED=True)
    identifiers = ["org/example:1", "org/missing:2", "org/example:1"]
    with (
        patch("controllers.openapi.plugins.application_services", return_value=application_service_graph),
        patch.object(DaemonCatalog, "installed", return_value=[TOOL]) as installed,
        patch.object(
            PluginLifecycleService,
            "install_from_marketplace_pkg",
            return_value=PluginInstallTaskStartResponse(task_id="task", all_installed=immediate),
        ) as install,
    ):
        response = world.client.post(
            f"/openapi/v1/workspaces/{world.workspace_id}/plugins:install",
            headers=world.headers,
            json={"identifiers": identifiers},
        )
    assert response.status_code == 200, response.json
    install.assert_called_once_with(world.workspace_id, identifiers)
    assert response.json is not None
    hints = response.json["hints"]
    if immediate:
        installed.assert_called_once_with(world.workspace_id)
        assert [hint["input"] for hint in hints] == [
            {"workspace_id": world.workspace_id, "provider": TOOL.tool_provider}
        ] * 2
    else:
        installed.assert_not_called()
        assert [hint["op"] for hint in hints] == ["describe.plugin.task"]


@pytest.mark.parametrize("status", list(PluginInstallTaskStatus))
def test_task_hints_stop_polling_after_completion(
    admitted_bearer: AdmittedWorld, application_service_graph: ApplicationServices, status: PluginInstallTaskStatus
) -> None:
    world = admitted_bearer
    now = datetime.now()
    task = PluginInstallTask(
        id="task", created_at=now, updated_at=now, status=status, total_plugins=1, completed_plugins=0, plugins=[]
    )
    with (
        patch("controllers.openapi.plugins.application_services", return_value=application_service_graph),
        patch.object(DaemonCatalog, "installed", return_value=[]) as installed,
        patch.object(PluginLifecycleService, "fetch_install_task", return_value=task) as fetch,
    ):
        response = world.client.get(
            f"/openapi/v1/workspaces/{world.workspace_id}/plugin-tasks/task", headers=world.headers
        )
    assert response.status_code == 200, response.json
    fetch.assert_called_once_with(world.workspace_id, "task")
    assert response.json is not None
    assert response.json["status"] == status.value
    if status in (PluginInstallTaskStatus.Pending, PluginInstallTaskStatus.Running):
        assert response.json["hints"][0]["input"] == {"workspace_id": world.workspace_id, "task_id": "task"}
    else:
        assert response.json["hints"] == []
    assert installed.called == (status == PluginInstallTaskStatus.Success)


@pytest.mark.parametrize(("present", "removed", "code"), [(False, False, 404), (True, False, 503), (True, True, 200)])
def test_uninstall_resolves_workspace_installation(
    admitted_bearer: AdmittedWorld,
    application_service_graph: ApplicationServices,
    present: bool,
    removed: bool,
    code: int,
) -> None:
    world = admitted_bearer
    with (
        patch("controllers.openapi.plugins.application_services", return_value=application_service_graph),
        patch.object(DaemonCatalog, "installed", return_value=[TOOL] if present else []) as installed,
        patch.object(PluginLifecycleService, "uninstall", return_value=removed) as uninstall,
    ):
        response = world.client.delete(
            f"/openapi/v1/workspaces/{world.workspace_id}/plugins/org/example", headers=world.headers
        )
    assert response.status_code == code, response.json
    installed.assert_called_once_with(world.workspace_id)
    if present:
        uninstall.assert_called_once_with(world.workspace_id, TOOL.installation_id)
    else:
        uninstall.assert_not_called()

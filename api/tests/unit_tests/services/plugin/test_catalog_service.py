from collections.abc import Callable
from unittest.mock import call, patch

import pytest

from extensions.ext_application_services import ApplicationServices
from machinery.context import RequestContext
from services.entities.feature_entities import PluginInstallationPermissionModel, PluginInstallationScope
from services.errors.plugin import PluginInstallationForbiddenError
from services.plugin.catalog_contracts import CatalogPage
from services.plugin.catalog_gateway import DaemonCatalog

CONTEXT = RequestContext("request", None, "user", "tenant")


@pytest.mark.parametrize("failed", [False, True])
def test_counts_use_only_complete_pages(application_service_graph: ApplicationServices, failed: bool) -> None:
    catalog = application_service_graph.plugin_catalog
    plugin: dict[str, object] = {
        "plugin_id": "org/plugin",
        "declaration": {"endpoint": {"name": "service"}},
        "endpoints_setups": "9",
        "endpoints_active": -1,
    }
    plain: dict[str, object] = {**plugin, "declaration": dict[str, object](endpoint=None), "endpoints_setups": None}
    page = CatalogPage([plugin, plain], 42)
    with (
        patch.object(DaemonCatalog, "page", return_value=page),
        patch.object(
            DaemonCatalog, "endpoints", side_effect=[[True] * 100, RuntimeError() if failed else [False]]
        ) as read,
    ):
        result = catalog.list_with_total(CONTEXT, 2, 5)
    assert result.total == 42
    assert read.call_args_list == [
        call("tenant", "user", "org/plugin", 1, 100),
        call("tenant", "user", "org/plugin", 2, 100),
    ]
    assert result.plugins[0]["endpoints_setups"] == (9 if failed else 101)
    assert result.plugins[0]["endpoints_active"] == (0 if failed else 100)
    assert result.plugins[1]["endpoints_setups"] == result.plugins[1]["endpoints_active"] == 0


@pytest.mark.parametrize("cached", [False, True])
def test_marketplace_preview_stages_only_misses(application_service_graph: ApplicationServices, cached: bool) -> None:
    catalog = application_service_graph.plugin_catalog
    with (
        patch.object(DaemonCatalog, "require_installation", return_value=True) as policy,
        patch.object(DaemonCatalog, "cached_manifest", return_value={"cached": True} if cached else None),
        patch.object(DaemonCatalog, "stage_package", return_value={"cached": False}) as stage,
    ):
        assert catalog.fetch_marketplace_pkg("tenant", "org/plugin:1") == {"cached": cached}
    policy.assert_called_once_with()
    if cached:
        stage.assert_not_called()
    else:
        stage.assert_called_once_with("tenant", "org/plugin:1", True)


@pytest.mark.parametrize("enabled", [False, True])
def test_preview_rejects_before_reading_or_staging_a_package(
    application_service_graph: ApplicationServices, config_overrides: Callable[..., None], enabled: bool
) -> None:
    config_overrides(MARKETPLACE_ENABLED=enabled)
    denied = PluginInstallationPermissionModel(plugin_installation_scope=PluginInstallationScope.NONE)
    with (
        patch(
            "services.plugin.installation.SystemFeatureService.get_plugin_installation_permission", return_value=denied
        ) as policy,
        patch.object(DaemonCatalog, "cached_manifest") as lookup,
        patch.object(DaemonCatalog, "stage_package") as upload,
        pytest.raises(PluginInstallationForbiddenError if enabled else ValueError),
    ):
        application_service_graph.plugin_catalog.fetch_marketplace_pkg("tenant", "org/plugin:1")
    assert policy.call_count == int(enabled)
    lookup.assert_not_called()
    upload.assert_not_called()

from unittest.mock import patch

from adapters.model_catalog.bindings import BindingClient
from core.plugin.entities.plugin import PluginInstallationSource
from core.plugin.plugin_service import PluginService
from services.entities.model_provider_entities import PluginModelProviderBinding


def test_registry_reconciles_remote_debug_identity_before_provider_read() -> None:
    binding = PluginModelProviderBinding(
        provider="debug",
        plugin_id="org/debug",
        installation_id="installation-1",
        plugin_unique_identifier="org/debug:1.0.0",
        runtime_type="remote",
        source=PluginInstallationSource.Remote,
        version="1.0.0",
    )
    client = BindingClient()
    with (
        patch.object(client, "_request_with_plugin_daemon_response", return_value=[binding]) as request,
        patch.object(
            PluginService, "_should_invalidate_model_provider_cache_for_remote_model_plugins", return_value=True
        ) as should_invalidate,
        patch.object(PluginService, "invalidate_plugin_model_providers_cache") as invalidate,
        patch.object(PluginService, "_store_cached_remote_model_plugin_marker") as store_marker,
    ):
        assert client.list_model_provider_bindings("tenant-1") == [binding]
    request.assert_called_once_with(
        "GET", "plugin/tenant-1/management/models/bindings", list[PluginModelProviderBinding]
    )
    should_invalidate.assert_called_once_with("tenant-1", [binding])
    invalidate.assert_called_once_with("tenant-1")
    store_marker.assert_called_once_with("tenant-1", "org/debug:org/debug:1.0.0")

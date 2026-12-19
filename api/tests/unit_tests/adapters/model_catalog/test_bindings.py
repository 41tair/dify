from collections.abc import Sequence
from unittest.mock import patch

from adapters.model_catalog.bindings import BindingClient
from runtime_contracts.plugin.dependencies import PluginInstallationSource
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
    reconciled: list[tuple[str, Sequence[PluginModelProviderBinding]]] = []
    client = BindingClient(lambda tenant, items: reconciled.append((tenant, items)))
    with patch.object(client, "_request_with_plugin_daemon_response", return_value=[binding]) as request:
        assert client.list_model_provider_bindings("tenant-1") == [binding]
    request.assert_called_once_with(
        "GET", "plugin/tenant-1/management/models/bindings", list[PluginModelProviderBinding]
    )
    assert reconciled == [("tenant-1", [binding])]

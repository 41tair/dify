"""Load fresh installation identities before consulting cached provider declarations."""

from __future__ import annotations

from collections.abc import Sequence

from core.plugin.impl.base import BasePluginClient
from core.plugin.plugin_service import PluginService
from services.entities.model_provider_entities import PluginModelProviderBinding


class BindingClient(BasePluginClient):
    def list_model_provider_bindings(self, tenant_id: str) -> Sequence[PluginModelProviderBinding]:
        """Reconcile remote-debug identity before reading cached provider schemas."""
        bindings = self._request_with_plugin_daemon_response(
            "GET",
            f"plugin/{tenant_id}/management/models/bindings",
            list[PluginModelProviderBinding],
        )
        if PluginService._should_invalidate_model_provider_cache_for_remote_model_plugins(tenant_id, bindings):
            PluginService.invalidate_plugin_model_providers_cache(tenant_id)

        marker = PluginService._get_remote_model_plugin_cache_marker(bindings)
        PluginService._store_cached_remote_model_plugin_marker(tenant_id, marker)
        return bindings

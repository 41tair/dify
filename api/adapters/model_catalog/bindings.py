"""Load fresh installation identities before consulting cached provider declarations."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from core.plugin.impl.base import BasePluginClient
from services.entities.model_provider_entities import PluginModelProviderBinding


class BindingClient(BasePluginClient):
    def __init__(self, reconcile: Callable[[str, Sequence[PluginModelProviderBinding]], None]) -> None:
        super().__init__()
        self._reconcile = reconcile

    def list_model_provider_bindings(self, tenant_id: str) -> Sequence[PluginModelProviderBinding]:
        """Reconcile remote-debug identity before reading cached provider schemas."""
        bindings = self._request_with_plugin_daemon_response(
            "GET",
            f"plugin/{tenant_id}/management/models/bindings",
            list[PluginModelProviderBinding],
        )
        self._reconcile(tenant_id, bindings)
        return bindings

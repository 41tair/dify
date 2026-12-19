"""Manage a single category of workspace plugin updates per request."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from domain.plugins.auto_upgrade import TenantPluginAutoUpgradeCategory as Category
from domain.plugins.auto_upgrade import TenantPluginAutoUpgradeStrategySetting as Strategy
from domain.plugins.auto_upgrade import UpgradeSettings


class UpgradeSettingsStore(Protocol):
    def read(self, tenant_id: str, category: Category) -> UpgradeSettings | None: ...
    def update(
        self, tenant_id: str, category: Category, change: Callable[[UpgradeSettings | None], UpgradeSettings]
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class UpgradeSettingsService:
    store: UpgradeSettingsStore
    default_time: Callable[[str], int]

    def fetch(self, tenant_id: str, category: Category) -> UpgradeSettings:
        """Missing categories appear disabled without creating a strategy."""
        return self.store.read(tenant_id, category) or UpgradeSettings(Strategy.DISABLED, self.default_time(tenant_id))

    def change(self, tenant_id: str, category: Category, settings: UpgradeSettings) -> bool:
        """Replace only the requested category and report success after commit."""
        self.store.update(tenant_id, category, lambda _: settings)
        return True

    def exclude(self, tenant_id: str, category: Category, plugin_id: str) -> bool:
        """Excluding from an absent category creates a fix-only strategy at midnight."""

        def exclude_one(current: UpgradeSettings | None) -> UpgradeSettings:
            return (current or UpgradeSettings(Strategy.FIX_ONLY, 0)).excluding(plugin_id)

        self.store.update(tenant_id, category, exclude_one)
        return True

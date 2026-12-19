"""Category-specific plugin upgrade settings detached from workspace storage."""

import enum
from dataclasses import dataclass, replace


class TenantPluginAutoUpgradeCategory(enum.StrEnum):
    TOOL = "tool"
    MODEL = "model"
    EXTENSION = "extension"
    AGENT_STRATEGY = "agent-strategy"
    DATASOURCE = "datasource"
    TRIGGER = "trigger"


class TenantPluginAutoUpgradeStrategySetting(enum.StrEnum):
    DISABLED = "disabled"
    FIX_ONLY = "fix_only"
    LATEST = "latest"


class TenantPluginAutoUpgradeMode(enum.StrEnum):
    ALL = "all"
    PARTIAL = "partial"
    EXCLUDE = "exclude"


@dataclass(frozen=True, slots=True)
class UpgradeSettings:
    strategy_setting: TenantPluginAutoUpgradeStrategySetting
    upgrade_time_of_day: int
    upgrade_mode: TenantPluginAutoUpgradeMode = TenantPluginAutoUpgradeMode.EXCLUDE
    exclude_plugins: tuple[str, ...] = ()
    include_plugins: tuple[str, ...] = ()

    def excluding(self, plugin_id: str) -> "UpgradeSettings":
        """Disable a single plugin while preserving the current schedule and other selections."""
        if self.upgrade_mode == TenantPluginAutoUpgradeMode.ALL:
            return replace(self, upgrade_mode=TenantPluginAutoUpgradeMode.EXCLUDE, exclude_plugins=(plugin_id,))
        if self.upgrade_mode == TenantPluginAutoUpgradeMode.PARTIAL:
            included = list(self.include_plugins)
            if plugin_id in included:
                included.remove(plugin_id)
            return replace(self, include_plugins=tuple(included))
        if plugin_id in self.exclude_plugins:
            return self
        return replace(self, exclude_plugins=(*self.exclude_plugins, plugin_id))

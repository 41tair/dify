import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from models.account import (
    TenantPluginAutoUpgradeCategory,
    TenantPluginAutoUpgradeMode,
    TenantPluginAutoUpgradeStrategy,
    TenantPluginAutoUpgradeStrategySetting,
)
from services.plugin.plugin_auto_upgrade_service import PluginAutoUpgradeService

MODULE = "services.plugin.plugin_auto_upgrade_service"
_PLUGIN_AUTO_UPGRADE_SERVICE_PLUGIN_CATEGORY = TenantPluginAutoUpgradeCategory.TOOL
STRATEGY_MODELS = (TenantPluginAutoUpgradeStrategy,)


def _strategy(
    tenant_id: str,
    *,
    category: TenantPluginAutoUpgradeCategory = _PLUGIN_AUTO_UPGRADE_SERVICE_PLUGIN_CATEGORY,
    setting: TenantPluginAutoUpgradeStrategySetting = TenantPluginAutoUpgradeStrategySetting.FIX_ONLY,
    mode: TenantPluginAutoUpgradeMode = TenantPluginAutoUpgradeMode.EXCLUDE,
    exclude: list[str] | None = None,
    include: list[str] | None = None,
    upgrade_time: int = 0,
) -> TenantPluginAutoUpgradeStrategy:
    return TenantPluginAutoUpgradeStrategy(
        tenant_id=tenant_id,
        category=category,
        strategy_setting=setting,
        upgrade_time_of_day=upgrade_time,
        upgrade_mode=mode,
        exclude_plugins=exclude or [],
        include_plugins=include or [],
    )


class TestPluginAutoUpgradeServiceCases:
    class TestBackfillStrategyCategories:
        @pytest.mark.parametrize("sqlite_session", [STRATEGY_MODELS], indirect=True)
        def test_creates_default_missing_categories_without_fetching_daemon(self, sqlite_session: Session) -> None:
            tenant_id = str(uuid4())
            tool_strategy = _strategy(tenant_id)
            sqlite_session.add(tool_strategy)
            sqlite_session.commit()
            installer = MagicMock()

            with patch(f"{MODULE}.PluginInstaller", return_value=installer):
                result = PluginAutoUpgradeService.backfill_strategy_categories(tenant_id, session=sqlite_session)
                expected_time = PluginAutoUpgradeService.default_upgrade_time_of_day(tenant_id)

            strategies = list(sqlite_session.scalars(select(TenantPluginAutoUpgradeStrategy)).all())
            assert result.created_count == len(TenantPluginAutoUpgradeCategory) - 1
            assert result.normalized is False
            installer.list_plugins.assert_not_called()
            assert len(strategies) == len(TenantPluginAutoUpgradeCategory)
            assert tool_strategy.upgrade_time_of_day == expected_time
            model_strategy = next(
                strategy for strategy in strategies if strategy.category == TenantPluginAutoUpgradeCategory.MODEL
            )
            assert model_strategy.strategy_setting == TenantPluginAutoUpgradeStrategySetting.LATEST
            assert model_strategy.upgrade_time_of_day == expected_time

        def test_default_upgrade_time_is_aligned_to_fifteen_minutes(self) -> None:
            default_time = PluginAutoUpgradeService.default_upgrade_time_of_day(str(uuid4()))
            assert default_time % (15 * 60) == 0
            assert 0 <= default_time < 24 * 60 * 60

        @pytest.mark.parametrize("sqlite_session", [STRATEGY_MODELS], indirect=True)
        def test_creates_missing_categories_and_splits_known_plugins(
            self, sqlite_session: Session, caplog: pytest.LogCaptureFixture
        ) -> None:
            tenant_id = str(uuid4())
            tool_strategy = _strategy(
                tenant_id,
                exclude=["tool-plugin", "model-plugin", "unknown-plugin"],
                include=["model-plugin", "tool-plugin"],
            )
            model_strategy = _strategy(
                tenant_id,
                category=TenantPluginAutoUpgradeCategory.MODEL,
                exclude=["tool-plugin", "model-plugin", "unknown-plugin"],
                include=["model-plugin", "tool-plugin"],
            )
            sqlite_session.add_all([tool_strategy, model_strategy])
            sqlite_session.commit()
            installed_plugins = [
                SimpleNamespace(
                    plugin_id="tool-plugin",
                    declaration=SimpleNamespace(category=TenantPluginAutoUpgradeCategory.TOOL),
                ),
                SimpleNamespace(
                    plugin_id="model-plugin",
                    declaration=SimpleNamespace(category=TenantPluginAutoUpgradeCategory.MODEL),
                ),
            ]
            installer = MagicMock()
            installer.list_plugins.return_value = installed_plugins

            with (
                patch(f"{MODULE}.PluginInstaller", return_value=installer),
                caplog.at_level(logging.WARNING, logger=MODULE),
            ):
                result = PluginAutoUpgradeService.backfill_strategy_categories(tenant_id, session=sqlite_session)

            strategies = list(sqlite_session.scalars(select(TenantPluginAutoUpgradeStrategy)).all())
            assert result.created_count == len(TenantPluginAutoUpgradeCategory) - 2
            assert result.normalized is True
            assert len(strategies) == len(TenantPluginAutoUpgradeCategory)
            assert tool_strategy.exclude_plugins == ["tool-plugin"]
            assert tool_strategy.include_plugins == ["tool-plugin"]
            assert model_strategy.exclude_plugins == ["model-plugin"]
            assert model_strategy.include_plugins == ["model-plugin"]
            assert (
                "Skipped unknown plugin IDs while backfilling plugin auto-upgrade strategies: "
                f"tenant_id={tenant_id}, field=exclude_plugins, plugin_ids=['unknown-plugin']" in caplog.messages
            )


"""SQLite-backed lifecycle coverage for plugin permissions and auto-upgrade strategies."""


_PLUGIN_LIFECYCLE_SQLITE_PLUGIN_CATEGORY = TenantPluginAutoUpgradeCategory.TOOL

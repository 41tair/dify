"""Persist one tenant and category per short transaction."""

from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from domain.plugins.auto_upgrade import TenantPluginAutoUpgradeCategory as Category
from domain.plugins.auto_upgrade import UpgradeSettings
from models.account import TenantPluginAutoUpgradeStrategy as Strategy


def _settings(row: Strategy) -> UpgradeSettings:
    return UpgradeSettings(
        row.strategy_setting,
        row.upgrade_time_of_day,
        row.upgrade_mode,
        tuple(row.exclude_plugins),
        tuple(row.include_plugins),
    )


class UpgradeSettingsRepository:
    def __init__(self, session_factory: sessionmaker[Session]):
        self._session_factory = session_factory

    def read(self, tenant_id: str, category: Category) -> UpgradeSettings | None:
        """Return detached values or None when this category has no persisted override."""
        with self._session_factory() as session:
            row = session.scalar(select(Strategy).where(Strategy.tenant_id == tenant_id, Strategy.category == category))
            return _settings(row) if row else None

    def update(
        self, tenant_id: str, category: Category, change: Callable[[UpgradeSettings | None], UpgradeSettings]
    ) -> None:
        """Lock existing selections through the local transformation and commit once."""
        with self._session_factory.begin() as session:
            row = session.scalar(
                select(Strategy).where(Strategy.tenant_id == tenant_id, Strategy.category == category).with_for_update()
            )
            updated = change(_settings(row) if row else None)
            if row is None:
                row = Strategy(tenant_id=tenant_id, category=category)
                session.add(row)
            row.strategy_setting = updated.strategy_setting
            row.upgrade_time_of_day = updated.upgrade_time_of_day
            row.upgrade_mode = updated.upgrade_mode
            row.exclude_plugins = list(updated.exclude_plugins)
            row.include_plugins = list(updated.include_plugins)

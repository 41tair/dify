"""Round-trip workspace upgrade policies through the production transaction boundary."""

import pytest

from domain.plugins.auto_upgrade import TenantPluginAutoUpgradeCategory as Category
from domain.plugins.auto_upgrade import TenantPluginAutoUpgradeMode as Mode
from domain.plugins.auto_upgrade import TenantPluginAutoUpgradeStrategySetting as Strategy
from domain.plugins.auto_upgrade import UpgradeSettings
from extensions.ext_application_services import ApplicationServices


@pytest.mark.parametrize(
    ("mode", "after", "excluded", "included"),
    [
        (Mode.EXCLUDE, Mode.EXCLUDE, ("other", "target"), ("target", "keep")),
        (Mode.PARTIAL, Mode.PARTIAL, ("other",), ("keep",)),
        (Mode.ALL, Mode.EXCLUDE, ("target",), ("target", "keep")),
    ],
)
def test_exclude_in_one_category(
    application_service_graph: ApplicationServices,
    mode: Mode,
    after: Mode,
    excluded: tuple[str, ...],
    included: tuple[str, ...],
) -> None:
    service = application_service_graph.plugins.upgrades
    settings = UpgradeSettings(Strategy.LATEST, 900, mode, ("other",), ("target", "keep"))
    assert service.change("tenant", Category.TOOL, settings)
    assert service.change("tenant", Category.MODEL, settings)
    assert service.exclude("tenant", Category.TOOL, "target")
    assert service.exclude("tenant", Category.TOOL, "target")
    assert service.fetch("tenant", Category.TOOL) == UpgradeSettings(Strategy.LATEST, 900, after, excluded, included)
    assert service.fetch("tenant", Category.MODEL) == settings
    assert service.change("tenant", Category.TOOL, settings)
    assert service.fetch("tenant", Category.TOOL) == settings


def test_one_exclusion_removes_all_duplicate_selections(application_service_graph: ApplicationServices) -> None:
    """One request must stop scheduling the target without reordering or deduplicating other selections."""
    service = application_service_graph.plugins.upgrades
    settings = UpgradeSettings(Strategy.LATEST, 900, Mode.PARTIAL, (), ("target", "b", "target", "a", "b"))
    service.change("tenant", Category.TOOL, settings)

    assert service.exclude("tenant", Category.TOOL, "target")
    assert service.fetch("tenant", Category.TOOL).include_plugins == ("b", "a", "b")


def test_missing_categories_are_disabled_until_explicitly_excluded(
    application_service_graph: ApplicationServices,
) -> None:
    service = application_service_graph.plugins.upgrades
    assert service.fetch("tenant", Category.TOOL).strategy_setting == Strategy.DISABLED
    assert service.store.read("tenant", Category.TOOL) is None
    assert service.exclude("tenant", Category.TOOL, "target")
    assert service.fetch("tenant", Category.TOOL) == UpgradeSettings(Strategy.FIX_ONLY, 0, exclude_plugins=("target",))
    assert service.store.read("other", Category.TOOL) is None

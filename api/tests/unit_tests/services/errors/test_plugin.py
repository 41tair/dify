"""Plugin verification and icon URLs."""

from __future__ import annotations

from collections.abc import Callable
from unittest.mock import MagicMock, patch

import pytest

from adapters.plugin_icons import plugin_icon_url
from core.plugin.plugin_service import PluginService
from enums import DeploymentEdition


@pytest.fixture(autouse=True)
def _plugin_config(config_overrides: Callable[..., None]) -> None:
    config_overrides(
        CONSOLE_API_URL="https://console.example.com",
        MARKETPLACE_ENABLED=True,
        DEPLOYMENT_EDITION=DeploymentEdition.COMMUNITY,
    )


@pytest.mark.parametrize("base", ["", "https://console.example.com", "https://console.example.com/dify/"])
def test_plugin_icon_url_preserves_base_and_encodes_parameters(
    config_overrides: Callable[..., None], base: str
) -> None:
    config_overrides(CONSOLE_API_URL=base)
    url = plugin_icon_url("tenant-1", "light & dark.svg")
    prefix = f"{base.rstrip('/')}/console/api/workspaces/current/plugin/icon"
    assert url == f"{prefix}?tenant_id=tenant-1&filename=light+%26+dark.svg"


class TestIsPluginVerified:
    @patch("core.plugin.plugin_service.PluginInstaller")
    def test_returns_true_when_verified(self, mock_installer_cls: MagicMock) -> None:
        mock_installer_cls.return_value.fetch_plugin_manifest.return_value.verified = True

        assert PluginService.is_plugin_verified("t1", "uid-1") is True

    @patch("core.plugin.plugin_service.PluginInstaller")
    def test_returns_false_on_exception(self, mock_installer_cls: MagicMock) -> None:
        mock_installer_cls.return_value.fetch_plugin_manifest.side_effect = RuntimeError("not found")

        assert PluginService.is_plugin_verified("t1", "uid-1") is False

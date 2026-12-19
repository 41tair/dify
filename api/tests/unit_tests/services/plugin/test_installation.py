"""Policy and download errors shared by preview and lifecycle operations."""

from typing import cast
from unittest.mock import patch

import pytest
from pytest_mock import MockerFixture

from core.plugin.impl.exc import PluginDaemonClientSideError
from runtime_contracts.plugin.installation import PluginVerification
from services.entities.feature_entities import PluginInstallationPermissionModel, PluginInstallationScope
from services.errors.plugin import PluginInstallationForbiddenError
from services.plugin import installation

Category = PluginVerification.AuthorizedCategory
Scope = PluginInstallationScope


@pytest.mark.parametrize(
    ("scope", "category", "allowed"),
    [
        (Scope.OFFICIAL_ONLY, Category.Langgenius, True),
        (Scope.OFFICIAL_ONLY, Category.Partner, False),
        (Scope.OFFICIAL_ONLY, None, False),
        (Scope.OFFICIAL_AND_SPECIFIC_PARTNERS, Category.Partner, True),
        (Scope.OFFICIAL_AND_SPECIFIC_PARTNERS, Category.Community, False),
        (Scope.OFFICIAL_AND_SPECIFIC_PARTNERS, None, False),
        (Scope.NONE, Category.Langgenius, False),
        (Scope.ALL, None, True),
    ],
)
def test_installation_scope(
    scope: PluginInstallationScope, category: PluginVerification.AuthorizedCategory | None, allowed: bool
) -> None:
    permission = PluginInstallationPermissionModel(plugin_installation_scope=scope)
    verification = PluginVerification(authorized_category=category) if category else None
    with patch.object(installation.SystemFeatureService, "get_plugin_installation_permission", return_value=permission):
        if allowed:
            installation.check_scope(verification)
        else:
            with pytest.raises(PluginInstallationForbiddenError):
                installation.check_scope(verification)


def test_unknown_scope_always_raises() -> None:
    permission = PluginInstallationPermissionModel()
    permission.plugin_installation_scope = cast(PluginInstallationScope, "unknown-scope")
    with (
        patch.object(installation.SystemFeatureService, "get_plugin_installation_permission", return_value=permission),
        pytest.raises(PluginInstallationForbiddenError, match="policy is invalid"),
    ):
        installation.check_scope(None)


def test_download_plugin_pkg_maps_download_failure(mocker: MockerFixture) -> None:
    mocker.patch(
        "services.plugin.installation.download_plugin_pkg",
        side_effect=ValueError("Failed to download file: HTTP 429"),
    )

    with pytest.raises(PluginDaemonClientSideError, match="HTTP 429"):
        installation.download_package("langgenius-agent:0.0.1@abcdef")

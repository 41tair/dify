"""Deployment and download adapter shared by catalog previews and installation commands."""

from core.helper.marketplace import download_plugin_pkg
from core.plugin.entities.plugin_daemon import PluginVerification
from core.plugin.impl.exc import PluginDaemonClientSideError
from services.entities.feature_entities import PluginInstallationPermissionModel, PluginInstallationScope
from services.errors.plugin import PluginInstallationForbiddenError
from services.system_feature_service import SystemFeatureService


def require_permission() -> PluginInstallationPermissionModel:
    """Read the validated deployment policy, rejecting deny-all before any installation side effect."""
    policy = SystemFeatureService.get_plugin_installation_permission()
    if policy.plugin_installation_scope == PluginInstallationScope.NONE:
        raise PluginInstallationForbiddenError("Installing plugins is not allowed")
    return policy


def check_scope(verification: PluginVerification | None) -> None:
    """Re-read policy after verification. Missing verification cannot satisfy a restricted scope."""
    scope = require_permission().plugin_installation_scope
    category = verification.authorized_category if verification is not None else None
    match scope:
        case PluginInstallationScope.OFFICIAL_ONLY:
            if category != PluginVerification.AuthorizedCategory.Langgenius:
                raise PluginInstallationForbiddenError("Plugin installation is restricted to official only")
        case PluginInstallationScope.OFFICIAL_AND_SPECIFIC_PARTNERS:
            if category not in (
                PluginVerification.AuthorizedCategory.Langgenius,
                PluginVerification.AuthorizedCategory.Partner,
            ):
                raise PluginInstallationForbiddenError(
                    "Plugin installation is restricted to official and specific partners"
                )
        case PluginInstallationScope.ALL:
            pass
        case _:
            raise PluginInstallationForbiddenError("Plugin installation policy is invalid")


def download_package(identifier: str) -> bytes:
    """Download one size-limited package and retain the public rejection message on failure."""
    try:
        return download_plugin_pkg(identifier)
    except ValueError as error:
        raise PluginDaemonClientSideError(str(error)) from error

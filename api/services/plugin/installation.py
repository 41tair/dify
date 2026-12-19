"""Deployment and download adapter shared by catalog previews and installation commands."""

from collections.abc import Sequence

from configs import dify_config
from core.helper.download import download_with_size_limit
from core.helper.marketplace import download_plugin_pkg
from core.helper.model_provider_cache import ProviderCredentialsCache, ProviderCredentialsCacheType
from core.plugin.impl.exc import PluginDaemonClientSideError
from runtime_contracts.plugin.installation import PluginVerification
from services.enterprise.plugin_manager_service import PluginManagerService, PreUninstallPluginRequest
from services.entities.feature_entities import PluginInstallationPermissionModel, PluginInstallationScope
from services.errors.plugin import PluginInstallationForbiddenError
from services.system_feature_service import SystemFeatureService


def require_permission() -> PluginInstallationPermissionModel:
    """Read the validated deployment policy, rejecting deny-all before any installation side effect."""
    policy = SystemFeatureService.get_plugin_installation_permission()
    if policy.plugin_installation_scope == PluginInstallationScope.NONE:
        raise PluginInstallationForbiddenError("Installing plugins is not allowed")
    return policy


def require_signature() -> bool:
    """Use the current signature setting only after the installation policy admits the request."""
    return require_permission().restrict_to_marketplace_only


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


def download_github(repo: str, version: str, package: str) -> bytes:
    """Bound the release download before staging it and preserve the existing client error."""
    try:
        return download_with_size_limit(
            f"https://github.com/{repo}/releases/download/{version}/{package}", dify_config.PLUGIN_MAX_PACKAGE_SIZE
        )
    except ValueError as error:
        raise PluginDaemonClientSideError(str(error)) from error


def retain_version(tenant_id: str, identifier: str) -> None:
    """Before removal, let the enterprise manager retain the last runtime reference on a best-effort basis."""
    if SystemFeatureService.is_plugin_manager_enabled():
        PluginManagerService.try_pre_uninstall_plugin(
            PreUninstallPluginRequest(tenant_id=tenant_id, plugin_unique_identifier=identifier)
        )


def invalidate_credentials(tenant_id: str, provider_ids: Sequence[str]) -> None:
    """Evict the affected credentials and both workspace configuration sources after commit."""
    from core.provider_manager import ProviderConfigurationCacheSource, ProviderManager

    for provider_id in provider_ids:
        ProviderCredentialsCache(
            tenant_id=tenant_id, identity_id=provider_id, cache_type=ProviderCredentialsCacheType.PROVIDER
        ).delete()
    ProviderManager.invalidate_configurations_cache(
        tenant_id,
        sources=(
            ProviderConfigurationCacheSource.PREFERRED_MODEL_PROVIDERS,
            ProviderConfigurationCacheSource.PROVIDER_CREDENTIALS,
        ),
    )

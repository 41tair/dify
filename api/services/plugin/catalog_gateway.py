"""Adapt the daemon, shared provider cache and built-in tool registry to catalog values."""

from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from mimetypes import guess_type
from typing import Any, override

from clients.plugin.catalog import PluginCatalogClient
from clients.plugin.endpoint import PluginEndpointClient
from clients.plugin.installer import PluginLifecycleClient
from configs import dify_config
from core.helper.position_helper import is_filtered
from core.plugin.entities.plugin import PluginCategory
from core.plugin.impl.asset import PluginAssetManager
from core.plugin.impl.exc import PluginDaemonClientSideError, PluginDaemonInternalError
from core.plugin.impl.plugin import PluginInstaller
from core.tools.builtin_tool.providers._positions import BuiltinToolProviderSort
from core.tools.tool_manager import ToolManager
from domain.plugins.catalog import CategoryFilter
from models.provider_ids import ToolProviderID
from services.plugin import installation
from services.plugin.catalog_contracts import (
    CatalogPage,
    CatalogRequestError,
    CatalogUnavailableError,
    CategoryPage,
    InstalledPlugin,
)
from services.plugin.remote_model_cache import RemoteModelCache
from services.tools.tools_transform_service import ToolTransformService


@contextmanager
def _catalog_request() -> Generator[None]:
    """Translate client rejections without exposing internal daemon failures as client errors."""
    try:
        yield
    except PluginDaemonClientSideError as error:
        raise CatalogRequestError(error.description) from error


def builtin_tools(tenant_id: str, filters: CategoryFilter) -> list[dict[str, Any]]:
    """Return visible hardcoded tools in configured order without decrypting credentials."""
    defaults = {str(ToolProviderID(row.provider)): row for row in ToolManager.list_default_builtin_providers(tenant_id)}
    providers = []
    for provider in ToolManager.list_hardcoded_providers():
        if not is_filtered(
            include_set=dify_config.POSITION_TOOL_INCLUDES_SET,
            exclude_set=dify_config.POSITION_TOOL_EXCLUDES_SET,
            data=provider,
            name_func=lambda item: item.entity.identity.name,
        ):
            item = ToolTransformService.builtin_provider_to_user_provider(
                provider_controller=provider,
                db_provider=defaults.get(provider.entity.identity.name),
                decrypt_credentials=False,
            )
            if filters.matches(
                item.name,
                getattr(item.label, filters.language) or item.label.en_US,
                getattr(item.description, filters.language) or item.description.en_US,
                item.labels,
            ):
                ToolTransformService.repack_provider(tenant_id=tenant_id, provider=item)
                providers.append(item)
    return [provider.to_dict() for provider in BuiltinToolProviderSort.sort(providers)]


class DaemonCatalog(PluginCatalogClient):
    def __init__(self, remote_models: RemoteModelCache) -> None:
        """Bind the same provider cache used by model binding reads."""
        super().__init__()
        self._remote_models = remote_models

    def installed(self, tenant_id: str) -> Sequence[InstalledPlugin]:
        """Read installed sources and provider identities without querying the marketplace."""
        try:
            with _catalog_request():
                plugins = PluginInstaller().list_plugins(tenant_id)
        except PluginDaemonInternalError as error:
            raise CatalogUnavailableError from error
        return [
            InstalledPlugin(
                plugin_id=plugin.plugin_id,
                installation_id=plugin.installation_id,
                identifier=plugin.plugin_unique_identifier,
                category=str(plugin.declaration.category),
                label=plugin.declaration.label.model_dump(),
                version=plugin.version,
                source=str(plugin.source),
                model_provider=f"{plugin.plugin_id}/{model.provider}" if (model := plugin.declaration.model) else None,
                tool_provider=f"{plugin.plugin_id}/{tool.identity.name}" if (tool := plugin.declaration.tool) else None,
            )
            for plugin in plugins
        ]

    def page(self, tenant_id: str, page: int, page_size: int) -> CatalogPage:
        """Detach the requested page and preserve all daemon fields for Console serialization."""
        with _catalog_request():
            result = self.list_plugins_with_total(tenant_id, page, page_size)
        return CatalogPage([item.model_dump() for item in result.list], result.total)

    def endpoints(self, tenant_id: str, account_id: str, plugin_id: str, page: int, page_size: int) -> Sequence[bool]:
        """Read a single scoped page, propagating failures to the best-effort reconciliation."""
        return [
            item.enabled
            for item in PluginEndpointClient().list_endpoints_for_single_plugin(
                tenant_id=tenant_id, user_id=account_id, plugin_id=plugin_id, page=page, page_size=page_size
            )
        ]

    def category(
        self, tenant_id: str, category: str, page: int, page_size: int, filters: CategoryFilter
    ) -> CategoryPage:
        """Update the shared remote marker only when the page is authoritative for the workspace."""
        with _catalog_request():
            result = self.list_plugins_by_category(
                tenant_id,
                PluginCategory(category),
                page,
                page_size,
                query=filters.query,
                tags=filters.tags,
                language=filters.language,
            )
        if filters.complete_models(category, page, result.has_more):
            self._remote_models.reconcile(tenant_id, result.list)
        tools = builtin_tools(tenant_id, filters) if category == PluginCategory.Tool else []
        return CategoryPage([item.model_dump() for item in result.list], result.has_more, tools)

    def installed_ids(self, tenant_id: str, category: str) -> Sequence[str]:
        """Request tenant-scoped identifiers without loading plugin manifests."""
        with _catalog_request():
            return self.list_installed_plugin_ids(tenant_id, PluginCategory(category))

    def installations(self, tenant_id: str, ids: Sequence[str]) -> Sequence[Mapping[str, Any]]:
        """Keep daemon installation order, source metadata and declaration fields."""
        with _catalog_request():
            return [item.model_dump() for item in PluginInstaller().fetch_plugin_installation_by_ids(tenant_id, ids)]

    def get_asset(self, tenant_id: str, filename: str) -> tuple[bytes, str]:
        """Return icon bytes for the explicit public tenant, falling back to a binary MIME type."""
        mime_type, _ = guess_type(filename)
        with _catalog_request():
            return PluginAssetManager().fetch_asset(tenant_id, filename), mime_type or "application/octet-stream"

    @override
    def extract_asset(self, tenant_id: str, plugin_unique_identifier: str, filename: str) -> bytes:
        """Translate rejected archive reads while preserving missing-file errors."""
        with _catalog_request():
            return super().extract_asset(tenant_id, plugin_unique_identifier, filename)

    def manifest(self, tenant_id: str, identifier: str) -> Mapping[str, Any]:
        """Fetch the admitted tenant's manifest, translating a rejected identifier."""
        with _catalog_request():
            return PluginInstaller().fetch_plugin_manifest(tenant_id, identifier).model_dump()

    def cached_manifest(self, tenant_id: str, identifier: str) -> Mapping[str, Any] | None:
        """Marketplace staging historically treats every daemon lookup failure as a cache miss."""
        try:
            manifest = PluginInstaller().fetch_plugin_manifest(tenant_id, identifier)
        except Exception:
            return None
        return manifest.model_dump()

    def require_installation(self) -> bool:
        """Resolve the shared installation policy before probing the package cache."""
        if not dify_config.MARKETPLACE_ENABLED:
            raise ValueError("marketplace is not enabled")
        return installation.require_signature()

    def stage_package(self, tenant_id: str, identifier: str, verify: bool) -> Mapping[str, Any]:
        """Only freshly uploaded packages must recheck verification category."""
        with _catalog_request():
            package = installation.download_package(identifier)
            response = PluginLifecycleClient().upload_pkg(tenant_id, package, verify_signature=verify)
            installation.check_scope(response.verification)
        return response.manifest.model_dump()

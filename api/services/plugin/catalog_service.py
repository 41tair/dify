"""Workspace plugin discovery. Only public marketplace metadata is shared across tenants."""

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from domain.plugins.catalog import CategoryFilter, endpoint_count
from machinery.context import RequestContext
from services.plugin.catalog_contracts import (
    CatalogPage,
    CategoryPage,
    InstalledPlugin,
    LatestPluginCache,
    MarketplaceSearchPage,
)

logger = logging.getLogger(__name__)
_ENDPOINT_PAGE_SIZE = 100


class CatalogSource(Protocol):
    """Return detached daemon snapshots for the given workspace. No transaction spans requests."""

    def installed(self, tenant_id: str) -> Sequence[InstalledPlugin]: ...
    def page(self, tenant_id: str, page: int, page_size: int) -> CatalogPage: ...
    def endpoints(
        self, tenant_id: str, account_id: str, plugin_id: str, page: int, page_size: int
    ) -> Sequence[bool]: ...
    def category(
        self, tenant_id: str, category: str, page: int, page_size: int, filters: CategoryFilter
    ) -> CategoryPage: ...
    def installations(self, tenant_id: str, ids: Sequence[str]) -> Sequence[Mapping[str, Any]]: ...
    def installed_ids(self, tenant_id: str, category: str) -> Sequence[str]: ...


class PluginContent(Protocol):
    """Read-only files and manifests, also used by published apps."""

    def get_asset(self, tenant_id: str, filename: str) -> tuple[bytes, str]: ...
    def extract_asset(self, tenant_id: str, plugin_unique_identifier: str, filename: str) -> bytes: ...
    def fetch_plugin_readme(self, tenant_id: str, plugin_unique_identifier: str, language: str) -> str: ...
    def manifest(self, tenant_id: str, identifier: str) -> Mapping[str, Any]: ...


class PackagePreview(Protocol):
    """Check policy and stage packages only for the admitted marketplace preview use case."""

    def cached_manifest(self, tenant_id: str, identifier: str) -> Mapping[str, Any] | None: ...
    def require_installation(self) -> bool:
        """Reject disabled or forbidden marketplace installs, otherwise return the signature requirement."""
        ...

    def stage_package(self, tenant_id: str, identifier: str, verify: bool) -> Mapping[str, Any]:
        """Download and stage one package, then enforce verification scope before exposing its manifest."""
        ...


class MarketplaceSearch(Protocol):
    def __call__(self, *, query: str, category: str, page: int, page_size: int) -> MarketplaceSearchPage: ...


@dataclass(frozen=True, slots=True)
class PluginCatalogService:
    source: CatalogSource
    content: PluginContent
    preview: PackagePreview
    versions: Callable[[Sequence[str]], Mapping[str, LatestPluginCache | None]]
    search: MarketplaceSearch

    def list_latest_versions(self, plugin_ids: Sequence[str]) -> Mapping[str, LatestPluginCache | None]:
        """Return best-effort public metadata independently of workspace installation state."""
        return self.versions(plugin_ids)

    def installed_by_id(self, context: RequestContext) -> dict[str, InstalledPlugin]:
        """Index the admitted workspace's installations, preserving last-match behavior for duplicate IDs."""
        return {plugin.plugin_id: plugin for plugin in self.source.installed(context.active_workspace_id)}

    def marketplace(
        self, context: RequestContext, *, query: str, category: str, page: int, page_size: int
    ) -> tuple[MarketplaceSearchPage, Mapping[str, InstalledPlugin]]:
        """Search first. A failed search must never trigger a daemon request."""
        result = self.search(query=query, category=category, page=page, page_size=page_size)
        return result, self.installed_by_id(context)

    def installed_versions(
        self, context: RequestContext, category: str | None
    ) -> list[tuple[InstalledPlugin, str | None]]:
        """Filter before version lookup. None selects all categories or denotes an unknown version."""
        plugins = [
            item
            for item in self.source.installed(context.active_workspace_id)
            if category is None or item.category == category
        ]
        latest = self.list_latest_versions([plugin.plugin_id for plugin in plugins])
        return [(plugin, version.version if (version := latest.get(plugin.plugin_id)) else None) for plugin in plugins]

    def list_with_total(self, context: RequestContext, page: int, page_size: int) -> CatalogPage:
        """Reconcile only endpoint-capable plugins, keeping the original total and normalized fallback counts."""
        result = self.source.page(context.active_workspace_id, page, page_size)
        return CatalogPage([self._with_counts(context, item) for item in result.plugins], result.total)

    def _with_counts(self, context: RequestContext, plugin: Mapping[str, Any]) -> Mapping[str, Any]:
        """Replace both counters only after all live pages succeed, never with a partial sum."""
        setups = endpoint_count(plugin["endpoints_setups"])
        active = endpoint_count(plugin["endpoints_active"])
        if plugin["declaration"]["endpoint"] is not None:
            try:
                setups, active = self._live_counts(context, plugin["plugin_id"])
            except Exception:
                logger.warning(
                    "Endpoint lookup failed for tenant %s plugin %s",
                    context.active_workspace_id,
                    plugin["plugin_id"],
                    exc_info=True,
                )
        return {**plugin, "endpoints_setups": setups, "endpoints_active": active}

    def _live_counts(self, context: RequestContext, plugin_id: str) -> tuple[int, int]:
        """Count live endpoints of one plugin until the first short page or propagate the failure."""
        page = 1
        setups = active = 0
        full = True
        while full:
            flags = self.source.endpoints(
                context.active_workspace_id, context.account_id, plugin_id, page, _ENDPOINT_PAGE_SIZE
            )
            setups += len(flags)
            active += sum(flags)
            full = len(flags) >= _ENDPOINT_PAGE_SIZE
            page += 1
        return setups, active

    def list_by_category(
        self,
        context: RequestContext,
        category: str,
        page: int,
        page_size: int,
        *,
        query: str,
        tags: Sequence[str],
        language: str,
    ) -> CategoryPage:
        """Use the same query, tags and language for installed plugins and built-in tools."""
        return self.source.category(
            context.active_workspace_id, category, page, page_size, CategoryFilter(query, tags, language)
        )

    def list_installed_plugin_ids(self, context: RequestContext, category: str) -> Sequence[str]:
        """Read lightweight IDs without loading declarations."""
        return self.source.installed_ids(context.active_workspace_id, category)

    def list_installations_from_ids(self, context: RequestContext, ids: Sequence[str]) -> Sequence[Mapping[str, Any]]:
        """Resolve only the requested installations in the admitted workspace."""
        return self.source.installations(context.active_workspace_id, ids)

    def extract_asset(self, context: RequestContext, identifier: str, filename: str) -> bytes:
        """Only the admitted workspace can select an archive for asset extraction."""
        return self.content.extract_asset(context.active_workspace_id, identifier, filename)

    def readme(self, context: RequestContext, identifier: str, language: str) -> str:
        """Resolve the installation in the admitted workspace and retain the caller's language."""
        return self.content.fetch_plugin_readme(context.active_workspace_id, identifier, language)

    def fetch_marketplace_pkg(self, tenant_id: str, identifier: str) -> Mapping[str, Any]:
        """After plugin admission check installation policy even on hits, checking signatures only on cache misses."""
        verify = self.preview.require_installation()
        cached = self.preview.cached_manifest(tenant_id, identifier)
        if cached is not None:
            return cached
        return self.preview.stage_package(tenant_id, identifier, verify)

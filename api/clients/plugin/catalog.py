"""Daemon wire operations specific to the plugin catalog."""

import logging
from collections.abc import Mapping, Sequence

from pydantic import BaseModel, Field
from requests import HTTPError

from core.plugin.entities.plugin import PluginEntity
from core.plugin.entities.plugin_daemon import PluginListResponse, PluginModelProviderEntity
from core.plugin.impl.base import BasePluginClient
from core.plugin.impl.plugin import PluginInstaller
from domain.plugins.catalog import PluginCategory
from runtime_contracts.plugin.dependencies import PluginInstallationSource

logger = logging.getLogger(__name__)


class PluginInstalledIdsDaemonResponse(BaseModel):
    plugin_ids: list[str]


class PluginListWithoutTotalResponse(BaseModel):
    list: list[PluginEntity]
    has_more: bool


class PluginReadmeResponse(BaseModel):
    content: str = Field(description="The readme of the plugin.")
    language: str = Field(description="The language of the readme.")


class PluginCatalogClient(BasePluginClient):
    def fetch_plugin_readme(self, tenant_id: str, plugin_unique_identifier: str, language: str) -> str:
        """
        Fetch plugin readme
        """
        try:
            response = self._request_with_plugin_daemon_response(
                "GET",
                f"plugin/{tenant_id}/management/fetch/readme",
                PluginReadmeResponse,
                params={
                    "tenant_id": tenant_id,
                    "plugin_unique_identifier": plugin_unique_identifier,
                    "language": language,
                },
            )
            return response.content
        except HTTPError as e:
            message = e.args[0]
            if "404" in message:
                return ""
            raise e

    def list_installed_plugin_ids(self, tenant_id: str, category: PluginCategory) -> list[str]:
        """List all currently installed plugin IDs in one category."""
        result = self._request_with_plugin_daemon_response(
            "GET",
            f"plugin/{tenant_id}/management/installation/ids",
            PluginInstalledIdsDaemonResponse,
            params={"category": category.value},
        )
        return result.plugin_ids

    def list_plugins_with_total(self, tenant_id: str, page: int, page_size: int) -> PluginListResponse:
        """Return the requested workspace page and its total using daemon pagination."""
        return self._request_with_plugin_daemon_response(
            "GET",
            f"plugin/{tenant_id}/management/list",
            PluginListResponse,
            params={"page": page, "page_size": page_size, "response_type": "paged"},
        )

    def list_plugins_by_category(
        self,
        tenant_id: str,
        category: PluginCategory,
        page: int,
        page_size: int,
        *,
        query: str = "",
        tags: Sequence[str] = (),
        language: str = "en_US",
    ) -> PluginListWithoutTotalResponse:
        """Pass filters through before pagination and return the daemon continuation signal."""
        return self._request_with_plugin_daemon_response(
            "GET",
            f"plugin/{tenant_id}/management/{category.value}/list",
            PluginListWithoutTotalResponse,
            params={
                "page": page,
                "page_size": page_size,
                "response_type": "paged",
                "query": query,
                "tags": list(tags),
                "language": language,
            },
        )

    def extract_asset(self, tenant_id: str, plugin_unique_identifier: str, filename: str) -> bytes:
        """Read an archive-relative asset or propagate the existing daemon and missing-file failures."""
        response = self._request(
            method="GET",
            path=f"plugin/{tenant_id}/extract-asset/",
            params={"plugin_unique_identifier": plugin_unique_identifier, "file_path": filename},
        )
        if response.status_code != 200:
            raise ValueError(f"can not found asset {plugin_unique_identifier}, {str(response.status_code)}")
        return response.content


def resolve_model_provider_installation_sources(
    tenant_id: str,
    providers: Sequence[PluginModelProviderEntity],
) -> Mapping[str, PluginInstallationSource]:
    """Batch only missing sources and match the exact installed version. On failure keep sources unknown."""
    unresolved_plugin_ids = list(
        dict.fromkeys(provider.plugin_id for provider in providers if provider.installation_source is None)
    )
    if not unresolved_plugin_ids:
        return {}

    try:
        installations = PluginInstaller().fetch_plugin_installation_by_ids(tenant_id, unresolved_plugin_ids)
    except Exception:
        logger.warning(
            "Failed to resolve model provider installation sources for tenant %s.",
            tenant_id,
            exc_info=True,
        )
        return {}

    return {installation.plugin_unique_identifier: installation.source for installation in installations}

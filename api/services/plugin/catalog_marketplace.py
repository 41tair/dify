"""Read marketplace metadata and populate the existing five-minute latest-version cache."""

import logging
from collections.abc import Mapping, Sequence

import httpx
from pydantic import BaseModel, ConfigDict

from configs import dify_config
from core.helper import ssrf_proxy
from core.helper.marketplace import MARKETPLACE_TIMEOUT, batch_fetch_plugin_manifests, marketplace_api_url
from extensions.ext_redis import RedisClientWrapper
from services.plugin.catalog_contracts import (
    LatestPluginCache,
    MarketplaceSearchPage,
    MarketplaceSearchUnavailableError,
)

logger = logging.getLogger(__name__)
_VERSION_PREFIX = "plugin_service:latest_plugin:"


class _MarketplaceSearchResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    data: MarketplaceSearchPage


def search_plugins(*, query: str, category: str, page: int, page_size: int) -> MarketplaceSearchPage:
    """The marketplace's own search, with the body the web plugin page sends."""
    url = str(marketplace_api_url / "api/v1/plugins/search/advanced")
    try:
        response = ssrf_proxy.post(
            url,
            max_retries=0,
            follow_redirects=False,
            json={
                "page": page,
                "page_size": page_size,
                "query": query,
                "category": category,
                "sort_by": "install_count",
                "sort_order": "DESC",
                "tags": [],
                "exclude": [],
                "type": "plugin",
            },
            headers={"X-Dify-Version": dify_config.project.version},
            timeout=MARKETPLACE_TIMEOUT,
        )
        response.raise_for_status()
        return _MarketplaceSearchResponse.model_validate_json(response.content).data
    except (httpx.HTTPError, ValueError) as error:
        raise MarketplaceSearchUnavailableError(str(error)) from error


class MarketplaceVersions:
    def __init__(self, redis: RedisClientWrapper) -> None:
        """Bind the shared cache without reading it until requested."""
        self._redis = redis

    def latest(self, plugin_ids: Sequence[str]) -> Mapping[str, LatestPluginCache | None]:
        """Look up each requested ID once, keeping cache hits offline and ignoring unsolicited manifests."""
        result: dict[str, LatestPluginCache | None] = {}
        missing: list[str] = []
        try:
            for plugin_id in dict.fromkeys(plugin_ids):
                cached = self._redis.get(f"{_VERSION_PREFIX}{plugin_id}")
                if cached:
                    result[plugin_id] = LatestPluginCache.model_validate_json(cached)
                else:
                    missing.append(plugin_id)

            manifests = (
                {item.plugin_id: item for item in batch_fetch_plugin_manifests(missing)}
                if missing and dify_config.MARKETPLACE_ENABLED
                else {}
            )
            for plugin_id in missing:
                manifest = manifests.get(plugin_id)
                if manifest is None:
                    result[plugin_id] = None
                else:
                    latest = LatestPluginCache(
                        plugin_id=plugin_id,
                        version=manifest.latest_version,
                        unique_identifier=manifest.latest_package_identifier,
                        status=manifest.status,
                        deprecated_reason=manifest.deprecated_reason,
                        alternative_plugin_id=manifest.alternative_plugin_id,
                    )
                    self._redis.setex(f"{_VERSION_PREFIX}{plugin_id}", 300, latest.model_dump_json())
                    result[plugin_id] = latest
        except Exception:
            logger.exception("failed to fetch latest plugin version")
        return result

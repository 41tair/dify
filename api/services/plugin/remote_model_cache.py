"""Keep remote model discovery consistent across catalog and provider binding reads."""

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from redis.exceptions import RedisError

from configs import dify_config
from extensions.ext_redis import RedisClientWrapper
from runtime_contracts.plugin.dependencies import PluginInstallationSource

logger = logging.getLogger(__name__)


class ModelPluginIdentity(Protocol):
    plugin_id: str
    plugin_unique_identifier: str
    source: PluginInstallationSource


@dataclass(frozen=True, slots=True)
class RemoteModelCache:
    redis: RedisClientWrapper
    cached_ids: Callable[[str], set[str] | None]
    invalidate: Callable[[str], None]

    def reconcile(self, tenant_id: str, plugins: Sequence[ModelPluginIdentity]) -> None:
        """Replace the tenant marker only after invalidating stale provider metadata."""
        key = f"plugin_model_providers_remote_debug:tenant_id:{tenant_id}"
        remote = [item for item in plugins if item.source == PluginInstallationSource.Remote]
        marker = "\n".join(sorted(f"{item.plugin_id}:{item.plugin_unique_identifier}" for item in remote)) or None
        previous = self._read(key)
        if previous != marker:
            self.invalidate(tenant_id)
        elif remote:
            cached = self.cached_ids(tenant_id)
            if cached is not None and any(item.plugin_id not in cached for item in remote):
                self.invalidate(tenant_id)
        try:
            if marker is None:
                self.redis.delete(key)
            else:
                self.redis.setex(key, dify_config.PLUGIN_MODEL_PROVIDERS_CACHE_TTL, marker)
        except (RedisError, RuntimeError):
            logger.warning("Failed to update remote model marker for tenant %s", tenant_id, exc_info=True)

    def _read(self, key: str) -> str | None:
        """Treat unreadable markers as absent and discard malformed data."""
        try:
            value = self.redis.get(key)
            if value is None or isinstance(value, str):
                return value
            if isinstance(value, bytes):
                try:
                    return value.decode()
                except UnicodeDecodeError:
                    pass
            logger.warning("Discarding invalid remote model marker for %s", key)
            self.redis.delete(key)
        except (RedisError, RuntimeError):
            logger.warning("Failed to read remote model marker for %s", key, exc_info=True)
        return None

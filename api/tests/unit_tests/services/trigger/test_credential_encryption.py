"""Tests for services.trigger.credential_encryption — cache key generation."""

from __future__ import annotations

from services.trigger.credential_encryption import (
    TriggerProviderCredentialsCache,
    TriggerProviderPropertiesCache,
)


class TestCacheKeyGeneration:
    def test_credentials_cache_key_contains_ids(self) -> None:
        cache = TriggerProviderCredentialsCache(tenant_id="t1", provider_id="p1", credential_id="c1")
        assert "t1" in cache.cache_key
        assert "p1" in cache.cache_key
        assert "c1" in cache.cache_key

    def test_properties_cache_key_contains_ids(self) -> None:
        cache = TriggerProviderPropertiesCache(tenant_id="t1", provider_id="p1", subscription_id="s1")
        assert "t1" in cache.cache_key
        assert "p1" in cache.cache_key
        assert "s1" in cache.cache_key

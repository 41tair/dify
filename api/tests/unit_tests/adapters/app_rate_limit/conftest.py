from collections.abc import Callable, Generator
from unittest.mock import MagicMock, patch

import pytest

from adapters.app_rate_limit import RateLimit


@pytest.fixture
def mock_time() -> Generator[MagicMock]:
    """Mock time.time() for deterministic tests."""
    with patch("time.time", return_value=1000.0, autospec=True) as mock:
        yield mock


@pytest.fixture
def sample_generator() -> Callable[..., Generator[str]]:
    """Sample generator for testing RateLimitGenerator."""

    def _create_generator(items: list[str] | None = None, raise_error: bool = False) -> Generator[str]:
        items = items or ["item1", "item2", "item3"]
        for item in items:
            if raise_error and item == "item2":
                raise ValueError("Test error")
            yield item

    return _create_generator


@pytest.fixture
def sample_mapping() -> dict[str, str]:
    """Sample mapping for testing RateLimitGenerator."""
    return {"key1": "value1", "key2": "value2"}


@pytest.fixture(autouse=True)
def reset_rate_limit_instances() -> Generator[None]:
    """Clear RateLimit singleton instances between tests."""
    RateLimit._instance_dict.clear()
    yield
    RateLimit._instance_dict.clear()


@pytest.fixture
def redis_patch() -> Generator[MagicMock]:
    """Patch redis_client globally for rate limit tests."""
    with patch("adapters.app_rate_limit.redis_client") as mock:
        yield mock

"""Builder credential display behavior."""

from services.trigger.trigger_subscription_builder_service import masked_credentials
from tests.unit_tests.services.trigger.provider_test_helpers import make_provider_config


class TestMaskedCredentials:
    def test_short_secret_fully_masked(self) -> None:
        schema = [make_provider_config(name="key")]
        result = masked_credentials(schema, {"key": "ab"})
        assert result["key"] == "**"

    def test_long_secret_partially_masked(self) -> None:
        schema = [make_provider_config(name="key")]
        result = masked_credentials(schema, {"key": "abcdef"})
        assert result["key"].startswith("ab")
        assert result["key"].endswith("ef")
        assert "**" in result["key"]

    def test_non_secret_field_unchanged(self) -> None:
        schema = [make_provider_config(name="host", config_type="text-input")]
        result = masked_credentials(schema, {"host": "example.com"})
        assert result["host"] == "example.com"

    def test_unknown_key_passes_through(self) -> None:
        result = masked_credentials([], {"unknown": "value"})
        assert result["unknown"] == "value"

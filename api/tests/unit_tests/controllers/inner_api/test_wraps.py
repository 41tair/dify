"""
Unit tests for inner_api auth decorators
"""

from collections.abc import Callable

import pytest
from flask import Flask
from werkzeug.exceptions import HTTPException, NotFound

from controllers.inner_api.wraps import (
    InnerApiUnauthorizedError,
    agent_inner_api_only,
    enterprise_inner_api_only,
    inner_api_only,
    knowledge_fs_inner_api_only,
    plugin_inner_api_only,
)
from enums import DeploymentEdition


@pytest.fixture(autouse=True)
def _inner_api_config(config_overrides: Callable[..., None]) -> None:
    config_overrides(
        INNER_API=True,
        INNER_API_KEY="valid_key",
        PLUGIN_DAEMON_KEY="plugin_key",
        INNER_API_KEY_FOR_PLUGIN="valid_plugin_key",
    )


class TestEnterpriseInnerApiOnly:
    """Test enterprise_inner_api_only decorator"""

    def test_should_allow_when_inner_api_enabled_and_valid_key(self, app: Flask) -> None:
        """Test that valid API key allows access when INNER_API is enabled"""

        # Arrange
        @enterprise_inner_api_only
        def protected_view() -> str:
            return "success"

        # Act
        with app.test_request_context(headers={"X-Inner-Api-Key": "valid_key"}):
            result = protected_view()

        # Assert
        assert result == "success"

    def test_should_return_404_when_inner_api_disabled(self, app: Flask, config_overrides: Callable[..., None]) -> None:
        """Test that 404 is returned when INNER_API is disabled"""

        # Arrange
        @enterprise_inner_api_only
        def protected_view() -> str:
            return "success"

        # Act & Assert
        config_overrides(INNER_API=False)
        with app.test_request_context():
            with pytest.raises(HTTPException) as exc_info:
                protected_view()
            assert exc_info.value.code == 404

    def test_should_return_401_when_api_key_missing(self, app: Flask) -> None:
        """Test that 401 is returned when X-Inner-Api-Key header is missing"""

        # Arrange
        @enterprise_inner_api_only
        def protected_view() -> str:
            return "success"

        # Act & Assert
        with app.test_request_context(headers={}):
            with pytest.raises(HTTPException) as exc_info:
                protected_view()
            assert exc_info.value.code == 401

    def test_should_return_401_when_api_key_invalid(self, app: Flask) -> None:
        """Test that 401 is returned when X-Inner-Api-Key header is invalid"""

        # Arrange
        @enterprise_inner_api_only
        def protected_view() -> str:
            return "success"

        # Act & Assert
        with app.test_request_context(headers={"X-Inner-Api-Key": "invalid_key"}):
            with pytest.raises(HTTPException) as exc_info:
                protected_view()
            assert exc_info.value.code == 401


class TestInnerApiOnly:
    """Test inner_api_only decorator."""

    def test_should_allow_when_inner_api_enabled_and_valid_key(self, app: Flask) -> None:
        @inner_api_only
        def protected_view() -> str:
            return "success"

        with app.test_request_context(headers={"X-Inner-Api-Key": "valid_key"}):
            result = protected_view()

        assert result == "success"

    def test_should_return_404_when_inner_api_disabled(self, app: Flask, config_overrides: Callable[..., None]) -> None:
        @inner_api_only
        def protected_view() -> str:
            return "success"

        config_overrides(INNER_API=False)
        with app.test_request_context():
            with pytest.raises(HTTPException) as exc_info:
                protected_view()
            assert exc_info.value.code == 404

    def test_should_return_401_when_api_key_missing(self, app: Flask) -> None:
        @inner_api_only
        def protected_view() -> str:
            return "success"

        with app.test_request_context(headers={}):
            with pytest.raises(HTTPException) as exc_info:
                protected_view()
            assert exc_info.value.code == 401

    def test_should_return_401_when_api_key_invalid(self, app: Flask) -> None:
        @inner_api_only
        def protected_view() -> str:
            return "success"

        with app.test_request_context(headers={"X-Inner-Api-Key": "invalid_key"}):
            with pytest.raises(HTTPException) as exc_info:
                protected_view()
            assert exc_info.value.code == 401


class TestPluginInnerApiOnly:
    """Test plugin_inner_api_only decorator"""

    def test_should_allow_when_plugin_daemon_key_set_and_valid_key(self, app: Flask) -> None:
        """Test that valid API key allows access when PLUGIN_DAEMON_KEY is set"""

        # Arrange
        @plugin_inner_api_only
        def protected_view() -> str:
            return "success"

        # Act
        with app.test_request_context(headers={"X-Inner-Api-Key": "valid_plugin_key"}):
            result = protected_view()

        # Assert
        assert result == "success"

    def test_should_return_404_when_plugin_daemon_key_not_set(
        self, app: Flask, config_overrides: Callable[..., None]
    ) -> None:
        """Test that 404 is returned when PLUGIN_DAEMON_KEY is not set"""

        # Arrange
        @plugin_inner_api_only
        def protected_view() -> str:
            return "success"

        # Act & Assert
        config_overrides(PLUGIN_DAEMON_KEY="")
        with app.test_request_context():
            with pytest.raises(HTTPException) as exc_info:
                protected_view()
            assert exc_info.value.code == 404

    def test_should_return_404_when_api_key_invalid(self, app: Flask) -> None:
        """Test that 404 is returned when X-Inner-Api-Key header is invalid (note: returns 404, not 401)"""

        # Arrange
        @plugin_inner_api_only
        def protected_view() -> str:
            return "success"

        # Act & Assert
        with app.test_request_context(headers={"X-Inner-Api-Key": "invalid_key"}):
            with pytest.raises(HTTPException) as exc_info:
                protected_view()
            assert exc_info.value.code == 404


class TestKnowledgeFSInnerApiOnly:
    """KnowledgeFS uses the same trusted transport key without exposing plugin semantics."""

    def test_should_allow_valid_shared_inner_key(self, app: Flask, config_overrides: Callable[..., None]) -> None:
        @knowledge_fs_inner_api_only
        def protected_view() -> str:
            return "success"

        config_overrides(
            PLUGIN_DAEMON_KEY="plugin_key",
            INNER_API_KEY_FOR_PLUGIN="valid_plugin_key",
            DEPLOYMENT_EDITION=DeploymentEdition.CLOUD,
            KNOWLEDGE_FS_ENABLED=True,
        )
        with app.test_request_context(headers={"X-Inner-Api-Key": "valid_plugin_key"}):
            assert protected_view() == "success"

    def test_should_hide_endpoint_when_knowledge_fs_is_disabled(
        self, app: Flask, config_overrides: Callable[..., None]
    ) -> None:
        @knowledge_fs_inner_api_only
        def protected_view() -> str:
            pytest.fail("disabled KnowledgeFS must not enter the handler")

        config_overrides(DEPLOYMENT_EDITION=DeploymentEdition.CLOUD, KNOWLEDGE_FS_ENABLED=False)
        with app.test_request_context(headers={"X-Inner-Api-Key": "valid_plugin_key"}):
            with pytest.raises(NotFound):
                protected_view()

    def test_should_hide_endpoint_for_invalid_key(self, app: Flask, config_overrides: Callable[..., None]) -> None:
        @knowledge_fs_inner_api_only
        def protected_view() -> str:
            return "success"

        config_overrides(PLUGIN_DAEMON_KEY="plugin_key", INNER_API_KEY_FOR_PLUGIN="valid_plugin_key")
        with app.test_request_context(headers={"X-Inner-Api-Key": "invalid"}):
            with pytest.raises(HTTPException) as exc_info:
                protected_view()

        assert exc_info.value.code == 404


@pytest.mark.parametrize("guard", [agent_inner_api_only, plugin_inner_api_only])
@pytest.mark.parametrize("key", [None, "", "valid_key", "valid_plugin_key"])
def test_shared_bridge_key(
    app: Flask,
    guard: Callable[[Callable[[], str]], Callable[[], str]],
    key: str | None,
    config_overrides: Callable[..., None],
) -> None:
    """Only the configured plugin key admits either bridge, even with enterprise access disabled."""
    config_overrides(INNER_API=False)

    @guard
    def view() -> str:
        return "ok"

    with app.test_request_context(headers={} if key is None else {"X-Inner-Api-Key": key}):
        if key == "valid_plugin_key":
            assert view() == "ok"
        else:
            with pytest.raises(NotFound):
                view()


def test_enterprise_failure_contract(app: Flask) -> None:
    """A plugin credential cannot authorize enterprise calls."""

    @inner_api_only
    def view() -> None:
        pytest.fail("invalid credentials must stop before the view")

    with app.test_request_context(headers={"X-Inner-Api-Key": "valid_plugin_key"}):
        with pytest.raises(InnerApiUnauthorizedError) as failure:
            view()
        assert (failure.value.code, failure.value.error_code, failure.value.description) == (
            401,
            "inner_api_unauthorized",
            "Unauthorized.",
        )

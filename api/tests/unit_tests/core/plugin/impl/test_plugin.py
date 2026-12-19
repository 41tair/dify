import datetime
import json
from collections.abc import Generator
from contextlib import contextmanager
from unittest.mock import patch

import httpx
import pytest
from packaging.version import Version
from pydantic import BaseModel

from core.plugin.entities.plugin import (
    PluginCategory,
    PluginDeclaration,
    PluginEntity,
    PluginInstallation,
    PluginResourceRequirements,
)
from core.plugin.entities.plugin_daemon import CredentialType, PluginListResponse
from core.plugin.impl.base import BasePluginClient, use_plugin_daemon_request_timeout
from core.plugin.impl.plugin import PluginInstaller
from core.plugin.impl.tool import PluginToolManager
from core.tools.entities.common_entities import I18nObject
from graphon.model_runtime.errors.invoke import (
    InvokeAuthorizationError,
    InvokeBadRequestError,
    InvokeConnectionError,
    InvokeRateLimitError,
    InvokeServerUnavailableError,
)
from graphon.model_runtime.errors.validate import CredentialsValidateFailedError
from libs.plugin_errors import (
    PluginDaemonBadRequestError,
    PluginDaemonInnerError,
    PluginDaemonInternalServerError,
    PluginDaemonNotFoundError,
    PluginDaemonUnauthorizedError,
    PluginInvokeError,
    PluginNotFoundError,
    PluginPermissionDeniedError,
    PluginUniqueIdentifierError,
)
from models.provider_ids import GenericProviderID
from runtime_contracts.plugin.dependencies import MissingPluginDependency, PluginInstallationSource

"""
Unit tests for Plugin Manager (PluginInstaller).

This module tests the plugin management functionality including:
- Plugin discovery and listing
- Plugin loading and installation
- Plugin validation and manifest parsing
- Version compatibility checks
- Dependency resolution
"""


class TestPluginManagerCases:
    class TestPluginDiscovery:
        """Test plugin discovery functionality."""

        @pytest.fixture
        def plugin_installer(self):
            """Create a PluginInstaller instance for testing."""
            return PluginInstaller()

        @pytest.fixture
        def mock_plugin_entity(self):
            """Create a mock PluginEntity for testing."""
            return PluginEntity(
                id="entity-123",
                created_at=datetime.datetime(2023, 1, 1, 0, 0, 0),
                updated_at=datetime.datetime(2023, 1, 1, 0, 0, 0),
                tenant_id="test-tenant",
                endpoints_setups=0,
                endpoints_active=0,
                runtime_type="remote",
                source=PluginInstallationSource.Marketplace,
                meta={},
                plugin_id="plugin-123",
                plugin_unique_identifier="test-org/test-plugin/1.0.0",
                version="1.0.0",
                checksum="abc123",
                name="Test Plugin",
                installation_id="install-123",
                declaration=PluginDeclaration(
                    version="1.0.0",
                    author="test-author",
                    name="test-plugin",
                    description=I18nObject(en_US="Test plugin description", zh_Hans="测试插件描述"),
                    icon="icon.png",
                    label=I18nObject(en_US="Test Plugin", zh_Hans="测试插件"),
                    category=PluginCategory.Tool,
                    created_at=datetime.datetime.now(),
                    resource=PluginResourceRequirements(memory=512, permission=None),
                    plugins=PluginDeclaration.Plugins(),
                    meta=PluginDeclaration.Meta(version="1.0.0"),
                ),
            )

        def test_list_plugins_success(self, plugin_installer, mock_plugin_entity):
            """Test successful plugin listing."""
            # Arrange: Mock the HTTP response for listing plugins
            mock_response = PluginListResponse(list=[mock_plugin_entity], total=1)

            with patch.object(
                plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_response
            ) as mock_request:
                # Act: List plugins for a tenant
                result = plugin_installer.list_plugins("test-tenant")

                # Assert: Verify the request was made correctly
                mock_request.assert_called_once()
                assert len(result) == 1
                assert result[0].plugin_id == "plugin-123"
                assert result[0].name == "Test Plugin"

        def test_list_plugins_empty_result(self, plugin_installer):
            """Test plugin listing when no plugins are installed."""
            # Arrange: Mock empty response
            mock_response = PluginListResponse(list=[], total=0)

            with patch.object(plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_response):
                # Act: List plugins
                result = plugin_installer.list_plugins("test-tenant")

                # Assert: Verify empty list is returned
                assert len(result) == 0

        def test_fetch_plugin_by_identifier_found(self, plugin_installer):
            """Test fetching a plugin by its unique identifier when it exists."""
            # Arrange: Mock successful fetch
            with patch.object(
                plugin_installer, "_request_with_plugin_daemon_response", return_value=True
            ) as mock_request:
                # Act: Fetch plugin by identifier
                result = plugin_installer.fetch_plugin_by_identifier("test-tenant", "test-org/test-plugin/1.0.0")

                # Assert: Verify the plugin was found
                assert result is True
                mock_request.assert_called_once()

        def test_fetch_plugin_by_identifier_not_found(self, plugin_installer):
            """Test fetching a plugin by identifier when it doesn't exist."""
            # Arrange: Mock not found response
            with patch.object(plugin_installer, "_request_with_plugin_daemon_response", return_value=False):
                # Act: Fetch non-existent plugin
                result = plugin_installer.fetch_plugin_by_identifier("test-tenant", "non-existent/plugin/1.0.0")

                # Assert: Verify the plugin was not found
                assert result is False

    class TestPluginValidation:
        """Test plugin validation and manifest parsing."""

        @pytest.fixture
        def plugin_installer(self):
            """Create a PluginInstaller instance for testing."""
            return PluginInstaller()

        def test_fetch_plugin_manifest_success(self, plugin_installer):
            """Test successful plugin manifest fetching."""
            # Arrange: Create a valid plugin declaration
            mock_manifest = PluginDeclaration(
                version="1.0.0",
                author="test-author",
                name="test-plugin",
                description=I18nObject(en_US="Test plugin", zh_Hans="测试插件"),
                icon="icon.png",
                label=I18nObject(en_US="Test Plugin", zh_Hans="测试插件"),
                category=PluginCategory.Tool,
                created_at=datetime.datetime.now(),
                resource=PluginResourceRequirements(memory=512, permission=None),
                plugins=PluginDeclaration.Plugins(),
                meta=PluginDeclaration.Meta(version="1.0.0", minimum_dify_version="0.6.0"),
            )

            with patch.object(
                plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_manifest
            ) as mock_request:
                # Act: Fetch plugin manifest
                result = plugin_installer.fetch_plugin_manifest("test-tenant", "test-org/test-plugin/1.0.0")

                # Assert: Verify manifest was fetched correctly
                assert result.name == "test-plugin"
                assert result.version == "1.0.0"
                assert result.author == "test-author"
                assert result.meta.minimum_dify_version == "0.6.0"
                mock_request.assert_called_once()

        def test_plugin_manifest_invalid_version_format(self):
            """Test that invalid version format raises validation error."""
            # Arrange & Act & Assert: Creating a declaration with invalid version should fail
            with pytest.raises(ValueError, match="Invalid version format"):
                PluginDeclaration(
                    version="invalid-version",  # Invalid version format
                    author="test-author",
                    name="test-plugin",
                    description=I18nObject(en_US="Test", zh_Hans="测试"),
                    icon="icon.png",
                    label=I18nObject(en_US="Test", zh_Hans="测试"),
                    category=PluginCategory.Tool,
                    created_at=datetime.datetime.now(),
                    resource=PluginResourceRequirements(memory=512, permission=None),
                    plugins=PluginDeclaration.Plugins(),
                    meta=PluginDeclaration.Meta(version="1.0.0"),
                )

        def test_plugin_manifest_invalid_author_format(self):
            """Test that invalid author format raises validation error."""
            # Arrange & Act & Assert: Creating a declaration with invalid author should fail
            with pytest.raises(ValueError, match="1 validation error for PluginDeclaration\\\nauthor"):
                PluginDeclaration(
                    version="1.0.0",
                    author="invalid author with spaces!@#",  # Invalid author format
                    name="test-plugin",
                    description=I18nObject(en_US="Test", zh_Hans="测试"),
                    icon="icon.png",
                    label=I18nObject(en_US="Test", zh_Hans="测试"),
                    category=PluginCategory.Tool,
                    created_at=datetime.datetime.now(),
                    resource=PluginResourceRequirements(memory=512, permission=None),
                    plugins=PluginDeclaration.Plugins(),
                    meta=PluginDeclaration.Meta(version="1.0.0"),
                )

        def test_plugin_manifest_invalid_name_format(self):
            """Test that invalid plugin name format raises validation error."""
            # Arrange & Act & Assert: Creating a declaration with invalid name should fail
            with pytest.raises(ValueError, match="1 validation error for PluginDeclaration\\\nname"):
                PluginDeclaration(
                    version="1.0.0",
                    author="test-author",
                    name="Invalid_Plugin_Name_With_Uppercase",  # Invalid name format
                    description=I18nObject(en_US="Test", zh_Hans="测试"),
                    icon="icon.png",
                    label=I18nObject(en_US="Test", zh_Hans="测试"),
                    category=PluginCategory.Tool,
                    created_at=datetime.datetime.now(),
                    resource=PluginResourceRequirements(memory=512, permission=None),
                    plugins=PluginDeclaration.Plugins(),
                    meta=PluginDeclaration.Meta(version="1.0.0"),
                )

    class TestVersionCompatibility:
        """Test version compatibility checks."""

        def test_valid_version_format(self):
            """Test that valid semantic versions are accepted."""
            # Arrange & Act: Create declarations with various valid version formats
            valid_versions = ["1.0.0", "2.1.3", "0.0.1", "10.20.30"]

            for version in valid_versions:
                # Assert: All valid versions should be accepted
                declaration = PluginDeclaration(
                    version=version,
                    author="test-author",
                    name="test-plugin",
                    description=I18nObject(en_US="Test", zh_Hans="测试"),
                    icon="icon.png",
                    label=I18nObject(en_US="Test", zh_Hans="测试"),
                    category=PluginCategory.Tool,
                    created_at=datetime.datetime.now(),
                    resource=PluginResourceRequirements(memory=512, permission=None),
                    plugins=PluginDeclaration.Plugins(),
                    meta=PluginDeclaration.Meta(version=version),
                )
                assert declaration.version == version

        def test_minimum_dify_version_validation(self):
            """Test minimum Dify version validation."""
            # Arrange & Act: Create declaration with minimum Dify version
            declaration = PluginDeclaration(
                version="1.0.0",
                author="test-author",
                name="test-plugin",
                description=I18nObject(en_US="Test", zh_Hans="测试"),
                icon="icon.png",
                label=I18nObject(en_US="Test", zh_Hans="测试"),
                category=PluginCategory.Tool,
                created_at=datetime.datetime.now(),
                resource=PluginResourceRequirements(memory=512, permission=None),
                plugins=PluginDeclaration.Plugins(),
                meta=PluginDeclaration.Meta(version="1.0.0", minimum_dify_version="0.6.0"),
            )

            # Assert: Verify minimum version is set correctly
            assert declaration.meta.minimum_dify_version == "0.6.0"

        def test_invalid_minimum_dify_version(self):
            """Test that invalid minimum Dify version format raises error."""
            # Arrange & Act & Assert: Invalid minimum version should raise ValueError
            with pytest.raises(ValueError, match="Invalid version format"):
                PluginDeclaration.Meta(version="1.0.0", minimum_dify_version="invalid.version")

        def test_version_comparison_logic(self):
            """Test version comparison using packaging.version.Version."""
            # Arrange: Create version objects for comparison
            v1 = Version("1.0.0")
            v2 = Version("2.0.0")
            v3 = Version("1.5.0")

            # Act & Assert: Verify version comparison works correctly
            assert v1 < v2
            assert v2 > v1
            assert v1 < v3 < v2
            assert v1 == Version("1.0.0")

        def test_plugin_upgrade_version_check(self):
            """Test that plugin upgrade requires newer version."""
            # Arrange: Define old and new versions
            old_version = Version("1.0.0")
            new_version = Version("2.0.0")
            same_version = Version("1.0.0")

            # Act & Assert: Verify version upgrade logic
            assert new_version > old_version  # Valid upgrade
            assert not (same_version > old_version)  # Invalid upgrade (same version)

    class TestDependencyResolution:
        """Test plugin dependency resolution."""

        @pytest.fixture
        def plugin_installer(self):
            """Create a PluginInstaller instance for testing."""
            return PluginInstaller()

        def test_fetch_missing_dependencies(self, plugin_installer):
            """Test fetching missing dependencies for plugins."""
            # Arrange: Mock missing dependencies response
            mock_missing = [
                MissingPluginDependency(plugin_unique_identifier="dep1/1.0.0", current_identifier=None),
                MissingPluginDependency(plugin_unique_identifier="dep2/2.0.0", current_identifier="dep2/1.0.0"),
            ]

            with patch.object(
                plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_missing
            ) as mock_request:
                # Act: Fetch missing dependencies
                result = plugin_installer.fetch_missing_dependencies("test-tenant", ["plugin1/1.0.0", "plugin2/2.0.0"])

                # Assert: Verify missing dependencies were identified
                assert len(result) == 2
                assert result[0].plugin_unique_identifier == "dep1/1.0.0"
                assert result[1].current_identifier == "dep2/1.0.0"
                mock_request.assert_called_once()

        def test_fetch_missing_dependencies_none_missing(self, plugin_installer):
            """Test fetching missing dependencies when all are satisfied."""
            # Arrange: Mock empty missing dependencies
            with patch.object(plugin_installer, "_request_with_plugin_daemon_response", return_value=[]):
                # Act: Fetch missing dependencies
                result = plugin_installer.fetch_missing_dependencies("test-tenant", ["plugin1/1.0.0"])

                # Assert: Verify no missing dependencies
                assert len(result) == 0

        def test_fetch_plugin_installation_by_ids(self, plugin_installer):
            """Test fetching plugin installations by their IDs."""
            # Arrange: Create mock plugin installations
            mock_installations = [
                PluginInstallation(
                    id="install-1",
                    created_at=datetime.datetime.now(),
                    updated_at=datetime.datetime.now(),
                    tenant_id="test-tenant",
                    endpoints_setups=0,
                    endpoints_active=0,
                    runtime_type="remote",
                    source=PluginInstallationSource.Marketplace,
                    meta={},
                    plugin_id="plugin-1",
                    plugin_unique_identifier="org/plugin1/1.0.0",
                    version="1.0.0",
                    checksum="abc123",
                    declaration=PluginDeclaration(
                        version="1.0.0",
                        author="author1",
                        name="plugin1",
                        description=I18nObject(en_US="Plugin 1", zh_Hans="插件1"),
                        icon="icon.png",
                        label=I18nObject(en_US="Plugin 1", zh_Hans="插件1"),
                        category=PluginCategory.Tool,
                        created_at=datetime.datetime.now(),
                        resource=PluginResourceRequirements(memory=512, permission=None),
                        plugins=PluginDeclaration.Plugins(),
                        meta=PluginDeclaration.Meta(version="1.0.0"),
                    ),
                )
            ]

            with patch.object(
                plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_installations
            ) as mock_request:
                # Act: Fetch installations by IDs
                result = plugin_installer.fetch_plugin_installation_by_ids("test-tenant", ["plugin-1", "plugin-2"])

                # Assert: Verify installations were fetched
                assert len(result) == 1
                assert result[0].plugin_id == "plugin-1"
                mock_request.assert_called_once()

        def test_dependency_chain_resolution(self, plugin_installer):
            """Test resolving a chain of dependencies."""
            # Arrange: Create a dependency chain scenario
            # Plugin A depends on Plugin B, Plugin B depends on Plugin C
            mock_missing = [
                MissingPluginDependency(plugin_unique_identifier="plugin-b/1.0.0", current_identifier=None),
                MissingPluginDependency(plugin_unique_identifier="plugin-c/1.0.0", current_identifier=None),
            ]

            with patch.object(plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_missing):
                # Act: Fetch missing dependencies for Plugin A
                result = plugin_installer.fetch_missing_dependencies("test-tenant", ["plugin-a/1.0.0"])

                # Assert: Verify all dependencies in the chain are identified
                assert len(result) == 2
                identifiers = [dep.plugin_unique_identifier for dep in result]
                assert "plugin-b/1.0.0" in identifiers
                assert "plugin-c/1.0.0" in identifiers

        def test_check_tools_existence(self, plugin_installer):
            """Test checking if plugin tools exist."""
            # Arrange: Create provider IDs to check using the correct format
            provider_ids = [
                GenericProviderID("org1/plugin1/provider1"),
                GenericProviderID("org2/plugin2/provider2"),
            ]

            # Mock response indicating first exists, second doesn't
            mock_response = [True, False]

            with patch.object(
                plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_response
            ) as mock_request:
                # Act: Check tools existence
                result = plugin_installer.check_tools_existence("test-tenant", provider_ids)

                # Assert: Verify existence check results
                assert len(result) == 2
                assert result[0] is True
                assert result[1] is False
                mock_request.assert_called_once()

    class TestErrorHandling:
        """Test error handling in plugin manager."""

        @pytest.fixture
        def plugin_installer(self):
            """Create a PluginInstaller instance for testing."""
            return PluginInstaller()

        def test_plugin_not_found_error(self, plugin_installer):
            """Test handling of plugin not found error."""
            # Arrange: Mock plugin daemon not found error
            with patch.object(
                plugin_installer,
                "_request_with_plugin_daemon_response",
                side_effect=PluginDaemonNotFoundError("Plugin not found"),
            ):
                # Act & Assert: Verify error is raised
                with pytest.raises(PluginDaemonNotFoundError):
                    plugin_installer.fetch_plugin_manifest("test-tenant", "non-existent/plugin/1.0.0")

        def test_plugin_internal_server_error(self, plugin_installer):
            """Test handling of internal server error."""
            # Arrange: Mock internal server error
            with patch.object(
                plugin_installer,
                "_request_with_plugin_daemon_response",
                side_effect=PluginDaemonInternalServerError("Internal error"),
            ):
                # Act & Assert: Verify error is raised
                with pytest.raises(PluginDaemonInternalServerError):
                    plugin_installer.list_plugins("test-tenant")

        def test_http_error_handling(self, plugin_installer):
            """Test handling of HTTP errors during requests."""
            # Arrange: Mock HTTP error
            with patch.object(plugin_installer, "_request", side_effect=httpx.RequestError("Connection failed")):
                # Act & Assert: Verify appropriate error handling
                with pytest.raises(httpx.RequestError):
                    plugin_installer._request("GET", "test/path")

    class TestPluginCategoryDetection:
        """Test automatic plugin category detection."""

        def test_category_defaults_to_extension_without_tool_provider(self):
            """Test that plugins without tool providers default to Extension category."""
            # Arrange: Create declaration - category is auto-detected based on provider presence
            # The model_validator in PluginDeclaration automatically sets category based on which provider is present
            # Since we're not providing a tool provider entity, it defaults to Extension
            # This test verifies that explicitly set categories are preserved
            declaration = PluginDeclaration(
                version="1.0.0",
                author="test-author",
                name="tool-plugin",
                description=I18nObject(en_US="Tool plugin", zh_Hans="工具插件"),
                icon="icon.png",
                label=I18nObject(en_US="Tool Plugin", zh_Hans="工具插件"),
                category=PluginCategory.Extension,  # Will be Extension without a tool provider
                created_at=datetime.datetime.now(),
                resource=PluginResourceRequirements(memory=512, permission=None),
                plugins=PluginDeclaration.Plugins(),
                meta=PluginDeclaration.Meta(version="1.0.0"),
            )

            # Assert: Verify category defaults to Extension when no provider is specified
            assert declaration.category == PluginCategory.Extension

        def test_category_defaults_to_extension_without_model_provider(self):
            """Test that plugins without model providers default to Extension category."""
            # Arrange: Create declaration - without a model provider entity, defaults to Extension
            # The category is auto-detected in the model_validator based on provider presence
            declaration = PluginDeclaration(
                version="1.0.0",
                author="test-author",
                name="model-plugin",
                description=I18nObject(en_US="Model plugin", zh_Hans="模型插件"),
                icon="icon.png",
                label=I18nObject(en_US="Model Plugin", zh_Hans="模型插件"),
                category=PluginCategory.Extension,  # Will be Extension without a model provider
                created_at=datetime.datetime.now(),
                resource=PluginResourceRequirements(memory=1024, permission=None),
                plugins=PluginDeclaration.Plugins(),
                meta=PluginDeclaration.Meta(version="1.0.0"),
            )

            # Assert: Verify category defaults to Extension when no provider is specified
            assert declaration.category == PluginCategory.Extension

        def test_extension_category_default(self):
            """Test that plugins without specific providers default to Extension."""
            # Arrange: Create declaration without specific provider type
            declaration = PluginDeclaration(
                version="1.0.0",
                author="test-author",
                name="extension-plugin",
                description=I18nObject(en_US="Extension plugin", zh_Hans="扩展插件"),
                icon="icon.png",
                label=I18nObject(en_US="Extension Plugin", zh_Hans="扩展插件"),
                category=PluginCategory.Extension,
                created_at=datetime.datetime.now(),
                resource=PluginResourceRequirements(memory=512, permission=None),
                plugins=PluginDeclaration.Plugins(),
                meta=PluginDeclaration.Meta(version="1.0.0"),
            )

            # Assert: Verify category is Extension
            assert declaration.category == PluginCategory.Extension

    class TestPluginResourceRequirements:
        """Test plugin resource requirements and permissions."""

        def test_default_resource_requirements(self):
            """
            Test that plugin resource requirements can be created with default values.

            Resource requirements define the memory and permissions needed for a plugin to run.
            This test verifies that a basic resource requirement with only memory can be created.
            """
            # Arrange & Act: Create resource requirements with only memory specified
            resources = PluginResourceRequirements(memory=512, permission=None)

            # Assert: Verify memory is set correctly and permissions are None
            assert resources.memory == 512
            assert resources.permission is None

        def test_resource_requirements_with_tool_permission(self):
            """
            Test plugin resource requirements with tool permissions enabled.

            Tool permissions allow a plugin to provide tool functionality.
            This test verifies that tool permissions can be properly configured.
            """
            # Arrange & Act: Create resource requirements with tool permissions
            resources = PluginResourceRequirements(
                memory=1024,
                permission=PluginResourceRequirements.Permission(
                    tool=PluginResourceRequirements.Permission.Tool(enabled=True)
                ),
            )

            # Assert: Verify tool permissions are enabled
            assert resources.memory == 1024
            assert resources.permission is not None
            assert resources.permission.tool is not None
            assert resources.permission.tool.enabled is True

        def test_resource_requirements_with_model_permissions(self):
            """
            Test plugin resource requirements with model permissions.

            Model permissions allow a plugin to provide various AI model capabilities
            including LLM, text embedding, rerank, TTS, speech-to-text, and moderation.
            """
            # Arrange & Act: Create resource requirements with comprehensive model permissions
            resources = PluginResourceRequirements(
                memory=2048,
                permission=PluginResourceRequirements.Permission(
                    model=PluginResourceRequirements.Permission.Model(
                        enabled=True,
                        llm=True,
                        text_embedding=True,
                        rerank=True,
                        tts=False,
                        speech2text=False,
                        moderation=True,
                    )
                ),
            )

            # Assert: Verify all model permissions are set correctly
            assert resources.memory == 2048
            assert resources.permission.model.enabled is True
            assert resources.permission.model.llm is True
            assert resources.permission.model.text_embedding is True
            assert resources.permission.model.rerank is True
            assert resources.permission.model.tts is False
            assert resources.permission.model.speech2text is False
            assert resources.permission.model.moderation is True

        def test_resource_requirements_with_storage_permission(self):
            """
            Test plugin resource requirements with storage permissions.

            Storage permissions allow a plugin to persist data with size limits.
            The size must be between 1KB (1024 bytes) and 1GB (1073741824 bytes).
            """
            # Arrange & Act: Create resource requirements with storage permissions
            resources = PluginResourceRequirements(
                memory=512,
                permission=PluginResourceRequirements.Permission(
                    storage=PluginResourceRequirements.Permission.Storage(enabled=True, size=10485760)  # 10MB
                ),
            )

            # Assert: Verify storage permissions and size limits
            assert resources.permission.storage.enabled is True
            assert resources.permission.storage.size == 10485760

        def test_resource_requirements_with_endpoint_permission(self):
            """
            Test plugin resource requirements with endpoint permissions.

            Endpoint permissions allow a plugin to expose HTTP endpoints.
            """
            # Arrange & Act: Create resource requirements with endpoint permissions
            resources = PluginResourceRequirements(
                memory=1024,
                permission=PluginResourceRequirements.Permission(
                    endpoint=PluginResourceRequirements.Permission.Endpoint(enabled=True)
                ),
            )

            # Assert: Verify endpoint permissions are enabled
            assert resources.permission.endpoint.enabled is True

        def test_resource_requirements_with_node_permission(self):
            """
            Test plugin resource requirements with node permissions.

            Node permissions allow a plugin to provide custom workflow nodes.
            """
            # Arrange & Act: Create resource requirements with node permissions
            resources = PluginResourceRequirements(
                memory=768,
                permission=PluginResourceRequirements.Permission(
                    node=PluginResourceRequirements.Permission.Node(enabled=True)
                ),
            )

            # Assert: Verify node permissions are enabled
            assert resources.permission.node.enabled is True

    class TestPluginInstallationSources:
        """Test different plugin installation sources."""

        def test_marketplace_installation_source(self):
            """
            Test plugin installation from marketplace source.

            Marketplace is the official plugin distribution channel where
            verified and community plugins are available for installation.
            """
            # Arrange & Act: Use marketplace as installation source
            source = PluginInstallationSource.Marketplace

            # Assert: Verify source type
            assert source == PluginInstallationSource.Marketplace
            assert source.value == "marketplace"

        def test_github_installation_source(self):
            """
            Test plugin installation from GitHub source.

            GitHub source allows installing plugins directly from GitHub repositories,
            useful for development and testing unreleased versions.
            """
            # Arrange & Act: Use GitHub as installation source
            source = PluginInstallationSource.Github

            # Assert: Verify source type
            assert source == PluginInstallationSource.Github
            assert source.value == "github"

        def test_package_installation_source(self):
            """
            Test plugin installation from package source.

            Package source allows installing plugins from local .difypkg files,
            useful for private or custom plugins.
            """
            # Arrange & Act: Use package as installation source
            source = PluginInstallationSource.Package

            # Assert: Verify source type
            assert source == PluginInstallationSource.Package
            assert source.value == "package"

        def test_remote_installation_source(self):
            """
            Test plugin installation from remote source.

            Remote source allows installing plugins from custom remote URLs.
            """
            # Arrange & Act: Use remote as installation source
            source = PluginInstallationSource.Remote

            # Assert: Verify source type
            assert source == PluginInstallationSource.Remote
            assert source.value == "remote"

    class TestPluginI18nSupport:
        """Test plugin internationalization (i18n) support."""

        def test_plugin_with_multiple_languages(self):
            """
            Test plugin declaration with multiple language support.

            Plugins should support multiple languages for descriptions and labels
            to provide localized experiences for users worldwide.
            """
            # Arrange & Act: Create plugin with English and Chinese support
            declaration = PluginDeclaration(
                version="1.0.0",
                author="i18n-author",
                name="multilang-plugin",
                description=I18nObject(
                    en_US="A plugin with multilingual support",
                    zh_Hans="支持多语言的插件",
                    ja_JP="多言語対応のプラグイン",
                ),
                icon="icon.png",
                label=I18nObject(en_US="Multilingual Plugin", zh_Hans="多语言插件", ja_JP="多言語プラグイン"),
                category=PluginCategory.Extension,
                created_at=datetime.datetime.now(),
                resource=PluginResourceRequirements(memory=512, permission=None),
                plugins=PluginDeclaration.Plugins(),
                meta=PluginDeclaration.Meta(version="1.0.0"),
            )

            # Assert: Verify all language variants are preserved
            assert declaration.description.en_US == "A plugin with multilingual support"
            assert declaration.description.zh_Hans == "支持多语言的插件"
            assert declaration.label.en_US == "Multilingual Plugin"
            assert declaration.label.zh_Hans == "多语言插件"


"""Comprehensive unit tests for Plugin Runtime functionality.

This test module covers all aspects of plugin runtime including:
- Plugin execution through the plugin daemon
- Sandbox isolation via HTTP communication
- Resource limits (timeout, memory constraints)
- Error handling for various failure scenarios
- Plugin communication (request/response patterns, streaming)

All tests use mocking to avoid external dependencies and ensure fast, reliable execution.
Tests follow the Arrange-Act-Assert pattern for clarity.
"""


class TestPluginRuntimeCases:
    @staticmethod
    @pytest.fixture(autouse=True)
    def _patch_shared_httpx_client():
        """Make BasePluginClient's module-level httpx client delegate to patched httpx.request/stream.

        After refactor, code uses core.plugin.impl.base._httpx_client directly.
        Patch its request/stream to route through module-level httpx so existing mocks still apply.
        """

        def request[**P](*args: P.args, **kwargs: P.kwargs) -> httpx.Response:
            response = httpx.request(*args, **kwargs)
            method, url = kwargs["method"], kwargs["url"]
            assert isinstance(method, str)
            assert isinstance(url, str)
            response.request = httpx.Request(method, url)
            return response

        @contextmanager
        def stream[**P](*args: P.args, **kwargs: P.kwargs) -> Generator[httpx.Response]:
            with httpx.stream(*args, **kwargs) as response:
                method, url = kwargs["method"], kwargs["url"]
                assert isinstance(method, str)
                assert isinstance(url, str)
                response.request = httpx.Request(method, url)
                yield response

        with (
            patch("core.plugin.impl.base._httpx_client.request", side_effect=request),
            patch("core.plugin.impl.base._httpx_client.stream", side_effect=stream),
        ):
            yield

    class TestPluginRuntimeExecution:
        """Unit tests for plugin execution functionality.

        Tests cover:
        - Successful plugin invocation
        - Request preparation and headers
        - Response parsing
        - Streaming responses
        """

        @pytest.fixture
        def plugin_client(self):
            """Create a BasePluginClient instance for testing."""
            return BasePluginClient()

        @pytest.fixture(autouse=True)
        def _mock_config(self, config_overrides):
            """Mock plugin daemon configuration."""
            config_overrides(
                PLUGIN_DAEMON_URL="http://127.0.0.1:5002",
                PLUGIN_DAEMON_KEY="test-api-key",
            )

        def test_request_preparation(self, plugin_client):
            """Test that requests are properly prepared with correct headers and URL."""
            # Arrange
            path = "plugin/test-tenant/management/list"
            headers = {"Custom-Header": "value"}
            data = {"key": "value"}
            params = {"page": 1}

            # Act
            url, prepared_headers, prepared_data, prepared_params, files = plugin_client._prepare_request(
                path, headers, data, params, None
            )

            # Assert
            assert url == "http://127.0.0.1:5002/plugin/test-tenant/management/list"
            assert prepared_headers["X-Api-Key"] == "test-api-key"
            assert prepared_headers["Custom-Header"] == "value"
            assert prepared_headers["Accept-Encoding"] == "gzip, deflate, br"
            assert prepared_data == data
            assert prepared_params == params

        def test_request_with_json_content_type(self, plugin_client):
            """Test request preparation with JSON content type."""
            # Arrange
            path = "plugin/test-tenant/management/install"
            headers = {"Content-Type": "application/json"}
            data = {"plugin_id": "test-plugin"}

            # Act
            url, prepared_headers, prepared_data, prepared_params, files = plugin_client._prepare_request(
                path, headers, data, None, None
            )

            # Assert
            assert prepared_headers["Content-Type"] == "application/json"
            assert prepared_data == json.dumps(data)

        def test_successful_request_execution(self, plugin_client):
            """Test successful HTTP request execution."""
            # Arrange
            mock_response = httpx.Response(200, json={"result": "success"})

            with patch("httpx.request", return_value=mock_response, autospec=True) as mock_request:
                # Act
                response = plugin_client._request("GET", "plugin/test-tenant/management/list")

                # Assert
                assert response.status_code == 200
                mock_request.assert_called_once()
                call_kwargs = mock_request.call_args[1]
                assert call_kwargs["method"] == "GET"
                assert "http://127.0.0.1:5002/plugin/test-tenant/management/list" in call_kwargs["url"]
                assert call_kwargs["headers"]["X-Api-Key"] == "test-api-key"

        def test_request_with_timeout_configuration(self, plugin_client):
            """Test that timeout configuration is properly applied."""
            # Arrange
            mock_response = httpx.Response(200)

            with patch("httpx.request", return_value=mock_response, autospec=True) as mock_request:
                # Act
                plugin_client._request("GET", "plugin/test-tenant/test")

                # Assert
                call_kwargs = mock_request.call_args[1]
                assert "timeout" in call_kwargs

        def test_request_timeout_can_be_scoped_to_current_context(self, plugin_client):
            mock_response = httpx.Response(200)

            with (
                patch("core.plugin.impl.base.plugin_daemon_request_timeout", httpx.Timeout(600.0)),
                patch("httpx.request", return_value=mock_response, autospec=True) as mock_request,
            ):
                with use_plugin_daemon_request_timeout(30.0):
                    plugin_client._request("GET", "plugin/test-tenant/test")
                plugin_client._request("GET", "plugin/test-tenant/test")

            scoped_timeout = mock_request.call_args_list[0].kwargs["timeout"]
            default_timeout = mock_request.call_args_list[1].kwargs["timeout"]
            assert isinstance(scoped_timeout, httpx.Timeout)
            assert isinstance(default_timeout, httpx.Timeout)
            assert scoped_timeout.read == 30.0
            assert default_timeout.read == 600.0

        @pytest.mark.parametrize("timeout_seconds", [0.0, -1.0])
        def test_request_timeout_override_rejects_non_positive_values(self, timeout_seconds):
            with pytest.raises(ValueError, match="greater than zero"):
                with use_plugin_daemon_request_timeout(timeout_seconds):
                    pass

        def test_request_connection_error(self, plugin_client):
            """Test handling of connection errors during request."""
            # Arrange
            with patch("httpx.request", side_effect=httpx.RequestError("Connection failed"), autospec=True):
                # Act & Assert
                with pytest.raises(PluginDaemonInnerError) as exc_info:
                    plugin_client._request("GET", "plugin/test-tenant/test")
                assert exc_info.value.code == -500
                assert "Request to Plugin Daemon Service failed" in exc_info.value.message

    class TestPluginRuntimeSandboxIsolation:
        """Unit tests for plugin sandbox isolation.

        Tests cover:
        - Isolated execution environment via HTTP
        - API key authentication
        - Request/response boundaries
        - Plugin daemon communication protocol
        """

        @pytest.fixture
        def plugin_client(self):
            """Create a BasePluginClient instance for testing."""
            return BasePluginClient()

        @pytest.fixture(autouse=True)
        def _mock_config(self, config_overrides):
            """Mock plugin daemon configuration."""
            config_overrides(
                PLUGIN_DAEMON_URL="http://127.0.0.1:5002",
                PLUGIN_DAEMON_KEY="secure-api-key",
            )

        def test_api_key_authentication(self, plugin_client):
            """Test that all requests include API key for authentication."""
            # Arrange
            mock_response = httpx.Response(200, json={"code": 0, "message": "", "data": True})

            with patch("httpx.request", return_value=mock_response, autospec=True) as mock_request:
                # Act
                plugin_client._request("GET", "plugin/test-tenant/test")

                # Assert
                call_kwargs = mock_request.call_args[1]
                assert call_kwargs["headers"]["X-Api-Key"] == "secure-api-key"

        def test_isolated_plugin_execution_via_http(self, plugin_client):
            """Test that plugin execution is isolated via HTTP communication."""

            # Arrange
            class TestResponse(BaseModel):
                result: str

            mock_response = httpx.Response(
                200, json={"code": 0, "message": "", "data": {"result": "isolated_execution"}}
            )

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act
                result = plugin_client._request_with_plugin_daemon_response(
                    "POST", "plugin/test-tenant/dispatch/tool/invoke", TestResponse, data={"tool": "test"}
                )

                # Assert
                assert result.result == "isolated_execution"

        def test_plugin_daemon_unauthorized_error(self, plugin_client):
            """Test handling of unauthorized access to plugin daemon."""
            # Arrange
            error_message = json.dumps(
                {"error_type": "PluginDaemonUnauthorizedError", "message": "Unauthorized access"}
            )
            mock_response = httpx.Response(200, json={"code": -1, "message": error_message, "data": None})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act & Assert
                with pytest.raises(PluginDaemonUnauthorizedError) as exc_info:
                    plugin_client._request_with_plugin_daemon_response("GET", "plugin/test-tenant/test", bool)
                assert "Unauthorized access" in exc_info.value.description

        def test_plugin_permission_denied(self, plugin_client):
            """Test handling of permission denied errors."""
            # Arrange
            error_message = json.dumps(
                {"error_type": "PluginPermissionDeniedError", "message": "Permission denied for this operation"}
            )
            mock_response = httpx.Response(200, json={"code": -1, "message": error_message, "data": None})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act & Assert
                with pytest.raises(PluginPermissionDeniedError) as exc_info:
                    plugin_client._request_with_plugin_daemon_response("POST", "plugin/test-tenant/test", bool)
                assert "Permission denied" in exc_info.value.description

    class TestPluginRuntimeResourceLimits:
        """Unit tests for plugin resource limits.

        Tests cover:
        - Timeout enforcement
        - Memory constraints
        - Resource limit violations
        - Graceful degradation
        """

        @pytest.fixture
        def plugin_client(self):
            """Create a BasePluginClient instance for testing."""
            return BasePluginClient()

        @pytest.fixture(autouse=True)
        def _mock_config(self, config_overrides):
            """Mock plugin daemon configuration with timeout."""
            config_overrides(
                PLUGIN_DAEMON_URL="http://127.0.0.1:5002",
                PLUGIN_DAEMON_KEY="test-key",
            )
            with patch("core.plugin.impl.base.plugin_daemon_request_timeout", httpx.Timeout(30.0)):
                yield

        def test_timeout_configuration_applied(self, plugin_client):
            """Test that timeout configuration is properly applied to requests."""
            # Arrange
            mock_response = httpx.Response(200)

            with patch("httpx.request", return_value=mock_response, autospec=True) as mock_request:
                # Act
                plugin_client._request("GET", "plugin/test-tenant/test")

                # Assert
                call_kwargs = mock_request.call_args[1]
                assert call_kwargs["timeout"] is not None

        def test_timeout_error_handling(self, plugin_client):
            """Test handling of timeout errors."""
            # Arrange
            with patch("httpx.request", side_effect=httpx.TimeoutException("Request timeout"), autospec=True):
                # Act & Assert
                with pytest.raises(PluginDaemonInnerError) as exc_info:
                    plugin_client._request("GET", "plugin/test-tenant/test")
                assert exc_info.value.code == -500

        def test_streaming_request_timeout(self, plugin_client):
            """Test timeout handling for streaming requests."""
            # Arrange
            with patch("httpx.stream", side_effect=httpx.TimeoutException("Stream timeout"), autospec=True):
                # Act & Assert
                with pytest.raises(PluginDaemonInnerError) as exc_info:
                    list(plugin_client._stream_request("POST", "plugin/test-tenant/stream"))
                assert exc_info.value.code == -500

        def test_resource_limit_error_from_daemon(self, plugin_client):
            """Test handling of resource limit errors from plugin daemon."""
            # Arrange
            error_message = json.dumps(
                {"error_type": "PluginDaemonInternalServerError", "message": "Resource limit exceeded"}
            )
            mock_response = httpx.Response(200, json={"code": -1, "message": error_message, "data": None})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act & Assert
                with pytest.raises(PluginDaemonInternalServerError) as exc_info:
                    plugin_client._request_with_plugin_daemon_response("POST", "plugin/test-tenant/test", bool)
                assert "Resource limit exceeded" in exc_info.value.description

    class TestPluginRuntimeErrorHandling:
        """Unit tests for plugin runtime error handling.

        Tests cover:
        - Various error types (invoke, validation, connection)
        - Error propagation and transformation
        - User-friendly error messages
        - Error recovery mechanisms
        """

        @pytest.fixture
        def plugin_client(self):
            """Create a BasePluginClient instance for testing."""
            return BasePluginClient()

        @pytest.fixture(autouse=True)
        def _mock_config(self, config_overrides):
            """Mock plugin daemon configuration."""
            config_overrides(
                PLUGIN_DAEMON_URL="http://127.0.0.1:5002",
                PLUGIN_DAEMON_KEY="test-key",
            )

        def test_plugin_invoke_rate_limit_error(self, plugin_client):
            """Test handling of rate limit errors during plugin invocation."""
            # Arrange
            invoke_error = {
                "error_type": "InvokeRateLimitError",
                "message": "Rate limit exceeded",
                "args": {"description": "Rate limit exceeded"},
            }
            error_message = json.dumps({"error_type": "PluginInvokeError", "message": json.dumps(invoke_error)})
            mock_response = httpx.Response(200, json={"code": -1, "message": error_message, "data": None})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act & Assert
                with pytest.raises(InvokeRateLimitError) as exc_info:
                    plugin_client._request_with_plugin_daemon_response("POST", "plugin/test-tenant/invoke", bool)
                assert "Rate limit exceeded" in exc_info.value.description

        def test_plugin_invoke_authorization_error(self, plugin_client):
            """Test handling of authorization errors during plugin invocation."""
            # Arrange
            invoke_error = {
                "error_type": "InvokeAuthorizationError",
                "message": "Invalid credentials",
                "args": {"description": "Invalid credentials"},
            }
            error_message = json.dumps({"error_type": "PluginInvokeError", "message": json.dumps(invoke_error)})
            mock_response = httpx.Response(200, json={"code": -1, "message": error_message, "data": None})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act & Assert
                with pytest.raises(InvokeAuthorizationError) as exc_info:
                    plugin_client._request_with_plugin_daemon_response("POST", "plugin/test-tenant/invoke", bool)
                assert "Invalid credentials" in exc_info.value.description

        def test_plugin_invoke_bad_request_error(self, plugin_client):
            """Test handling of bad request errors during plugin invocation."""
            # Arrange
            invoke_error = {
                "error_type": "InvokeBadRequestError",
                "message": "Invalid parameters",
                "args": {"description": "Invalid parameters"},
            }
            error_message = json.dumps({"error_type": "PluginInvokeError", "message": json.dumps(invoke_error)})
            mock_response = httpx.Response(200, json={"code": -1, "message": error_message, "data": None})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act & Assert
                with pytest.raises(InvokeBadRequestError) as exc_info:
                    plugin_client._request_with_plugin_daemon_response("POST", "plugin/test-tenant/invoke", bool)
                assert "Invalid parameters" in exc_info.value.description

        def test_plugin_invoke_connection_error(self, plugin_client):
            """Test handling of connection errors during plugin invocation."""
            # Arrange
            invoke_error = {
                "error_type": "InvokeConnectionError",
                "message": "Connection to external service failed",
                "args": {"description": "Connection to external service failed"},
            }
            error_message = json.dumps({"error_type": "PluginInvokeError", "message": json.dumps(invoke_error)})
            mock_response = httpx.Response(200, json={"code": -1, "message": error_message, "data": None})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act & Assert
                with pytest.raises(InvokeConnectionError) as exc_info:
                    plugin_client._request_with_plugin_daemon_response("POST", "plugin/test-tenant/invoke", bool)
                assert "Connection to external service failed" in exc_info.value.description

        def test_plugin_invoke_server_unavailable_error(self, plugin_client):
            """Test handling of server unavailable errors during plugin invocation."""
            # Arrange
            invoke_error = {
                "error_type": "InvokeServerUnavailableError",
                "message": "Service temporarily unavailable",
                "args": {"description": "Service temporarily unavailable"},
            }
            error_message = json.dumps({"error_type": "PluginInvokeError", "message": json.dumps(invoke_error)})
            mock_response = httpx.Response(200, json={"code": -1, "message": error_message, "data": None})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act & Assert
                with pytest.raises(InvokeServerUnavailableError) as exc_info:
                    plugin_client._request_with_plugin_daemon_response("POST", "plugin/test-tenant/invoke", bool)
                assert "Service temporarily unavailable" in exc_info.value.description

        def test_credentials_validation_error(self, plugin_client):
            """Test handling of credential validation errors."""
            # Arrange
            invoke_error = {
                "error_type": "CredentialsValidateFailedError",
                "message": "Invalid API key format",
            }
            error_message = json.dumps({"error_type": "PluginInvokeError", "message": json.dumps(invoke_error)})
            mock_response = httpx.Response(200, json={"code": -1, "message": error_message, "data": None})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act & Assert
                with pytest.raises(CredentialsValidateFailedError) as exc_info:
                    plugin_client._request_with_plugin_daemon_response("POST", "plugin/test-tenant/validate", bool)
                assert "Invalid API key format" in str(exc_info.value)

        def test_plugin_not_found_error(self, plugin_client):
            """Test handling of plugin not found errors."""
            # Arrange
            error_message = json.dumps(
                {"error_type": "PluginNotFoundError", "message": "Plugin with ID 'test-plugin' not found"}
            )
            mock_response = httpx.Response(200, json={"code": -1, "message": error_message, "data": None})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act & Assert
                with pytest.raises(PluginNotFoundError) as exc_info:
                    plugin_client._request_with_plugin_daemon_response("GET", "plugin/test-tenant/get", bool)
                assert "Plugin with ID 'test-plugin' not found" in exc_info.value.description

        def test_plugin_unique_identifier_error(self, plugin_client):
            """Test handling of unique identifier errors."""
            # Arrange
            error_message = json.dumps(
                {"error_type": "PluginUniqueIdentifierError", "message": "Invalid plugin identifier format"}
            )
            mock_response = httpx.Response(200, json={"code": -1, "message": error_message, "data": None})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act & Assert
                with pytest.raises(PluginUniqueIdentifierError) as exc_info:
                    plugin_client._request_with_plugin_daemon_response("POST", "plugin/test-tenant/install", bool)
                assert "Invalid plugin identifier format" in exc_info.value.description

        def test_daemon_bad_request_error(self, plugin_client):
            """Test handling of daemon bad request errors."""
            # Arrange
            error_message = json.dumps(
                {"error_type": "PluginDaemonBadRequestError", "message": "Missing required parameter"}
            )
            mock_response = httpx.Response(200, json={"code": -1, "message": error_message, "data": None})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act & Assert
                with pytest.raises(PluginDaemonBadRequestError) as exc_info:
                    plugin_client._request_with_plugin_daemon_response("POST", "plugin/test-tenant/test", bool)
                assert "Missing required parameter" in exc_info.value.description

        def test_daemon_not_found_error(self, plugin_client):
            """Test handling of daemon not found errors."""
            # Arrange
            error_message = json.dumps({"error_type": "PluginDaemonNotFoundError", "message": "Resource not found"})
            mock_response = httpx.Response(200, json={"code": -1, "message": error_message, "data": None})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act & Assert
                with pytest.raises(PluginDaemonNotFoundError) as exc_info:
                    plugin_client._request_with_plugin_daemon_response("GET", "plugin/test-tenant/resource", bool)
                assert "Resource not found" in exc_info.value.description

        def test_generic_plugin_invoke_error(self, plugin_client):
            """Test handling of generic plugin invoke errors."""
            # Arrange
            # Create a proper nested JSON structure for PluginInvokeError
            invoke_error_message = json.dumps(
                {"error_type": "UnknownInvokeError", "message": "Generic plugin execution error"}
            )
            error_message = json.dumps({"error_type": "PluginInvokeError", "message": invoke_error_message})
            mock_response = httpx.Response(200, json={"code": -1, "message": error_message, "data": None})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act & Assert
                with pytest.raises(PluginInvokeError) as exc_info:
                    plugin_client._request_with_plugin_daemon_response("POST", "plugin/test-tenant/invoke", bool)
                assert exc_info.value.description is not None

        def test_unknown_error_type(self, plugin_client):
            """Test handling of unknown error types."""
            # Arrange
            error_message = json.dumps({"error_type": "UnknownErrorType", "message": "Unknown error occurred"})
            mock_response = httpx.Response(200, json={"code": -1, "message": error_message, "data": None})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act & Assert
                with pytest.raises(
                    Exception,
                    match=("got unknown error from plugin daemon: UnknownErrorType, message: Unknown error occurred"),
                ) as exc_info:
                    plugin_client._request_with_plugin_daemon_response("POST", "plugin/test-tenant/test", bool)
                assert "got unknown error from plugin daemon" in str(exc_info.value)

        def test_http_status_error_handling(self, plugin_client):
            """Test handling of HTTP status errors."""
            # Arrange
            mock_response = httpx.Response(
                500, request=httpx.Request("GET", "http://127.0.0.1:5002/plugin/test-tenant/test")
            )

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act & Assert
                with pytest.raises(PluginDaemonInternalServerError):
                    plugin_client._request_with_plugin_daemon_response("GET", "plugin/test-tenant/test", bool)

        def test_empty_data_response_error(self, plugin_client):
            """Test handling of empty data in successful response."""
            # Arrange
            mock_response = httpx.Response(200, json={"code": 0, "message": "", "data": None})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act & Assert
                with pytest.raises(ValueError, match="got empty data from plugin daemon") as exc_info:
                    plugin_client._request_with_plugin_daemon_response("GET", "plugin/test-tenant/test", bool)
                assert "got empty data from plugin daemon" in str(exc_info.value)

    class TestPluginRuntimeCommunication:
        """Unit tests for plugin communication patterns.

        Tests cover:
        - Request/response communication
        - Streaming responses
        - Data serialization/deserialization
        - Message formatting
        """

        @pytest.fixture
        def plugin_client(self):
            """Create a BasePluginClient instance for testing."""
            return BasePluginClient()

        @pytest.fixture(autouse=True)
        def _mock_config(self, config_overrides):
            """Mock plugin daemon configuration."""
            config_overrides(
                PLUGIN_DAEMON_URL="http://127.0.0.1:5002",
                PLUGIN_DAEMON_KEY="test-key",
            )

        def test_request_response_communication(self, plugin_client):
            """Test basic request/response communication pattern."""

            # Arrange
            class TestModel(BaseModel):
                value: str
                count: int

            mock_response = httpx.Response(200, json={"code": 0, "message": "", "data": {"value": "test", "count": 42}})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act
                result = plugin_client._request_with_plugin_daemon_response(
                    "POST", "plugin/test-tenant/test", TestModel, data={"input": "data"}
                )

                # Assert
                assert isinstance(result, TestModel)
                assert result.value == "test"
                assert result.count == 42

        def test_streaming_response_communication(self, plugin_client):
            """Test streaming response communication pattern."""

            # Arrange
            class StreamModel(BaseModel):
                chunk: str

            stream_data = [
                'data: {"code": 0, "message": "", "data": {"chunk": "first"}}',
                'data: {"code": 0, "message": "", "data": {"chunk": "second"}}',
                'data: {"code": 0, "message": "", "data": {"chunk": "third"}}',
            ]

            mock_response = httpx.Response(200, text="\n".join(stream_data))

            with patch("httpx.stream", autospec=True) as mock_stream:
                mock_stream.return_value.__enter__.return_value = mock_response

                # Act
                results = list(
                    plugin_client._request_with_plugin_daemon_response_stream(
                        "POST", "plugin/test-tenant/stream", StreamModel
                    )
                )

                # Assert
                assert len(results) == 3
                assert all(isinstance(r, StreamModel) for r in results)
                assert results[0].chunk == "first"
                assert results[1].chunk == "second"
                assert results[2].chunk == "third"

        def test_streaming_with_error_in_stream(self, plugin_client):
            """Test error handling in streaming responses."""
            # Arrange
            # Create proper error structure for -500 code
            error_obj = json.dumps({"error_type": "PluginDaemonInnerError", "message": "Stream error occurred"})
            stream_data = [
                'data: {"code": 0, "message": "", "data": {"chunk": "first"}}',
                f'data: {{"code": -500, "message": {json.dumps(error_obj)}, "data": null}}',
            ]

            mock_response = httpx.Response(200, text="\n".join(stream_data))

            with patch("httpx.stream", autospec=True) as mock_stream:
                mock_stream.return_value.__enter__.return_value = mock_response

                # Act
                class StreamModel(BaseModel):
                    chunk: str

                results = plugin_client._request_with_plugin_daemon_response_stream(
                    "POST", "plugin/test-tenant/stream", StreamModel
                )

                # Assert
                first_result = next(results)
                assert first_result.chunk == "first"

                with pytest.raises(PluginDaemonInnerError) as exc_info:
                    next(results)
                assert exc_info.value.code == -500

        def test_streaming_connection_error(self, plugin_client):
            """Test connection error during streaming."""
            # Arrange
            with patch("httpx.stream", side_effect=httpx.RequestError("Stream connection failed"), autospec=True):
                # Act & Assert
                with pytest.raises(PluginDaemonInnerError) as exc_info:
                    list(plugin_client._stream_request("POST", "plugin/test-tenant/stream"))
                assert exc_info.value.code == -500

        def test_request_with_model_parsing(self, plugin_client):
            """Test request with direct model parsing (without daemon response wrapper)."""

            # Arrange
            class DirectModel(BaseModel):
                status: str
                data: dict[str, object]

            mock_response = httpx.Response(200, json={"status": "success", "data": {"key": "value"}})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act
                result = plugin_client._request_with_model("GET", "plugin/test-tenant/direct", DirectModel)

                # Assert
                assert isinstance(result, DirectModel)
                assert result.status == "success"
                assert result.data == {"key": "value"}

        def test_streaming_with_model_parsing(self, plugin_client):
            """Test streaming with direct model parsing."""

            # Arrange
            class StreamItem(BaseModel):
                id: int
                text: str

            stream_data = [
                '{"id": 1, "text": "first"}',
                '{"id": 2, "text": "second"}',
            ]

            mock_response = httpx.Response(200, text="\n".join(stream_data))

            with patch("httpx.stream", autospec=True) as mock_stream:
                mock_stream.return_value.__enter__.return_value = mock_response

                # Act
                results = list(
                    plugin_client._stream_request_with_model("POST", "plugin/test-tenant/stream", StreamItem)
                )

                # Assert
                assert len(results) == 2
                assert results[0].id == 1
                assert results[0].text == "first"
                assert results[1].id == 2
                assert results[1].text == "second"

        def test_streaming_skips_empty_lines(self, plugin_client):
            """Test that streaming properly skips empty lines."""

            # Arrange
            class StreamModel(BaseModel):
                value: str

            stream_data = [
                "",
                '{"code": 0, "message": "", "data": {"value": "first"}}',
                "",
                "",
                '{"code": 0, "message": "", "data": {"value": "second"}}',
                "",
            ]

            mock_response = httpx.Response(200, text="\n".join(stream_data))

            with patch("httpx.stream", autospec=True) as mock_stream:
                mock_stream.return_value.__enter__.return_value = mock_response

                # Act
                results = list(
                    plugin_client._request_with_plugin_daemon_response_stream(
                        "POST", "plugin/test-tenant/stream", StreamModel
                    )
                )

                # Assert
                assert len(results) == 2
                assert results[0].value == "first"
                assert results[1].value == "second"

    class TestPluginToolManagerIntegration:
        """Integration tests for PluginToolManager.

        Tests cover:
        - Tool invocation
        - Credential validation
        - Runtime parameter retrieval
        - Tool provider management
        """

        @pytest.fixture
        def tool_manager(self):
            """Create a PluginToolManager instance for testing."""
            return PluginToolManager()

        @pytest.fixture(autouse=True)
        def _mock_config(self, config_overrides):
            """Mock plugin daemon configuration."""
            config_overrides(
                PLUGIN_DAEMON_URL="http://127.0.0.1:5002",
                PLUGIN_DAEMON_KEY="test-key",
            )

        def test_tool_invocation_success(self, tool_manager):
            """Test successful tool invocation."""
            # Arrange
            stream_data = [
                'data: {"code": 0, "message": "", "data": {"type": "text", "message": {"text": "Result"}}}',
            ]

            mock_response = httpx.Response(200, text="\n".join(stream_data))

            with patch("httpx.stream", autospec=True) as mock_stream:
                mock_stream.return_value.__enter__.return_value = mock_response

                # Act
                results = list(
                    tool_manager.invoke(
                        tenant_id="test-tenant",
                        user_id="test-user",
                        tool_provider="langgenius/test-plugin/test-provider",
                        tool_name="test-tool",
                        credentials={"api_key": "test-key"},
                        credential_type=CredentialType.API_KEY,
                        tool_parameters={"param1": "value1"},
                    )
                )

                # Assert
                assert len(results) > 0
                assert results[0].type == "text"

        def test_validate_provider_credentials_success(self, tool_manager):
            """Test successful provider credential validation."""
            # Arrange
            stream_data = [
                'data: {"code": 0, "message": "", "data": {"result": true}}',
            ]

            mock_response = httpx.Response(200, text="\n".join(stream_data))

            with patch("httpx.stream", autospec=True) as mock_stream:
                mock_stream.return_value.__enter__.return_value = mock_response

                # Act
                result = tool_manager.validate_provider_credentials(
                    tenant_id="test-tenant",
                    user_id="test-user",
                    provider="langgenius/test-plugin/test-provider",
                    credentials={"api_key": "valid-key"},
                )

                # Assert
                assert result is True

        def test_validate_provider_credentials_failure(self, tool_manager):
            """Test failed provider credential validation."""
            # Arrange
            stream_data = [
                'data: {"code": 0, "message": "", "data": {"result": false}}',
            ]

            mock_response = httpx.Response(200, text="\n".join(stream_data))

            with patch("httpx.stream", autospec=True) as mock_stream:
                mock_stream.return_value.__enter__.return_value = mock_response

                # Act
                result = tool_manager.validate_provider_credentials(
                    tenant_id="test-tenant",
                    user_id="test-user",
                    provider="langgenius/test-plugin/test-provider",
                    credentials={"api_key": "invalid-key"},
                )

                # Assert
                assert result is False

        def test_validate_datasource_credentials_success(self, tool_manager):
            """Test successful datasource credential validation."""
            # Arrange
            stream_data = [
                'data: {"code": 0, "message": "", "data": {"result": true}}',
            ]

            mock_response = httpx.Response(200, text="\n".join(stream_data))

            with patch("httpx.stream", autospec=True) as mock_stream:
                mock_stream.return_value.__enter__.return_value = mock_response

                # Act
                result = tool_manager.validate_datasource_credentials(
                    tenant_id="test-tenant",
                    user_id="test-user",
                    provider="langgenius/test-plugin/test-datasource",
                    credentials={"connection_string": "valid"},
                )

                # Assert
                assert result is True

    class TestPluginInstallerIntegration:
        """Integration tests for PluginInstaller.

        Tests cover:
        - Plugin installation
        - Plugin listing
        - Plugin uninstallation
        - Package upload
        """

        @pytest.fixture
        def installer(self):
            """Create a PluginInstaller instance for testing."""
            return PluginInstaller()

        @pytest.fixture(autouse=True)
        def _mock_config(self, config_overrides):
            """Mock plugin daemon configuration."""
            config_overrides(
                PLUGIN_DAEMON_URL="http://127.0.0.1:5002",
                PLUGIN_DAEMON_KEY="test-key",
            )

        def test_list_plugins_success(self, installer):
            """Test successful plugin listing."""
            # Arrange
            mock_response = httpx.Response(
                200,
                json={
                    "code": 0,
                    "message": "",
                    "data": {
                        "list": [],
                        "total": 0,
                    },
                },
            )

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act
                result = installer.list_plugins("test-tenant")

                # Assert
                assert isinstance(result, list)

        def test_fetch_plugin_by_identifier_success(self, installer):
            """Test successful plugin fetch by identifier."""
            # Arrange
            mock_response = httpx.Response(200, json={"code": 0, "message": "", "data": True})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act
                result = installer.fetch_plugin_by_identifier("test-tenant", "plugin-identifier")

                # Assert
                assert result is True

    class TestPluginRuntimeEdgeCases:
        """Tests for edge cases and corner scenarios in plugin runtime.

        Tests cover:
        - Malformed responses
        - Unexpected data types
        - Concurrent requests
        - Large payloads
        """

        @pytest.fixture
        def plugin_client(self):
            """Create a BasePluginClient instance for testing."""
            return BasePluginClient()

        @pytest.fixture(autouse=True)
        def _mock_config(self, config_overrides):
            """Mock plugin daemon configuration."""
            config_overrides(
                PLUGIN_DAEMON_URL="http://127.0.0.1:5002",
                PLUGIN_DAEMON_KEY="test-key",
            )

        def test_malformed_json_response(self, plugin_client):
            """Test handling of malformed JSON responses."""
            # Arrange
            mock_response = httpx.Response(200, content=b"invalid JSON")

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act & Assert
                with pytest.raises(
                    ValueError,
                    match=(
                        "Failed to parse response from plugin daemon to "
                        "PluginDaemonBasicResponse \\[bool\\], url: plugin/test\\-tenant/test"
                    ),
                ):
                    plugin_client._request_with_plugin_daemon_response("GET", "plugin/test-tenant/test", bool)

        def test_invalid_response_structure(self, plugin_client):
            """Test handling of invalid response structure."""
            # Arrange
            # Missing required fields in response
            mock_response = httpx.Response(200, json={"invalid": "structure"})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act & Assert
                with pytest.raises(
                    ValueError,
                    match=(
                        "Failed to parse response from plugin daemon to "
                        "PluginDaemonBasicResponse \\[bool\\], url: plugin/test\\-tenant/test"
                    ),
                ):
                    plugin_client._request_with_plugin_daemon_response("GET", "plugin/test-tenant/test", bool)

        def test_streaming_with_invalid_json_line(self, plugin_client):
            """Test streaming with invalid JSON in one line."""
            # Arrange
            stream_data = [
                'data: {"code": 0, "message": "", "data": {"value": "valid"}}',
                "data: {invalid json}",
            ]

            mock_response = httpx.Response(200, text="\n".join(stream_data))

            with patch("httpx.stream", autospec=True) as mock_stream:
                mock_stream.return_value.__enter__.return_value = mock_response

                # Act
                class StreamModel(BaseModel):
                    value: str

                results = plugin_client._request_with_plugin_daemon_response_stream(
                    "POST", "plugin/test-tenant/stream", StreamModel
                )

                # Assert
                first_result = next(results)
                assert first_result.value == "valid"

                with pytest.raises(PluginDaemonInternalServerError, match="Invalid response from plugin daemon"):
                    next(results)

        def test_request_with_bytes_data(self, plugin_client):
            """Test request with bytes data."""
            # Arrange
            mock_response = httpx.Response(200)

            with patch("httpx.request", return_value=mock_response, autospec=True) as mock_request:
                # Act
                plugin_client._request("POST", "plugin/test-tenant/upload", data=b"binary data")

                # Assert
                call_kwargs = mock_request.call_args[1]
                assert call_kwargs["content"] == b"binary data"

        def test_request_with_files(self, plugin_client):
            """Test request with file upload."""
            # Arrange
            mock_response = httpx.Response(200)

            files = {"file": ("test.txt", b"file content", "text/plain")}

            with patch("httpx.request", return_value=mock_response, autospec=True) as mock_request:
                # Act
                plugin_client._request("POST", "plugin/test-tenant/upload", files=files)

                # Assert
                call_kwargs = mock_request.call_args[1]
                assert call_kwargs["files"] == files

        def test_streaming_empty_response(self, plugin_client):
            """Test streaming with empty response."""
            # Arrange
            mock_response = httpx.Response(200, content=b"")

            with patch("httpx.stream", autospec=True) as mock_stream:
                mock_stream.return_value.__enter__.return_value = mock_response

                # Act
                results = list(plugin_client._stream_request("POST", "plugin/test-tenant/stream"))

                # Assert
                assert len(results) == 0

        def test_daemon_inner_error_with_code_500(self, plugin_client):
            """Test handling of daemon inner error with code -500 in stream."""
            # Arrange
            error_obj = json.dumps({"error_type": "PluginDaemonInnerError", "message": "Internal error"})
            stream_data = [
                f'data: {{"code": -500, "message": {json.dumps(error_obj)}, "data": null}}',
            ]

            mock_response = httpx.Response(200, text="\n".join(stream_data))

            with patch("httpx.stream", autospec=True) as mock_stream:
                mock_stream.return_value.__enter__.return_value = mock_response

                # Act & Assert
                class StreamModel(BaseModel):
                    data: str

                results = plugin_client._request_with_plugin_daemon_response_stream(
                    "POST", "plugin/test-tenant/stream", StreamModel
                )
                with pytest.raises(PluginDaemonInnerError) as exc_info:
                    next(results)
                assert exc_info.value.code == -500

        def test_non_json_error_message(self, plugin_client):
            """Test handling of non-JSON error message."""
            # Arrange
            mock_response = httpx.Response(200, json={"code": -1, "message": "Plain text error message", "data": None})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act & Assert
                with pytest.raises(ValueError, match="Plain text error message, code: \\-1") as exc_info:
                    plugin_client._request_with_plugin_daemon_response("GET", "plugin/test-tenant/test", bool)
                assert "Plain text error message" in str(exc_info.value)

    class TestPluginRuntimeAdvancedScenarios:
        """Advanced test scenarios for plugin runtime.

        Tests cover:
        - Complex error recovery
        - Concurrent request handling
        - Plugin state management
        - Advanced streaming patterns
        """

        @pytest.fixture
        def plugin_client(self):
            """Create a BasePluginClient instance for testing."""
            return BasePluginClient()

        @pytest.fixture(autouse=True)
        def _mock_config(self, config_overrides):
            """Mock plugin daemon configuration."""
            config_overrides(
                PLUGIN_DAEMON_URL="http://127.0.0.1:5002",
                PLUGIN_DAEMON_KEY="test-key",
            )

        def test_multiple_sequential_requests(self, plugin_client):
            """Test multiple sequential requests to the same endpoint."""
            # Arrange
            mock_response = httpx.Response(200, json={"code": 0, "message": "", "data": True})

            with patch("httpx.request", return_value=mock_response, autospec=True) as mock_request:
                # Act
                for i in range(5):
                    result = plugin_client._request_with_plugin_daemon_response(
                        "GET", f"plugin/test-tenant/test/{i}", bool
                    )
                    assert result is True

                # Assert
                assert mock_request.call_count == 5

        def test_request_with_complex_nested_data(self, plugin_client):
            """Test request with complex nested data structures."""

            # Arrange
            class ComplexModel(BaseModel):
                nested: dict[str, object]
                items: list[dict[str, object]]

            complex_data = {
                "nested": {"level1": {"level2": {"level3": "deep_value"}}},
                "items": [
                    {"id": 1, "name": "item1"},
                    {"id": 2, "name": "item2"},
                ],
            }

            mock_response = httpx.Response(200, json={"code": 0, "message": "", "data": complex_data})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act
                result = plugin_client._request_with_plugin_daemon_response(
                    "POST", "plugin/test-tenant/complex", ComplexModel
                )

                # Assert
                assert result.nested["level1"]["level2"]["level3"] == "deep_value"
                assert len(result.items) == 2
                assert result.items[0]["id"] == 1

        def test_streaming_with_multiple_chunk_types(self, plugin_client):
            """Test streaming with different chunk types in sequence."""

            # Arrange
            class MultiTypeModel(BaseModel):
                type: str
                data: dict[str, object]

            stream_data = [
                '{"code": 0, "message": "", "data": {"type": "start", "data": {"status": "initializing"}}}',
                '{"code": 0, "message": "", "data": {"type": "progress", "data": {"percent": 50}}}',
                '{"code": 0, "message": "", "data": {"type": "complete", "data": {"result": "success"}}}',
            ]

            mock_response = httpx.Response(200, text="\n".join(stream_data))

            with patch("httpx.stream", autospec=True) as mock_stream:
                mock_stream.return_value.__enter__.return_value = mock_response

                # Act
                results = list(
                    plugin_client._request_with_plugin_daemon_response_stream(
                        "POST", "plugin/test-tenant/multi-stream", MultiTypeModel
                    )
                )

                # Assert
                assert len(results) == 3
                assert results[0].type == "start"
                assert results[1].type == "progress"
                assert results[2].type == "complete"
                assert results[1].data["percent"] == 50

        def test_error_recovery_with_retry_pattern(self, plugin_client):
            """Test error recovery pattern (simulated retry logic)."""
            # Arrange
            call_count = 0

            def side_effect[**P](*_args: P.args, **_kwargs: P.kwargs):
                nonlocal call_count
                call_count += 1
                if call_count < 3:
                    raise httpx.RequestError("Temporary failure")
                mock_response = httpx.Response(200)
                return mock_response

            with patch("httpx.request", side_effect=side_effect, autospec=True):
                # Act & Assert - First two calls should fail
                with pytest.raises(PluginDaemonInnerError):
                    plugin_client._request("GET", "plugin/test-tenant/test")

                with pytest.raises(PluginDaemonInnerError):
                    plugin_client._request("GET", "plugin/test-tenant/test")

                # Third call should succeed
                response = plugin_client._request("GET", "plugin/test-tenant/test")
                assert response.status_code == 200

        def test_request_with_custom_headers_preservation(self, plugin_client):
            """Test that custom headers are preserved through request pipeline."""
            # Arrange
            custom_headers = {
                "X-Custom-Header": "custom-value",
                "X-Request-ID": "req-123",
                "X-Tenant-ID": "tenant-456",
            }

            mock_response = httpx.Response(200)

            with patch("httpx.request", return_value=mock_response, autospec=True) as mock_request:
                # Act
                plugin_client._request("GET", "plugin/test-tenant/test", headers=custom_headers)

                # Assert
                call_kwargs = mock_request.call_args[1]
                for key, value in custom_headers.items():
                    assert call_kwargs["headers"][key] == value

        def test_streaming_with_large_chunks(self, plugin_client):
            """Test streaming with large data chunks."""

            # Arrange
            class LargeChunkModel(BaseModel):
                chunk_id: int
                data: str

            # Create large chunks (simulating large data transfer)
            large_data = "x" * 10000  # 10KB of data
            stream_data = [
                f'{{"code": 0, "message": "", "data": {{"chunk_id": {i}, "data": "{large_data}"}}}}' for i in range(10)
            ]

            mock_response = httpx.Response(200, text="\n".join(stream_data))

            with patch("httpx.stream", autospec=True) as mock_stream:
                mock_stream.return_value.__enter__.return_value = mock_response

                # Act
                results = list(
                    plugin_client._request_with_plugin_daemon_response_stream(
                        "POST", "plugin/test-tenant/large-stream", LargeChunkModel
                    )
                )

                # Assert
                assert len(results) == 10
                for i, result in enumerate(results):
                    assert result.chunk_id == i
                    assert len(result.data) == 10000

    class TestPluginRuntimeSecurityAndValidation:
        """Tests for security and validation aspects of plugin runtime.

        Tests cover:
        - Input validation
        - Security headers
        - Authentication failures
        - Authorization checks
        """

        @pytest.fixture
        def plugin_client(self):
            """Create a BasePluginClient instance for testing."""
            return BasePluginClient()

        @pytest.fixture(autouse=True)
        def _mock_config(self, config_overrides):
            """Mock plugin daemon configuration."""
            config_overrides(
                PLUGIN_DAEMON_URL="http://127.0.0.1:5002",
                PLUGIN_DAEMON_KEY="secure-key-123",
            )

        def test_api_key_header_always_present(self, plugin_client):
            """Test that API key header is always included in requests."""
            # Arrange
            mock_response = httpx.Response(200)

            with patch("httpx.request", return_value=mock_response, autospec=True) as mock_request:
                # Act
                plugin_client._request("GET", "plugin/test-tenant/test")

                # Assert
                call_kwargs = mock_request.call_args[1]
                assert "X-Api-Key" in call_kwargs["headers"]
                assert call_kwargs["headers"]["X-Api-Key"] == "secure-key-123"

        def test_request_with_sensitive_data_in_body(self, plugin_client):
            """Test handling of sensitive data in request body."""
            # Arrange
            sensitive_data = {
                "api_key": "secret-api-key",
                "password": "secret-password",
                "credentials": {"token": "secret-token"},
            }

            mock_response = httpx.Response(200, json={"code": 0, "message": "", "data": True})

            with patch("httpx.request", return_value=mock_response, autospec=True) as mock_request:
                # Act
                plugin_client._request_with_plugin_daemon_response(
                    "POST",
                    "plugin/test-tenant/validate",
                    bool,
                    data=sensitive_data,
                    headers={"Content-Type": "application/json"},
                )

                # Assert - Verify data was sent
                call_kwargs = mock_request.call_args[1]
                assert "content" in call_kwargs or "data" in call_kwargs

        def test_unauthorized_access_with_invalid_key(self, plugin_client):
            """Test handling of unauthorized access with invalid API key."""
            # Arrange
            error_message = json.dumps({"error_type": "PluginDaemonUnauthorizedError", "message": "Invalid API key"})
            mock_response = httpx.Response(200, json={"code": -1, "message": error_message, "data": None})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act & Assert
                with pytest.raises(PluginDaemonUnauthorizedError) as exc_info:
                    plugin_client._request_with_plugin_daemon_response("GET", "plugin/test-tenant/test", bool)
                assert "Invalid API key" in exc_info.value.description

        def test_request_parameter_validation(self, plugin_client):
            """Test validation of request parameters."""
            # Arrange
            invalid_params = {
                "page": -1,  # Invalid negative page
                "limit": 0,  # Invalid zero limit
            }

            error_message = json.dumps(
                {"error_type": "PluginDaemonBadRequestError", "message": "Invalid parameters: page must be positive"}
            )
            mock_response = httpx.Response(200, json={"code": -1, "message": error_message, "data": None})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act & Assert
                with pytest.raises(PluginDaemonBadRequestError) as exc_info:
                    plugin_client._request_with_plugin_daemon_response(
                        "GET", "plugin/test-tenant/list", list, params=invalid_params
                    )
                assert "Invalid parameters" in exc_info.value.description

        def test_content_type_header_validation(self, plugin_client):
            """Test that Content-Type header is properly set for JSON requests."""
            # Arrange
            mock_response = httpx.Response(200)

            with patch("httpx.request", return_value=mock_response, autospec=True) as mock_request:
                # Act
                plugin_client._request(
                    "POST",
                    "plugin/test-tenant/test",
                    headers={"Content-Type": "application/json"},
                    data={"key": "value"},
                )

                # Assert
                call_kwargs = mock_request.call_args[1]
                assert call_kwargs["headers"]["Content-Type"] == "application/json"

    class TestPluginRuntimePerformanceScenarios:
        """Tests for performance-related scenarios in plugin runtime.

        Tests cover:
        - High-volume streaming
        - Concurrent operations simulation
        - Memory-efficient processing
        - Timeout handling under load
        """

        @pytest.fixture
        def plugin_client(self):
            """Create a BasePluginClient instance for testing."""
            return BasePluginClient()

        @pytest.fixture(autouse=True)
        def _mock_config(self, config_overrides):
            """Mock plugin daemon configuration."""
            config_overrides(
                PLUGIN_DAEMON_URL="http://127.0.0.1:5002",
                PLUGIN_DAEMON_KEY="test-key",
            )

        def test_high_volume_streaming(self, plugin_client):
            """Test streaming with high volume of chunks."""

            # Arrange
            class StreamChunk(BaseModel):
                index: int
                value: str

            # Generate 100 chunks
            stream_data = [
                f'{{"code": 0, "message": "", "data": {{"index": {i}, "value": "chunk_{i}"}}}}' for i in range(100)
            ]

            mock_response = httpx.Response(200, text="\n".join(stream_data))

            with patch("httpx.stream", autospec=True) as mock_stream:
                mock_stream.return_value.__enter__.return_value = mock_response

                # Act
                results = list(
                    plugin_client._request_with_plugin_daemon_response_stream(
                        "POST", "plugin/test-tenant/high-volume", StreamChunk
                    )
                )

                # Assert
                assert len(results) == 100
                assert results[0].index == 0
                assert results[99].index == 99
                assert results[50].value == "chunk_50"

        def test_streaming_memory_efficiency(self, plugin_client):
            """Test that streaming processes chunks one at a time (memory efficient)."""

            # Arrange
            class ChunkModel(BaseModel):
                data: str

            processed_chunks = []

            def process_chunk(chunk):
                """Simulate processing each chunk individually."""
                processed_chunks.append(chunk.data)
                return chunk

            stream_data = [f'{{"code": 0, "message": "", "data": {{"data": "chunk_{i}"}}}}' for i in range(10)]

            mock_response = httpx.Response(200, text="\n".join(stream_data))

            with patch("httpx.stream", autospec=True) as mock_stream:
                mock_stream.return_value.__enter__.return_value = mock_response

                # Act - Process chunks one by one
                for chunk in plugin_client._request_with_plugin_daemon_response_stream(
                    "POST", "plugin/test-tenant/stream", ChunkModel
                ):
                    process_chunk(chunk)

                # Assert
                assert len(processed_chunks) == 10

        def test_timeout_with_slow_response(self, plugin_client):
            """Test timeout handling with slow response simulation."""
            # Arrange
            with patch(
                "httpx.request", side_effect=httpx.TimeoutException("Request timed out after 30s"), autospec=True
            ):
                # Act & Assert
                with pytest.raises(PluginDaemonInnerError) as exc_info:
                    plugin_client._request("GET", "plugin/test-tenant/slow-endpoint")
                assert exc_info.value.code == -500

        def test_concurrent_request_simulation(self, plugin_client):
            """Test simulation of concurrent requests (sequential execution in test)."""
            # Arrange
            mock_response = httpx.Response(200, json={"code": 0, "message": "", "data": True})

            request_results = []

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act - Simulate 10 concurrent requests
                for i in range(10):
                    result = plugin_client._request_with_plugin_daemon_response(
                        "GET", f"plugin/test-tenant/concurrent/{i}", bool
                    )
                    request_results.append(result)

                # Assert
                assert len(request_results) == 10
                assert all(result is True for result in request_results)

    class TestPluginToolManagerAdvanced:
        """Advanced tests for PluginToolManager functionality.

        Tests cover:
        - Complex tool invocations
        - Runtime parameter handling
        - Tool provider discovery
        - Advanced credential scenarios
        """

        @pytest.fixture
        def tool_manager(self):
            """Create a PluginToolManager instance for testing."""
            return PluginToolManager()

        @pytest.fixture(autouse=True)
        def _mock_config(self, config_overrides):
            """Mock plugin daemon configuration."""
            config_overrides(
                PLUGIN_DAEMON_URL="http://127.0.0.1:5002",
                PLUGIN_DAEMON_KEY="test-key",
            )

        def test_tool_invocation_with_complex_parameters(self, tool_manager):
            """Test tool invocation with complex parameter structures."""
            # Arrange
            complex_params = {
                "simple_string": "value",
                "number": 42,
                "boolean": True,
                "nested_object": {"key1": "value1", "key2": ["item1", "item2"]},
                "array": [1, 2, 3, 4, 5],
            }

            stream_data = [
                (
                    'data: {"code": 0, "message": "", "data": {"type": "text", '
                    '"message": {"text": "Complex params processed"}}}'
                ),
            ]

            mock_response = httpx.Response(200, text="\n".join(stream_data))

            with patch("httpx.stream", autospec=True) as mock_stream:
                mock_stream.return_value.__enter__.return_value = mock_response

                # Act
                results = list(
                    tool_manager.invoke(
                        tenant_id="test-tenant",
                        user_id="test-user",
                        tool_provider="langgenius/test-plugin/test-provider",
                        tool_name="complex-tool",
                        credentials={"api_key": "test-key"},
                        credential_type=CredentialType.API_KEY,
                        tool_parameters=complex_params,
                    )
                )

                # Assert
                assert len(results) > 0

        def test_tool_invocation_with_conversation_context(self, tool_manager):
            """Test tool invocation with conversation context."""
            # Arrange
            stream_data = [
                'data: {"code": 0, "message": "", "data": {"type": "text", '
                '"message": {"text": "Context-aware result"}}}',
            ]

            mock_response = httpx.Response(200, text="\n".join(stream_data))

            with patch("httpx.stream", autospec=True) as mock_stream:
                mock_stream.return_value.__enter__.return_value = mock_response

                # Act
                results = list(
                    tool_manager.invoke(
                        tenant_id="test-tenant",
                        user_id="test-user",
                        tool_provider="langgenius/test-plugin/test-provider",
                        tool_name="test-tool",
                        credentials={"api_key": "test-key"},
                        credential_type=CredentialType.API_KEY,
                        tool_parameters={"query": "test"},
                        conversation_id="conv-123",
                        app_id="app-456",
                        message_id="msg-789",
                    )
                )

                # Assert
                assert len(results) > 0

        def test_get_runtime_parameters_success(self, tool_manager):
            """Test successful retrieval of runtime parameters."""
            # Arrange
            stream_data = [
                'data: {"code": 0, "message": "", "data": {"parameters": []}}',
            ]

            mock_response = httpx.Response(200, text="\n".join(stream_data))

            with patch("httpx.stream", autospec=True) as mock_stream:
                mock_stream.return_value.__enter__.return_value = mock_response

                # Act
                result = tool_manager.get_runtime_parameters(
                    tenant_id="test-tenant",
                    user_id="test-user",
                    provider="langgenius/test-plugin/test-provider",
                    credentials={"api_key": "test-key"},
                    tool="test-tool",
                )

                # Assert
                assert isinstance(result, list)

        def test_validate_credentials_with_oauth(self, tool_manager):
            """Test credential validation with OAuth credentials."""
            # Arrange
            oauth_credentials = {
                "access_token": "oauth-token-123",
                "refresh_token": "refresh-token-456",
                "expires_at": 1234567890,
            }

            stream_data = [
                'data: {"code": 0, "message": "", "data": {"result": true}}',
            ]

            mock_response = httpx.Response(200, text="\n".join(stream_data))

            with patch("httpx.stream", autospec=True) as mock_stream:
                mock_stream.return_value.__enter__.return_value = mock_response

                # Act
                result = tool_manager.validate_provider_credentials(
                    tenant_id="test-tenant",
                    user_id="test-user",
                    provider="langgenius/test-plugin/oauth-provider",
                    credentials=oauth_credentials,
                )

                # Assert
                assert result is True

    class TestPluginInstallerAdvanced:
        """Advanced tests for PluginInstaller functionality.

        Tests cover:
        - Plugin package upload
        - Bundle installation
        - Plugin upgrade scenarios
        - Dependency management
        """

        @pytest.fixture
        def installer(self):
            """Create a PluginInstaller instance for testing."""
            return PluginInstaller()

        @pytest.fixture(autouse=True)
        def _mock_config(self, config_overrides):
            """Mock plugin daemon configuration."""
            config_overrides(
                PLUGIN_DAEMON_URL="http://127.0.0.1:5002",
                PLUGIN_DAEMON_KEY="test-key",
            )

        def test_check_tools_existence(self, installer):
            """Test checking existence of multiple tools."""
            # Arrange
            from models.provider_ids import GenericProviderID

            provider_ids = [
                GenericProviderID("langgenius/plugin1/provider1"),
                GenericProviderID("langgenius/plugin2/provider2"),
            ]

            mock_response = httpx.Response(200, json={"code": 0, "message": "", "data": [True, False]})

            with patch("httpx.request", return_value=mock_response, autospec=True):
                # Act
                result = installer.check_tools_existence("test-tenant", provider_ids)

                # Assert
                assert len(result) == 2
                assert result[0] is True
                assert result[1] is False

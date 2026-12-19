import datetime
from collections.abc import Callable
from unittest.mock import patch

import httpx
import pytest

from clients.plugin.installer import PluginLifecycleClient
from core.plugin.entities.plugin import PluginDeclaration, PluginResourceRequirements
from domain.plugins.catalog import PluginCategory
from libs.plugin_errors import (
    PluginDaemonBadRequestError,
)
from runtime_contracts.i18n import I18nObject
from runtime_contracts.plugin.bundle import PluginBundleDependency, PluginBundleDependencyType
from runtime_contracts.plugin.dependencies import PluginInstallationSource
from runtime_contracts.plugin.installation import (
    PluginDecodeResponse,
    PluginInstallTask,
    PluginInstallTaskStartResponse,
    PluginInstallTaskStatus,
    PluginVerification,
)


@pytest.fixture
def plugin_installer() -> PluginLifecycleClient:
    return PluginLifecycleClient()


class TestPluginLifecycleClient:
    class TestPluginLoading:
        """Test plugin loading and installation functionality."""

        @pytest.fixture
        def mock_plugin_declaration(self) -> PluginDeclaration:
            """Create a mock PluginDeclaration for testing."""
            return PluginDeclaration(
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
                meta=PluginDeclaration.Meta(version="1.0.0"),
            )

        def test_upload_pkg_success(
            self, plugin_installer: PluginLifecycleClient, mock_plugin_declaration: PluginDeclaration
        ) -> None:
            """Test successful plugin package upload."""
            # Arrange: Create mock package data and expected response
            pkg_data = b"mock-plugin-package-data"
            mock_response = PluginDecodeResponse(
                unique_identifier="test-org/test-plugin/1.0.0",
                manifest=mock_plugin_declaration,
                verification=PluginVerification(authorized_category=PluginVerification.AuthorizedCategory.Community),
            )

            with patch.object(
                plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_response
            ) as mock_request:
                # Act: Upload plugin package
                result = plugin_installer.upload_pkg("test-tenant", pkg_data, verify_signature=False)

                # Assert: Verify upload was successful
                assert result.unique_identifier == "test-org/test-plugin/1.0.0"
                assert result.manifest.name == "test-plugin"
                mock_request.assert_called_once()

        def test_upload_pkg_with_signature_verification(
            self, plugin_installer: PluginLifecycleClient, mock_plugin_declaration: PluginDeclaration
        ) -> None:
            """Test plugin package upload with signature verification enabled."""
            # Arrange: Create mock package data
            pkg_data = b"signed-plugin-package"
            mock_response = PluginDecodeResponse(
                unique_identifier="verified-org/verified-plugin/1.0.0",
                manifest=mock_plugin_declaration,
                verification=PluginVerification(authorized_category=PluginVerification.AuthorizedCategory.Partner),
            )

            with patch.object(
                plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_response
            ) as mock_request:
                # Act: Upload with signature verification
                result = plugin_installer.upload_pkg("test-tenant", pkg_data, verify_signature=True)

                # Assert: Verify signature verification was requested
                call_args = mock_request.call_args
                assert call_args[1]["data"]["verify_signature"] == "true"
                assert result.verification is not None
                assert result.verification.authorized_category == PluginVerification.AuthorizedCategory.Partner

        def test_install_from_identifiers_success(self, plugin_installer: PluginLifecycleClient) -> None:
            """Test successful plugin installation from identifiers."""
            # Arrange: Mock installation response
            mock_response = PluginInstallTaskStartResponse(all_installed=False, task_id="task-123")

            with patch.object(
                plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_response
            ) as mock_request:
                # Act: Install plugins from identifiers
                result = plugin_installer.install_from_identifiers(
                    tenant_id="test-tenant",
                    identifiers=["plugin1/1.0.0", "plugin2/2.0.0"],
                    source=PluginInstallationSource.Marketplace,
                    metas=[{"key": "value1"}, {"key": "value2"}],
                )

                # Assert: Verify installation task was created
                assert result.task_id == "task-123"
                assert result.all_installed is False
                mock_request.assert_called_once()

        def test_install_from_identifiers_all_installed(self, plugin_installer: PluginLifecycleClient) -> None:
            """Test installation when all plugins are already installed."""
            # Arrange: Mock response indicating all plugins are installed
            mock_response = PluginInstallTaskStartResponse(all_installed=True, task_id="")

            with patch.object(plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_response):
                # Act: Attempt to install already-installed plugins
                result = plugin_installer.install_from_identifiers(
                    tenant_id="test-tenant",
                    identifiers=["existing-plugin/1.0.0"],
                    source=PluginInstallationSource.Package,
                    metas=[{}],
                )

                # Assert: Verify all_installed flag is True
                assert result.all_installed is True

        def test_fetch_plugin_installation_task(self, plugin_installer: PluginLifecycleClient) -> None:
            """Test fetching a specific plugin installation task."""
            # Arrange: Mock installation task
            mock_task = PluginInstallTask(
                id="task-123",
                created_at=datetime.datetime.now(),
                updated_at=datetime.datetime.now(),
                status=PluginInstallTaskStatus.Running,
                total_plugins=3,
                completed_plugins=1,
                plugins=[],
            )

            with patch.object(
                plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_task
            ) as mock_request:
                # Act: Fetch installation task
                result = plugin_installer.fetch_plugin_installation_task("test-tenant", "task-123")

                # Assert: Verify task details
                assert result.status == PluginInstallTaskStatus.Running
                assert result.total_plugins == 3
                assert result.completed_plugins == 1
                mock_request.assert_called_once()

        def test_uninstall_plugin_success(self, plugin_installer: PluginLifecycleClient) -> None:
            """Test successful plugin uninstallation."""
            # Arrange: Mock successful uninstall
            with patch.object(
                plugin_installer, "_request_with_plugin_daemon_response", return_value=True
            ) as mock_request:
                # Act: Uninstall plugin
                result = plugin_installer.uninstall("test-tenant", "install-123")

                # Assert: Verify uninstallation succeeded
                assert result is True
                mock_request.assert_called_once()

        def test_upgrade_plugin_success(self, plugin_installer: PluginLifecycleClient) -> None:
            """Test successful plugin upgrade."""
            # Arrange: Mock upgrade response
            mock_response = PluginInstallTaskStartResponse(all_installed=False, task_id="upgrade-task-123")

            with patch.object(
                plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_response
            ) as mock_request:
                # Act: Upgrade plugin
                result = plugin_installer.upgrade_plugin(
                    tenant_id="test-tenant",
                    original_plugin_unique_identifier="plugin/1.0.0",
                    new_plugin_unique_identifier="plugin/2.0.0",
                    source=PluginInstallationSource.Marketplace,
                    meta={"upgrade": "true"},
                )

                # Assert: Verify upgrade task was created
                assert result.task_id == "upgrade-task-123"
                mock_request.assert_called_once()

    class TestPluginTaskManagement:
        """Test plugin installation task management."""

        def test_fetch_plugin_installation_tasks(self, plugin_installer: PluginLifecycleClient) -> None:
            """Test fetching multiple plugin installation tasks."""
            # Arrange: Create mock installation tasks
            mock_tasks = [
                PluginInstallTask(
                    id="task-1",
                    created_at=datetime.datetime.now(),
                    updated_at=datetime.datetime.now(),
                    status=PluginInstallTaskStatus.Running,
                    total_plugins=2,
                    completed_plugins=1,
                    plugins=[],
                ),
                PluginInstallTask(
                    id="task-2",
                    created_at=datetime.datetime.now(),
                    updated_at=datetime.datetime.now(),
                    status=PluginInstallTaskStatus.Success,
                    total_plugins=1,
                    completed_plugins=1,
                    plugins=[],
                ),
            ]

            with patch.object(
                plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_tasks
            ) as mock_request:
                # Act: Fetch installation tasks
                result = plugin_installer.fetch_plugin_installation_tasks("test-tenant", page=1, page_size=10)

                # Assert: Verify tasks were fetched
                assert len(result) == 2
                assert result[0].status == PluginInstallTaskStatus.Running
                assert result[1].status == PluginInstallTaskStatus.Success
                mock_request.assert_called_once()

        def test_delete_plugin_installation_task(self, plugin_installer: PluginLifecycleClient) -> None:
            """Test deleting a specific plugin installation task."""
            # Arrange: Mock successful deletion
            with patch.object(
                plugin_installer, "_request_with_plugin_daemon_response", return_value=True
            ) as mock_request:
                # Act: Delete installation task
                result = plugin_installer.delete_plugin_installation_task("test-tenant", "task-123")

                # Assert: Verify deletion succeeded
                assert result is True
                mock_request.assert_called_once()

        def test_delete_all_plugin_installation_task_items(self, plugin_installer: PluginLifecycleClient) -> None:
            """Test deleting all plugin installation task items."""
            # Arrange: Mock successful deletion of all items
            with patch.object(
                plugin_installer, "_request_with_plugin_daemon_response", return_value=True
            ) as mock_request:
                # Act: Delete all task items
                result = plugin_installer.delete_all_plugin_installation_task_items("test-tenant")

                # Assert: Verify all items were deleted
                assert result is True
                mock_request.assert_called_once()

        def test_delete_plugin_installation_task_item(self, plugin_installer: PluginLifecycleClient) -> None:
            """Test deleting a specific item from an installation task."""
            # Arrange: Mock successful item deletion
            with patch.object(
                plugin_installer, "_request_with_plugin_daemon_response", return_value=True
            ) as mock_request:
                # Act: Delete specific task item
                result = plugin_installer.delete_plugin_installation_task_item(
                    "test-tenant", "task-123", "plugin-identifier"
                )

                # Assert: Verify item was deleted
                assert result is True
                mock_request.assert_called_once()

    class TestPluginBundleOperations:
        """Test plugin bundle operations and dependency extraction."""

        def test_upload_bundle_with_marketplace_dependencies(self, plugin_installer: PluginLifecycleClient) -> None:
            """
            Test uploading a bundle with marketplace dependencies.

            Marketplace dependencies reference plugins available in the official marketplace
            by organization, plugin name, and version.
            """
            # Arrange: Create mock bundle with marketplace dependencies
            bundle_data = b"mock-marketplace-bundle"
            mock_dependencies = [
                PluginBundleDependency(
                    type=PluginBundleDependencyType.Marketplace,
                    value=PluginBundleDependency.Marketplace(
                        organization="langgenius", plugin="search-tool", version="1.2.0"
                    ),
                )
            ]

            with patch.object(plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_dependencies):
                # Act: Upload bundle
                result = plugin_installer.upload_bundle("test-tenant", bundle_data)

                # Assert: Verify marketplace dependency was extracted
                assert len(result) == 1
                assert result[0].type == PluginBundleDependencyType.Marketplace
                assert isinstance(result[0].value, PluginBundleDependency.Marketplace)
                assert result[0].value.organization == "langgenius"
                assert result[0].value.plugin == "search-tool"

        def test_upload_bundle_with_github_dependencies(self, plugin_installer: PluginLifecycleClient) -> None:
            """
            Test uploading a bundle with GitHub dependencies.

            GitHub dependencies reference plugins hosted on GitHub repositories
            with specific releases and package files.
            """
            # Arrange: Create mock bundle with GitHub dependencies
            bundle_data = b"mock-github-bundle"
            mock_dependencies = [
                PluginBundleDependency(
                    type=PluginBundleDependencyType.Github,
                    value=PluginBundleDependency.Github(
                        repo_address="https://github.com/example/plugin",
                        repo="example/plugin",
                        release="v2.0.0",
                        packages="plugin-v2.0.0.zip",
                    ),
                )
            ]

            with patch.object(plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_dependencies):
                # Act: Upload bundle
                result = plugin_installer.upload_bundle("test-tenant", bundle_data)

                # Assert: Verify GitHub dependency was extracted
                assert len(result) == 1
                assert result[0].type == PluginBundleDependencyType.Github
                assert isinstance(result[0].value, PluginBundleDependency.Github)
                assert result[0].value.repo == "example/plugin"
                assert result[0].value.release == "v2.0.0"

        def test_upload_bundle_with_package_dependencies(self, plugin_installer: PluginLifecycleClient) -> None:
            """
            Test uploading a bundle with package dependencies.

            Package dependencies include the full plugin manifest and unique identifier,
            allowing for self-contained plugin bundles.
            """
            # Arrange: Create mock bundle with package dependencies
            bundle_data = b"mock-package-bundle"
            mock_manifest = PluginDeclaration(
                version="1.5.0",
                author="bundle-author",
                name="bundled-plugin",
                description=I18nObject(en_US="Bundled plugin", zh_Hans="捆绑插件"),
                icon="icon.png",
                label=I18nObject(en_US="Bundled Plugin", zh_Hans="捆绑插件"),
                category=PluginCategory.Extension,
                created_at=datetime.datetime.now(),
                resource=PluginResourceRequirements(memory=512, permission=None),
                plugins=PluginDeclaration.Plugins(),
                meta=PluginDeclaration.Meta(version="1.5.0"),
            )

            mock_dependencies = [
                PluginBundleDependency(
                    type=PluginBundleDependencyType.Package,
                    value=PluginBundleDependency.Package(
                        unique_identifier="org/bundled-plugin/1.5.0", manifest=mock_manifest
                    ),
                )
            ]

            with patch.object(plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_dependencies):
                # Act: Upload bundle
                result = plugin_installer.upload_bundle("test-tenant", bundle_data)

                # Assert: Verify package dependency was extracted with manifest
                assert len(result) == 1
                assert result[0].type == PluginBundleDependencyType.Package
                assert isinstance(result[0].value, PluginBundleDependency.Package)
                assert result[0].value.unique_identifier == "org/bundled-plugin/1.5.0"
                assert result[0].value.manifest.name == "bundled-plugin"

        def test_upload_bundle_with_mixed_dependencies(self, plugin_installer: PluginLifecycleClient) -> None:
            """
            Test uploading a bundle with multiple dependency types.

            Real-world plugin bundles often have dependencies from various sources:
            marketplace plugins, GitHub repositories, and packaged plugins.
            """
            # Arrange: Create mock bundle with mixed dependencies
            bundle_data = b"mock-mixed-bundle"
            mock_dependencies = [
                PluginBundleDependency(
                    type=PluginBundleDependencyType.Marketplace,
                    value=PluginBundleDependency.Marketplace(organization="org1", plugin="plugin1", version="1.0.0"),
                ),
                PluginBundleDependency(
                    type=PluginBundleDependencyType.Github,
                    value=PluginBundleDependency.Github(
                        repo_address="https://github.com/org2/plugin2",
                        repo="org2/plugin2",
                        release="v1.0.0",
                        packages="plugin2.zip",
                    ),
                ),
            ]

            with patch.object(plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_dependencies):
                # Act: Upload bundle
                result = plugin_installer.upload_bundle("test-tenant", bundle_data, verify_signature=True)

                # Assert: Verify all dependency types were extracted
                assert len(result) == 2
                assert result[0].type == PluginBundleDependencyType.Marketplace
                assert result[1].type == PluginBundleDependencyType.Github

    class TestPluginTaskStatusTransitions:
        """Test plugin installation task status transitions and lifecycle."""

        def test_task_status_pending(self, plugin_installer: PluginLifecycleClient) -> None:
            """
            Test plugin installation task in pending status.

            Pending status indicates the task has been created but not yet started.
            No plugins have been processed yet.
            """
            # Arrange: Create mock task in pending status
            mock_task = PluginInstallTask(
                id="pending-task",
                created_at=datetime.datetime.now(),
                updated_at=datetime.datetime.now(),
                status=PluginInstallTaskStatus.Pending,
                total_plugins=3,
                completed_plugins=0,  # No plugins completed yet
                plugins=[],
            )

            with patch.object(plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_task):
                # Act: Fetch task
                result = plugin_installer.fetch_plugin_installation_task("test-tenant", "pending-task")

                # Assert: Verify pending status
                assert result.status == PluginInstallTaskStatus.Pending
                assert result.completed_plugins == 0
                assert result.total_plugins == 3

        def test_task_status_running(self, plugin_installer: PluginLifecycleClient) -> None:
            """
            Test plugin installation task in running status.

            Running status indicates the task is actively installing plugins.
            Some plugins may be completed while others are still in progress.
            """
            # Arrange: Create mock task in running status
            mock_task = PluginInstallTask(
                id="running-task",
                created_at=datetime.datetime.now(),
                updated_at=datetime.datetime.now(),
                status=PluginInstallTaskStatus.Running,
                total_plugins=5,
                completed_plugins=2,  # 2 out of 5 completed
                plugins=[],
            )

            with patch.object(plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_task):
                # Act: Fetch task
                result = plugin_installer.fetch_plugin_installation_task("test-tenant", "running-task")

                # Assert: Verify running status and progress
                assert result.status == PluginInstallTaskStatus.Running
                assert result.completed_plugins == 2
                assert result.total_plugins == 5
                assert result.completed_plugins < result.total_plugins

        def test_task_status_success(self, plugin_installer: PluginLifecycleClient) -> None:
            """
            Test plugin installation task in success status.

            Success status indicates all plugins in the task have been
            successfully installed without errors.
            """
            # Arrange: Create mock task in success status
            mock_task = PluginInstallTask(
                id="success-task",
                created_at=datetime.datetime.now(),
                updated_at=datetime.datetime.now(),
                status=PluginInstallTaskStatus.Success,
                total_plugins=4,
                completed_plugins=4,  # All plugins completed
                plugins=[],
            )

            with patch.object(plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_task):
                # Act: Fetch task
                result = plugin_installer.fetch_plugin_installation_task("test-tenant", "success-task")

                # Assert: Verify success status and completion
                assert result.status == PluginInstallTaskStatus.Success
                assert result.completed_plugins == result.total_plugins
                assert result.completed_plugins == 4

        def test_task_status_failed(self, plugin_installer: PluginLifecycleClient) -> None:
            """
            Test plugin installation task in failed status.

            Failed status indicates the task encountered errors during installation.
            Some plugins may have been installed before the failure occurred.
            """
            # Arrange: Create mock task in failed status
            mock_task = PluginInstallTask(
                id="failed-task",
                created_at=datetime.datetime.now(),
                updated_at=datetime.datetime.now(),
                status=PluginInstallTaskStatus.Failed,
                total_plugins=3,
                completed_plugins=1,  # Only 1 completed before failure
                plugins=[],
            )

            with patch.object(plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_task):
                # Act: Fetch task
                result = plugin_installer.fetch_plugin_installation_task("test-tenant", "failed-task")

                # Assert: Verify failed status
                assert result.status == PluginInstallTaskStatus.Failed
                assert result.completed_plugins < result.total_plugins

    class TestPackageValidation:
        def test_decode_plugin_from_identifier(self, plugin_installer: PluginLifecycleClient) -> None:
            """Test decoding plugin information from identifier."""
            # Arrange: Create mock decode response
            mock_declaration = PluginDeclaration(
                version="2.0.0",
                author="decode-author",
                name="decode-plugin",
                description=I18nObject(en_US="Decoded plugin", zh_Hans="解码插件"),
                icon="icon.png",
                label=I18nObject(en_US="Decode Plugin", zh_Hans="解码插件"),
                category=PluginCategory.Model,
                created_at=datetime.datetime.now(),
                resource=PluginResourceRequirements(memory=1024, permission=None),
                plugins=PluginDeclaration.Plugins(),
                meta=PluginDeclaration.Meta(version="2.0.0"),
            )

            mock_response = PluginDecodeResponse(
                unique_identifier="org/decode-plugin/2.0.0",
                manifest=mock_declaration,
                verification=None,
            )

            with patch.object(plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_response):
                # Act: Decode plugin from identifier
                result = plugin_installer.decode_plugin_from_identifier("test-tenant", "org/decode-plugin/2.0.0")

                # Assert: Verify decoded information
                assert result.unique_identifier == "org/decode-plugin/2.0.0"
                assert result.manifest.name == "decode-plugin"
                # Category will be Extension unless a model provider entity is provided
                assert result.manifest.category == PluginCategory.Extension

        def test_upload_bundle_with_dependencies(self, plugin_installer: PluginLifecycleClient) -> None:
            """Test uploading a plugin bundle and extracting dependencies."""
            # Arrange: Create mock bundle data and dependencies
            bundle_data = b"mock-bundle-data"
            mock_dependencies = [
                PluginBundleDependency(
                    type=PluginBundleDependencyType.Marketplace,
                    value=PluginBundleDependency.Marketplace(organization="org1", plugin="plugin1", version="1.0.0"),
                ),
                PluginBundleDependency(
                    type=PluginBundleDependencyType.Github,
                    value=PluginBundleDependency.Github(
                        repo_address="https://github.com/org/repo",
                        repo="org/repo",
                        release="v1.0.0",
                        packages="plugin.zip",
                    ),
                ),
            ]

            with patch.object(
                plugin_installer, "_request_with_plugin_daemon_response", return_value=mock_dependencies
            ) as mock_request:
                # Act: Upload bundle
                result = plugin_installer.upload_bundle("test-tenant", bundle_data, verify_signature=False)

                # Assert: Verify dependencies were extracted
                assert len(result) == 2
                assert result[0].type == PluginBundleDependencyType.Marketplace
                assert result[1].type == PluginBundleDependencyType.Github
                mock_request.assert_called_once()

        def test_plugin_bad_request_error(self, plugin_installer: PluginLifecycleClient) -> None:
            """Test handling of bad request error."""
            # Arrange: Mock bad request error
            with patch.object(
                plugin_installer,
                "_request_with_plugin_daemon_response",
                side_effect=PluginDaemonBadRequestError("Invalid request"),
            ):
                # Act & Assert: Verify error is raised
                with pytest.raises(PluginDaemonBadRequestError):
                    plugin_installer.install_from_identifiers(
                        "test-tenant", [], PluginInstallationSource.Marketplace, []
                    )


class TestPluginRuntimeCases:
    class TestPluginInstallerIntegration:
        """Integration tests for PluginInstaller.

        Tests cover:
        - Plugin installation
        - Plugin listing
        - Plugin uninstallation
        - Package upload
        """

        @pytest.fixture
        def installer(self) -> PluginLifecycleClient:
            """Create a lifecycle client for testing."""
            return PluginLifecycleClient()

        @pytest.fixture(autouse=True)
        def _mock_config(self, config_overrides: Callable[..., None]) -> None:
            """Mock plugin daemon configuration."""
            config_overrides(
                PLUGIN_DAEMON_URL="http://127.0.0.1:5002",
                PLUGIN_DAEMON_KEY="test-key",
            )

        def test_uninstall_plugin_success(self, installer: PluginLifecycleClient) -> None:
            """Test successful plugin uninstallation."""
            # Arrange
            mock_response = httpx.Response(200, json={"code": 0, "message": "", "data": True})

            mock_response.request = httpx.Request("POST", "https://daemon.test")
            with patch("core.plugin.impl.base._httpx_client.request", return_value=mock_response):
                # Act
                result = installer.uninstall("test-tenant", "plugin-installation-id")

                # Assert
                assert result is True

        def test_upload_plugin_package_success(self, installer: PluginLifecycleClient) -> None:
            """Test successful plugin package upload."""
            # Arrange
            plugin_package = b"fake-plugin-package-data"
            mock_response = httpx.Response(
                200,
                json={
                    "code": 0,
                    "message": "",
                    "data": {
                        "unique_identifier": "test-org/test-plugin",
                        "manifest": {
                            "version": "1.0.0",
                            "author": "test-org",
                            "name": "test-plugin",
                            "description": {"en_US": "Test plugin"},
                            "icon": "icon.png",
                            "label": {"en_US": "Test Plugin"},
                            "created_at": "2024-01-01T00:00:00Z",
                            "resource": {"memory": 256},
                            "plugins": {},
                            "meta": {},
                        },
                        "verification": None,
                    },
                },
            )

            mock_response.request = httpx.Request("POST", "https://daemon.test")
            with patch("core.plugin.impl.base._httpx_client.request", return_value=mock_response):
                # Act
                result = installer.upload_pkg("test-tenant", plugin_package, verify_signature=False)

                # Assert
                assert result.unique_identifier == "test-org/test-plugin"

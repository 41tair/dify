"""Plugin lifecycle, verification, icon URLs and credential cleanup."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from core.helper.model_provider_cache import ProviderCredentialsCacheType
from core.provider_manager import ProviderConfigurationCacheSource
from enums import DeploymentEdition
from extensions.application_services.plugin import (
    build_plugin_catalog,
    build_plugin_management,
    build_remote_model_cache,
)
from extensions.ext_redis import RedisClientWrapper
from libs.plugin_errors import PluginDaemonClientSideError
from models import ProviderType
from models.provider import Provider, ProviderCredential, TenantPreferredModelProvider
from repositories.model_provider.catalog import ModelCatalogRepository
from runtime_contracts.plugin.dependencies import PluginInstallationSource
from runtime_contracts.plugin.installation import PluginInstallTask, PluginInstallTaskStatus, PluginVerification
from services.entities.feature_entities import (
    PluginInstallationPermissionModel,
    PluginInstallationScope,
)
from services.errors.plugin import PluginInstallationForbiddenError
from services.plugin.lifecycle import PluginLifecycleService
from services.system_feature_service import SystemFeatureService


def _make_permission(
    restrict_to_marketplace: bool = False,
    scope: PluginInstallationScope = PluginInstallationScope.ALL,
) -> PluginInstallationPermissionModel:
    return PluginInstallationPermissionModel(
        restrict_to_marketplace_only=restrict_to_marketplace,
        plugin_installation_scope=scope,
    )


TENANT_ID = "11111111-1111-1111-1111-111111111111"
OTHER_TENANT_ID = "22222222-2222-2222-2222-222222222222"
USER_ID = "33333333-3333-3333-3333-333333333333"


def _build_install_task(*, task_id: str = "task-1", status: PluginInstallTaskStatus) -> PluginInstallTask:
    now = datetime.now()
    return PluginInstallTask(
        id=task_id,
        created_at=now,
        updated_at=now,
        status=status,
        total_plugins=1,
        completed_plugins=1 if status != PluginInstallTaskStatus.Pending else 0,
        plugins=[],
    )


def _lifecycle(session: Session | None = None) -> PluginLifecycleService:
    """Compose after installing the daemon fakes, with the same connection as the test workspace."""
    factory = sessionmaker(bind=session.get_bind() if session is not None else None)
    redis = RedisClientWrapper()
    return build_plugin_management(
        factory, build_plugin_catalog(redis, build_remote_model_cache(redis)), ModelCatalogRepository(factory)
    ).lifecycle


@pytest.fixture(autouse=True)
def _plugin_config(config_overrides: Callable[..., None]) -> None:
    config_overrides(
        CONSOLE_API_URL="https://console.example.com",
        MARKETPLACE_ENABLED=True,
        DEPLOYMENT_EDITION=DeploymentEdition.COMMUNITY,
    )


class TestCheckMarketplaceOnlyPermission:
    @patch("services.plugin.installation.SystemFeatureService", wraps=SystemFeatureService)
    def test_raises_when_restricted(self, mock_fs: MagicMock) -> None:
        mock_fs.get_plugin_installation_permission.return_value = _make_permission(restrict_to_marketplace=True)

        with pytest.raises(PluginInstallationForbiddenError):
            _lifecycle()._require_external_source()

    @patch("services.plugin.installation.SystemFeatureService", wraps=SystemFeatureService)
    def test_passes_when_not_restricted(self, mock_fs: MagicMock) -> None:
        mock_fs.get_plugin_installation_permission.return_value = _make_permission(restrict_to_marketplace=False)

        _lifecycle()._require_external_source()  # should not raise

    @patch("services.plugin.installation.SystemFeatureService", wraps=SystemFeatureService)
    def test_raises_when_scope_denies_all(self, mock_fs: MagicMock) -> None:
        mock_fs.get_plugin_installation_permission.return_value = _make_permission(scope=PluginInstallationScope.NONE)

        with pytest.raises(PluginInstallationForbiddenError, match="not allowed"):
            _lifecycle()._require_external_source()


class TestUpgradePluginWithMarketplace:
    def test_raises_when_marketplace_disabled(self, config_overrides: Callable[..., None]) -> None:
        config_overrides(MARKETPLACE_ENABLED=False)

        with pytest.raises(ValueError, match="marketplace is not enabled"):
            _lifecycle().upgrade_plugin_with_marketplace("t1", "old-uid", "new-uid")

    def test_raises_when_same_identifier(self) -> None:
        with pytest.raises(ValueError, match="same plugin"):
            _lifecycle().upgrade_plugin_with_marketplace("t1", "same-uid", "same-uid")

    @patch("extensions.application_services.plugin.marketplace")
    @patch("services.plugin.installation.SystemFeatureService", wraps=SystemFeatureService)
    @patch("extensions.application_services.plugin.PluginLifecycleClient")
    def test_skips_download_when_already_installed(
        self, mock_installer_cls: MagicMock, mock_fs: MagicMock, mock_marketplace: MagicMock
    ) -> None:
        mock_fs.get_plugin_installation_permission.return_value = _make_permission()
        installer = mock_installer_cls.return_value
        installer.fetch_plugin_manifest.return_value = MagicMock()
        installer.upgrade_plugin.return_value = MagicMock()

        _lifecycle().upgrade_plugin_with_marketplace("t1", "old-uid", "new-uid")

        mock_marketplace.record_install_plugin_event.assert_called_once_with("new-uid")
        installer.upgrade_plugin.assert_called_once()

    @patch("services.plugin.installation.download_plugin_pkg")
    @patch("services.plugin.installation.SystemFeatureService", wraps=SystemFeatureService)
    @patch("extensions.application_services.plugin.PluginLifecycleClient")
    def test_downloads_when_not_installed(
        self, mock_installer_cls: MagicMock, mock_fs: MagicMock, mock_download: MagicMock
    ) -> None:
        mock_fs.get_plugin_installation_permission.return_value = _make_permission()
        installer = mock_installer_cls.return_value
        installer.fetch_plugin_manifest.side_effect = RuntimeError("not found")
        mock_download.return_value = b"pkg-bytes"
        upload_resp = MagicMock()
        upload_resp.verification = None
        installer.upload_pkg.return_value = upload_resp
        installer.upgrade_plugin.return_value = MagicMock()

        _lifecycle().upgrade_plugin_with_marketplace("t1", "old-uid", "new-uid")

        mock_download.assert_called_once_with("new-uid")
        installer.upload_pkg.assert_called_once()

    @pytest.mark.parametrize(
        "scope",
        [PluginInstallationScope.OFFICIAL_ONLY, PluginInstallationScope.OFFICIAL_AND_SPECIFIC_PARTNERS],
    )
    @patch("services.plugin.installation.download_plugin_pkg")
    @patch("extensions.application_services.plugin.marketplace")
    @patch("services.plugin.installation.SystemFeatureService", wraps=SystemFeatureService)
    @patch("extensions.application_services.plugin.PluginLifecycleClient")
    def test_rejects_cached_pkg_outside_scope(
        self,
        mock_installer_cls: MagicMock,
        mock_fs: MagicMock,
        mock_marketplace: MagicMock,
        mock_download: MagicMock,
        scope: PluginInstallationScope,
    ) -> None:
        mock_fs.get_plugin_installation_permission.return_value = _make_permission(scope=scope)
        installer = mock_installer_cls.return_value
        installer.fetch_plugin_manifest.return_value = MagicMock()
        decode_resp = MagicMock()
        decode_resp.verification.authorized_category = PluginVerification.AuthorizedCategory.Community
        installer.decode_plugin_from_identifier.return_value = decode_resp

        with pytest.raises(PluginInstallationForbiddenError):
            _lifecycle().upgrade_plugin_with_marketplace("t1", "old-uid", "new-uid")

        installer.upgrade_plugin.assert_not_called()
        mock_marketplace.record_install_plugin_event.assert_not_called()
        # the rejection must not fall through to the download branch and cache the pkg again
        mock_download.assert_not_called()
        installer.upload_pkg.assert_not_called()

    @patch("services.plugin.installation.SystemFeatureService", wraps=SystemFeatureService)
    @patch("extensions.application_services.plugin.PluginLifecycleClient")
    def test_rejects_before_touching_daemon_when_scope_is_none(
        self, mock_installer_cls: MagicMock, mock_fs: MagicMock
    ) -> None:
        mock_fs.get_plugin_installation_permission.return_value = _make_permission(scope=PluginInstallationScope.NONE)
        installer = mock_installer_cls.return_value

        with pytest.raises(PluginInstallationForbiddenError):
            _lifecycle().upgrade_plugin_with_marketplace("t1", "old-uid", "new-uid")

        installer.fetch_plugin_manifest.assert_not_called()
        installer.upgrade_plugin.assert_not_called()

    @patch("extensions.application_services.plugin.marketplace")
    @patch("services.plugin.installation.SystemFeatureService", wraps=SystemFeatureService)
    @patch("extensions.application_services.plugin.PluginLifecycleClient")
    def test_allows_cached_official_pkg_under_official_only(
        self, mock_installer_cls: MagicMock, mock_fs: MagicMock, mock_marketplace: MagicMock
    ) -> None:
        mock_fs.get_plugin_installation_permission.return_value = _make_permission(
            scope=PluginInstallationScope.OFFICIAL_ONLY
        )
        installer = mock_installer_cls.return_value
        installer.fetch_plugin_manifest.return_value = MagicMock()
        decode_resp = MagicMock()
        decode_resp.verification.authorized_category = PluginVerification.AuthorizedCategory.Langgenius
        installer.decode_plugin_from_identifier.return_value = decode_resp

        _lifecycle().upgrade_plugin_with_marketplace("t1", "old-uid", "new-uid")

        mock_marketplace.record_install_plugin_event.assert_called_once_with("new-uid")
        installer.upgrade_plugin.assert_called_once()


class TestUpgradePluginWithGithub:
    @patch("services.plugin.installation.SystemFeatureService", wraps=SystemFeatureService)
    @patch("extensions.application_services.plugin.PluginLifecycleClient")
    def test_checks_marketplace_permission_and_delegates(
        self, mock_installer_cls: MagicMock, mock_fs: MagicMock
    ) -> None:
        mock_fs.get_plugin_installation_permission.return_value = _make_permission()
        installer = mock_installer_cls.return_value
        installer.upgrade_plugin.return_value = MagicMock()

        _lifecycle().upgrade_plugin_with_github("t1", "old-uid", "new-uid", "org/repo", "v1", "pkg.difypkg")

        installer.upgrade_plugin.assert_called_once()
        call_args = installer.upgrade_plugin.call_args
        assert call_args[0][3] == PluginInstallationSource.Github


class TestUploadPkg:
    @patch("services.plugin.installation.SystemFeatureService", wraps=SystemFeatureService)
    @patch("extensions.application_services.plugin.PluginLifecycleClient")
    def test_runs_permission_and_scope_checks(self, mock_installer_cls: MagicMock, mock_fs: MagicMock) -> None:
        mock_fs.get_plugin_installation_permission.return_value = _make_permission()
        upload_resp = MagicMock()
        upload_resp.verification = None
        mock_installer_cls.return_value.upload_pkg.return_value = upload_resp

        result = _lifecycle().upload_pkg("t1", b"pkg-bytes")

        assert result is upload_resp


class TestInstallFromMarketplacePkg:
    def test_raises_when_marketplace_disabled(self, config_overrides: Callable[..., None]) -> None:
        config_overrides(MARKETPLACE_ENABLED=False)

        with pytest.raises(ValueError, match="marketplace is not enabled"):
            _lifecycle().install_from_marketplace_pkg("t1", ["uid-1"])

    @patch("services.plugin.installation.download_plugin_pkg")
    @patch("services.plugin.installation.SystemFeatureService", wraps=SystemFeatureService)
    @patch("extensions.application_services.plugin.PluginLifecycleClient")
    def test_downloads_when_not_cached(
        self, mock_installer_cls: MagicMock, mock_fs: MagicMock, mock_download: MagicMock
    ) -> None:
        mock_fs.get_plugin_installation_permission.return_value = _make_permission()
        installer = mock_installer_cls.return_value
        installer.fetch_plugin_manifest.side_effect = RuntimeError("not found")
        mock_download.return_value = b"pkg"
        upload_resp = MagicMock()
        upload_resp.verification = None
        upload_resp.unique_identifier = "resolved-uid"
        installer.upload_pkg.return_value = upload_resp
        installer.install_from_identifiers.return_value = "task-id"

        result = _lifecycle().install_from_marketplace_pkg("t1", ["uid-1"])

        assert result == "task-id"
        installer.install_from_identifiers.assert_called_once()
        call_args = installer.install_from_identifiers.call_args[0]
        assert call_args[1] == ["resolved-uid"]

    @patch("services.plugin.installation.SystemFeatureService", wraps=SystemFeatureService)
    @patch("extensions.application_services.plugin.PluginLifecycleClient")
    def test_uses_cached_when_already_downloaded(self, mock_installer_cls: MagicMock, mock_fs: MagicMock) -> None:
        mock_fs.get_plugin_installation_permission.return_value = _make_permission()
        installer = mock_installer_cls.return_value
        installer.fetch_plugin_manifest.return_value = MagicMock()
        decode_resp = MagicMock()
        decode_resp.verification = None
        installer.decode_plugin_from_identifier.return_value = decode_resp
        installer.install_from_identifiers.return_value = "task-id"

        _lifecycle().install_from_marketplace_pkg("t1", ["uid-1"])

        installer.install_from_identifiers.assert_called_once()
        call_args = installer.install_from_identifiers.call_args[0]
        assert call_args[1] == ["uid-1"]

    @patch("services.plugin.installation.download_plugin_pkg")
    @patch("services.plugin.installation.SystemFeatureService", wraps=SystemFeatureService)
    @patch("extensions.application_services.plugin.PluginLifecycleClient")
    def test_rejects_cached_pkg_outside_scope(
        self, mock_installer_cls: MagicMock, mock_fs: MagicMock, mock_download: MagicMock
    ) -> None:
        mock_fs.get_plugin_installation_permission.return_value = _make_permission(
            scope=PluginInstallationScope.OFFICIAL_ONLY
        )
        installer = mock_installer_cls.return_value
        installer.fetch_plugin_manifest.return_value = MagicMock()
        decode_resp = MagicMock()
        decode_resp.verification.authorized_category = PluginVerification.AuthorizedCategory.Community
        installer.decode_plugin_from_identifier.return_value = decode_resp

        with pytest.raises(PluginInstallationForbiddenError):
            _lifecycle().install_from_marketplace_pkg("t1", ["uid-1"])

        installer.install_from_identifiers.assert_not_called()
        # the rejection must not fall through to the download branch and cache the pkg again
        mock_download.assert_not_called()
        installer.upload_pkg.assert_not_called()


class TestUninstall:
    @patch("extensions.application_services.plugin.PluginLifecycleClient")
    def test_direct_uninstall_when_plugin_not_found(self, mock_installer_cls: MagicMock) -> None:
        installer = mock_installer_cls.return_value
        no_plugins: list[object] = []
        installer.list_plugins.return_value = no_plugins
        installer.uninstall.return_value = True

        result = _lifecycle().uninstall("t1", "install-1")

        assert result is True
        installer.uninstall.assert_called_once_with("t1", "install-1")

    @patch("extensions.application_services.plugin.PluginLifecycleClient")
    def test_preserves_credentials_when_replacing_plugin(
        self, mock_installer_cls: MagicMock, sqlite_session: Session
    ) -> None:
        tenant_id = str(uuid4())
        plugin_id = "org/myplugin"
        provider_name = f"{plugin_id}/model-provider"

        credential = ProviderCredential(
            tenant_id=tenant_id,
            provider_name=provider_name,
            credential_name="default",
            encrypted_config="{}",
        )
        sqlite_session.add(credential)
        sqlite_session.flush()

        provider = Provider(
            tenant_id=tenant_id,
            provider_name=provider_name,
            credential_id=credential.id,
        )
        sqlite_session.add(provider)

        preferred_provider = TenantPreferredModelProvider(
            tenant_id=tenant_id,
            provider_name=provider_name,
            preferred_provider_type=ProviderType.CUSTOM,
        )
        sqlite_session.add(preferred_provider)
        sqlite_session.commit()

        plugin = MagicMock(installation_id="install-1", plugin_id=plugin_id)
        installer = mock_installer_cls.return_value
        installer.list_plugins.return_value = [plugin]
        installer.uninstall.return_value = True

        result = _lifecycle(sqlite_session).uninstall(tenant_id, "install-1", preserve_credentials=True)

        assert result is True
        sqlite_session.expire_all()
        assert sqlite_session.get(ProviderCredential, credential.id) is not None
        stored_provider = sqlite_session.get(Provider, provider.id)
        assert stored_provider is not None
        assert stored_provider.credential_id == credential.id
        assert sqlite_session.get(TenantPreferredModelProvider, preferred_provider.id) is not None

    @patch("extensions.application_services.plugin.PluginLifecycleClient")
    def test_preserves_credentials_when_daemon_uninstall_fails(
        self, mock_installer_cls: MagicMock, sqlite_session: Session
    ) -> None:
        tenant_id = str(uuid4())
        plugin_id = "org/myplugin"
        credential = ProviderCredential(
            tenant_id=tenant_id,
            provider_name=f"{plugin_id}/model-provider",
            credential_name="default",
            encrypted_config="{}",
        )
        sqlite_session.add(credential)
        sqlite_session.commit()

        plugin = MagicMock(installation_id="install-1", plugin_id=plugin_id)
        installer = mock_installer_cls.return_value
        installer.list_plugins.return_value = [plugin]
        installer.uninstall.return_value = False

        result = _lifecycle(sqlite_session).uninstall(tenant_id, "install-1")

        assert result is False
        sqlite_session.expire_all()
        assert sqlite_session.get(ProviderCredential, credential.id) is not None


def test_github_rejection_does_not_reach_the_daemon() -> None:
    with (
        patch("services.plugin.installation.require_permission", return_value=_make_permission()),
        patch("services.plugin.installation.download_with_size_limit", side_effect=ValueError("HTTP 403")),
        patch("extensions.application_services.plugin.PluginLifecycleClient") as installer,
        pytest.raises(PluginDaemonClientSideError, match="HTTP 403"),
    ):
        _lifecycle().upload_pkg_from_github("tenant-id", "owner/repo", "v1.0.0", "plugin.difypkg")
    installer.return_value.upload_pkg.assert_not_called()


class TestPluginModelProviderCacheInvalidation:
    def test_get_debugging_key_does_not_invalidate_model_provider_cache(self) -> None:
        """Reading a debug key does not mean a debug runtime has registered a model provider."""
        with (
            patch("extensions.application_services.plugin.PluginDebuggingClient") as debugging_client_cls,
            patch(
                "extensions.application_services.plugin.PluginService.invalidate_plugin_model_providers_cache"
            ) as invalidate_cache,
        ):
            debugging_client_cls.return_value.get_debugging_key.return_value = "debug-key"

            result = _lifecycle().debugging("tenant-1")["key"]

        assert result == "debug-key"
        debugging_client_cls.return_value.get_debugging_key.assert_called_once_with("tenant-1")
        invalidate_cache.assert_not_called()

    def test_fetch_install_task_invalidates_model_provider_cache_when_finished(self) -> None:
        """Finished plugin install tasks invalidate tenant provider cache."""
        task = _build_install_task(status=PluginInstallTaskStatus.Success)

        with (
            patch("extensions.application_services.plugin.PluginLifecycleClient") as installer_cls,
            patch(
                "extensions.application_services.plugin.PluginService.invalidate_plugin_model_providers_cache"
            ) as invalidate_cache,
        ):
            installer_cls.return_value.fetch_plugin_installation_task.return_value = task

            result = _lifecycle().fetch_install_task("tenant-1", "task-1")

        assert result is task
        invalidate_cache.assert_called_once_with("tenant-1")

    def test_fetch_install_tasks_invalidates_model_provider_cache_for_finished_tasks(self) -> None:
        """Finished tasks from task list polling also invalidate tenant provider cache."""
        task = _build_install_task(status=PluginInstallTaskStatus.Success)

        with (
            patch("extensions.application_services.plugin.PluginLifecycleClient") as installer_cls,
            patch(
                "extensions.application_services.plugin.PluginService.invalidate_plugin_model_providers_cache"
            ) as invalidate_cache,
        ):
            installer_cls.return_value.fetch_plugin_installation_tasks.return_value = [task]

            result = _lifecycle().fetch_install_tasks("tenant-1", 1, 256)

        assert result == [task]
        invalidate_cache.assert_called_once_with("tenant-1")

    def test_fetch_install_tasks_ignores_running_model_provider_cache_tasks(self) -> None:
        """Running plugin install tasks do not invalidate provider cache until they reach a terminal state."""
        task = _build_install_task(status=PluginInstallTaskStatus.Running)

        with (
            patch("extensions.application_services.plugin.PluginLifecycleClient") as installer_cls,
            patch(
                "extensions.application_services.plugin.PluginService.invalidate_plugin_model_providers_cache"
            ) as invalidate_cache,
        ):
            installer_cls.return_value.fetch_plugin_installation_tasks.return_value = [task]

            result = _lifecycle().fetch_install_tasks("tenant-1", 1, 256)

        assert result == [task]
        invalidate_cache.assert_not_called()

    def test_upgrade_plugin_with_marketplace_invalidates_model_provider_cache_for_tenant(self) -> None:
        """Marketplace upgrades invalidate only the mutated tenant provider cache."""
        with (
            patch("services.plugin.installation.SystemFeatureService", wraps=SystemFeatureService) as feature_service,
            patch("extensions.application_services.plugin.PluginLifecycleClient") as installer_cls,
            patch("extensions.application_services.plugin.marketplace") as marketplace,
            patch(
                "extensions.application_services.plugin.PluginService.invalidate_plugin_model_providers_cache"
            ) as invalidate_cache,
        ):
            feature_service.get_plugin_installation_permission.return_value = PluginInstallationPermissionModel(
                restrict_to_marketplace_only=False,
                plugin_installation_scope=PluginInstallationScope.ALL,
            )
            installer = installer_cls.return_value
            installer.fetch_plugin_manifest.return_value = MagicMock()
            decode_response = MagicMock()
            decode_response.verification = None
            installer.decode_plugin_from_identifier.return_value = decode_response
            installer.upgrade_plugin.return_value = "task-id"

            result = _lifecycle().upgrade_plugin_with_marketplace("tenant-1", "old-uid", "new-uid")

        assert result == "task-id"
        marketplace.record_install_plugin_event.assert_called_once_with("new-uid")
        invalidate_cache.assert_called_once_with("tenant-1")

    def test_install_from_local_pkg_invalidates_model_provider_cache_for_tenant(self) -> None:
        """Starting a plugin install invalidates only the mutated tenant provider cache."""
        with (
            patch("services.plugin.installation.require_permission", return_value=_make_permission()),
            patch("services.plugin.installation.check_scope"),
            patch("extensions.application_services.plugin.PluginLifecycleClient") as installer_cls,
            patch(
                "extensions.application_services.plugin.PluginService.invalidate_plugin_model_providers_cache"
            ) as invalidate_cache,
        ):
            installer = installer_cls.return_value
            decode_response = MagicMock()
            decode_response.verification = None
            installer.decode_plugin_from_identifier.return_value = decode_response
            installer.install_from_identifiers.return_value = "task-id"

            result = _lifecycle().install_from_local_pkg(
                "tenant-1",
                [
                    "langgenius/openai:1.0.0",
                    "langgenius/tavily:1.0.0",
                ],
            )

        assert result == "task-id"
        installer.install_from_identifiers.assert_called_once_with(
            "tenant-1",
            [
                "langgenius/openai:1.0.0",
                "langgenius/tavily:1.0.0",
            ],
            PluginInstallationSource.Package,
            [
                {"plugin_unique_identifier": "langgenius/openai:1.0.0"},
                {"plugin_unique_identifier": "langgenius/tavily:1.0.0"},
            ],
        )
        invalidate_cache.assert_called_once_with("tenant-1")

    def test_upgrade_plugin_with_github_invalidates_model_provider_cache_for_tenant(self) -> None:
        """Starting a plugin upgrade invalidates only the mutated tenant provider cache."""
        with (
            patch("services.plugin.installation.require_permission", return_value=_make_permission()),
            patch("extensions.application_services.plugin.PluginLifecycleClient") as installer_cls,
            patch(
                "extensions.application_services.plugin.PluginService.invalidate_plugin_model_providers_cache"
            ) as invalidate_cache,
        ):
            installer = installer_cls.return_value
            installer.upgrade_plugin.return_value = "task-id"

            result = _lifecycle().upgrade_plugin_with_github(
                "tenant-1", "old-uid", "new-uid", "langgenius/openai", "1.0.0", "openai.difypkg"
            )

        assert result == "task-id"
        invalidate_cache.assert_called_once_with("tenant-1")

    def test_install_from_github_invalidates_model_provider_cache_for_tenant(self) -> None:
        """GitHub installs invalidate only the mutated tenant provider cache."""
        with (
            patch("services.plugin.installation.require_permission", return_value=_make_permission()),
            patch("services.plugin.installation.check_scope"),
            patch("extensions.application_services.plugin.PluginLifecycleClient") as installer_cls,
            patch(
                "extensions.application_services.plugin.PluginService.invalidate_plugin_model_providers_cache"
            ) as invalidate_cache,
        ):
            installer = installer_cls.return_value
            decode_response = MagicMock()
            decode_response.verification = None
            installer.decode_plugin_from_identifier.return_value = decode_response
            installer.install_from_identifiers.return_value = "task-id"

            result = _lifecycle().install_from_github(
                "tenant-1", "langgenius/openai:1.0.0", "langgenius/openai", "1.0.0", "openai.difypkg"
            )

        assert result == "task-id"
        invalidate_cache.assert_called_once_with("tenant-1")

    def test_install_from_marketplace_pkg_invalidates_model_provider_cache_for_tenant(self) -> None:
        """Marketplace package installs invalidate only the mutated tenant provider cache."""
        with (
            patch("services.plugin.installation.SystemFeatureService", wraps=SystemFeatureService) as feature_service,
            patch("services.plugin.installation.check_scope"),
            patch("extensions.application_services.plugin.PluginLifecycleClient") as installer_cls,
            patch(
                "extensions.application_services.plugin.PluginService.invalidate_plugin_model_providers_cache"
            ) as invalidate_cache,
        ):
            feature_service.get_plugin_installation_permission.return_value = SimpleNamespace(
                plugin_installation_scope=PluginInstallationScope.ALL, restrict_to_marketplace_only=False
            )
            installer = installer_cls.return_value
            installer.fetch_plugin_manifest.return_value = MagicMock()
            decode_response = MagicMock()
            decode_response.verification = None
            installer.decode_plugin_from_identifier.return_value = decode_response
            installer.install_from_identifiers.return_value = "task-id"

            result = _lifecycle().install_from_marketplace_pkg("tenant-1", ["langgenius/openai:1.0.0"])

        assert result == "task-id"
        invalidate_cache.assert_called_once_with("tenant-1")

    def test_uninstall_invalidates_model_provider_cache_for_tenant(self) -> None:
        """Successful uninstall invalidates only the mutated tenant provider cache."""
        with (
            patch("extensions.application_services.plugin.PluginLifecycleClient") as installer_cls,
            patch(
                "extensions.application_services.plugin.PluginService.invalidate_plugin_model_providers_cache"
            ) as invalidate_cache,
        ):
            installer = installer_cls.return_value
            installer.list_plugins.return_value = list[object]()
            installer.uninstall.return_value = True

            result = _lifecycle().uninstall("tenant-1", "installation-1")

        assert result is True
        invalidate_cache.assert_called_once_with("tenant-1")

    def test_uninstall_existing_plugin_invalidates_cache_after_credential_cleanup(
        self, sqlite_session: Session
    ) -> None:
        """Successful uninstall with plugin metadata also invalidates the mutated tenant provider cache."""
        plugin_id = "langgenius/openai"
        provider_name = f"{plugin_id}/openai"
        plugin = SimpleNamespace(
            installation_id="installation-1",
            plugin_id=plugin_id,
            plugin_unique_identifier="langgenius/openai:1.0.0",
        )
        credential = ProviderCredential(
            tenant_id=TENANT_ID,
            provider_name=provider_name,
            credential_name="Target credential",
            encrypted_config="{}",
            user_id=USER_ID,
        )
        other_credential = ProviderCredential(
            tenant_id=OTHER_TENANT_ID,
            provider_name=provider_name,
            credential_name="Other credential",
            encrypted_config="{}",
            user_id=USER_ID,
        )
        sqlite_session.add_all([credential, other_credential])
        sqlite_session.flush()
        provider = Provider(
            tenant_id=TENANT_ID,
            provider_name=provider_name,
            provider_type=ProviderType.CUSTOM,
            credential_id=credential.id,
        )
        other_provider = Provider(
            tenant_id=OTHER_TENANT_ID,
            provider_name=provider_name,
            provider_type=ProviderType.CUSTOM,
            credential_id=other_credential.id,
        )
        preferred_provider = TenantPreferredModelProvider(
            tenant_id=TENANT_ID,
            provider_name=provider_name,
            preferred_provider_type=ProviderType.CUSTOM,
        )
        other_preferred_provider = TenantPreferredModelProvider(
            tenant_id=OTHER_TENANT_ID,
            provider_name=provider_name,
            preferred_provider_type=ProviderType.CUSTOM,
        )
        sqlite_session.add_all([provider, other_provider, preferred_provider, other_preferred_provider])
        sqlite_session.commit()
        credential_id = credential.id
        other_credential_id = other_credential.id
        provider_id = provider.id
        other_provider_id = other_provider.id
        preferred_provider_id = preferred_provider.id
        other_preferred_provider_id = other_preferred_provider.id

        with (
            patch("extensions.application_services.plugin.PluginLifecycleClient") as installer_cls,
            patch("services.plugin.installation.ProviderCredentialsCache") as credentials_cache,
            patch(
                "extensions.application_services.plugin.PluginService.invalidate_plugin_model_providers_cache"
            ) as invalidate_cache,
            patch("core.provider_manager.ProviderManager.invalidate_configurations_cache") as invalidate_configurations,
        ):
            installer = installer_cls.return_value
            installer.list_plugins.return_value = [plugin]
            installer.uninstall.return_value = True

            result = _lifecycle(sqlite_session).uninstall(TENANT_ID, "installation-1")

        assert result is True
        installer.uninstall.assert_called_once_with(TENANT_ID, "installation-1")
        invalidate_cache.assert_called_once_with(TENANT_ID)
        invalidate_configurations.assert_called_once_with(
            TENANT_ID,
            sources=(
                ProviderConfigurationCacheSource.PREFERRED_MODEL_PROVIDERS,
                ProviderConfigurationCacheSource.PROVIDER_CREDENTIALS,
            ),
        )
        credentials_cache.assert_called_once_with(
            tenant_id=TENANT_ID,
            identity_id=provider_id,
            cache_type=ProviderCredentialsCacheType.PROVIDER,
        )
        credentials_cache.return_value.delete.assert_called_once_with()

        sqlite_session.expunge_all()
        assert sqlite_session.get(ProviderCredential, credential_id) is None
        persisted_provider = sqlite_session.get(Provider, provider_id)
        assert persisted_provider is not None
        assert persisted_provider.credential_id is None
        assert sqlite_session.get(TenantPreferredModelProvider, preferred_provider_id) is None
        assert sqlite_session.get(ProviderCredential, other_credential_id) is not None
        persisted_other_provider = sqlite_session.get(Provider, other_provider_id)
        assert persisted_other_provider is not None
        assert persisted_other_provider.credential_id == other_credential_id
        assert sqlite_session.get(TenantPreferredModelProvider, other_preferred_provider_id) is not None


class TestEnterpriseRetainsReplacedPluginVersion:
    """Upgrades tell the enterprise plugin manager about the version they replace, like uninstalls do.

    Without the call the plugin daemon drops the replaced version once no tenant uses it, and its
    runtime (DifyPlugin and pods on Kubernetes) is left behind where the enterprise console cannot
    list or remove it.
    """

    @staticmethod
    def _upgrade(source: str) -> list[object]:
        """Run one upgrade and return what reached the plugin manager hook and the daemon, in order."""
        calls: list[object] = []

        def record_pre_uninstall(body: object) -> None:
            calls.append(body)

        def record_upgrade(*_args: object) -> str:
            calls.append("upgrade_plugin")
            return "task-id"

        with (
            patch("services.plugin.installation.SystemFeatureService", wraps=SystemFeatureService) as feature_service,
            patch("services.plugin.installation.require_permission", return_value=_make_permission()),
            patch("extensions.application_services.plugin.PluginLifecycleClient") as installer_cls,
            patch("extensions.application_services.plugin.marketplace"),
            patch("extensions.application_services.plugin.PluginService.invalidate_plugin_model_providers_cache"),
            patch(
                "services.plugin.installation.PluginManagerService.try_pre_uninstall_plugin",
                side_effect=record_pre_uninstall,
            ),
        ):
            feature_service.get_plugin_installation_permission.return_value = PluginInstallationPermissionModel(
                restrict_to_marketplace_only=False,
                plugin_installation_scope=PluginInstallationScope.ALL,
            )
            installer = installer_cls.return_value
            installer.decode_plugin_from_identifier.return_value.verification = None
            installer.upgrade_plugin.side_effect = record_upgrade

            if source == "marketplace":
                result = _lifecycle().upgrade_plugin_with_marketplace(TENANT_ID, "old-uid", "new-uid")
            else:
                result = _lifecycle().upgrade_plugin_with_github(
                    TENANT_ID, "old-uid", "new-uid", "langgenius/openai", "1.0.0", "openai.difypkg"
                )

        assert result == "task-id"
        return calls

    @pytest.mark.parametrize("source", ["marketplace", "github"])
    def test_enterprise_upgrade_keeps_replaced_version_before_upgrading(
        self, source: str, config_overrides: Callable[..., None]
    ) -> None:
        from services.enterprise.plugin_manager_service import PreUninstallPluginRequest

        config_overrides(DEPLOYMENT_EDITION=DeploymentEdition.ENTERPRISE)

        calls = self._upgrade(source)

        assert calls == [
            PreUninstallPluginRequest(tenant_id=TENANT_ID, plugin_unique_identifier="old-uid"),
            "upgrade_plugin",
        ]

    @pytest.mark.parametrize("source", ["marketplace", "github"])
    def test_community_upgrade_does_not_call_enterprise_plugin_manager(self, source: str) -> None:
        assert self._upgrade(source) == ["upgrade_plugin"]


@pytest.mark.parametrize("success", [True, False])
def test_enterprise_uninstall_notifies_before_removal_and_invalidates_after_commit(
    config_overrides: Callable[..., None], success: bool, sqlite_session: Session
) -> None:
    from dataclasses import replace

    from services.enterprise.plugin_manager_service import PreUninstallPluginRequest

    config_overrides(DEPLOYMENT_EDITION=DeploymentEdition.ENTERPRISE)
    events: list[object] = []
    plugin = SimpleNamespace(
        plugin_id="org/test_plugin", installation_id="id", plugin_unique_identifier="org/test_plugin:1"
    )

    def remove(tenant_id: str, installation_id: str) -> bool:
        events.append((tenant_id, installation_id))
        return success

    def after_commit(tenant_id: str, ids: Sequence[str]) -> None:
        assert not ids
        with Session(sqlite_session.get_bind()) as session:
            remaining = session.scalars(
                select(TenantPreferredModelProvider.provider_name).where(
                    TenantPreferredModelProvider.tenant_id == tenant_id
                )
            ).all()
        events.append(tuple(remaining))

    for name in ("org/test_plugin/model", "org/testXplugin/model"):
        sqlite_session.add(
            TenantPreferredModelProvider(
                tenant_id=TENANT_ID, provider_name=name, preferred_provider_type=ProviderType.CUSTOM
            )
        )
    sqlite_session.commit()

    with (
        patch("services.plugin.installation.PluginManagerService.try_pre_uninstall_plugin", side_effect=events.append),
        patch("extensions.application_services.plugin.PluginLifecycleClient") as client,
    ):
        client.return_value.list_plugins.return_value = [plugin]
        client.return_value.uninstall.side_effect = remove
        service = replace(_lifecycle(sqlite_session), invalidate_credentials=after_commit, invalidate=events.append)
        assert service.uninstall(TENANT_ID, "id") is success
    expected: list[object] = [
        PreUninstallPluginRequest(tenant_id=TENANT_ID, plugin_unique_identifier=plugin.plugin_unique_identifier),
        (TENANT_ID, "id"),
    ]
    if success:
        expected.extend([("org/testXplugin/model",), TENANT_ID])
    assert events == expected

import io
from collections.abc import Callable
from dataclasses import dataclass
from http import HTTPStatus
from inspect import unwrap
from typing import Any
from unittest.mock import patch

import pytest
from flask import Blueprint, Flask
from flask.testing import FlaskClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from werkzeug.datastructures import FileStorage
from werkzeug.test import TestResponse

from constants import HEADER_NAME_CSRF_TOKEN
from controllers.console.workspace.endpoint import DeprecatedEndpointCreateApi, EndpointCollectionApi
from controllers.console.workspace.plugin import (
    ParserAutoUpgradeChange,
    ParserAutoUpgradeFetch,
    ParserExcludePlugin,
    ParserGithubInstall,
    ParserGithubUpgrade,
    ParserGithubUpload,
    ParserMarketplaceUpgrade,
    ParserPluginIdentifiers,
    ParserTasks,
    ParserUninstall,
    PluginAutoUpgradeExcludePluginApi,
    PluginChangeAutoUpgradeApi,
    PluginDebuggingKeyApi,
    PluginDeleteAllInstallTaskItemsApi,
    PluginDeleteInstallTaskApi,
    PluginDeleteInstallTaskItemApi,
    PluginFetchAutoUpgradeApi,
    PluginFetchInstallTaskApi,
    PluginFetchInstallTasksApi,
    PluginInstallFromGithubApi,
    PluginInstallFromMarketplaceApi,
    PluginInstallFromPkgApi,
    PluginUninstallApi,
    PluginUpgradeFromGithubApi,
    PluginUpgradeFromMarketplaceApi,
    PluginUploadFromBundleApi,
    PluginUploadFromGithubApi,
    PluginUploadFromPkgApi,
)
from controllers.console.workspace.plugin_permission import PluginChangePermissionApi, PluginFetchPermissionApi
from enums import CloudPlan, DeploymentEdition
from extensions.ext_application_services import ApplicationServices
from extensions.ext_login import DifyLoginManager, bind_account_loader, load_user_from_request, unauthorized_handler
from libs.datetime_utils import naive_utc_now
from libs.external_api import ExternalApi
from libs.passport import PassportService
from libs.plugin_errors import PluginDaemonClientSideError
from libs.token import _real_cookie_name, generate_csrf_token
from machinery.context import RequestContext
from models.account import (
    Account,
    AccountStatus,
    Tenant,
    TenantAccountJoin,
    TenantAccountRole,
    TenantPluginAutoUpgradeCategory,
    TenantPluginAutoUpgradeMode,
    TenantPluginAutoUpgradeStrategy,
    TenantPluginAutoUpgradeStrategySetting,
    TenantPluginDebugPermission,
    TenantPluginInstallPermission,
    TenantPluginPermission,
)
from repositories.account.repository import SQLAlchemyAccountRepository
from repositories.workspace.workspace_repository import WorkspaceRepository
from runtime_contracts.plugin.installation import PluginInstallTask
from services.errors.billing import BillingUpstreamUnavailableError
from services.plugin.lifecycle import PluginLifecycleService
from services.plugin.plugin_auto_upgrade_service import PluginAutoUpgradeService
from tests.helpers.unit.controllers.error_body import raised_error
from tests.helpers.unit.model_factories import make_account

CONTEXT = RequestContext("request", None, "u1", "t1")


def _expected_i18n(en_us: str) -> dict[str, str]:
    return {"en_US": en_us, "zh_Hans": en_us, "pt_BR": en_us, "ja_JP": en_us}


def _plugin_task_payload() -> dict[str, Any]:
    return {
        "id": "task-1",
        "created_at": "2024-02-03T04:05:06",
        "updated_at": "2024-02-03T04:06:07",
        "status": "running",
        "total_plugins": 2,
        "completed_plugins": 1,
        "plugins": [
            {
                "plugin_unique_identifier": "langgenius/demo_plugin:1.2.3@sha256:abc",
                "plugin_id": "langgenius/demo_plugin",
                "status": "success",
                "message": "installed",
                "icon": "icon.svg",
                "labels": {"en_US": "Demo Plugin"},
                "source": "marketplace",
            }
        ],
    }


def _plugin_task() -> PluginInstallTask:
    return PluginInstallTask.model_validate(_plugin_task_payload())


def _expected_plugin_task_dump() -> dict[str, Any]:
    return {
        "id": "task-1",
        "created_at": "2024-02-03T04:05:06",
        "updated_at": "2024-02-03T04:06:07",
        "status": "running",
        "total_plugins": 2,
        "completed_plugins": 1,
        "plugins": [
            {
                "plugin_unique_identifier": "langgenius/demo_plugin:1.2.3@sha256:abc",
                "plugin_id": "langgenius/demo_plugin",
                "status": "success",
                "message": "installed",
                "icon": "icon.svg",
                "labels": _expected_i18n("Demo Plugin"),
                "source": "marketplace",
            }
        ],
    }


def _account(role: TenantAccountRole = TenantAccountRole.OWNER) -> Account:
    return make_account(account_id="u1", name="Test User", email="u1@example.com", role=role)


@pytest.fixture
def user() -> Account:
    return _account()


@pytest.fixture
def tenant() -> str:
    return "t1"


class TestPluginDebuggingKeyApi:
    def test_debugging_key_success(self, app: Flask) -> None:
        api = PluginDebuggingKeyApi()
        method = unwrap(api.get)

        with (
            app.test_request_context("/"),
            patch("services.plugin.lifecycle.PluginLifecycleService.debugging", return_value={"key": "k"}),
        ):
            result = method(api, CONTEXT)

        assert result["key"] == "k"

    def test_debugging_key_error(self, app: Flask) -> None:
        api = PluginDebuggingKeyApi()
        method = unwrap(api.get)

        with (
            app.test_request_context("/"),
            patch(
                "services.plugin.lifecycle.PluginLifecycleService.debugging",
                side_effect=PluginDaemonClientSideError("error"),
            ),
        ):
            result = raised_error(lambda: method(api, CONTEXT))
            assert result == ({"code": "plugin_error", "message": "error"}, 400)


class TestPluginUploadFromPkgApi:
    def test_upload_pkg_success(self, app: Flask) -> None:
        api = PluginUploadFromPkgApi()
        method = unwrap(api.post)

        data = {
            "pkg": (io.BytesIO(b"x"), "test.pkg"),
        }

        with (
            app.test_request_context("/", data=data, content_type="multipart/form-data"),
            patch("services.plugin.lifecycle.PluginLifecycleService.upload_pkg", return_value={"ok": True}),
        ):
            result = method(api, CONTEXT)

        assert result["ok"] is True

    def test_upload_pkg_too_large(self, app: Flask) -> None:
        api = PluginUploadFromPkgApi()
        method = unwrap(api.post)

        data = {
            "pkg": (io.BytesIO(b"x"), "test.pkg"),
        }

        with (
            app.test_request_context("/", data=data, content_type="multipart/form-data"),
            patch.object(PluginLifecycleService, "package_limit", 0),
            patch("services.plugin.lifecycle.PluginLifecycleService.upload_pkg") as upload_pkg_mock,
        ):
            with pytest.raises(ValueError, match="File size exceeds the maximum allowed size") as exc_info:
                method(api, CONTEXT)
            assert "File size exceeds the maximum allowed size" in str(exc_info.value)

        upload_pkg_mock.assert_not_called()


class TestPluginInstallFromPkgApi:
    def test_install_from_pkg(self, app: Flask) -> None:
        api = PluginInstallFromPkgApi()
        method = unwrap(api.post)

        payload = {"plugin_unique_identifiers": ["p1"]}

        with (
            app.test_request_context("/", json=payload),
            patch("services.plugin.lifecycle.PluginLifecycleService.install_from_local_pkg", return_value={"ok": True}),
        ):
            result = method(api, ParserPluginIdentifiers.model_validate(payload), CONTEXT)

        assert result["ok"] is True


class TestPluginUninstallApi:
    @pytest.mark.parametrize("preserve_credentials", [False, True])
    def test_uninstall(self, app: Flask, preserve_credentials: bool) -> None:
        api = PluginUninstallApi()
        method = unwrap(api.post)

        payload = {
            "plugin_installation_id": "x",
            "preserve_credentials": preserve_credentials,
        }

        with (
            app.test_request_context("/", json=payload),
            patch("services.plugin.lifecycle.PluginLifecycleService.uninstall", return_value=True) as uninstall_mock,
        ):
            result = method(api, ParserUninstall.model_validate(payload), CONTEXT)

        assert result["success"] is True
        uninstall_mock.assert_called_once_with(
            "t1",
            "x",
            preserve_credentials=preserve_credentials,
        )


class TestPluginUploadFromGithubApi:
    def test_success(self, app: Flask, user: Account) -> None:
        api = PluginUploadFromGithubApi()
        method = unwrap(api.post)

        payload = {"repo": "r", "version": "v", "package": "p"}

        with (
            app.test_request_context("/", json=payload),
            patch("services.plugin.lifecycle.PluginLifecycleService.upload_pkg_from_github", return_value={"ok": True}),
        ):
            result = method(api, ParserGithubUpload.model_validate(payload), CONTEXT)

        assert result["ok"] is True

    def test_daemon_error(self, app: Flask) -> None:
        api = PluginUploadFromGithubApi()
        method = unwrap(api.post)

        payload = {"repo": "r", "version": "v", "package": "p"}

        with (
            app.test_request_context("/", json=payload),
            patch(
                "services.plugin.lifecycle.PluginLifecycleService.upload_pkg_from_github",
                side_effect=PluginDaemonClientSideError("error"),
            ),
        ):
            result = raised_error(lambda: method(api, ParserGithubUpload.model_validate(payload), CONTEXT))
            assert result == ({"code": "plugin_error", "message": "error"}, 400)

    def test_download_error_reports_status(self, app: Flask) -> None:
        api = PluginUploadFromGithubApi()
        method = unwrap(api.post)

        payload = {"repo": "r", "version": "v", "package": "p"}

        with (
            app.test_request_context("/", json=payload),
            patch(
                "services.plugin.lifecycle.PluginLifecycleService.upload_pkg_from_github",
                side_effect=PluginDaemonClientSideError("Failed to download file: HTTP 403"),
            ),
        ):
            result = raised_error(lambda: method(api, ParserGithubUpload.model_validate(payload), CONTEXT))
            assert result == ({"code": "plugin_error", "message": "Failed to download file: HTTP 403"}, 400)


class TestPluginUploadFromBundleApi:
    def test_success(self, app: Flask) -> None:
        api = PluginUploadFromBundleApi()
        method = unwrap(api.post)

        file = FileStorage(
            stream=io.BytesIO(b"x"),
            filename="test.bundle",
            content_type="application/octet-stream",
        )

        with (
            app.test_request_context(
                "/",
                data={"bundle": file},
                content_type="multipart/form-data",
            ),
            patch("services.plugin.lifecycle.PluginLifecycleService.upload_bundle", return_value={"ok": True}),
        ):
            result = method(api, CONTEXT)

        assert result["ok"] is True

    def test_too_large(self, app: Flask) -> None:
        api = PluginUploadFromBundleApi()
        method = unwrap(api.post)

        file = FileStorage(
            stream=io.BytesIO(b"x"),
            filename="test.bundle",
            content_type="application/octet-stream",
        )

        with (
            app.test_request_context(
                "/",
                data={"bundle": file},
                content_type="multipart/form-data",
            ),
            patch.object(PluginLifecycleService, "bundle_limit", 0),
            patch("services.plugin.lifecycle.PluginLifecycleService.upload_bundle") as upload_bundle_mock,
        ):
            with pytest.raises(ValueError, match="File size exceeds the maximum allowed size") as exc_info:
                method(api, CONTEXT)
            assert "File size exceeds the maximum allowed size" in str(exc_info.value)

        upload_bundle_mock.assert_not_called()


class TestPluginInstallFromGithubApi:
    def test_success(self, app: Flask) -> None:
        api = PluginInstallFromGithubApi()
        method = unwrap(api.post)

        payload = {
            "plugin_unique_identifier": "p",
            "repo": "r",
            "version": "v",
            "package": "pkg",
        }

        with (
            app.test_request_context("/", json=payload),
            patch("services.plugin.lifecycle.PluginLifecycleService.install_from_github", return_value={"ok": True}),
        ):
            result = method(api, ParserGithubInstall.model_validate(payload), CONTEXT)

        assert result["ok"] is True

    def test_daemon_error(self, app: Flask) -> None:
        api = PluginInstallFromGithubApi()
        method = unwrap(api.post)

        payload = {
            "plugin_unique_identifier": "p",
            "repo": "r",
            "version": "v",
            "package": "pkg",
        }

        with (
            app.test_request_context("/", json=payload),
            patch(
                "services.plugin.lifecycle.PluginLifecycleService.install_from_github",
                side_effect=PluginDaemonClientSideError("error"),
            ),
        ):
            result = raised_error(lambda: method(api, ParserGithubInstall.model_validate(payload), CONTEXT))
            assert result == ({"code": "plugin_error", "message": "error"}, 400)


class TestPluginInstallFromMarketplaceApi:
    def test_success(self, app: Flask) -> None:
        api = PluginInstallFromMarketplaceApi()
        method = unwrap(api.post)

        payload = {"plugin_unique_identifiers": ["p1"]}

        with (
            app.test_request_context("/", json=payload),
            patch(
                "services.plugin.lifecycle.PluginLifecycleService.install_from_marketplace_pkg",
                return_value={"ok": True},
            ),
        ):
            result = method(api, ParserPluginIdentifiers.model_validate(payload), CONTEXT)

        assert result["ok"] is True

    def test_daemon_error(self, app: Flask) -> None:
        api = PluginInstallFromMarketplaceApi()
        method = unwrap(api.post)

        payload = {"plugin_unique_identifiers": ["p1"]}

        with (
            app.test_request_context("/", json=payload),
            patch(
                "services.plugin.lifecycle.PluginLifecycleService.install_from_marketplace_pkg",
                side_effect=PluginDaemonClientSideError("error"),
            ),
        ):
            result = raised_error(lambda: method(api, ParserPluginIdentifiers.model_validate(payload), CONTEXT))
            assert result == ({"code": "plugin_error", "message": "error"}, 400)


class TestPluginFetchInstallTasksApi:
    def test_success(self, app: Flask) -> None:
        api = PluginFetchInstallTasksApi()
        method = unwrap(api.get)

        with (
            app.test_request_context("/?page=1&page_size=10"),
            patch(
                "services.plugin.lifecycle.PluginLifecycleService.fetch_install_tasks",
                return_value=[_plugin_task()],
            ),
        ):
            result = method(api, ParserTasks(), CONTEXT)

        assert result == {"tasks": [_expected_plugin_task_dump()]}

    def test_daemon_error(self, app: Flask) -> None:
        api = PluginFetchInstallTasksApi()
        method = unwrap(api.get)

        with (
            app.test_request_context("/?page=1&page_size=10"),
            patch(
                "services.plugin.lifecycle.PluginLifecycleService.fetch_install_tasks",
                side_effect=PluginDaemonClientSideError("error"),
            ),
        ):
            result = raised_error(lambda: method(api, ParserTasks(), CONTEXT))
            assert result == ({"code": "plugin_error", "message": "error"}, 400)


class TestPluginFetchInstallTaskApi:
    def test_success(self, app: Flask) -> None:
        api = PluginFetchInstallTaskApi()
        method = unwrap(api.get)

        with (
            app.test_request_context("/"),
            patch("services.plugin.lifecycle.PluginLifecycleService.fetch_install_task", return_value=_plugin_task()),
        ):
            result = method(api, CONTEXT, "x")

        assert result == {"task": _expected_plugin_task_dump()}

    def test_daemon_error(self, app: Flask) -> None:
        api = PluginFetchInstallTaskApi()
        method = unwrap(api.get)

        with (
            app.test_request_context("/"),
            patch(
                "services.plugin.lifecycle.PluginLifecycleService.fetch_install_task",
                side_effect=PluginDaemonClientSideError("error"),
            ),
        ):
            result = raised_error(lambda: method(api, CONTEXT, "t"))
            assert result == ({"code": "plugin_error", "message": "error"}, 400)


class TestPluginDeleteInstallTaskApi:
    def test_success(self, app: Flask) -> None:
        api = PluginDeleteInstallTaskApi()
        method = unwrap(api.post)

        with (
            app.test_request_context("/"),
            patch("services.plugin.lifecycle.PluginLifecycleService.delete_tasks", return_value=True),
        ):
            result = method(api, CONTEXT, "x")

        assert result["success"] is True

    def test_daemon_error(self, app: Flask) -> None:
        api = PluginDeleteInstallTaskApi()
        method = unwrap(api.post)

        with (
            app.test_request_context("/"),
            patch(
                "services.plugin.lifecycle.PluginLifecycleService.delete_tasks",
                side_effect=PluginDaemonClientSideError("error"),
            ),
        ):
            result = raised_error(lambda: method(api, CONTEXT, "t"))
            assert result == ({"code": "plugin_error", "message": "error"}, 400)


class TestPluginDeleteAllInstallTaskItemsApi:
    def test_success(self, app: Flask) -> None:
        api = PluginDeleteAllInstallTaskItemsApi()
        method = unwrap(api.post)

        with (
            app.test_request_context("/"),
            patch("services.plugin.lifecycle.PluginLifecycleService.delete_tasks", return_value=True),
        ):
            result = method(api, CONTEXT)

        assert result["success"] is True

    def test_daemon_error(self, app: Flask) -> None:
        api = PluginDeleteAllInstallTaskItemsApi()
        method = unwrap(api.post)

        with (
            app.test_request_context("/"),
            patch(
                "services.plugin.lifecycle.PluginLifecycleService.delete_tasks",
                side_effect=PluginDaemonClientSideError("error"),
            ),
        ):
            result = raised_error(lambda: method(api, CONTEXT))
            assert result == ({"code": "plugin_error", "message": "error"}, 400)


class TestPluginDeleteInstallTaskItemApi:
    def test_success(self, app: Flask) -> None:
        api = PluginDeleteInstallTaskItemApi()
        method = unwrap(api.post)

        with (
            app.test_request_context("/"),
            patch("services.plugin.lifecycle.PluginLifecycleService.delete_tasks", return_value=True),
        ):
            result = method(api, CONTEXT, "task1", "item1")

        assert result["success"] is True

    def test_daemon_error(self, app: Flask) -> None:
        api = PluginDeleteInstallTaskItemApi()
        method = unwrap(api.post)

        with (
            app.test_request_context("/"),
            patch(
                "services.plugin.lifecycle.PluginLifecycleService.delete_tasks",
                side_effect=PluginDaemonClientSideError("error"),
            ),
        ):
            result = raised_error(lambda: method(api, CONTEXT, "task1", "item1"))
            assert result == ({"code": "plugin_error", "message": "error"}, 400)


class TestPluginUpgradeFromMarketplaceApi:
    def test_success(self, app: Flask, user: Account) -> None:
        api = PluginUpgradeFromMarketplaceApi()
        method = unwrap(api.post)

        payload = {
            "original_plugin_unique_identifier": "p1",
            "new_plugin_unique_identifier": "p2",
        }

        with (
            app.test_request_context("/", json=payload),
            patch(
                "services.plugin.lifecycle.PluginLifecycleService.upgrade_plugin_with_marketplace",
                return_value={"ok": True},
            ),
        ):
            result = method(api, ParserMarketplaceUpgrade.model_validate(payload), CONTEXT)

        assert result["ok"] is True

    def test_daemon_error(self, app: Flask) -> None:
        api = PluginUpgradeFromMarketplaceApi()
        method = unwrap(api.post)

        payload = {
            "original_plugin_unique_identifier": "p1",
            "new_plugin_unique_identifier": "p2",
        }

        with (
            app.test_request_context("/", json=payload),
            patch(
                "services.plugin.lifecycle.PluginLifecycleService.upgrade_plugin_with_marketplace",
                side_effect=PluginDaemonClientSideError("error"),
            ),
        ):
            result = raised_error(lambda: method(api, ParserMarketplaceUpgrade.model_validate(payload), CONTEXT))
            assert result == ({"code": "plugin_error", "message": "error"}, 400)


class TestPluginUpgradeFromGithubApi:
    def test_success(self, app: Flask) -> None:
        api = PluginUpgradeFromGithubApi()
        method = unwrap(api.post)

        payload = {
            "original_plugin_unique_identifier": "p1",
            "new_plugin_unique_identifier": "p2",
            "repo": "r",
            "version": "v",
            "package": "pkg",
        }

        with (
            app.test_request_context("/", json=payload),
            patch(
                "services.plugin.lifecycle.PluginLifecycleService.upgrade_plugin_with_github",
                return_value={"ok": True},
            ),
        ):
            result = method(api, ParserGithubUpgrade.model_validate(payload), CONTEXT)

        assert result["ok"] is True

    def test_daemon_error(self, app: Flask) -> None:
        api = PluginUpgradeFromGithubApi()
        method = unwrap(api.post)

        payload = {
            "original_plugin_unique_identifier": "p1",
            "new_plugin_unique_identifier": "p2",
            "repo": "r",
            "version": "v",
            "package": "pkg",
        }

        with (
            app.test_request_context("/", json=payload),
            patch(
                "services.plugin.lifecycle.PluginLifecycleService.upgrade_plugin_with_github",
                side_effect=PluginDaemonClientSideError("error"),
            ),
        ):
            result = raised_error(lambda: method(api, ParserGithubUpgrade.model_validate(payload), CONTEXT))
            assert result == ({"code": "plugin_error", "message": "error"}, 400)


class TestPluginChangeAutoUpgradeApi:
    def test_success(self, app: Flask, sqlite_session: Session) -> None:
        api = PluginChangeAutoUpgradeApi()
        method = unwrap(api.post)

        payload = {
            "category": TenantPluginAutoUpgradeCategory.TOOL.value,
            "auto_upgrade": {
                "strategy_setting": TenantPluginAutoUpgradeStrategySetting.FIX_ONLY,
                "upgrade_time_of_day": 0,
                "upgrade_mode": TenantPluginAutoUpgradeMode.EXCLUDE,
                "exclude_plugins": list[str](),
                "include_plugins": list[str](),
            },
        }

        with app.test_request_context("/", json=payload):
            result = method(api, ParserAutoUpgradeChange.model_validate(payload), CONTEXT)

        assert result["success"] is True
        saved = sqlite_session.scalar(
            select(TenantPluginAutoUpgradeStrategy).where(
                TenantPluginAutoUpgradeStrategy.tenant_id == "t1",
                TenantPluginAutoUpgradeStrategy.category == TenantPluginAutoUpgradeCategory.TOOL,
            )
        )
        assert saved is not None
        assert saved.strategy_setting == TenantPluginAutoUpgradeStrategySetting.FIX_ONLY
        assert saved.upgrade_mode == TenantPluginAutoUpgradeMode.EXCLUDE

    def test_success_with_model_category_auto_upgrade(self, app: Flask, sqlite_session: Session) -> None:
        api = PluginChangeAutoUpgradeApi()
        method = unwrap(api.post)

        payload = {
            "category": TenantPluginAutoUpgradeCategory.MODEL.value,
            "auto_upgrade": {
                "strategy_setting": TenantPluginAutoUpgradeStrategySetting.LATEST,
                "upgrade_time_of_day": 3600,
                "upgrade_mode": TenantPluginAutoUpgradeMode.ALL,
                "exclude_plugins": list[str](),
                "include_plugins": list[str](),
            },
        }

        with app.test_request_context("/", json=payload):
            result = method(api, ParserAutoUpgradeChange.model_validate(payload), CONTEXT)

        assert result["success"] is True
        saved = sqlite_session.scalar(
            select(TenantPluginAutoUpgradeStrategy).where(
                TenantPluginAutoUpgradeStrategy.tenant_id == "t1",
                TenantPluginAutoUpgradeStrategy.category == TenantPluginAutoUpgradeCategory.MODEL,
            )
        )
        assert saved is not None
        assert saved.strategy_setting == TenantPluginAutoUpgradeStrategySetting.LATEST
        assert saved.upgrade_time_of_day == 3600
        assert saved.upgrade_mode == TenantPluginAutoUpgradeMode.ALL

    def test_auto_upgrade_fail(self, app: Flask) -> None:
        api = PluginChangeAutoUpgradeApi()
        method = unwrap(api.post)

        payload = {
            "category": TenantPluginAutoUpgradeCategory.TOOL.value,
            "auto_upgrade": {
                "strategy_setting": TenantPluginAutoUpgradeStrategySetting.FIX_ONLY,
                "upgrade_time_of_day": 0,
                "upgrade_mode": TenantPluginAutoUpgradeMode.EXCLUDE,
                "exclude_plugins": list[str](),
                "include_plugins": list[str](),
            },
        }

        with (
            app.test_request_context("/", json=payload),
            patch("services.plugin.upgrade_settings.UpgradeSettingsService.change", return_value=False),
        ):
            result = method(api, ParserAutoUpgradeChange.model_validate(payload), CONTEXT)

        assert result["success"] is False


class TestPluginFetchAutoUpgradeApi:
    def test_returns_saved_strategy_for_tenant_and_category(self, app: Flask, sqlite_session: Session) -> None:
        api = PluginFetchAutoUpgradeApi()
        method = unwrap(api.get)
        sqlite_session.add_all(
            TenantPluginAutoUpgradeStrategy(
                tenant_id=tenant_id,
                category=category,
                strategy_setting=TenantPluginAutoUpgradeStrategySetting.FIX_ONLY,
                upgrade_time_of_day=hour,
                upgrade_mode=TenantPluginAutoUpgradeMode.EXCLUDE,
                exclude_plugins=[],
                include_plugins=[],
            )
            for tenant_id, category, hour in (
                ("t1", TenantPluginAutoUpgradeCategory.TOOL, 1),
                ("t2", TenantPluginAutoUpgradeCategory.TOOL, 2),
                ("t1", TenantPluginAutoUpgradeCategory.MODEL, 3),
            )
        )
        sqlite_session.commit()

        with app.test_request_context(f"/?category={TenantPluginAutoUpgradeCategory.TOOL.value}"):
            result = method(
                api,
                ParserAutoUpgradeFetch.model_validate({"category": TenantPluginAutoUpgradeCategory.TOOL.value}),
                CONTEXT,
            )

        assert result["category"] == TenantPluginAutoUpgradeCategory.TOOL
        assert result["auto_upgrade"]["upgrade_time_of_day"] == 1

    def test_returns_disabled_settings_when_strategy_is_missing(self, app: Flask) -> None:
        api = PluginFetchAutoUpgradeApi()
        method = unwrap(api.get)

        with (
            app.test_request_context(f"/?category={TenantPluginAutoUpgradeCategory.MODEL.value}"),
        ):
            result = method(
                api,
                ParserAutoUpgradeFetch.model_validate({"category": TenantPluginAutoUpgradeCategory.MODEL.value}),
                CONTEXT,
            )

        assert result == {
            "category": TenantPluginAutoUpgradeCategory.MODEL,
            "auto_upgrade": {
                "strategy_setting": TenantPluginAutoUpgradeStrategySetting.DISABLED,
                "upgrade_time_of_day": PluginAutoUpgradeService.default_upgrade_time_of_day("t1"),
                "upgrade_mode": TenantPluginAutoUpgradeMode.EXCLUDE,
                "exclude_plugins": [],
                "include_plugins": [],
            },
        }


class TestPluginAutoUpgradeExcludePluginApi:
    def test_success(self, app: Flask, sqlite_session: Session) -> None:
        api = PluginAutoUpgradeExcludePluginApi()
        method = unwrap(api.post)

        payload = {"plugin_id": "p", "category": TenantPluginAutoUpgradeCategory.TOOL.value}

        with app.test_request_context("/", json=payload):
            result = method(api, ParserExcludePlugin.model_validate(payload), CONTEXT)

        assert result["success"] is True
        saved = sqlite_session.scalar(
            select(TenantPluginAutoUpgradeStrategy).where(
                TenantPluginAutoUpgradeStrategy.tenant_id == "t1",
                TenantPluginAutoUpgradeStrategy.category == TenantPluginAutoUpgradeCategory.TOOL,
            )
        )
        assert saved is not None
        assert saved.exclude_plugins == ["p"]

    def test_fail(self, app: Flask) -> None:
        api = PluginAutoUpgradeExcludePluginApi()
        method = unwrap(api.post)

        payload = {"plugin_id": "p", "category": TenantPluginAutoUpgradeCategory.TOOL.value}

        with (
            app.test_request_context("/", json=payload),
            patch("services.plugin.upgrade_settings.UpgradeSettingsService.exclude", return_value=False),
        ):
            result = method(api, ParserExcludePlugin.model_validate(payload), CONTEXT)

        assert result["success"] is False


@dataclass(frozen=True)
class _PluginSessionHarness:
    client: FlaskClient
    headers: dict[str, str]
    tenant_id: str
    session_factory: sessionmaker[Session]


def _make_plugin_session_harness(
    sqlite_session_factory: sessionmaker[Session],
    config_overrides: Callable[..., None],
    application_service_graph: ApplicationServices,
    *,
    role: TenantAccountRole = TenantAccountRole.OWNER,
    status: AccountStatus = AccountStatus.ACTIVE,
) -> _PluginSessionHarness:
    config_overrides(
        DEPLOYMENT_EDITION=DeploymentEdition.CLOUD,
        RBAC_ENABLED=False,
        LOGIN_DISABLED=False,
        SECRET_KEY="plugin-session-http-secret-at-least-32-bytes",
        CONSOLE_API_URL="https://console.example.test",
        CONSOLE_WEB_URL="https://console.example.test",
    )
    now = naive_utc_now()
    with sqlite_session_factory.begin() as session:
        account = Account(
            email="plugin-owner@example.com",
            name="Plugin owner",
            status=status,
            initialized_at=now if status == AccountStatus.ACTIVE else None,
        )
        account.last_active_at = now
        tenant = Tenant(name="Plugin workspace")
        session.add_all([account, tenant])
        session.flush()
        session.add(
            TenantAccountJoin(
                tenant_id=tenant.id,
                account_id=account.id,
                role=role,
                current=True,
            )
        )
        account_id, tenant_id = account.id, tenant.id

    app = Flask(__name__)
    app.config["TESTING"] = True
    app.extensions["application_services"] = application_service_graph
    accounts = SQLAlchemyAccountRepository(sqlite_session_factory)
    bind_account_loader(app, lambda uid: accounts.load_identity(uid, now=naive_utc_now()))
    login_manager = DifyLoginManager()
    login_manager.request_loader(load_user_from_request)
    login_manager.unauthorized_handler(unauthorized_handler)
    login_manager.init_app(app)

    blueprint = Blueprint("console", __name__, url_prefix="/console/api")
    api = ExternalApi(blueprint)
    api.add_resource(EndpointCollectionApi, "/workspaces/current/endpoints")
    api.add_resource(DeprecatedEndpointCreateApi, "/workspaces/current/endpoints/create")
    api.add_resource(PluginChangePermissionApi, "/workspaces/current/plugin/permission/change")
    api.add_resource(PluginFetchPermissionApi, "/workspaces/current/plugin/permission/fetch")
    api.add_resource(PluginChangeAutoUpgradeApi, "/workspaces/current/plugin/auto-upgrade/change")
    api.add_resource(PluginAutoUpgradeExcludePluginApi, "/workspaces/current/plugin/auto-upgrade/exclude")
    api.add_resource(PluginInstallFromMarketplaceApi, "/workspaces/current/plugin/install/marketplace")
    api.add_resource(PluginUninstallApi, "/workspaces/current/plugin/uninstall")
    api.add_resource(PluginDebuggingKeyApi, "/workspaces/current/plugin/debugging-key")
    api.add_resource(PluginUploadFromPkgApi, "/workspaces/current/plugin/upload/pkg")
    api.add_resource(PluginUploadFromGithubApi, "/workspaces/current/plugin/upload/github")
    api.add_resource(PluginUploadFromBundleApi, "/workspaces/current/plugin/upload/bundle")
    api.add_resource(PluginInstallFromPkgApi, "/workspaces/current/plugin/install/pkg")
    api.add_resource(PluginInstallFromGithubApi, "/workspaces/current/plugin/install/github")
    api.add_resource(PluginUpgradeFromGithubApi, "/workspaces/current/plugin/upgrade/github")
    app.register_blueprint(blueprint)

    client = app.test_client()
    csrf_token = generate_csrf_token(account_id)
    client.set_cookie(_real_cookie_name("csrf_token"), csrf_token)
    headers = {
        "Authorization": f"Bearer {PassportService().issue({'user_id': account_id})}",
        HEADER_NAME_CSRF_TOKEN: csrf_token,
    }
    return _PluginSessionHarness(
        client=client,
        headers=headers,
        tenant_id=tenant_id,
        session_factory=sqlite_session_factory,
    )


class TestPluginSessionRoutes:
    @pytest.mark.parametrize("suffix", ["", "/create"])
    @pytest.mark.parametrize(
        ("role", "rbac", "granted", "expected"),
        [
            (TenantAccountRole.NORMAL, False, False, HTTPStatus.FORBIDDEN),
            (TenantAccountRole.OWNER, True, False, HTTPStatus.FORBIDDEN),
            (TenantAccountRole.NORMAL, True, True, HTTPStatus.UNPROCESSABLE_ENTITY),
            (TenantAccountRole.ADMIN, False, False, HTTPStatus.UNPROCESSABLE_ENTITY),
        ],
    )
    def test_endpoint_authorization_precedes_request_validation(
        self,
        sqlite_session_factory: sessionmaker[Session],
        application_service_graph: ApplicationServices,
        config_overrides: Callable[..., None],
        suffix: str,
        role: TenantAccountRole,
        rbac: bool,
        granted: bool,
        expected: HTTPStatus,
    ) -> None:
        harness = _make_plugin_session_harness(
            sqlite_session_factory, config_overrides, application_service_graph, role=role
        )
        config_overrides(RBAC_ENABLED=rbac)
        with patch("services.enterprise.rbac_service.RBACService.CheckAccess.check", return_value=granted) as check:
            result = harness.client.post(
                "/console/api/workspaces/current/endpoints" + suffix, headers=harness.headers, json={}
            )
        assert result.status_code == expected
        assert check.called == rbac

    @pytest.mark.parametrize("role", [TenantAccountRole.NORMAL, TenantAccountRole.ADMIN])
    def test_endpoint_checks_management_role_before_initialization(
        self,
        sqlite_session_factory: sessionmaker[Session],
        application_service_graph: ApplicationServices,
        config_overrides: Callable[..., None],
        role: TenantAccountRole,
    ) -> None:
        harness = _make_plugin_session_harness(
            sqlite_session_factory,
            config_overrides,
            application_service_graph,
            role=role,
            status=AccountStatus.UNINITIALIZED,
        )
        result = harness.client.post("/console/api/workspaces/current/endpoints", headers=harness.headers, json={})
        if role == TenantAccountRole.NORMAL:
            assert result.status_code == HTTPStatus.FORBIDDEN
        else:
            assert result.get_json()["code"] == "account_not_initialized"

    def test_auto_upgrade_change_checks_local_admin_only_after_payload_validation(
        self,
        sqlite_session_factory: sessionmaker[Session],
        application_service_graph: ApplicationServices,
        config_overrides: Callable[..., None],
    ) -> None:
        harness = _make_plugin_session_harness(
            sqlite_session_factory, config_overrides, application_service_graph, role=TenantAccountRole.NORMAL
        )
        url = "/console/api/workspaces/current/plugin/auto-upgrade/change"
        invalid = harness.client.post(url, headers=harness.headers, json={})
        assert invalid.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        valid = harness.client.post(
            url,
            headers=harness.headers,
            json={"category": TenantPluginAutoUpgradeCategory.TOOL.value, "auto_upgrade": {}},
        )
        assert valid.status_code == HTTPStatus.FORBIDDEN
        with harness.session_factory() as session:
            assert session.scalar(select(TenantPluginAutoUpgradeStrategy)) is None

    def test_permission_fetch_and_change_round_trip(
        self,
        sqlite_session_factory: sessionmaker[Session],
        application_service_graph: ApplicationServices,
        config_overrides: Callable[..., None],
    ) -> None:
        harness = _make_plugin_session_harness(sqlite_session_factory, config_overrides, application_service_graph)

        default_resp = harness.client.get(
            "/console/api/workspaces/current/plugin/permission/fetch",
            headers=harness.headers,
        )
        assert default_resp.status_code == HTTPStatus.OK
        assert default_resp.get_json() == {
            "install_permission": TenantPluginInstallPermission.ADMINS,
            "debug_permission": TenantPluginDebugPermission.EVERYONE,
        }

        change_resp = harness.client.post(
            "/console/api/workspaces/current/plugin/permission/change",
            headers=harness.headers,
            json={
                "install_permission": TenantPluginInstallPermission.NOBODY,
                "debug_permission": TenantPluginDebugPermission.ADMINS,
            },
        )
        assert change_resp.status_code == HTTPStatus.OK
        assert change_resp.get_json() == {"success": True}

        fetched_resp = harness.client.get(
            "/console/api/workspaces/current/plugin/permission/fetch",
            headers=harness.headers,
        )
        assert fetched_resp.status_code == HTTPStatus.OK
        assert fetched_resp.get_json() == {
            "install_permission": TenantPluginInstallPermission.NOBODY,
            "debug_permission": TenantPluginDebugPermission.ADMINS,
        }

    # spec: plugin-management/default-setting-limits-install-to-admins
    def test_default_install_denies_member_before_billing_or_upload(
        self,
        sqlite_session_factory: sessionmaker[Session],
        application_service_graph: ApplicationServices,
        config_overrides: Callable[..., None],
    ) -> None:
        harness = _make_plugin_session_harness(
            sqlite_session_factory, config_overrides, application_service_graph, role=TenantAccountRole.NORMAL
        )
        with (
            patch("controllers.console.wraps.FeatureService.get_workspace_plan") as plan,
            patch.object(PluginLifecycleService, "upload_pkg") as upload,
        ):
            response = harness.client.post("/console/api/workspaces/current/plugin/upload/pkg", headers=harness.headers)
        assert response.status_code == HTTPStatus.FORBIDDEN
        plan.assert_not_called()
        upload.assert_not_called()

    @pytest.mark.parametrize("blocked", [False, True])
    def test_member_debug_uses_debug_policy_before_billing(
        self,
        sqlite_session_factory: sessionmaker[Session],
        application_service_graph: ApplicationServices,
        config_overrides: Callable[..., None],
        blocked: bool,
    ) -> None:
        harness = _make_plugin_session_harness(
            sqlite_session_factory, config_overrides, application_service_graph, role=TenantAccountRole.NORMAL
        )
        if blocked:
            with sqlite_session_factory.begin() as session:
                session.add(
                    TenantPluginPermission(
                        tenant_id=harness.tenant_id,
                        install_permission=TenantPluginInstallPermission.EVERYONE,
                        debug_permission=TenantPluginDebugPermission.ADMINS,
                    )
                )
        with (
            patch("controllers.console.wraps.FeatureService.get_workspace_plan", return_value=CloudPlan.TEAM) as plan,
            patch.object(PluginLifecycleService, "debugging", return_value={"key": "key"}) as key,
        ):
            response = harness.client.get(
                "/console/api/workspaces/current/plugin/debugging-key", headers=harness.headers
            )
        assert response.status_code == (HTTPStatus.FORBIDDEN if blocked else HTTPStatus.OK)
        assert plan.called is not blocked
        assert key.called is not blocked

    @pytest.mark.parametrize("rbac", [False, True])
    # spec: plugin-management/permission-nobody-blocks-all-installs
    # spec: plugin-management/ee-rbac-overrides-workspace-plugin-permission
    def test_marketplace_install_respects_the_active_policy(
        self,
        sqlite_session_factory: sessionmaker[Session],
        application_service_graph: ApplicationServices,
        config_overrides: Callable[..., None],
        rbac: bool,
    ) -> None:
        harness = _make_plugin_session_harness(sqlite_session_factory, config_overrides, application_service_graph)
        with sqlite_session_factory.begin() as session:
            session.add(
                TenantPluginPermission(
                    tenant_id=harness.tenant_id, install_permission=TenantPluginInstallPermission.NOBODY
                )
            )
        config_overrides(RBAC_ENABLED=rbac)
        with (
            patch("services.enterprise.rbac_service.RBACService.CheckAccess.check", return_value=True) as check,
            patch.object(
                WorkspaceRepository,
                "get_plugin_permissions",
                wraps=application_service_graph.workspaces.plugin_permissions.store.get_plugin_permissions,
            ) as read,
            patch.object(PluginLifecycleService, "install_from_marketplace_pkg", return_value={"ok": True}) as install,
        ):
            response = harness.client.post(
                "/console/api/workspaces/current/plugin/install/marketplace",
                headers=harness.headers,
                json={"plugin_unique_identifiers": ["p1"]},
            )
        assert response.status_code == (HTTPStatus.OK if rbac else HTTPStatus.FORBIDDEN)
        if rbac:
            read.assert_not_called()
        else:
            read.assert_called_once_with(harness.tenant_id)
        assert check.called == rbac
        assert install.called == rbac

    # spec: plugin-management/ee-rbac-denial-stops-the-request
    def test_rbac_denial_precedes_uninstall(
        self,
        sqlite_session_factory: sessionmaker[Session],
        application_service_graph: ApplicationServices,
        config_overrides: Callable[..., None],
    ) -> None:
        harness = _make_plugin_session_harness(sqlite_session_factory, config_overrides, application_service_graph)
        config_overrides(RBAC_ENABLED=True)
        with (
            patch("services.enterprise.rbac_service.RBACService.CheckAccess.check", return_value=False) as check,
            patch.object(PluginLifecycleService, "uninstall") as uninstall,
        ):
            response = harness.client.post(
                "/console/api/workspaces/current/plugin/uninstall",
                headers=harness.headers,
                json={"plugin_installation_id": "p1"},
            )
        assert response.status_code == HTTPStatus.FORBIDDEN
        check.assert_called_once()
        uninstall.assert_not_called()

    @pytest.mark.parametrize("role", [TenantAccountRole.OWNER, TenantAccountRole.ADMIN])
    def test_rbac_preserves_privileged_changes_and_omitted_field_defaults(
        self,
        sqlite_session_factory: sessionmaker[Session],
        application_service_graph: ApplicationServices,
        config_overrides: Callable[..., None],
        role: TenantAccountRole,
    ) -> None:
        harness = _make_plugin_session_harness(
            sqlite_session_factory, config_overrides, application_service_graph, role=role
        )
        config_overrides(RBAC_ENABLED=True)
        changed = harness.client.post(
            "/console/api/workspaces/current/plugin/permission/change", headers=harness.headers, json={}
        )
        assert changed.status_code == HTTPStatus.OK
        fetched = harness.client.get("/console/api/workspaces/current/plugin/permission/fetch", headers=harness.headers)
        assert fetched.get_json() == {"install_permission": "everyone", "debug_permission": "everyone"}

    # spec: plugin-management/only-owner-or-admin-may-change-permissions
    @pytest.mark.parametrize("rbac_enabled", [False, True])
    def test_permission_change_rejects_non_admin_without_writing(
        self,
        sqlite_session_factory: sessionmaker[Session],
        application_service_graph: ApplicationServices,
        config_overrides: Callable[..., None],
        rbac_enabled: bool,
    ) -> None:
        harness = _make_plugin_session_harness(
            sqlite_session_factory,
            config_overrides,
            application_service_graph,
            role=TenantAccountRole.NORMAL,
        )

        config_overrides(RBAC_ENABLED=rbac_enabled)
        invalid = harness.client.post(
            "/console/api/workspaces/current/plugin/permission/change",
            headers=harness.headers,
            json={"install_permission": "invalid"},
        )
        assert invalid.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        resp = harness.client.post(
            "/console/api/workspaces/current/plugin/permission/change",
            headers=harness.headers,
            json={
                "install_permission": TenantPluginInstallPermission.EVERYONE,
                "debug_permission": TenantPluginDebugPermission.EVERYONE,
            },
        )
        assert resp.status_code == HTTPStatus.FORBIDDEN
        with harness.session_factory() as verify_session:
            assert (
                verify_session.scalar(
                    select(TenantPluginPermission).where(TenantPluginPermission.tenant_id == harness.tenant_id)
                )
                is None
            )

    def test_auto_upgrade_change_and_exclude_persist_through_with_session(
        self,
        sqlite_session_factory: sessionmaker[Session],
        application_service_graph: ApplicationServices,
        config_overrides: Callable[..., None],
    ) -> None:
        harness = _make_plugin_session_harness(sqlite_session_factory, config_overrides, application_service_graph)

        change_resp = harness.client.post(
            "/console/api/workspaces/current/plugin/auto-upgrade/change",
            headers=harness.headers,
            json={
                "category": TenantPluginAutoUpgradeCategory.TOOL.value,
                "auto_upgrade": {
                    "strategy_setting": TenantPluginAutoUpgradeStrategySetting.LATEST,
                    "upgrade_time_of_day": 7200,
                    "upgrade_mode": TenantPluginAutoUpgradeMode.EXCLUDE,
                    "exclude_plugins": ["author/alpha"],
                    "include_plugins": [],
                },
            },
        )
        assert change_resp.status_code == HTTPStatus.OK
        assert change_resp.get_json() == {"success": True}

        exclude_resp = harness.client.post(
            "/console/api/workspaces/current/plugin/auto-upgrade/exclude",
            headers=harness.headers,
            json={
                "plugin_id": "author/beta",
                "category": TenantPluginAutoUpgradeCategory.TOOL.value,
            },
        )
        assert exclude_resp.status_code == HTTPStatus.OK
        assert exclude_resp.get_json() == {"success": True}

        with harness.session_factory() as verify_session:
            strategy = verify_session.scalar(
                select(TenantPluginAutoUpgradeStrategy).where(
                    TenantPluginAutoUpgradeStrategy.tenant_id == harness.tenant_id,
                    TenantPluginAutoUpgradeStrategy.category == TenantPluginAutoUpgradeCategory.TOOL,
                )
            )
            assert strategy is not None
            assert strategy.strategy_setting == TenantPluginAutoUpgradeStrategySetting.LATEST
            assert strategy.upgrade_time_of_day == 7200
            assert strategy.exclude_plugins == ["author/alpha", "author/beta"]


_LOCAL_PLUGIN_PACKAGE_ROUTES = (
    ("/console/api/workspaces/current/plugin/debugging-key", "PluginLifecycleService.debugging"),
    ("/console/api/workspaces/current/plugin/upload/pkg", "PluginLifecycleService.upload_pkg"),
    ("/console/api/workspaces/current/plugin/upload/github", "PluginLifecycleService.upload_pkg_from_github"),
    ("/console/api/workspaces/current/plugin/upload/bundle", "PluginLifecycleService.upload_bundle"),
    ("/console/api/workspaces/current/plugin/install/pkg", "PluginLifecycleService.install_from_local_pkg"),
    ("/console/api/workspaces/current/plugin/install/github", "PluginLifecycleService.install_from_github"),
    ("/console/api/workspaces/current/plugin/upgrade/github", "PluginLifecycleService.upgrade_plugin_with_github"),
)


class TestLocalPluginPackagePaidPlanRoutes:
    def _request_local_plugin_route(self, harness: _PluginSessionHarness, route: str) -> TestResponse:
        if route == "/console/api/workspaces/current/plugin/debugging-key":
            return harness.client.get(route, headers=harness.headers)
        if route == "/console/api/workspaces/current/plugin/upload/pkg":
            return harness.client.post(
                route,
                headers=harness.headers,
                data={"pkg": (io.BytesIO(b"pkg-bytes"), "demo.difypkg")},
                content_type="multipart/form-data",
            )
        if route == "/console/api/workspaces/current/plugin/upload/bundle":
            return harness.client.post(
                route,
                headers=harness.headers,
                data={"bundle": (io.BytesIO(b"bundle-bytes"), "demo.difybndl")},
                content_type="multipart/form-data",
            )
        if route == "/console/api/workspaces/current/plugin/upload/github":
            return harness.client.post(
                route,
                headers=harness.headers,
                json={"repo": "acme/demo", "version": "v1.0.0", "package": "demo.difypkg"},
            )
        if route == "/console/api/workspaces/current/plugin/install/github":
            return harness.client.post(
                route,
                headers=harness.headers,
                json={
                    "plugin_unique_identifier": "acme/demo:1.0.0@checksum",
                    "repo": "acme/demo",
                    "version": "v1.0.0",
                    "package": "demo.difypkg",
                },
            )
        if route == "/console/api/workspaces/current/plugin/upgrade/github":
            return harness.client.post(
                route,
                headers=harness.headers,
                json={
                    "original_plugin_unique_identifier": "acme/demo:1.0.0@checksum",
                    "new_plugin_unique_identifier": "acme/demo:1.1.0@checksum",
                    "repo": "acme/demo",
                    "version": "v1.1.0",
                    "package": "demo.difypkg",
                },
            )
        return harness.client.post(
            route,
            headers=harness.headers,
            json={"plugin_unique_identifiers": ["acme/demo:1.0.0@checksum"]},
        )

    @pytest.mark.parametrize(("route", "service_target"), _LOCAL_PLUGIN_PACKAGE_ROUTES)
    # spec: plugin-management/cloud-sandbox-cannot-upload-or-install-local-packages
    def test_cloud_sandbox_is_blocked_before_calling_plugin_service(
        self,
        sqlite_session_factory: sessionmaker[Session],
        application_service_graph: ApplicationServices,
        config_overrides: Callable[..., None],
        route: str,
        service_target: str,
    ) -> None:
        harness = _make_plugin_session_harness(sqlite_session_factory, config_overrides, application_service_graph)

        with (
            patch(
                "controllers.console.wraps.FeatureService.get_workspace_plan",
                return_value=CloudPlan.SANDBOX,
            ) as get_workspace_plan,
            patch(f"services.plugin.lifecycle.{service_target}") as service_mock,
        ):
            resp = self._request_local_plugin_route(harness, route)

        assert resp.status_code == HTTPStatus.FORBIDDEN
        payload = resp.get_json()
        assert payload is not None
        assert payload["code"] == "paid_plan_required"
        get_workspace_plan.assert_called_once_with(harness.tenant_id)
        service_mock.assert_not_called()

    @pytest.mark.parametrize("plan", [CloudPlan.PROFESSIONAL, CloudPlan.TEAM])
    @pytest.mark.parametrize(("route", "service_target"), _LOCAL_PLUGIN_PACKAGE_ROUTES)
    # spec: plugin-management/cloud-paid-workspace-can-upload-and-install-local-packages
    def test_cloud_paid_plan_is_allowed_to_reach_plugin_service(
        self,
        sqlite_session_factory: sessionmaker[Session],
        application_service_graph: ApplicationServices,
        config_overrides: Callable[..., None],
        plan: CloudPlan,
        route: str,
        service_target: str,
    ) -> None:
        harness = _make_plugin_session_harness(sqlite_session_factory, config_overrides, application_service_graph)
        service_return_value: Any = (
            {"key": "debug-key"} if service_target == "PluginLifecycleService.debugging" else {"ok": True}
        )

        with (
            patch(
                "controllers.console.wraps.FeatureService.get_workspace_plan",
                return_value=plan,
            ) as get_workspace_plan,
            patch(
                f"services.plugin.lifecycle.{service_target}",
                return_value=service_return_value,
            ) as service_mock,
        ):
            resp = self._request_local_plugin_route(harness, route)

        assert resp.status_code == HTTPStatus.OK
        if service_target == "PluginLifecycleService.debugging":
            payload = resp.get_json()
            assert payload is not None
            assert payload["key"] == "debug-key"
        else:
            assert resp.get_json() == {"ok": True}
        get_workspace_plan.assert_called_once_with(harness.tenant_id)
        service_mock.assert_called_once()

    @pytest.mark.parametrize(("route", "service_target"), _LOCAL_PLUGIN_PACKAGE_ROUTES)
    # spec: plugin-management/cloud-billing-outage-fails-closed-for-local-packages
    def test_cloud_billing_outage_fails_closed_before_calling_plugin_service(
        self,
        sqlite_session_factory: sessionmaker[Session],
        application_service_graph: ApplicationServices,
        config_overrides: Callable[..., None],
        route: str,
        service_target: str,
    ) -> None:
        harness = _make_plugin_session_harness(sqlite_session_factory, config_overrides, application_service_graph)

        with (
            patch(
                "controllers.console.wraps.FeatureService.get_workspace_plan",
                side_effect=BillingUpstreamUnavailableError("billing unavailable"),
            ),
            patch(f"services.plugin.lifecycle.{service_target}") as service_mock,
        ):
            resp = self._request_local_plugin_route(harness, route)

        assert resp.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        service_mock.assert_not_called()

    @pytest.mark.parametrize("edition", [DeploymentEdition.COMMUNITY, DeploymentEdition.ENTERPRISE])
    @pytest.mark.parametrize(("route", "service_target"), _LOCAL_PLUGIN_PACKAGE_ROUTES)
    # spec: plugin-management/community-and-enterprise-skip-billing-for-local-packages
    def test_non_cloud_editions_skip_billing_lookup(
        self,
        sqlite_session_factory: sessionmaker[Session],
        application_service_graph: ApplicationServices,
        config_overrides: Callable[..., None],
        edition: DeploymentEdition,
        route: str,
        service_target: str,
    ) -> None:
        harness = _make_plugin_session_harness(sqlite_session_factory, config_overrides, application_service_graph)
        config_overrides(DEPLOYMENT_EDITION=edition)
        service_return_value: Any = (
            {"key": "debug-key"} if service_target == "PluginLifecycleService.debugging" else {"ok": True}
        )

        with (
            patch("controllers.console.wraps._is_setup_completed", return_value=True),
            patch(
                "controllers.console.wraps.FeatureService.get_workspace_plan",
                side_effect=AssertionError("billing must not be queried outside cloud"),
            ),
            patch(
                f"services.plugin.lifecycle.{service_target}",
                return_value=service_return_value,
            ) as service_mock,
        ):
            resp = self._request_local_plugin_route(harness, route)

        assert resp.status_code == HTTPStatus.OK
        if service_target == "PluginLifecycleService.debugging":
            payload = resp.get_json()
            assert payload is not None
            assert payload["key"] == "debug-key"
        else:
            assert resp.get_json() == {"ok": True}
        service_mock.assert_called_once()


@pytest.fixture(autouse=True)
def _bind_plugins(monkeypatch: pytest.MonkeyPatch, application_service_graph: ApplicationServices) -> None:
    from controllers.console.workspace import plugin as module

    monkeypatch.setattr(module, "application_services", lambda: application_service_graph)

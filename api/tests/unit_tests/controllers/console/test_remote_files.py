from __future__ import annotations

import urllib.parse
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

import libs.login as login_module
from controllers.common.errors import (
    BlockedFileExtensionError,
    FileTooLargeError,
    ForbiddenError,
    RemoteFileAccessDeniedError,
    RemoteFileInvalidResponseError,
    RemoteFileInvalidUrlError,
    RemoteFileNotFoundError,
    RemoteFileUnavailableError,
    RemoteFileUrlBlockedError,
    UnsupportedFileTypeError,
)
from controllers.console import remote_files as remote_files_module
from enums.creator import CreatorUserRole
from extensions.ext_application_services import ApplicationServices
from libs.exception import BaseHTTPException
from machinery.context import RequestContext
from machinery.errors import ActiveWorkspaceRequiredError
from models import Account, Tenant
from models.account import AccountStatus
from services.entities.remote_file import RemoteFileUploadResult
from services.entities.upload_file import FileUploadActor
from services.errors.file import (
    BlockedFileExtensionError as ServiceBlockedFileExtensionError,
)
from services.errors.file import FileTooLargeError as ServiceFileTooLargeError
from services.errors.file import UnsupportedFileTypeError as ServiceUnsupportedFileTypeError
from services.remote_file_service import (
    RemoteFileAccessDeniedError as RemoteFileAccessDeniedServiceError,
)
from services.remote_file_service import RemoteFileError, RemoteFileInfoResult
from services.remote_file_service import (
    RemoteFileInvalidResponseError as RemoteFileInvalidResponseServiceError,
)
from services.remote_file_service import RemoteFileInvalidUrlError as RemoteFileInvalidUrlServiceError
from services.remote_file_service import RemoteFileNotFoundError as RemoteFileNotFoundServiceError
from services.remote_file_service import RemoteFileUnavailableError as RemoteFileUnavailableServiceError
from services.remote_file_service import RemoteFileUrlBlockedError as RemoteFileUrlBlockedServiceError
from tests.helpers.unit.config_override import apply_config_overrides

REMOTE_FILE_ERROR_CASES: tuple[tuple[type[RemoteFileError], type[BaseHTTPException], str, int], ...] = (
    (RemoteFileInvalidUrlServiceError, RemoteFileInvalidUrlError, "remote_file_invalid_url", 400),
    (RemoteFileUrlBlockedServiceError, RemoteFileUrlBlockedError, "remote_file_url_blocked", 400),
    (RemoteFileNotFoundServiceError, RemoteFileNotFoundError, "remote_file_not_found", 404),
    (RemoteFileAccessDeniedServiceError, RemoteFileAccessDeniedError, "remote_file_access_denied", 400),
    (RemoteFileUnavailableServiceError, RemoteFileUnavailableError, "remote_file_unavailable", 502),
    (
        RemoteFileInvalidResponseServiceError,
        RemoteFileInvalidResponseError,
        "remote_file_invalid_response",
        502,
    ),
)


def _actor() -> FileUploadActor:
    return FileUploadActor(id="account-1", creator_role=CreatorUserRole.ACCOUNT)


def _upload_result() -> RemoteFileUploadResult:
    return RemoteFileUploadResult(
        id="file-1",
        name="report.txt",
        size=16,
        extension="txt",
        url="https://signed.example/file-1",
        mime_type="text/plain",
        created_by="account-1",
        created_at=datetime(2024, 1, 1, tzinfo=UTC),
    )


def _request_context() -> RequestContext:
    return RequestContext(
        request_id="request-1",
        trace_id="trace-1",
        account_id="account-1",
        active_workspace_id="tenant-1",
    )


@contextmanager
def _patch_application_services(remote_files: MagicMock) -> Generator[None]:
    with patch.object(
        remote_files_module,
        "application_services",
        return_value=SimpleNamespace(remote_files=remote_files),
    ):
        yield


class TestGetRemoteFileInfo:
    def test_decodes_url_and_preserves_console_missing_length_default(self, app: Flask) -> None:
        api = remote_files_module.GetRemoteFileInfo()
        handler = unwrap(api.get)
        remote_files = MagicMock()
        remote_files.fetch_info.return_value = RemoteFileInfoResult(
            content_type="text/plain",
            content_length=None,
        )
        target_url = "https://example.com/file?name=report.txt"
        encoded_url = urllib.parse.quote(target_url, safe="")

        with (
            app.test_request_context(f"/remote-files/{encoded_url}", method="GET"),
            _patch_application_services(remote_files),
        ):
            response = handler(api, _request_context(), encoded_url)

        assert response == {"file_type": "text/plain", "file_length": 0}
        remote_files.fetch_info.assert_called_once_with(url=target_url)

    @pytest.mark.parametrize(("service_error_type", "http_error", "error_code", "status"), REMOTE_FILE_ERROR_CASES)
    def test_translates_remote_file_errors(
        self,
        app: Flask,
        service_error_type: type[RemoteFileError],
        http_error: type[BaseHTTPException],
        error_code: str,
        status: int,
    ) -> None:
        api = remote_files_module.GetRemoteFileInfo()
        handler = unwrap(api.get)
        service_error = service_error_type("sensitive upstream details")
        remote_files = MagicMock()
        remote_files.fetch_info.side_effect = service_error

        with (
            app.test_request_context("/remote-files/url", method="GET"),
            _patch_application_services(remote_files),
            pytest.raises(http_error) as error_info,
        ):
            handler(api, _request_context(), "url")

        assert error_info.value.__cause__ is service_error
        assert error_info.value.data is not None
        assert error_info.value.data["code"] == error_code
        assert error_info.value.data["status"] == status
        assert "sensitive upstream details" not in error_info.value.data["message"]


class TestRemoteFileUpload:
    def test_controller_delegates_with_validated_payload(self, app: Flask) -> None:
        api = remote_files_module.RemoteFileUpload()
        handler = unwrap(api.post)
        account = _request_context()
        remote_file = _upload_result()

        with (
            app.test_request_context("/remote-files/upload", method="POST"),
            patch.object(remote_files_module, "upload_remote_file", return_value=remote_file) as upload,
        ):
            response, status = handler(
                api,
                remote_files_module.RemoteFileUploadPayload(url="https://example.com/report.txt"),
                account,
            )

        assert status == 201
        assert response["created_at"] == 1704067200
        upload.assert_called_once_with(
            url="https://example.com/report.txt",
            actor=_actor(),
            tenant_id="tenant-1",
        )

    def test_controller_rejects_account_without_active_tenant(self, app: Flask) -> None:
        api = remote_files_module.RemoteFileUpload()
        handler = unwrap(api.post)
        account = _request_context()._replace(active_workspace_id="")

        with (
            app.test_request_context("/remote-files/upload", method="POST"),
            patch.object(remote_files_module, "upload_remote_file") as upload,
            pytest.raises(ForbiddenError),
        ):
            handler(
                api,
                remote_files_module.RemoteFileUploadPayload(url="https://example.com/report.txt"),
                account,
            )

        upload.assert_not_called()

    def test_helper_passes_admitted_actor_and_tenant(self, app: Flask) -> None:
        actor = _actor()
        remote_files = MagicMock()
        remote_files.upload_from_url.return_value = _upload_result()

        with (
            app.test_request_context("/remote-files/upload", method="POST"),
            _patch_application_services(remote_files),
        ):
            result = remote_files_module.upload_remote_file(
                url="https://example.com/report.txt",
                actor=actor,
                tenant_id="app-tenant-id",
            )

        assert result == _upload_result()
        remote_files.upload_from_url.assert_called_once_with(
            url="https://example.com/report.txt",
            actor=actor,
            tenant_id="app-tenant-id",
        )

    @pytest.mark.parametrize(("service_error_type", "http_error", "error_code", "status"), REMOTE_FILE_ERROR_CASES)
    def test_helper_translates_remote_file_errors(
        self,
        app: Flask,
        service_error_type: type[RemoteFileError],
        http_error: type[BaseHTTPException],
        error_code: str,
        status: int,
    ) -> None:
        service_error = service_error_type("sensitive upstream details")
        remote_files = MagicMock()
        remote_files.upload_from_url.side_effect = service_error

        with (
            app.test_request_context("/remote-files/upload", method="POST"),
            _patch_application_services(remote_files),
            pytest.raises(http_error) as error_info,
        ):
            remote_files_module.upload_remote_file(
                url="https://example.com/report.txt",
                actor=_actor(),
                tenant_id="tenant-1",
            )

        assert error_info.value.__cause__ is service_error
        assert error_info.value.data is not None
        assert error_info.value.data["code"] == error_code
        assert error_info.value.data["status"] == status
        assert "sensitive upstream details" not in error_info.value.data["message"]

    @pytest.mark.parametrize(
        ("service_error", "http_error", "expected_message"),
        [
            (ServiceFileTooLargeError("sensitive upstream details"), FileTooLargeError, "File size exceeded."),
            (
                ServiceUnsupportedFileTypeError("sensitive upstream details"),
                UnsupportedFileTypeError,
                "File type not allowed.",
            ),
            (
                ServiceBlockedFileExtensionError("sensitive upstream details"),
                BlockedFileExtensionError,
                "The file extension is blocked for security reasons.",
            ),
        ],
    )
    def test_helper_translates_file_errors(
        self,
        app: Flask,
        service_error: Exception,
        http_error: type[BaseHTTPException],
        expected_message: str,
    ) -> None:
        remote_files = MagicMock()
        remote_files.upload_from_url.side_effect = service_error

        with (
            app.test_request_context("/remote-files/upload", method="POST"),
            _patch_application_services(remote_files),
            pytest.raises(http_error) as error_info,
        ):
            remote_files_module.upload_remote_file(
                url="https://example.com/report.txt",
                actor=_actor(),
                tenant_id="tenant-1",
            )

        assert error_info.value.__cause__ is service_error
        assert error_info.value.data is not None
        assert error_info.value.data["message"] == expected_message
        assert "sensitive upstream details" not in error_info.value.data["message"]


def test_remote_upload_requires_workspace_before_payload_validation(
    app: Flask, application_service_graph: ApplicationServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resolve the workspace before JSON validation, even on the login-only remote upload route."""
    apply_config_overrides(monkeypatch, LOGIN_DISABLED=True)
    account = Account(name="Uploader", email="user@example.com", status=AccountStatus.ACTIVE)
    monkeypatch.setattr(login_module, "current_user", account)
    monkeypatch.setitem(app.extensions, "application_services", application_service_graph)
    with app.test_request_context("/remote-files/upload", method="POST", json={}):
        with pytest.raises(ActiveWorkspaceRequiredError):
            remote_files_module.RemoteFileUpload().post()
    account._current_tenant = Tenant(name="Workspace")
    with app.test_request_context("/remote-files/upload", method="POST", json={"url": "invalid"}):
        with pytest.raises(RemoteFileInvalidUrlError):
            remote_files_module.RemoteFileUpload().post()

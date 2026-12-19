from io import BytesIO

import pytest
from flask import Flask
from werkzeug.exceptions import BadRequest

from controllers.common.errors import (
    BlockedFileExtensionError,
    FileTooLargeError,
    UnsupportedFileTypeError,
)
from controllers.openapi._models import FileUploadPayload
from controllers.openapi._multipart import body_from_request
from controllers.openapi._upload import file_fields
from controllers.openapi.auth.admission import AppCallerContext
from controllers.openapi.files import AppFileUploadApi
from enums.creator import CreatorUserRole
from libs.exception import BaseHTTPException
from services.errors.file import BlockedFileExtensionError as ServiceBlockedFileExtensionError
from services.errors.file import FileTooLargeError as ServiceFileTooLargeError
from services.errors.file import UnsupportedFileTypeError as ServiceUnsupportedFileTypeError
from tests.unit_tests.controllers.openapi.conftest import RecordingFiles

_UPLOADER = AppCallerContext(
    mode="workflow", app_id="app-1", caller_id="account-1", caller_role=CreatorUserRole.ACCOUNT, tenant_id="tenant-1"
)


def _body() -> FileUploadPayload:
    return FileUploadPayload.model_validate(body_from_request(file_fields=file_fields(FileUploadPayload)))


def test_upload_uses_injected_file_service(app: Flask, recording_files: RecordingFiles) -> None:

    with app.test_request_context(
        "/openapi/v1/apps/app-1/files",
        method="POST",
        data={"file": (BytesIO(b"hello"), "note.txt", "text/plain")},
        content_type="multipart/form-data",
    ):
        api = AppFileUploadApi()
        handler = vars(AppFileUploadApi.post)["__handler__"]
        result = handler(api, _UPLOADER, app_id="app-1", body=_body())

    assert result.id == "00000000-0000-0000-0000-000000000001"
    assert recording_files.received == [("note.txt", b"hello", "text/plain")]
    assert recording_files.uploaders == [(_UPLOADER.caller_id, CreatorUserRole.ACCOUNT, "tenant-1")]


@pytest.mark.parametrize(
    ("service_error", "controller_error", "status", "error_code", "message"),
    [
        (ServiceFileTooLargeError("too large"), FileTooLargeError, 413, "file_too_large", "too large"),
        (
            ServiceUnsupportedFileTypeError(),
            UnsupportedFileTypeError,
            415,
            "unsupported_file_type",
            "File type not allowed.",
        ),
        (
            ServiceBlockedFileExtensionError("blocked extension"),
            BlockedFileExtensionError,
            400,
            "file_extension_blocked",
            "blocked extension",
        ),
    ],
)
def test_upload_preserves_specific_file_errors(
    app: Flask,
    recording_files: RecordingFiles,
    service_error: ValueError,
    controller_error: type[BaseHTTPException],
    status: int,
    error_code: str,
    message: str,
) -> None:
    recording_files.error = service_error

    with app.test_request_context(
        "/openapi/v1/apps/app-1/files",
        method="POST",
        data={"file": (BytesIO(b"hello"), "note.txt", "text/plain")},
        content_type="multipart/form-data",
    ):
        api = AppFileUploadApi()
        handler = vars(AppFileUploadApi.post)["__handler__"]
        with pytest.raises(controller_error) as error_info:
            handler(api, _UPLOADER, app_id="app-1", body=_body())

    assert error_info.value.code == status
    assert error_info.value.error_code == error_code
    assert error_info.value.data == {"code": error_code, "message": message, "status": status}
    assert error_info.value.__cause__ is service_error


def test_upload_maps_other_value_errors_to_bad_request(app: Flask, recording_files: RecordingFiles) -> None:
    service_error = ValueError("Filename contains invalid characters")
    recording_files.error = service_error

    with app.test_request_context(
        "/openapi/v1/apps/app-1/files",
        method="POST",
        data={"file": (BytesIO(b"hello"), "../note.txt", "text/plain")},
        content_type="multipart/form-data",
    ):
        api = AppFileUploadApi()
        handler = vars(AppFileUploadApi.post)["__handler__"]
        with pytest.raises(BadRequest) as error_info:
            handler(api, _UPLOADER, app_id="app-1", body=_body())

    assert error_info.value.description == str(service_error)
    assert error_info.value.__cause__ is service_error

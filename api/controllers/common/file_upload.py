"""Multipart parsing and protocol errors shared by Console, Web and Service API file routes."""

from collections.abc import Generator
from contextlib import contextmanager

from flask import request
from werkzeug.datastructures import FileStorage

from controllers.common.errors import (
    BlockedFileExtensionError,
    FilenameNotExistsError,
    FileTooLargeError,
    NoFileUploadedError,
    RemoteFileAccessDeniedError,
    RemoteFileInvalidResponseError,
    RemoteFileInvalidUrlError,
    RemoteFileNotFoundError,
    RemoteFileUnavailableError,
    RemoteFileUrlBlockedError,
    TooManyFilesError,
    UnsupportedFileTypeError,
)
from services.errors import file as upload_errors
from services.remote_file_service import (
    RemoteFileAccessDeniedError as RemoteFileAccessDeniedServiceError,
)
from services.remote_file_service import (
    RemoteFileInvalidResponseError as RemoteFileInvalidResponseServiceError,
)
from services.remote_file_service import RemoteFileInvalidUrlError as RemoteFileInvalidUrlServiceError
from services.remote_file_service import RemoteFileNotFoundError as RemoteFileNotFoundServiceError
from services.remote_file_service import RemoteFileUnavailableError as RemoteFileUnavailableServiceError
from services.remote_file_service import RemoteFileUrlBlockedError as RemoteFileUrlBlockedServiceError


def multipart_file(*, require_mime: bool) -> tuple[FileStorage, str]:
    """Validate a single file field without reading it. Service API checks MIME before the filename."""
    if "file" not in request.files:
        raise NoFileUploadedError()
    if len(request.files) > 1 or len(request.files.getlist("file")) > 1:
        raise TooManyFilesError()
    file = request.files["file"]
    if require_mime and not file.mimetype:
        raise UnsupportedFileTypeError()
    if not file.filename:
        raise FilenameNotExistsError()
    return file, file.filename


@contextmanager
def end_user_upload_errors() -> Generator[None]:
    """Expose the size message but keep the generic blocked-extension response for end users."""
    try:
        yield
    except upload_errors.FileTooLargeError as error:
        raise FileTooLargeError(error.description) from error
    except upload_errors.UnsupportedFileTypeError as error:
        raise UnsupportedFileTypeError() from error
    except upload_errors.BlockedFileExtensionError as error:
        raise BlockedFileExtensionError() from error


@contextmanager
def remote_file_errors() -> Generator[None]:
    """Translate only outbound read failures and leave surface-specific upload errors to the caller."""
    try:
        yield
    except RemoteFileInvalidUrlServiceError as error:
        raise RemoteFileInvalidUrlError from error
    except RemoteFileUrlBlockedServiceError as error:
        raise RemoteFileUrlBlockedError from error
    except RemoteFileNotFoundServiceError as error:
        raise RemoteFileNotFoundError from error
    except RemoteFileAccessDeniedServiceError as error:
        raise RemoteFileAccessDeniedError from error
    except RemoteFileUnavailableServiceError as error:
        raise RemoteFileUnavailableError from error
    except RemoteFileInvalidResponseServiceError as error:
        raise RemoteFileInvalidResponseError from error

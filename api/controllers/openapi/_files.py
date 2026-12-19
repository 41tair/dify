"""Map validated OpenAPI file parts to inputs without reading an app or its variable configuration.

The multipart parser preserves scalar versus list placement. Check names and upload in request order,
so a later conflict does not read the conflicting stream or undo earlier uploads.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from werkzeug.datastructures import FileStorage
from werkzeug.exceptions import BadRequest

from controllers.common.errors import BlockedFileExtensionError, FileTooLargeError, UnsupportedFileTypeError
from controllers.openapi._errors import FilenameNotExists, InvalidFilePart
from extensions.ext_application_services import application_services
from services.entities.upload_file import FileUploadContext, UploadFileRecord
from services.errors import file as upload_errors
from services.file_service import local_file_input


def upload(part: FileStorage, *, uploader: FileUploadContext) -> UploadFileRecord:
    """Upload under the creator and resource tenant resolved by admission."""
    if not part.mimetype:
        raise UnsupportedFileTypeError()
    if not part.filename:
        raise FilenameNotExists()
    try:
        return application_services().files.upload_file(
            filename=part.filename,
            content=part.stream.read(),
            mimetype=part.mimetype,
            actor=uploader.actor,
            tenant_id=uploader.tenant_id,
        )
    except upload_errors.FileTooLargeError as exc:
        raise FileTooLargeError(exc.description) from exc
    except upload_errors.UnsupportedFileTypeError as exc:
        raise UnsupportedFileTypeError() from exc
    except upload_errors.BlockedFileExtensionError as exc:
        raise BlockedFileExtensionError(exc.description) from exc
    except ValueError as exc:
        raise BadRequest(str(exc)) from exc


def _mapping(part: FileStorage, *, uploader: FileUploadContext) -> dict[str, str]:
    """Use persisted upload metadata, falling back to the validated part MIME for older records."""
    uploaded = upload(part, uploader=uploader)
    try:
        return local_file_input(uploaded, fallback_mime=part.mimetype)
    except upload_errors.UnsupportedFileTypeError as error:
        raise UnsupportedFileTypeError() from error


def materialize(
    value: FileStorage | list[FileStorage], *, uploader: FileUploadContext
) -> dict[str, str] | list[dict[str, str]]:
    """Upload each part once, preserving the list marker even on a single element."""
    if isinstance(value, list):
        return [_mapping(part, uploader=uploader) for part in value]
    return _mapping(value, uploader=uploader)


def merge_files(
    inputs: Mapping[str, Any],
    files: Mapping[str, FileStorage | list[FileStorage]] | None,
    *,
    uploader: FileUploadContext,
) -> dict[str, Any]:
    """Copy input values and upload each non-conflicting name in order."""
    merged = dict(inputs)
    for name, value in (files or {}).items():
        if name in merged:
            raise InvalidFilePart(f"files[{name}]: {name} is also given in inputs")
        merged[name] = materialize(value, uploader=uploader)
    return merged

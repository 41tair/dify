"""Uploaded parts become the local-file mappings the file factory accepts, merged into inputs by name."""

from io import BytesIO
from uuid import UUID

import pytest
from werkzeug.datastructures import FileStorage

from controllers.common.errors import UnsupportedFileTypeError
from controllers.openapi._errors import FilenameNotExists, InvalidFilePart
from controllers.openapi._files import merge_files, upload
from enums.creator import CreatorUserRole
from factories.file_factory.validation import is_file_valid_with_config
from graphon.file import FileTransferMethod, FileType, FileUploadConfig
from services.entities.upload_file import FileUploadActor, FileUploadContext
from tests.unit_tests.controllers.openapi.conftest import RecordingFiles

_DOCUMENT_VARIABLE_CONFIG = FileUploadConfig(
    allowed_file_types=[FileType.DOCUMENT],
    allowed_file_upload_methods=[FileTransferMethod.LOCAL_FILE, FileTransferMethod.REMOTE_URL],
    number_limits=5,
)
_ACTOR = FileUploadActor(id="account-1", creator_role=CreatorUserRole.ACCOUNT)
_UPLOADER = FileUploadContext(actor=_ACTOR, tenant_id="tenant-1")


def _fs(name: str, mimetype: str) -> FileStorage:
    return FileStorage(stream=BytesIO(b"bytes"), filename=name, content_type=mimetype)


def test_parts_become_mappings_the_file_factory_accepts(recording_files: RecordingFiles) -> None:
    original = {"q": "hi"}
    inputs = merge_files(
        original,
        {"doc": _fs("r.pdf", "application/pdf"), "pages": [_fs("1.png", "image/png")]},
        uploader=_UPLOADER,
    )
    assert recording_files.received == [("r.pdf", b"bytes", "application/pdf"), ("1.png", b"bytes", "image/png")]
    assert original == {"q": "hi"}
    assert inputs == {
        "q": "hi",
        "doc": {"transfer_method": "local_file", "upload_file_id": str(UUID(int=1)), "type": FileType.DOCUMENT},
        "pages": [{"transfer_method": "local_file", "upload_file_id": str(UUID(int=2)), "type": FileType.IMAGE}],
    }
    assert is_file_valid_with_config(
        input_file_type=inputs["doc"]["type"],
        file_extension=".pdf",
        file_transfer_method=FileTransferMethod(inputs["doc"]["transfer_method"]),
        config=_DOCUMENT_VARIABLE_CONFIG,
    )


@pytest.mark.parametrize(("mime", "error"), [("", UnsupportedFileTypeError), ("text/plain", FilenameNotExists)])
def test_mime_precedes_filename_validation_and_neither_reads_bytes(
    recording_files: RecordingFiles, mime: str, error: type[Exception]
) -> None:
    part = _fs("", mime)
    with pytest.raises(error):
        upload(part, uploader=_UPLOADER)
    assert part.stream.tell() == 0
    assert not recording_files.received


def test_a_later_name_conflict_preserves_earlier_uploads_and_leaves_the_conflicting_stream_unread(
    recording_files: RecordingFiles,
) -> None:
    first = _fs("first.pdf", "application/pdf")
    conflict = _fs("second.pdf", "application/pdf")
    with pytest.raises(InvalidFilePart, match="second"):
        merge_files(
            {"second": "existing"},
            {"first": first, "second": conflict},
            uploader=_UPLOADER,
        )
    assert recording_files.received == [("first.pdf", b"bytes", "application/pdf")]
    assert conflict.stream.tell() == 0

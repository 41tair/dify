"""File projection is identical for a persisted result and a live node event."""

import pytest

from adapters.workflow_payloads import fetch_files_from_node_outputs
from graphon.file import FILE_MODEL_IDENTITY, File, FileTransferMethod, FileType
from graphon.variables.segments import ArrayFileSegment, FileSegment


@pytest.mark.parametrize("value", [None, {}, [], "text", 42, {"dify_model_identity": "wrong"}, [None, 42]])
def test_non_file_values_are_ignored(value: object) -> None:
    assert not fetch_files_from_node_outputs({"value": value})


def test_result_file_order_and_shallow_projection() -> None:
    file = File(
        file_id="original",
        file_type=FileType.DOCUMENT,
        transfer_method=FileTransferMethod.LOCAL_FILE,
        related_id="related",
        filename="original.txt",
        extension=".txt",
        mime_type="text/plain",
        size=1024,
        storage_key="key",
    )
    stored = {"id": "persisted", "dify_model_identity": FILE_MODEL_IDENTITY, "filename": "name"}
    result = fetch_files_from_node_outputs(
        {
            "segment": FileSegment(value=file),
            "array": ArrayFileSegment(value=[file, file]),
            "empty": ArrayFileSegment(value=[]),
            "raw": file,
            "stored": stored,
            "ignored": {"nested": file},
            "list": [stored, file, [stored], {"nested": stored}, None, "other", 42],
        }
    )
    assert [item["id"] for item in result] == ["original"] * 4 + ["persisted"] * 2 + ["original"]
    assert result[4] == result[5] == stored
    assert result[0]["size"] == 1024
    assert result[0]["type"] == "document"
    assert result[0]["transfer_method"] == "local_file"
    assert result[0]["extension"] == ".txt"
    assert result[0]["mime_type"] == "text/plain"
    assert result[0]["filename"] == "original.txt"
    assert "tenant_id" not in result[0]

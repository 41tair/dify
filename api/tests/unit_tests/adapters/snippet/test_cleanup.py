from unittest.mock import Mock, call

import pytest

from adapters.snippet.cleanup import SnippetCleanup
from machinery.context import RequestContext
from services.snippet.application import SnippetScope


def test_cleanup_limits_archive_to_owner_and_continues_after_storage_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    scope = SnippetScope(RequestContext("request", None, "account-1", "tenant-1"), "snippet-1")
    prefix = "tenant-1/app_id=snippet-1/"
    archive = Mock()
    archive.list_objects.return_value = [prefix + "first", prefix + "second"]
    archive.delete_object.side_effect = [OSError("unavailable"), None]
    monkeypatch.setattr("libs.archive_storage.get_archive_storage", lambda: archive)
    storage = Mock()
    storage.delete.side_effect = [OSError("unavailable"), None]

    SnippetCleanup(storage, archives=True)(scope, ("file-1", "file-2"))

    assert storage.delete.call_args_list == [call("file-1"), call("file-2")]
    archive.list_objects.assert_called_once_with(prefix)
    assert archive.delete_object.call_args_list == [call(prefix + "first"), call(prefix + "second")]

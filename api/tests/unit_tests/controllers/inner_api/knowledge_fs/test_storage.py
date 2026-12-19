"""Unit tests for the KnowledgeFS unified object-storage inner API."""

import inspect
import json
from base64 import b64encode, urlsafe_b64encode
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from typing import override

import pytest
from flask import Flask

from controllers.inner_api.knowledge_fs.storage import (
    KnowledgeFSObjectApi,
    KnowledgeFSObjectHealthApi,
    KnowledgeFSObjectListApi,
    KnowledgeFSObjectMetadataApi,
    KnowledgeFSObjectStorageHttpError,
    KnowledgeFSQueryImageApi,
    KnowledgeFSRemoteImageApi,
)
from extensions.application_services.knowledge_fs import KnowledgeFSInnerServices
from services.knowledge_fs.errors import KnowledgeFSRemoteImageError
from services.knowledge_fs.image_contracts import (
    KnowledgeFSResolvedRemoteImage,
    QueryImageRecord,
    WorkflowQueryImageGrant,
)
from services.knowledge_fs.object_storage import KnowledgeFSObjectStorageService
from tests.helpers.unit.knowledge_fs_inner import bind_inner
from tests.helpers.unit.knowledge_fs_storage import FakeStorage


def _metadata_header(metadata: dict[str, str]) -> str:
    return urlsafe_b64encode(json.dumps(metadata).encode()).decode().rstrip("=")


def test_remote_image_endpoint_returns_only_sniffed_bounded_image_bytes(
    inner: KnowledgeFSInnerServices,
    app: Flask,
) -> None:
    body = b"\x89PNG\r\n\x1a\nremote"
    image = KnowledgeFSResolvedRemoteImage(
        byte_size=len(body),
        mime_type="image/png",
        body=body,
        sha256="a" * 64,
    )

    def resolve(url: str) -> KnowledgeFSResolvedRemoteImage:
        assert url == "https://cdn.example.test/image.png"
        return image

    bind_inner(app, replace(inner, remote_image=resolve))
    handler = KnowledgeFSRemoteImageApi()

    with app.test_request_context("/?url=https%3A%2F%2Fcdn.example.test%2Fimage.png"):
        result = inspect.unwrap(handler.get)(handler)

    assert result.get_data() == body
    assert result.content_type == "image/png"
    assert result.headers["X-Knowledge-FS-Remote-Image-Sha256"] == "a" * 64


@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        (KnowledgeFSRemoteImageError("REMOTE_IMAGE_BLOCKED", "blocked", retryable=False), 403),
        (KnowledgeFSRemoteImageError("REMOTE_IMAGE_HOST_NOT_FOUND", "unresolvable", retryable=False), 404),
        (KnowledgeFSRemoteImageError("REMOTE_IMAGE_NOT_FOUND", "missing", retryable=False), 404),
        (KnowledgeFSRemoteImageError("REMOTE_IMAGE_TOO_LARGE", "large", retryable=False), 413),
        (
            KnowledgeFSRemoteImageError("REMOTE_IMAGE_CONTENT_UNSUPPORTED", "unsupported", retryable=False),
            415,
        ),
        (KnowledgeFSRemoteImageError("REMOTE_IMAGE_RATE_LIMITED", "limited", retryable=True), 429),
        (KnowledgeFSRemoteImageError("REMOTE_IMAGE_UPSTREAM_UNAVAILABLE", "offline", retryable=True), 502),
    ],
)
def test_remote_image_endpoint_maps_safe_failure_statuses(
    inner: KnowledgeFSInnerServices,
    error: KnowledgeFSRemoteImageError,
    expected_status: int,
    app: Flask,
) -> None:
    def fail(_url: str) -> KnowledgeFSResolvedRemoteImage:
        raise error

    bind_inner(app, replace(inner, remote_image=fail))
    handler = KnowledgeFSRemoteImageApi()

    with app.test_request_context("/?url=https%3A%2F%2Fcdn.example.test%2Fimage.png"):
        with pytest.raises(KnowledgeFSObjectStorageHttpError) as exc_info:
            inspect.unwrap(handler.get)(handler)

    assert exc_info.value.code == expected_status


@pytest.mark.parametrize(
    ("subject", "grant"), [("dify-account:account-1", None), ("dify-app:app-1", "short-lived-grant")]
)
def test_query_image_resolves_account_or_verified_grant(
    app: Flask,
    inner: KnowledgeFSInnerServices,
    subject: str,
    grant: str | None,
) -> None:
    body = b"\x89PNG\r\n\x1a\nquery"
    verified = WorkflowQueryImageGrant(100, "upload", "upload_file", subject, "tenant")

    class Files:
        def image_record(
            self, *, tenant_id: str, file_id: str, owner: str | WorkflowQueryImageGrant
        ) -> QueryImageRecord:
            assert (tenant_id, file_id) == ("tenant", "upload")
            assert owner == (verified if grant else "account-1")
            return QueryImageRecord("private-key", "image/png", len(body))

    def verify(
        value: str, *, expected_file_id: str, expected_subject_id: str, expected_tenant_id: str
    ) -> WorkflowQueryImageGrant:
        assert (value, expected_file_id, expected_subject_id, expected_tenant_id) == (
            grant,
            "upload",
            subject,
            "tenant",
        )
        return verified

    storage = FakeStorage()
    storage.save("private-key", body)
    images = replace(inner.images, files=Files(), open_stream=storage.load_stream, verify_grant=verify)
    bind_inner(app, replace(inner, images=images))
    handler = KnowledgeFSQueryImageApi()
    headers = {"X-Knowledge-FS-Query-Image-Grant": grant} if grant else {}
    with app.test_request_context(f"/?uploadFileId=upload&tenantId=tenant&subjectId={subject}", headers=headers):
        result = inspect.unwrap(handler.get)(handler)
    assert result.get_data() == body
    assert result.content_length == len(body)
    assert result.content_type == "image/png"
    assert result.headers["X-Query-Image-Sha256"] == sha256(body).hexdigest()
    assert result.headers["X-Query-Image-Upload-File-Id"] == "upload"


@pytest.mark.parametrize("grant", ["", "x" * 2049, "invalid"])
def test_invalid_grant_never_falls_back_to_account(app: Flask, grant: str) -> None:
    handler = KnowledgeFSQueryImageApi()
    with (
        app.test_request_context(
            "/?uploadFileId=upload&tenantId=tenant&subjectId=dify-account:account-1",
            headers={"X-Knowledge-FS-Query-Image-Grant": grant},
        ),
        pytest.raises(KnowledgeFSObjectStorageHttpError) as error,
    ):
        inspect.unwrap(handler.get)(handler)
    assert error.value.code == 400
    assert error.value.error_code == "query_image_grant_invalid"


def test_object_upload_reads_short_chunks_up_to_the_limit(app: Flask, monkeypatch: pytest.MonkeyPatch) -> None:
    class FragmentedInput(BytesIO):
        @override
        def read(self, size: int | None = -1, /) -> bytes:
            return super().read(min(2, size) if size is not None and size >= 0 else 2)

    handler = KnowledgeFSObjectApi()
    monkeypatch.setattr("controllers.inner_api.knowledge_fs.storage.KNOWLEDGE_FS_OBJECT_MAX_BYTES", 4)
    for data in (b"data", b"data-extra"):
        stream = FragmentedInput(data)
        with app.test_request_context(
            "/?key=tenant/object",
            method="PUT",
            environ_overrides={"wsgi.input": stream, "wsgi.input_terminated": True},
        ):
            if len(data) == 4:
                assert inspect.unwrap(handler.put)(handler)["sizeBytes"] == 4
            else:
                with pytest.raises(KnowledgeFSObjectStorageHttpError) as error:
                    inspect.unwrap(handler.put)(handler)
                assert error.value.code == 413
                assert stream.tell() == 5

    with app.test_request_context("/?key=tenant/object"):
        assert inspect.unwrap(handler.get)(handler).get_data() == b"data"


def test_storage_round_trip_returns_portable_metadata_stream_cursor_and_idempotent_delete(app: Flask) -> None:
    handler = KnowledgeFSObjectApi()
    metadata = KnowledgeFSObjectMetadataApi()
    listing = KnowledgeFSObjectListApi()
    health = KnowledgeFSObjectHealthApi()
    checksum = b64encode(sha256(b"data").digest()).decode()
    headers = {
        "X-Knowledge-FS-Metadata": _metadata_header({"tenantId": "tenant"}),
        "X-Knowledge-FS-Checksum-Sha256": checksum,
        "X-Knowledge-FS-Content-Type": "text/plain",
    }
    for key in ["tenant/a", "tenant/b"]:
        with app.test_request_context(f"/?key={key}", method="PUT", data=b"data", headers=headers):
            stored = inspect.unwrap(handler.put)(handler)
        assert stored == {
            "checksumSha256Base64": checksum,
            "contentType": "text/plain",
            "key": key,
            "metadata": {"tenantId": "tenant"},
            "sizeBytes": 4,
        }
        with app.test_request_context(f"/?key={key}"):
            assert inspect.unwrap(metadata.get)(metadata) == stored
            response = inspect.unwrap(handler.get)(handler)
            assert response.is_streamed
            assert response.get_data() == b"data"
            assert response.content_length == 4
            assert response.content_type == "text/plain"
            assert response.headers["X-Knowledge-FS-Checksum-Sha256"] == checksum
    with app.test_request_context("/?prefix=tenant/&limit=1"):
        page = inspect.unwrap(listing.get)(listing)
        assert page["nextCursor"] == "tenant/a"
    with app.test_request_context("/?prefix=tenant/&limit=1&cursor=tenant/a"):
        assert inspect.unwrap(listing.get)(listing)["objects"] == [stored]
    with app.test_request_context("/?key=tenant/a", method="DELETE"):
        assert inspect.unwrap(handler.delete)(handler) == ("", 204)
        assert inspect.unwrap(handler.delete)(handler) == ("", 204)
    with app.test_request_context("/?key=tenant/a"):
        for resource in (handler, metadata):
            with pytest.raises(KnowledgeFSObjectStorageHttpError) as missing:
                inspect.unwrap(resource.get)(resource)
            assert missing.value.code == 404
        assert inspect.unwrap(health.get)(health) == {"ok": True}


@pytest.mark.parametrize(
    ("headers", "status"),
    [({"X-Knowledge-FS-Metadata": "!"}, 400), ({"X-Knowledge-FS-Checksum-Sha256": b64encode(bytes(32)).decode()}, 422)],
)
def test_invalid_headers_rejected(app: Flask, headers: dict[str, str], status: int) -> None:
    handler = KnowledgeFSObjectApi()
    with (
        app.test_request_context("/?key=tenant/file", method="PUT", data=b"data", headers=headers),
        pytest.raises(KnowledgeFSObjectStorageHttpError) as error,
    ):
        inspect.unwrap(handler.put)(handler)
    assert error.value.code == status


def test_backend_without_scan_reports_unavailable(app: Flask, inner: KnowledgeFSInnerServices) -> None:
    bind_inner(app, replace(inner, objects=KnowledgeFSObjectStorageService(backend=FakeStorage(scan_supported=False))))
    health = KnowledgeFSObjectHealthApi()
    listing = KnowledgeFSObjectListApi()
    assert inspect.unwrap(health.get)(health) == ({"ok": False}, 503)
    with app.test_request_context("/"), pytest.raises(KnowledgeFSObjectStorageHttpError) as error:
        inspect.unwrap(listing.get)(listing)
    assert error.value.code == 503

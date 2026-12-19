"""Plugin callbacks use admitted IDs and retain the daemon envelope and signed URI behavior."""

import inspect
import json
from contextlib import nullcontext
from urllib.parse import parse_qs, urlsplit

import pytest
from flask import Flask
from sqlalchemy.orm import Session

from controllers.inner_api.plugin.plugin import (
    PluginDownloadFileRequestApi,
    PluginFetchAppInfoApi,
    PluginInvokeAppApi,
    PluginInvokeEncryptApi,
    PluginInvokeTextEmbeddingApi,
    PluginModelCatalogApi,
    PluginUploadFileRequestApi,
)
from core.workflow.file_reference import build_file_reference
from extensions.ext_application_services import ApplicationServices
from graphon.model_runtime.entities.model_entities import ModelType
from services.entities.file_request import RequestRequestDownloadFile, RequestRequestUploadFile
from services.file_request_service import DownloadFileRequestResult
from services.plugin.invocation_contracts import (
    RequestFetchAppInfo,
    RequestInvokeApp,
    RequestInvokeEncrypt,
    RequestInvokeTextEmbedding,
    RequestListModels,
)
from services.plugin.upload_signature import verify_plugin_file_signature
from tests.helpers.unit.config_override import apply_config_overrides
from tests.helpers.unit.model_factories import make_tenant


@pytest.fixture(autouse=True)
def _services(app: Flask, application_service_graph: ApplicationServices, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(app.extensions, "application_services", application_service_graph)


@pytest.mark.parametrize(
    ("message", "code", "status"),
    [
        ("Connection Error, 429 RESOURCE_EXHAUSTED. Please try again later.", "rate_limited", 429),
        ("timed out", "timeout", 504),
        ("temporarily unavailable", "unavailable", 503),
        ("invalid model input", "invocation_failed", None),
    ],
)
def test_embedding_error_classification(
    application_service_graph: ApplicationServices,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
    code: str,
    status: int | None,
) -> None:
    def reject(**_kwargs: object) -> None:
        raise ValueError(message)

    monkeypatch.setattr(application_service_graph.plugin_bridge.models, "invoke_text_embedding", reject)
    result = inspect.unwrap(PluginInvokeTextEmbeddingApi.post)(
        PluginInvokeTextEmbeddingApi(),
        user_id="user",
        tenant_id="tenant",
        payload=RequestInvokeTextEmbedding(provider="openai", model="embedding", texts=["hello"]),
    )
    assert result == {
        "data": None,
        "error": message,
        "error_code": code,
        "retryable": status is not None,
        **({"status": status} if status else {}),
    }


def test_model_catalog_receives_resolved_ids(
    application_service_graph: ApplicationServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    def catalog(*, tenant_id: str, user_id: str, payload: RequestListModels) -> dict[str, object]:
        assert (tenant_id, user_id, payload.model_type) == ("tenant", "user", ModelType.LLM)
        return {"items": [], "next_offset": None}

    monkeypatch.setattr(application_service_graph.plugin_bridge.models, "list_models", catalog)
    result = inspect.unwrap(PluginModelCatalogApi.post)(
        PluginModelCatalogApi(), user_id="user", tenant_id="tenant", payload=RequestListModels(model_type=ModelType.LLM)
    )
    assert result == {"data": {"items": [], "next_offset": None}, "error": ""}


def test_app_stream_ignores_untrusted_payload_user(
    application_service_graph: ApplicationServices, monkeypatch: pytest.MonkeyPatch, app: Flask
) -> None:
    def invoke(**kwargs: object) -> nullcontext[dict[str, str]]:
        assert kwargs["user_id"] == "admitted"
        assert kwargs["tenant_id"] == "tenant"
        assert kwargs["app_id"] == "app-id"
        assert "session" not in kwargs
        return nullcontext({"answer": "ok"})

    monkeypatch.setattr(application_service_graph.plugin_bridge.apps, "invoke_app", invoke)
    payload = RequestInvokeApp(app_id="app-id", query="hi", inputs={}, response_mode="streaming", user="other")
    with app.test_request_context("/invoke/app"):
        result = inspect.unwrap(PluginInvokeAppApi.post)(
            PluginInvokeAppApi(), user_id="admitted", tenant_id="tenant", payload=payload
        )
        assert json.loads(result.get_data()[14:]) == {"data": {"answer": "ok"}, "error": ""}
        result.close()


def test_fetch_app_info_rejects_unknown_app() -> None:
    with pytest.raises(ValueError, match="app not found"):
        inspect.unwrap(PluginFetchAppInfoApi.post)(
            PluginFetchAppInfoApi(), user_id="user", tenant_id="tenant", payload=RequestFetchAppInfo(app_id="unknown")
        )


def test_encrypt_preserves_nested_envelope() -> None:
    payload = RequestInvokeEncrypt(opt="encrypt", namespace="endpoint", identity="plugin", data={"plain": "value"})
    result = inspect.unwrap(PluginInvokeEncryptApi.post)(PluginInvokeEncryptApi(), "user", "tenant", payload)
    assert result == {"data": {"data": {"plain": "value"}}, "error": ""}


def test_upload_uses_the_admitted_end_user_and_internal_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    apply_config_overrides(monkeypatch, FILES_URL="https://public", INTERNAL_FILES_URL="https://internal")
    payload = RequestRequestUploadFile(filename="image.png", mimetype="image/png", conversation_id="conversation")
    result = inspect.unwrap(PluginUploadFileRequestApi.post)(PluginUploadFileRequestApi(), "owner", "tenant", payload)
    url = urlsplit(result["data"]["url"])
    assert (url.netloc, url.path) == ("internal", "/files/upload/for-plugin")
    query = parse_qs(url.query)
    assert query["tenant_id"] == ["tenant"]
    assert query["user_id"] == ["owner"]
    assert "user_from" not in query
    assert "max_size" not in query
    assert verify_plugin_file_signature(
        tenant_id="tenant",
        user_id="owner",
        filename=payload.filename,
        mimetype=payload.mimetype,
        conversation_id="conversation",
        timestamp=query["timestamp"][0],
        nonce=query["nonce"][0],
        sign=query["sign"][0],
    )


@pytest.mark.parametrize(
    ("for_external", "expected_url"),
    [
        (True, "https://files.example.com/files/tools/report.pdf?sign=1"),
        (False, "http://api:5001/files/tools/report.pdf?sign=1"),
    ],
)
def test_post_returns_signed_download_url(
    application_service_graph: ApplicationServices,
    monkeypatch: pytest.MonkeyPatch,
    sqlite_session: Session,
    for_external: bool,
    expected_url: str,
) -> None:
    tenant = make_tenant(tenant_id=None)
    sqlite_session.add(tenant)
    sqlite_session.commit()
    apply_config_overrides(monkeypatch, FILES_URL="https://files.example.com", INTERNAL_FILES_URL="http://api:5001")
    reference = build_file_reference(record_id="tool-file-1")
    mapping = {"transfer_method": "tool_file", "reference": reference}
    payload = RequestRequestDownloadFile.model_validate(
        {
            "tenant_id": tenant.id,
            "user_id": "user-id",
            "user_from": "account",
            "invoke_from": "debugger",
            "file": mapping,
            "for_external": for_external,
        }
    )

    def download(**kwargs: object) -> DownloadFileRequestResult:
        assert kwargs == {
            "tenant_id": tenant.id,
            "user_id": "user-id",
            "user_from": "account",
            "invoke_from": "debugger",
            "file_mapping": mapping,
        }
        return DownloadFileRequestResult(
            filename="report.pdf",
            mime_type="application/pdf",
            size=123,
            download_uri="/files/tools/report.pdf?sign=1",
        )

    monkeypatch.setattr(application_service_graph.file_requests, "request_download", download)
    raw_post = inspect.unwrap(PluginDownloadFileRequestApi.post)
    result = raw_post(PluginDownloadFileRequestApi(), payload=payload)
    assert result["data"] == {
        "filename": "report.pdf",
        "mime_type": "application/pdf",
        "size": 123,
        "download_url": expected_url,
    }


def test_download_rejects_unknown_tenant_before_file_lookup() -> None:
    payload = RequestRequestDownloadFile.model_validate(
        {
            "tenant_id": "missing",
            "user_id": "other",
            "user_from": "end-user",
            "invoke_from": "web-app",
            "file": {"transfer_method": "remote_url", "url": "https://example.com/docs"},
        }
    )

    with pytest.raises(ValueError, match="tenant not found"):
        inspect.unwrap(PluginDownloadFileRequestApi.post)(PluginDownloadFileRequestApi(), payload=payload)

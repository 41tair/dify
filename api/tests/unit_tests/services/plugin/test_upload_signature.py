"""Unit tests for services.plugin.upload_signature covering signing and verification invariants."""

from __future__ import annotations

import base64
import hashlib
import hmac
from collections.abc import Callable
from typing import Literal
from urllib.parse import parse_qs, urlparse

import pytest
from typing_extensions import TypedDict

from services.plugin.upload_signature import (
    get_signed_file_uri_for_plugin,
    verify_plugin_file_signature,
)


class _SignedPluginFile(TypedDict, closed=True):
    filename: str
    mimetype: str
    tenant_id: str
    user_id: str
    timestamp: str
    nonce: str
    sign: str


@pytest.fixture(autouse=True)
def _signature_config(config_overrides: Callable[..., None]) -> None:
    config_overrides(
        SECRET_KEY="unit-secret",
        FILES_URL="https://files.example.com",
        INTERNAL_FILES_URL="https://internal.example.com",
        FILES_ACCESS_TIMEOUT=120,
    )


def test_get_signed_file_uri_for_plugin_and_verify_roundtrip(
    monkeypatch: pytest.MonkeyPatch, config_overrides: Callable[..., None]
) -> None:
    config_overrides(FILES_ACCESS_TIMEOUT=60)
    monkeypatch.setattr("services.plugin.upload_signature.time.time", lambda: 1700000000)
    monkeypatch.setattr("services.plugin.upload_signature.os.urandom", lambda _: b"\x06" * 16)

    uri = get_signed_file_uri_for_plugin(
        filename="report.pdf",
        mimetype="application/pdf",
        tenant_id="tenant-id",
        user_id="user-id",
        conversation_id="conversation-id",
    )
    parsed = urlparse(uri)
    query = parse_qs(parsed.query)

    assert parsed.netloc == ""
    assert parsed.path == "/files/upload/for-plugin"
    assert query["tenant_id"] == ["tenant-id"]
    assert query["user_id"] == ["user-id"]
    assert query["conversation_id"] == ["conversation-id"]
    assert "max_size" not in query
    assert (
        verify_plugin_file_signature(
            filename="report.pdf",
            mimetype="application/pdf",
            tenant_id="tenant-id",
            user_id="user-id",
            conversation_id="conversation-id",
            timestamp=query["timestamp"][0],
            nonce=query["nonce"][0],
            sign=query["sign"][0],
        )
        is True
    )


@pytest.mark.parametrize(
    ("user_from", "forged_nonce_suffix"),
    [
        (None, "|1024"),
        ("account", "|account|1024"),
    ],
)
def test_plugin_upload_signature_binds_max_size_without_legacy_payload_ambiguity(
    monkeypatch: pytest.MonkeyPatch,
    config_overrides: Callable[..., None],
    user_from: Literal["account", "end-user"] | None,
    forged_nonce_suffix: str,
) -> None:
    config_overrides(FILES_ACCESS_TIMEOUT=60)
    monkeypatch.setattr("services.plugin.upload_signature.time.time", lambda: 1700000000)
    monkeypatch.setattr("services.plugin.upload_signature.os.urandom", lambda _: b"\x0a" * 16)

    uri = get_signed_file_uri_for_plugin(
        filename="report.pdf",
        mimetype="application/pdf",
        tenant_id="tenant-id",
        user_id="user-id",
        user_from=user_from,
        max_size=1024,
    )
    query = parse_qs(urlparse(uri).query)
    signed: _SignedPluginFile = {
        "filename": "report.pdf",
        "mimetype": "application/pdf",
        "tenant_id": "tenant-id",
        "user_id": "user-id",
        "timestamp": query["timestamp"][0],
        "nonce": query["nonce"][0],
        "sign": query["sign"][0],
    }

    assert query["max_size"] == ["1024"]
    assert verify_plugin_file_signature(**signed, user_from=user_from, max_size=1024) is True
    assert verify_plugin_file_signature(**signed, user_from=user_from, max_size=2048) is False
    assert verify_plugin_file_signature(**signed, user_from=user_from) is False
    forged: _SignedPluginFile = {**signed, "nonce": f"{signed['nonce']}{forged_nonce_suffix}"}
    assert verify_plugin_file_signature(**forged) is False


def test_plugin_upload_signature_binds_account_user_from(
    monkeypatch: pytest.MonkeyPatch, config_overrides: Callable[..., None]
) -> None:
    config_overrides(FILES_ACCESS_TIMEOUT=60)
    monkeypatch.setattr("services.plugin.upload_signature.time.time", lambda: 1700000000)
    monkeypatch.setattr("services.plugin.upload_signature.os.urandom", lambda _: b"\x09" * 16)

    uri = get_signed_file_uri_for_plugin(
        filename="report.pdf",
        mimetype="application/pdf",
        tenant_id="tenant-id",
        user_id="account-id",
        user_from="account",
    )
    query = parse_qs(urlparse(uri).query)

    assert query["user_from"] == ["account"]
    signed: _SignedPluginFile = {
        "filename": "report.pdf",
        "mimetype": "application/pdf",
        "tenant_id": "tenant-id",
        "user_id": "account-id",
        "timestamp": query["timestamp"][0],
        "nonce": query["nonce"][0],
        "sign": query["sign"][0],
    }
    assert verify_plugin_file_signature(**signed, user_from="account") is True
    assert verify_plugin_file_signature(**signed, user_from="end-user") is False
    assert verify_plugin_file_signature(**signed) is False


def test_verify_plugin_file_signature_rejects_invalid_signatures(
    monkeypatch: pytest.MonkeyPatch, config_overrides: Callable[..., None]
) -> None:
    config_overrides(FILES_ACCESS_TIMEOUT=30)
    monkeypatch.setattr("services.plugin.upload_signature.time.time", lambda: 1700000000)
    monkeypatch.setattr("services.plugin.upload_signature.os.urandom", lambda _: b"\x07" * 16)

    uri = get_signed_file_uri_for_plugin(
        filename="report.pdf",
        mimetype="application/pdf",
        tenant_id="tenant-id",
        user_id="user-id",
    )
    query = parse_qs(urlparse(uri).query)

    assert (
        verify_plugin_file_signature(
            filename="report.pdf",
            mimetype="application/pdf",
            tenant_id="tenant-id",
            user_id="user-id",
            timestamp=query["timestamp"][0],
            nonce=query["nonce"][0],
            sign="bad-signature",
        )
        is False
    )

    monkeypatch.setattr("services.plugin.upload_signature.time.time", lambda: 1700000100)
    assert (
        verify_plugin_file_signature(
            filename="report.pdf",
            mimetype="application/pdf",
            tenant_id="tenant-id",
            user_id="user-id",
            timestamp=query["timestamp"][0],
            nonce=query["nonce"][0],
            sign=query["sign"][0],
        )
        is False
    )


def test_verify_plugin_file_signature_rejects_malformed_signed_timestamp() -> None:
    timestamp = "not-a-timestamp"
    nonce = "nonce"
    payload = f"upload|report.pdf|application/pdf|tenant-id|user-id||{timestamp}|{nonce}"
    sign = base64.urlsafe_b64encode(hmac.new(b"unit-secret", payload.encode(), hashlib.sha256).digest()).decode()

    assert (
        verify_plugin_file_signature(
            filename="report.pdf",
            mimetype="application/pdf",
            tenant_id="tenant-id",
            user_id="user-id",
            timestamp=timestamp,
            nonce=nonce,
            sign=sign,
        )
        is False
    )

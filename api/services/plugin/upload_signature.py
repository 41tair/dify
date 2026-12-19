"""Shared plugin and Agent upload tickets with optional signed owner and size claims."""

import base64
import hashlib
import hmac
import json
import os
import time
import urllib.parse
from typing import Literal

from configs import dify_config
from core.tools.signature import bind_file_uri


def get_signed_file_uri_for_plugin(
    filename: str,
    mimetype: str,
    tenant_id: str,
    user_id: str,
    conversation_id: str | None = None,
    user_from: Literal["account", "end-user"] | None = None,
    max_size: int | None = None,
) -> str:
    """Build a signed plugin-upload URI without selecting a network origin."""

    timestamp = str(int(time.time()))
    nonce = os.urandom(16).hex()
    data_to_sign = _plugin_upload_signature_payload(
        filename=filename,
        mimetype=mimetype,
        tenant_id=tenant_id,
        user_id=user_id,
        conversation_id=conversation_id,
        timestamp=timestamp,
        nonce=nonce,
        user_from=user_from,
        max_size=max_size,
    )
    sign = hmac.new(dify_config.SECRET_KEY.encode(), data_to_sign.encode(), hashlib.sha256).digest()
    encoded_sign = base64.urlsafe_b64encode(sign).decode()
    query_params = {
        "timestamp": timestamp,
        "nonce": nonce,
        "sign": encoded_sign,
        "user_id": user_id,
        "tenant_id": tenant_id,
    }
    if conversation_id:
        query_params["conversation_id"] = conversation_id
    if user_from is not None:
        query_params["user_from"] = user_from
    if max_size is not None:
        query_params["max_size"] = str(max_size)
    query = urllib.parse.urlencode(query_params)
    return f"/files/upload/for-plugin?{query}"


def verify_plugin_file_signature(
    *,
    filename: str,
    mimetype: str,
    tenant_id: str,
    user_id: str,
    conversation_id: str | None = None,
    user_from: Literal["account", "end-user"] | None = None,
    timestamp: str,
    nonce: str,
    sign: str,
    max_size: int | None = None,
) -> bool:
    """Verify the signature used by the plugin-facing file upload endpoint."""

    data_to_sign = _plugin_upload_signature_payload(
        filename=filename,
        mimetype=mimetype,
        tenant_id=tenant_id,
        user_id=user_id,
        conversation_id=conversation_id,
        timestamp=timestamp,
        nonce=nonce,
        user_from=user_from,
        max_size=max_size,
    )
    recalculated_sign = hmac.new(dify_config.SECRET_KEY.encode(), data_to_sign.encode(), hashlib.sha256).digest()
    recalculated_encoded_sign = base64.urlsafe_b64encode(recalculated_sign).decode()

    if sign != recalculated_encoded_sign:
        return False

    try:
        signed_at = int(timestamp)
    except ValueError:
        return False

    current_time = int(time.time())
    return current_time - signed_at <= dify_config.FILES_ACCESS_TIMEOUT


def _plugin_upload_signature_payload(
    *,
    filename: str,
    mimetype: str,
    tenant_id: str,
    user_id: str,
    conversation_id: str | None,
    timestamp: str,
    nonce: str,
    user_from: Literal["account", "end-user"] | None,
    max_size: int | None,
) -> str:
    """Build the compatible upload signature payload with optional protected claims.

    Omitting ``max_size`` preserves the legacy payload. Size-limited tickets use
    a versioned JSON payload so unconstrained string fields cannot absorb or
    impersonate optional trailing claims.
    """

    if max_size is not None:
        return json.dumps(
            {
                "conversation_id": conversation_id or "",
                "filename": filename,
                "max_size": max_size,
                "mimetype": mimetype,
                "nonce": nonce,
                "tenant_id": tenant_id,
                "timestamp": timestamp,
                "user_from": user_from,
                "user_id": user_id,
                "version": 2,
            },
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )

    payload = f"upload|{filename}|{mimetype}|{tenant_id}|{user_id}|{conversation_id or ''}|{timestamp}|{nonce}"
    if user_from is not None:
        payload = f"{payload}|{user_from}"
    return payload


def bind_plugin_file_uri(uri: str, for_external: bool) -> str:
    """Bind a signed URI to the public origin or the internal origin with the public fallback."""
    origin = dify_config.FILES_URL if for_external else (dify_config.INTERNAL_FILES_URL or dify_config.FILES_URL)
    return bind_file_uri(uri, origin)

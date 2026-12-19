"""Only the trusted KnowledgeFS process can receive an encrypted tenant connection.

The Dify tenant binding is authoritative. Reads cannot allocate and a vector
batch is admitted before allocation regardless of the caller's cache state.
"""

import base64
import hmac
import json
import re
import secrets
import time
from collections.abc import Callable
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import ValidationError

from configs import dify_config
from extensions.ext_redis import redis_client
from services.knowledge_fs.binding_contracts import (
    BindingAuthorizationUnavailableError,
    BindingDisabledError,
    BindingPendingError,
    BindingUnavailableError,
    InvalidBindingSignatureError,
    TidbBindingRequest,
)
from services.knowledge_fs.index_contracts import IndexQuotaExceededError, IndexQuotaUnavailableError
from services.knowledge_fs.text_store_tidb import resolve_tidb_sql_endpoint as _sql_endpoint
from services.tidb_binding_service import (
    TidbBindingPendingError,
    TidbBindingUnavailableError,
    resolve_tidb_auth_binding,
)
from services.vector_space_admission_service import (
    VectorSpaceAdmissionError,
    VectorSpaceAdmissionService,
    VectorSpaceAdmissionUnavailableError,
)

_CLOCK_SKEW = 60


def binding_key() -> bytes | None:
    """Return the dedicated key only for an explicitly configured TiDB endpoint."""
    secret = dify_config.KNOWLEDGE_TIDB_BINDING_KEY
    if dify_config.VECTOR_STORE != "tidb_on_qdrant" or not secret:
        return None
    value = secret.get_secret_value()
    return bytes.fromhex(value) if re.fullmatch(r"[0-9a-fA-F]{64}", value) else None


def authenticate_lookup(key: bytes, raw: bytes, signature: str) -> TidbBindingRequest:
    """Authenticate the exact bytes before parsing and consume each fresh nonce once across processes."""
    expected = hmac.digest(key, b"kfs-tidb-request-v1\n" + raw, "sha256").hex()
    if not signature.isascii() or not hmac.compare_digest(expected, signature):
        raise InvalidBindingSignatureError
    payload = TidbBindingRequest.model_validate_json(raw)
    if abs(int(time.time()) - payload.issued_at) > _CLOCK_SKEW:
        raise InvalidBindingSignatureError
    # A timestamp at the upper limit remains admissible for two skew windows.
    if not redis_client.set(f"knowledge_fs:tidb_nonce:v1:{payload.nonce}", "1", ex=2 * _CLOCK_SKEW + 1, nx=True):
        raise InvalidBindingSignatureError
    return payload


def _gateway(endpoint: str) -> str:
    """Only emit an HTTPS gateway origin, preserving the old Qdrant SDK's implicit port."""
    parts = urlsplit(endpoint)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or parts.path not in ("", "/")
        or parts.port == 0
        or "\\" in endpoint
        or any(ch.isspace() for ch in endpoint)
    ):
        raise TidbBindingUnavailableError
    return f"https://{parts.hostname}:{parts.port or 6333}"


def _resolve(payload: TidbBindingRequest) -> dict[str, object]:
    """Resolve only this tenant's own binding after quota admission, with no cluster I/O for cached writes."""
    if batch := payload.admission:
        VectorSpaceAdmissionService().ensure_external_points_can_be_indexed(
            tenant_id=payload.tenant_id,
            batch_id=batch.batch_id,
            point_count=batch.point_count,
            dimension=batch.dimension,
        )
        if payload.admission_only:
            return {"tenantId": payload.tenant_id, "admitted": True}

    binding = resolve_tidb_auth_binding(payload.tenant_id, allow_create=payload.allow_create)
    if binding.tenant_id != payload.tenant_id or not binding.cluster_id:
        raise TidbBindingUnavailableError
    url = _gateway(binding.qdrant_endpoint or dify_config.TIDB_ON_QDRANT_URL or "")
    try:
        host, port = _sql_endpoint(binding.cluster_id)
    except Exception:
        # Existing vector access does not require the TiDB Cloud SQL metadata API.
        # Explicitly absent SQL coordinates must never fall back to a local server.
        host, port = "", 0
    return {
        "tenantId": payload.tenant_id,
        "clusterId": binding.cluster_id,
        "qdrantUrl": url,
        "account": binding.account,
        "password": binding.password,
        "sqlHost": host,
        "sqlPort": port,
    }


def sealed_lookup(key: bytes, payload: TidbBindingRequest) -> str:
    """Bind a successful response to the signed tenant and request nonce. Never return unsealed credentials."""
    aad = f"kfs-tidb-response-v1\n{payload.tenant_id}\n{payload.nonce}".encode()
    iv = secrets.token_bytes(12)
    plaintext = json.dumps(_resolve(payload), separators=(",", ":")).encode()
    response_key = hmac.digest(key, b"kfs-tidb-response-key-v1", "sha256")
    return base64.b64encode(iv + AESGCM(response_key).encrypt(iv, plaintext, aad)).decode("ascii")


def lookup_binding(read: Callable[[], tuple[bytes, str]]) -> str:
    """Check server availability before reading signed bytes, then authenticate before allocation.

    Request size errors propagate unchanged. Only a complete sealed result leaves
    this boundary. Preserve retry eligibility without exposing binding details.
    """
    key = binding_key()
    if key is None:
        raise BindingDisabledError
    raw, signature = read()
    try:
        payload = authenticate_lookup(key, raw, signature)
    except (InvalidBindingSignatureError, ValidationError):
        raise
    except Exception:
        raise BindingAuthorizationUnavailableError from None
    try:
        return sealed_lookup(key, payload)
    except TidbBindingPendingError:
        raise BindingPendingError(allow_create=payload.allow_create) from None
    except VectorSpaceAdmissionUnavailableError:
        raise IndexQuotaUnavailableError from None
    except VectorSpaceAdmissionError:
        raise IndexQuotaExceededError from None
    except Exception:
        raise BindingUnavailableError from None

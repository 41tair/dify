"""Immutable external full-text indexes, routed exclusively by Dify VECTOR_STORE.

SQL in KnowledgeFS supplies the exact authorized published IDs. This bridge
owns indexing and bounded recall. No provider may broaden that supplied scope.
"""

from contextlib import contextmanager, suppress
from typing import TYPE_CHECKING

from services.knowledge_fs.index_contracts import TextPayload, TextPoint, TextResult, VectorStoreUnavailableError
from services.knowledge_fs.search_ids import NATIVE_WINDOW, search_windows
from services.knowledge_fs.text_store_diagnostics import text_backend_stage

if TYPE_CHECKING:
    from collections.abc import Generator
    from typing import Protocol

    from services.knowledge_fs.text_search_deadline import TextSearchDeadline

    class TextClient(Protocol):
        def execute(self, payload: "TextPayload") -> TextResult: ...


@contextmanager
def configured_text_client(
    tenant_id: str, *, allow_create: bool = False, deadline: "TextSearchDeadline | None" = None
) -> "Generator[TextClient]":
    from configs import dify_config
    from services.knowledge_fs.text_store_native import ElasticsearchTextStore, QdrantTextStore, WeaviateTextStore
    from services.knowledge_fs.vector_store import configured_vector_client
    from services.knowledge_fs.vector_store_elasticsearch import ElasticsearchVectorStore
    from services.knowledge_fs.vector_store_weaviate import WeaviateVectorStore

    if dify_config.VECTOR_STORE == "tidb_on_qdrant":
        from services.knowledge_fs.text_store_tidb import TidbTextStore

        store = TidbTextStore.from_tenant(tenant_id, allow_create=allow_create, deadline=deadline)
        try:
            yield store
        except BaseException:
            # Preserve the original provider failure/cancellation if cleanup also fails.
            with suppress(Exception):
                store.close()
            raise
        else:
            with text_backend_stage("close"):
                store.close()
        return
    with configured_vector_client(tenant_id, allow_create=allow_create) as native:
        if isinstance(native, ElasticsearchVectorStore):
            yield ElasticsearchTextStore(native.client)
        elif isinstance(native, WeaviateVectorStore):
            yield WeaviateTextStore(native.client)
        elif dify_config.VECTOR_STORE == "qdrant":
            from qdrant_client import QdrantClient

            if not isinstance(native, QdrantClient):
                raise VectorStoreUnavailableError("Invalid configured full-text backend")
            yield QdrantTextStore(
                native,
                grpc_timeout=min(dify_config.QDRANT_CLIENT_TIMEOUT or 20, 60)
                if dify_config.QDRANT_GRPC_ENABLED
                else None,
            )
        else:
            raise VectorStoreUnavailableError("Configured backend does not support full-text indexes")


def execute_text_request(
    client: "TextClient", payload: TextPayload, deadline: "TextSearchDeadline | None" = None
) -> TextResult:
    """Run a validated operation, retaining per-window checks and order for packed search."""
    # Keep each native request inside its original authorization and result limits.
    # One failed window invalidates the entire response, including earlier hits.
    if len(payload.ids) > NATIVE_WINDOW:
        return {
            "points": [],
            "matches": [],
            "match_batches": [
                _execute_window(client, payload.model_copy(update={"ids": window}))["matches"]
                for window in search_windows(payload.ids, deadline)
            ],
        }
    return _execute_window(client, payload)


def _execute_window(client: "TextClient", payload: TextPayload) -> TextResult:
    """Execute one validated native window. Reject provider failures before merging any hits."""
    with text_backend_stage(payload.operation):
        result = client.execute(payload)
    with text_backend_stage("validate_response"):
        return _validate_text_result(result, payload)


def _validate_text_result(result: TextResult, payload: TextPayload) -> TextResult:
    """Require verified readbacks and uniformly scored or unscored authorized hits."""
    if payload.operation == "get":
        ids: set[str] = set()
        for point in result["points"]:
            parsed = TextPoint.model_validate(point)
            if parsed.id not in payload.ids or parsed.id in ids:
                raise VectorStoreUnavailableError("Unexpected full-text readback")
            ids.add(parsed.id)
    if payload.operation == "search":
        import math

        if len(result["matches"]) > payload.limit:
            raise VectorStoreUnavailableError("Unexpected full-text result count")
        seen: set[str] = set()
        scored = payload.text_format is None or any("score" in match for match in result["matches"])
        for match in result["matches"]:
            if match["id"] not in payload.ids or match["id"] in seen:
                raise VectorStoreUnavailableError("Unexpected full-text match")
            if scored:
                score = match.get("score")
                if not isinstance(score, (int, float)) or isinstance(score, bool) or not math.isfinite(score):
                    raise VectorStoreUnavailableError("Invalid full-text score")
            seen.add(match["id"])
    return result

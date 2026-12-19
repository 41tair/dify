"""HTTP event streams shared by the Console and Service API KnowledgeFS proxies."""

from collections.abc import Iterator
from http import HTTPStatus

from flask import Response
from werkzeug.wsgi import ClosingIterator

from services.knowledge_fs.product_remote import KnowledgeFSRemoteSSEResponse
from services.knowledge_fs.retrieval.contracts import EventStream


def knowledge_fs_stream_response(upstream: EventStream | KnowledgeFSRemoteSSEResponse) -> Response:
    """Forward an admitted stream and close it once, even when abandoned before the first read."""
    headers = dict(upstream.headers)
    if HTTPStatus.OK <= upstream.status_code < HTTPStatus.MULTIPLE_CHOICES:
        headers.setdefault("cache-control", "no-cache")
        headers.setdefault("content-type", "text/event-stream")
        headers.setdefault("x-accel-buffering", "no")

    closed = False

    def release() -> None:
        nonlocal closed
        if not closed:
            closed = True
            upstream.close()

    def generate() -> Iterator[bytes]:
        try:
            yield from upstream.chunks
        finally:
            release()

    return Response(
        ClosingIterator(generate(), release),
        status=upstream.status_code,
        headers=headers,
        direct_passthrough=True,
    )

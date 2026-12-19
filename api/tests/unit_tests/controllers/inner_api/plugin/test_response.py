import json
from collections.abc import Generator

from flask import Flask
from pydantic import BaseModel

from controllers.inner_api.plugin.response import plugin_events, plugin_stream


class _Chunk(BaseModel):
    value: int


class TestPluginEvents:
    def test_convert_to_event_stream_with_generator_and_error(self) -> None:
        def _stream() -> Generator[_Chunk | dict[str, int] | str]:
            yield _Chunk(value=1)
            yield {"x": 2}
            yield "ignored"
            raise RuntimeError("boom")

        chunks = list(plugin_events(_stream()))

        assert len(chunks) == 3
        first = json.loads(chunks[0].decode())
        second = json.loads(chunks[1].decode())
        error = json.loads(chunks[2].decode())
        assert first["data"]["value"] == 1
        assert second["data"]["x"] == 2
        assert error["error"] == "boom"

    def test_convert_to_event_stream_with_non_generator(self) -> None:
        chunks = list(plugin_events({"ok": True}))
        payload = json.loads(chunks[0].decode())
        assert payload["data"] == {"ok": True}
        assert payload["error"] == ""


def test_disconnect_closes_producer_and_preserves_binary_frame(app: Flask) -> None:
    """A client may stop after one frame. Release the producer without consuming the next event."""
    closed = []

    def produce() -> Generator[dict[str, int]]:
        try:
            yield {"value": 1}
            raise AssertionError("unexpected read")
        finally:
            closed.append(True)

    with app.test_request_context("/invoke/llm"):
        response = plugin_stream(produce())
        frame = next(iter(response.response))
        assert isinstance(frame, bytes)
        assert frame[:4] == b"\x0f\x00\x0a\x00"
        assert int.from_bytes(frame[4:8], "little") == len(frame) - 14
        assert json.loads(frame[14:]) == {"data": {"value": 1}, "error": ""}
        response.close()
        assert closed == [True]


def test_disconnect_before_first_frame_closes_open_producer(app: Flask) -> None:
    closed = []

    def produce() -> Generator[dict[str, int]]:
        try:
            yield {"setup": 1}
            raise AssertionError("unexpected read")
        finally:
            closed.append(True)

    producer = produce()
    next(producer)
    with app.test_request_context("/invoke/llm"):
        response = plugin_stream(producer)
        response.close()
        assert closed == [True]

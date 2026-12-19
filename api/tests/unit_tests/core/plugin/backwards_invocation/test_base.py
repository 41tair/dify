import json
from collections.abc import Generator

from pydantic import BaseModel

from core.plugin.backwards_invocation.base import BaseBackwardsInvocation


class _Chunk(BaseModel):
    value: int


class TestBaseBackwardsInvocation:
    def test_convert_to_event_stream_with_generator_and_error(self) -> None:
        def _stream() -> Generator[_Chunk | dict[str, int] | str]:
            yield _Chunk(value=1)
            yield {"x": 2}
            yield "ignored"
            raise RuntimeError("boom")

        chunks = list(BaseBackwardsInvocation.convert_to_event_stream(_stream()))

        assert len(chunks) == 3
        first = json.loads(chunks[0].decode())
        second = json.loads(chunks[1].decode())
        error = json.loads(chunks[2].decode())
        assert first["data"]["value"] == 1
        assert second["data"]["x"] == 2
        assert error["error"] == "boom"

    def test_convert_to_event_stream_with_non_generator(self) -> None:
        chunks = list(BaseBackwardsInvocation.convert_to_event_stream({"ok": True}))
        payload = json.loads(chunks[0].decode())
        assert payload["data"] == {"ok": True}
        assert payload["error"] == ""

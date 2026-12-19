"""Encode the plugin daemon's JSON envelope and length-prefixed byte stream."""

from collections.abc import Generator, Mapping

from flask import Response
from pydantic import BaseModel

from libs.helper import length_prefixed_response


class PluginResponse[T: Mapping | str | bool | int | BaseModel](BaseModel):
    data: T | None = None
    error: str = ""


type PluginOutput = Generator[BaseModel | Mapping | str] | BaseModel | Mapping


def plugin_events(output: PluginOutput) -> Generator[bytes]:
    """Emit one envelope per model or dictionary and a terminal envelope for deferred failures."""
    if isinstance(output, Generator):
        try:
            for chunk in output:
                if isinstance(chunk, BaseModel | dict):
                    yield PluginResponse(data=chunk).model_dump_json().encode()
        except Exception as error:
            yield PluginResponse(error=str(error)).model_dump_json().encode()
        finally:
            output.close()
    else:
        yield PluginResponse(data=output).model_dump_json().encode()


def plugin_stream(output: PluginOutput) -> Response:
    """Frame the prepared result before commit and release the producer on client disconnect."""
    events = plugin_events(output)
    response = length_prefixed_response(0xF, events)
    response.call_on_close(events.close)
    if isinstance(output, Generator):
        # An unstarted event generator never enters its finally block.
        response.call_on_close(output.close)
    return response

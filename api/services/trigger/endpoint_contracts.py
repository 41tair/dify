"""Values exchanged by public plugin callbacks, independent of the web framework."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class TriggerEndpointRequest:
    """Keep the original plugin bytes alongside the fields recorded for draft validation."""

    raw: bytes = field(repr=False)
    method: str
    url: str = field(repr=False)
    headers: tuple[tuple[str, str], ...] = field(repr=False)
    body: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class TriggerEndpointResponse:
    """Preserve binary bodies, missing headers and ordered duplicate fields."""

    status_code: int
    headers: tuple[tuple[str, str], ...] = field(repr=False)
    body: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class TriggerEndpointDispatch:
    """Events and their declarations come from the same plugin package."""

    response: TriggerEndpointResponse
    user_id: str
    events: tuple[str, ...]
    payload: Mapping[str, Any] = field(repr=False)
    event_names: frozenset[str]


class TriggerEndpointError(Exception):
    """A public trigger callback could not be processed."""


class TriggerEndpointLoadError(TriggerEndpointError):
    """A persisted subscription or its provider configuration could not be loaded."""


class TriggerEndpointProviderNotFoundError(TriggerEndpointError):
    """The subscription's plugin provider is no longer available."""


class TriggerEndpointEventNotFoundError(TriggerEndpointError):
    """The plugin dispatched an event absent from its provider declaration."""


class TriggerEndpointDispatchError(TriggerEndpointError):
    """Expose only the plugin's numeric rejection code to the caller."""

    def __init__(self, code: int) -> None:
        """Keep the daemon code for error mapping and discard private diagnostics."""
        super().__init__(code)
        self.code = code

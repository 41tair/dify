"""Builder Console command inputs and live observation contracts."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol
from uuid import NAMESPACE_URL, uuid5

from domain.dify_builder.contract import SessionView
from domain.dify_builder.models import Actor
from domain.dify_builder.progress import ProgressSnapshot


@dataclass(frozen=True)
class CommandSubmission:
    """Admission receipt. Pending work settles on the session stream."""

    command_id: str
    pending: bool
    session: SessionView | None = None


class SessionSubscription(Protocol):
    """The subscription surface used by command streams."""

    def receive(self, timeout: float | None = 0.1) -> bytes | None: ...

    def close(self) -> None: ...


def action_command_id(session_id: str, actor: Actor, client_action_id: str | None) -> str:
    """Use the existing action namespace at both command admission and receipt reads."""

    return (
        str(
            uuid5(NAMESPACE_URL, f"builder-action:{actor.tenant_id}:{actor.account_id}:{session_id}:{client_action_id}")
        )
        if client_action_id
        else ""
    )


@dataclass(frozen=True, slots=True)
class ActionCommand:
    """An untrusted client action identifier becomes a scoped command only at admission."""

    action_id: str
    client_action_id: str | None
    payload: dict
    receipt_snapshot: dict | None
    base_version: int
    base_app_revision: str


@dataclass(frozen=True, slots=True)
class MessageCommand:
    """A validated turn with native upload IDs in the caller's order."""

    text: str
    base_version: int
    client_turn_id: str
    attachments: list[str]


@dataclass(frozen=True, slots=True)
class SessionObservation:
    """The caller owns the live subscription. Missing progress means no newer pending snapshot."""

    view: SessionView
    subscription: SessionSubscription
    initial_progress: ProgressSnapshot | None
    read_view: Callable[[], SessionView]
    conversation_cleared: Callable[[], bool]

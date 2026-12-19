"""Execution slot ownership shared by editor, workflow and published App dispatch."""

from collections.abc import Callable
from typing import Protocol


class GenerationCharge(Protocol):
    def commit(self) -> None: ...
    def refund(self) -> None: ...


class GenerationSlots(Protocol):
    def enter(self, request_id: str) -> str: ...
    def exit(self, request_id: str) -> None: ...


def active_request_limit(app_limit: int | None, *, default: int, maximum: int) -> int:
    """Use the strictest positive configured bound. No positive limit means unlimited."""
    return min((limit for limit in (app_limit or default, maximum) if limit > 0), default=0)


def dispatch_generation[S: GenerationSlots, R](
    *, charge: GenerationCharge, slots: S, request_id: str, streaming: bool, action: Callable[[S, str], R]
) -> R:
    """Dispatch once after entering an execution slot and committing the reservation.

    The returned stream owns its slot. Blocking responses and failed starts release it here exactly once.
    A failed admission or execution attempt requests a refund before releasing the slot.
    """
    handed_off = False
    try:
        request_id = slots.enter(request_id)
        charge.commit()
        result = action(slots, request_id)
        handed_off = streaming
        return result
    except Exception:
        charge.refund()
        raise
    finally:
        if not handed_off:
            slots.exit(request_id)

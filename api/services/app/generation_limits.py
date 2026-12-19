"""Generation quota reservation and ownership of per-app concurrency slots."""

from collections.abc import Callable, Mapping
from typing import Protocol

from services.errors.app import QuotaExceededError
from services.errors.llm import InvokeRateLimitError


class Reservation(Protocol):
    def commit(self) -> None: ...

    def refund(self) -> None: ...


class AppSlots(Protocol):
    def gen_request_key(self) -> str: ...

    def enter(self, request_id: str) -> str: ...

    def exit(self, request_id: str) -> None: ...


def active_request_limit(app_limit: int | None, *, default: int, maximum: int) -> int:
    """Use the configured default for an unset or zero app limit. Zero means no positive cap applies."""
    return min((limit for limit in (app_limit or default, maximum) if limit > 0), default=0)


def run_with_generation_limits[Slots: AppSlots, Result](
    *,
    tenant_id: str,
    reserve: Callable[[], Reservation],
    limiter: Callable[[], Slots],
    streaming: bool,
    action: Callable[[Slots, str], Result],
) -> Result:
    """Dispatch once after reservation and admission. Only a live stream takes ownership of the slot.

    The action must return a response mapping or a stream that releases the slot on close.
    Before handoff, admission and execution failures refund the reservation.
    An unsuccessful claim owns no slot and must not attempt to delete a candidate key.
    """
    try:
        charge = reserve()
    except QuotaExceededError as error:
        raise InvokeRateLimitError(f"Workflow execution quota limit reached for tenant {tenant_id}") from error

    try:
        slots = limiter()
        request_id = slots.enter(slots.gen_request_key())
    except BaseException:
        charge.refund()
        raise

    handed_off = False
    try:
        charge.commit()
        response = action(slots, request_id)
        handed_off = streaming and not isinstance(response, Mapping)
        return response
    except BaseException:
        charge.refund()
        raise
    finally:
        if not handed_off:
            slots.exit(request_id)

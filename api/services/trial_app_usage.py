"""Reserve one trial across generation or audio inspection, without retaining a transaction."""

import logging
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Protocol

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class TrialReservation:
    """A successful request with no generated result can relinquish its trial."""

    cancelled: bool = False

    def cancel(self) -> None:
        """Request a single refund when the caller exits successfully without producing a result."""
        self.cancelled = True


class TrialCounter(Protocol):
    def charge(self, *, app_id: str, account_id: str) -> None:
        """Atomically recheck the listing and quota, commit one charge and release all locks or fail."""
        ...

    def refund(self, *, app_id: str, account_id: str) -> None:
        """Undo one charge in a new transaction, restoring first-use eligibility when the count reaches zero."""
        ...


@dataclass(frozen=True, slots=True)
class TrialAppUsage:
    counter: TrialCounter

    @contextmanager
    def reserve(self, *, app_id: str, account_id: str) -> Generator[TrialReservation]:
        """Charge before execution, refund a failed operation or empty result, and keep successful streams charged.

        A failed refund must not replace a provider exception. Without an existing error, surface refund failures.
        """
        self.counter.charge(app_id=app_id, account_id=account_id)
        reservation = TrialReservation()
        try:
            yield reservation
        except BaseException:
            try:
                self.counter.refund(app_id=app_id, account_id=account_id)
            except Exception as exc:
                # The exception chain can include private provider diagnostics.
                logger.log(
                    logging.ERROR,
                    "Trial quota refund failed (%s)",
                    type(exc).__name__,
                    extra={"attributes": {"app_id": app_id, "account_id": account_id}},
                )
            raise
        if reservation.cancelled:
            self.counter.refund(app_id=app_id, account_id=account_id)

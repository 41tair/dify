"""Ownership and cleanup around the generation dispatch boundary."""

from dataclasses import dataclass, field
from typing import Never, override

import pytest

from domain.model_runtime.errors import AppInvokeQuotaExceededError
from libs.generation_stream import RateLimitGenerator
from services.app.generation_limits import active_request_limit, run_with_generation_limits


@pytest.mark.parametrize(
    ("app_limit", "default", "maximum", "expected"),
    [
        (0, 0, 0, 0),
        (None, 15, 0, 15),
        (0, 15, 20, 15),
        (0, 0, 10, 10),
        (5, 0, 0, 5),
        (5, 0, 20, 5),
        (20, 0, 5, 5),
    ],
)
def test_strictest_positive_limit(app_limit: int | None, default: int, maximum: int, expected: int) -> None:
    assert active_request_limit(app_limit, default=default, maximum=maximum) == expected


@dataclass
class Charge:
    commits: int = 0
    refunds: int = 0

    def commit(self) -> None:
        self.commits += 1

    def refund(self) -> None:
        self.refunds += 1


@dataclass
class Slots:
    released: list[str] = field(default_factory=list)

    def gen_request_key(self) -> str:
        return "candidate"

    def enter(self, request_id: str) -> str:
        assert request_id == "candidate"
        return "admitted"

    def exit(self, request_id: str) -> None:
        self.released.append(request_id)


def test_limiter_setup_failure_releases_reservation() -> None:
    charge = Charge()

    def unavailable() -> Slots:
        raise ConnectionError("redis unavailable")

    def unexpected_dispatch(_slots: Slots, _request_id: str) -> Never:
        pytest.fail("admission failed before dispatch")

    with pytest.raises(ConnectionError, match="redis unavailable"):
        run_with_generation_limits(
            tenant_id="workspace",
            reserve=lambda: charge,
            limiter=unavailable,
            streaming=True,
            action=unexpected_dispatch,
        )

    assert charge == Charge(refunds=1)


@pytest.mark.parametrize("streaming", [False, True])
def test_immediate_response_releases_slot_even_for_streaming_request(streaming: bool) -> None:
    charge, slots = Charge(), Slots()
    result = run_with_generation_limits(
        tenant_id="workspace",
        reserve=lambda: charge,
        limiter=lambda: slots,
        streaming=streaming,
        action=lambda *_: {"ok": True},
    )
    assert result == {"ok": True}
    assert charge == Charge(commits=1)
    assert slots.released == ["admitted"]


def test_live_response_owns_slot_until_closed() -> None:
    charge, slots = Charge(), Slots()
    result = run_with_generation_limits(
        tenant_id="workspace",
        reserve=lambda: charge,
        limiter=lambda: slots,
        streaming=True,
        action=lambda limiter, key: RateLimitGenerator(limiter, iter(["chunk"]), key),
    )
    assert slots.released == []
    assert next(result) == "chunk"
    result.close()
    result.close()
    assert slots.released == ["admitted"]
    assert charge == Charge(commits=1)


def test_failed_claim_refunds_without_releasing_an_unowned_slot() -> None:
    class FullSlots(Slots):
        @override
        def enter(self, request_id: str) -> str:
            assert request_id == "candidate"
            raise AppInvokeQuotaExceededError("full")

    charge, slots = Charge(), FullSlots()

    def unexpected_dispatch(_slots: Slots, _request_id: str) -> Never:
        pytest.fail("a failed claim must stop dispatch")

    with pytest.raises(AppInvokeQuotaExceededError, match="full"):
        run_with_generation_limits(
            tenant_id="workspace",
            reserve=lambda: charge,
            limiter=lambda: slots,
            streaming=False,
            action=unexpected_dispatch,
        )
    assert charge == Charge(refunds=1)
    assert slots.released == []

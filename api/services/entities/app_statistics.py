"""Detached app and workflow monitoring rows for Console statistics."""

from decimal import Decimal
from typing import NamedTuple, TypedDict


class DailyMessageStatisticRecord(NamedTuple):
    date: str
    message_count: int


class DailyConversationStatisticRecord(NamedTuple):
    date: str
    conversation_count: int


class DailyTerminalStatisticRecord(NamedTuple):
    date: str
    terminal_count: int


class DailyTokenCostStatisticRecord(NamedTuple):
    date: str
    token_count: int | None
    total_price: Decimal | None
    currency: str | None


class AverageSessionInteractionStatisticRecord(NamedTuple):
    date: str
    interactions: float


class UserSatisfactionRateStatisticRecord(NamedTuple):
    date: str
    rate: float


class AverageResponseTimeStatisticRecord(NamedTuple):
    date: str
    latency: float


class TokensPerSecondStatisticRecord(NamedTuple):
    date: str
    tps: float


class DailyRunsStats(TypedDict):
    date: str
    runs: int


class DailyTerminalsStats(TypedDict):
    date: str
    terminal_count: int


class DailyTokenCostStats(TypedDict):
    date: str
    token_count: int


class AverageInteractionStats(TypedDict):
    date: str
    interactions: float

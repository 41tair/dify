"""Admit Console monitoring reads and interpret request dates in the account timezone."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum, auto
from typing import Protocol, TypedDict
from zoneinfo import ZoneInfoNotFoundError

from enums.app import AppMode
from enums.invocation import WorkflowRunTriggeredFrom
from libs.datetime_utils import parse_time_range
from machinery.context import RequestContext
from services.account_errors import AccountNotFoundError
from services.app.console_admission import CHAT_MODES, ConsoleAppAdmission
from services.entities.account_entities import AccountSnapshot
from services.entities.app_statistics import (
    AverageInteractionStats,
    AverageResponseTimeStatisticRecord,
    AverageSessionInteractionStatisticRecord,
    DailyConversationStatisticRecord,
    DailyMessageStatisticRecord,
    DailyRunsStats,
    DailyTerminalsStats,
    DailyTerminalStatisticRecord,
    DailyTokenCostStatisticRecord,
    DailyTokenCostStats,
    TokensPerSecondStatisticRecord,
    UserSatisfactionRateStatisticRecord,
)


class Statistic(StrEnum):
    """Console metrics. Workflow traffic is distinct from application messages."""

    DAILY_MESSAGES = auto()
    DAILY_CONVERSATIONS = auto()
    DAILY_TERMINALS = auto()
    DAILY_TOKEN_COSTS = auto()
    AVERAGE_SESSION_INTERACTIONS = auto()
    USER_SATISFACTION_RATES = auto()
    AVERAGE_RESPONSE_TIMES = auto()
    TOKENS_PER_SECOND = auto()
    WORKFLOW_DAILY_RUNS = auto()
    WORKFLOW_DAILY_TERMINALS = auto()
    WORKFLOW_DAILY_TOKEN_COSTS = auto()
    WORKFLOW_AVERAGE_APP_INTERACTIONS = auto()


class InvalidStatisticRangeError(ValueError):
    """A local date bound is invalid or the requested interval is reversed."""


_MODES = {
    Statistic.AVERAGE_SESSION_INTERACTIONS: CHAT_MODES,
    Statistic.AVERAGE_RESPONSE_TIMES: (AppMode.COMPLETION,),
    Statistic.WORKFLOW_AVERAGE_APP_INTERACTIONS: (AppMode.WORKFLOW,),
}


class _Bounds(TypedDict):
    tenant_id: str
    app_id: str
    start_date: datetime | None
    end_date: datetime | None
    timezone: str


class AppStatisticQuery(Protocol):
    """Read detached rows for one admitted app, excluding debugger traffic and foreign workspaces."""

    def get_daily_messages(
        self,
        *,
        tenant_id: str,
        app_id: str,
        start_date: datetime | None,
        end_date: datetime | None,
        timezone: str,
    ) -> Sequence[DailyMessageStatisticRecord]: ...

    def get_daily_conversations(
        self,
        *,
        tenant_id: str,
        app_id: str,
        start_date: datetime | None,
        end_date: datetime | None,
        timezone: str,
    ) -> Sequence[DailyConversationStatisticRecord]: ...

    def get_daily_terminals(
        self,
        *,
        tenant_id: str,
        app_id: str,
        start_date: datetime | None,
        end_date: datetime | None,
        timezone: str,
    ) -> Sequence[DailyTerminalStatisticRecord]: ...

    def get_daily_token_costs(
        self,
        *,
        tenant_id: str,
        app_id: str,
        start_date: datetime | None,
        end_date: datetime | None,
        timezone: str,
    ) -> Sequence[DailyTokenCostStatisticRecord]: ...

    def get_average_session_interactions(
        self,
        *,
        tenant_id: str,
        app_id: str,
        start_date: datetime | None,
        end_date: datetime | None,
        timezone: str,
    ) -> Sequence[AverageSessionInteractionStatisticRecord]: ...

    def get_user_satisfaction_rates(
        self,
        *,
        tenant_id: str,
        app_id: str,
        start_date: datetime | None,
        end_date: datetime | None,
        timezone: str,
    ) -> Sequence[UserSatisfactionRateStatisticRecord]: ...

    def get_average_response_times(
        self,
        *,
        tenant_id: str,
        app_id: str,
        start_date: datetime | None,
        end_date: datetime | None,
        timezone: str,
    ) -> Sequence[AverageResponseTimeStatisticRecord]: ...

    def get_tokens_per_second(
        self,
        *,
        tenant_id: str,
        app_id: str,
        start_date: datetime | None,
        end_date: datetime | None,
        timezone: str,
    ) -> Sequence[TokensPerSecondStatisticRecord]: ...


class WorkflowStatisticQuery(Protocol):
    """Aggregate only the selected trigger source within the admitted tenant and app."""

    def get_daily_runs_statistics(
        self,
        *,
        tenant_id: str,
        app_id: str,
        triggered_from: str,
        start_date: datetime | None,
        end_date: datetime | None,
        timezone: str,
    ) -> list[DailyRunsStats]: ...

    def get_daily_terminals_statistics(
        self,
        *,
        tenant_id: str,
        app_id: str,
        triggered_from: str,
        start_date: datetime | None,
        end_date: datetime | None,
        timezone: str,
    ) -> list[DailyTerminalsStats]: ...

    def get_daily_token_cost_statistics(
        self,
        *,
        tenant_id: str,
        app_id: str,
        triggered_from: str,
        start_date: datetime | None,
        end_date: datetime | None,
        timezone: str,
    ) -> list[DailyTokenCostStats]: ...

    def get_average_app_interaction_statistics(
        self,
        *,
        tenant_id: str,
        app_id: str,
        triggered_from: str,
        start_date: datetime | None,
        end_date: datetime | None,
        timezone: str,
    ) -> list[AverageInteractionStats]: ...


@dataclass(frozen=True, slots=True)
class StatisticQueryService:
    admission: ConsoleAppAdmission
    get_account: Callable[[str], AccountSnapshot | None]
    messages: AppStatisticQuery
    workflows: WorkflowStatisticQuery

    def query(
        self, context: RequestContext, app_id: str, *, metric: Statistic, start: str | None, end: str | None
    ) -> Sequence[object]:
        """After route authorization, hide unavailable apps and unsupported modes before parsing dates.

        Return account-local daily rows, using UTC for accounts without a timezone. Reject a vanished
        account or an invalid configured timezone before any aggregation.
        """
        app = self.admission.require_app(context, app_id, modes=_MODES.get(metric))
        account = self.get_account(context.account_id)
        if account is None:
            raise AccountNotFoundError
        timezone = account.timezone or "UTC"
        try:
            start_date, end_date = parse_time_range(start, end, timezone)
        except ZoneInfoNotFoundError as error:
            raise InvalidStatisticRangeError("Invalid account timezone") from error
        except ValueError as error:
            raise InvalidStatisticRangeError(str(error)) from error
        bounds = _Bounds(
            tenant_id=app.tenant_id,
            app_id=app.app_id,
            start_date=start_date,
            end_date=end_date,
            timezone=timezone,
        )
        match metric:
            case Statistic.DAILY_MESSAGES:
                return self.messages.get_daily_messages(**bounds)
            case Statistic.DAILY_CONVERSATIONS:
                return self.messages.get_daily_conversations(**bounds)
            case Statistic.DAILY_TERMINALS:
                return self.messages.get_daily_terminals(**bounds)
            case Statistic.DAILY_TOKEN_COSTS:
                return self.messages.get_daily_token_costs(**bounds)
            case Statistic.AVERAGE_SESSION_INTERACTIONS:
                return self.messages.get_average_session_interactions(**bounds)
            case Statistic.USER_SATISFACTION_RATES:
                return self.messages.get_user_satisfaction_rates(**bounds)
            case Statistic.AVERAGE_RESPONSE_TIMES:
                return self.messages.get_average_response_times(**bounds)
            case Statistic.TOKENS_PER_SECOND:
                return self.messages.get_tokens_per_second(**bounds)
            case Statistic.WORKFLOW_DAILY_RUNS:
                return self.workflows.get_daily_runs_statistics(
                    triggered_from=WorkflowRunTriggeredFrom.APP_RUN, **bounds
                )
            case Statistic.WORKFLOW_DAILY_TERMINALS:
                return self.workflows.get_daily_terminals_statistics(
                    triggered_from=WorkflowRunTriggeredFrom.APP_RUN, **bounds
                )
            case Statistic.WORKFLOW_DAILY_TOKEN_COSTS:
                return self.workflows.get_daily_token_cost_statistics(
                    triggered_from=WorkflowRunTriggeredFrom.APP_RUN, **bounds
                )
            case Statistic.WORKFLOW_AVERAGE_APP_INTERACTIONS:
                return self.workflows.get_average_app_interaction_statistics(
                    triggered_from=WorkflowRunTriggeredFrom.APP_RUN, **bounds
                )

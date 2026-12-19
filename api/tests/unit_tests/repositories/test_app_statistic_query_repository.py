from datetime import UTC, datetime
from decimal import Decimal
from typing import cast, override

import pytest
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session, sessionmaker

from models.enums import ConversationFromSource, FeedbackFromSource, FeedbackRating
from models.model import MessageFeedback
from repositories import app_statistic_query_repository as repository_module
from repositories.app_statistic_query_repository import AppStatisticQueryRepository
from runtime_contracts.generation import InvokeFrom
from services.entities.app_statistics import (
    AverageResponseTimeStatisticRecord,
    AverageSessionInteractionStatisticRecord,
    DailyConversationStatisticRecord,
    DailyMessageStatisticRecord,
    DailyTerminalStatisticRecord,
    DailyTokenCostStatisticRecord,
    TokensPerSecondStatisticRecord,
    UserSatisfactionRateStatisticRecord,
)
from tests.helpers.unit.model_factories import make_app, make_message


class _RecordingRepository(AppStatisticQueryRepository):
    def __init__(self) -> None:
        super().__init__(session_factory=cast(sessionmaker[Session], object()))
        self.rows: tuple[RowMapping, ...] = ()
        self.calls: list[tuple[str, dict[str, object]]] = []

    @override
    def _execute(self, sql_query: str, parameters: dict[str, object]) -> tuple[RowMapping, ...]:
        self.calls.append((sql_query, parameters.copy()))
        return self.rows


def _row(**values: object) -> RowMapping:
    return cast(RowMapping, values)


def test_app_statistic_repository_maps_results_and_preserves_query_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(repository_module, "convert_datetime_to_date", lambda field: field)
    repository = _RecordingRepository()
    start_date = datetime(2024, 1, 1, tzinfo=UTC)
    end_date = datetime(2024, 1, 2, tzinfo=UTC)

    repository.rows = (_row(date="2024-01-01", message_count=2),)
    assert repository.get_daily_messages(
        tenant_id="workspace-1",
        app_id="app-1",
        start_date=start_date,
        end_date=end_date,
        timezone="Asia/Shanghai",
    ) == (DailyMessageStatisticRecord(date="2024-01-01", message_count=2),)

    repository.rows = (_row(date="2024-01-01", conversation_count=3),)
    assert repository.get_daily_conversations(
        tenant_id="workspace-1",
        app_id="app-1",
        start_date=start_date,
        end_date=end_date,
        timezone="Asia/Shanghai",
    ) == (DailyConversationStatisticRecord(date="2024-01-01", conversation_count=3),)

    repository.rows = (_row(date="2024-01-01", terminal_count=4),)
    assert repository.get_daily_terminals(
        tenant_id="workspace-1",
        app_id="app-1",
        start_date=start_date,
        end_date=end_date,
        timezone="Asia/Shanghai",
    ) == (DailyTerminalStatisticRecord(date="2024-01-01", terminal_count=4),)

    repository.rows = (_row(date="2024-01-01", token_count=Decimal(5), total_price=Decimal("0.25")),)
    assert repository.get_daily_token_costs(
        tenant_id="workspace-1",
        app_id="app-1",
        start_date=start_date,
        end_date=end_date,
        timezone="Asia/Shanghai",
    ) == (
        DailyTokenCostStatisticRecord(
            date="2024-01-01",
            token_count=5,
            total_price=Decimal("0.25"),
            currency="USD",
        ),
    )

    repository.rows = (_row(date="2024-01-01", interactions=Decimal("2.345")),)
    assert repository.get_average_session_interactions(
        tenant_id="workspace-1",
        app_id="app-1",
        start_date=start_date,
        end_date=end_date,
        timezone="Asia/Shanghai",
    ) == (AverageSessionInteractionStatisticRecord(date="2024-01-01", interactions=2.34),)

    repository.rows = (_row(date="2024-01-01", message_count=10, feedback_count=1),)
    assert repository.get_user_satisfaction_rates(
        tenant_id="workspace-1",
        app_id="app-1",
        start_date=start_date,
        end_date=end_date,
        timezone="Asia/Shanghai",
    ) == (UserSatisfactionRateStatisticRecord(date="2024-01-01", rate=100.0),)

    repository.rows = (_row(date="2024-01-01", latency=1.234),)
    assert repository.get_average_response_times(
        tenant_id="workspace-1",
        app_id="app-1",
        start_date=start_date,
        end_date=end_date,
        timezone="Asia/Shanghai",
    ) == (AverageResponseTimeStatisticRecord(date="2024-01-01", latency=1234.0),)

    repository.rows = (_row(date="2024-01-01", tokens_per_second=15.55555),)
    assert repository.get_tokens_per_second(
        tenant_id="workspace-1",
        app_id="app-1",
        start_date=start_date,
        end_date=end_date,
        timezone="Asia/Shanghai",
    ) == (TokensPerSecondStatisticRecord(date="2024-01-01", tps=15.5556),)

    assert len(repository.calls) == 8
    for sql_query, parameters in repository.calls:
        assert "FROM apps WHERE id = :app_id AND tenant_id = :tenant_id" in sql_query
        assert "created_at >= :start_date" in sql_query
        assert "created_at < :end_date" in sql_query
        assert parameters == {
            "tz": "Asia/Shanghai",
            "tenant_id": "workspace-1",
            "app_id": "app-1",
            "excluded_invoke_from": InvokeFrom.DEBUGGER,
            "start_date": start_date,
            "end_date": end_date,
        }


def test_daily_messages_omit_time_range_when_not_provided(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(repository_module, "convert_datetime_to_date", lambda field: field)
    repository = _RecordingRepository()

    assert (
        repository.get_daily_messages(
            tenant_id="workspace-1",
            app_id="app-1",
            start_date=None,
            end_date=None,
            timezone="Asia/Shanghai",
        )
        == ()
    )

    sql_query, parameters = repository.calls[0]
    assert ":start_date" not in sql_query
    assert ":end_date" not in sql_query
    assert parameters == {
        "tz": "Asia/Shanghai",
        "tenant_id": "workspace-1",
        "app_id": "app-1",
        "excluded_invoke_from": InvokeFrom.DEBUGGER,
    }


def test_message_statistics_recheck_app_ownership_and_exclude_debugger(
    sqlite_session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only adapt the date expression for SQLite. Keep ownership and traffic filtering in real SQL."""
    monkeypatch.setattr(repository_module, "convert_datetime_to_date", lambda field: f"date({field})")
    with sqlite_session_factory.begin() as session:
        session.add(make_app())
        for channel in (InvokeFrom.WEB_APP, InvokeFrom.DEBUGGER):
            session.add(
                make_message(
                    message_id=channel.value,
                    query="test",
                    message=[],
                    answer="yes",
                    from_source=ConversationFromSource.API,
                    invoke_from=channel.value,
                    created_at=datetime(2024, 1, 1, tzinfo=UTC),
                )
            )
    repository = AppStatisticQueryRepository(session_factory=sqlite_session_factory)

    def read(tenant_id: str) -> tuple[DailyMessageStatisticRecord, ...]:
        return repository.get_daily_messages(
            tenant_id=tenant_id, app_id="app-1", start_date=None, end_date=None, timezone="UTC"
        )

    assert read("tenant-1") == (DailyMessageStatisticRecord("2024-01-01", 1),)
    assert read("foreign-workspace") == ()


def test_satisfaction_counts_each_message_once_and_excludes_foreign_feedback(
    sqlite_session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two likes on one message and a mismatched app's like on the other yield one of two liked messages."""
    monkeypatch.setattr(repository_module, "convert_datetime_to_date", lambda field: f"date({field})")
    with sqlite_session_factory.begin() as session:
        session.add(make_app())
        for message_id in ("first", "second"):
            session.add(
                make_message(
                    message_id=message_id,
                    query="test",
                    message=[],
                    answer="yes",
                    from_source=ConversationFromSource.API,
                    invoke_from=InvokeFrom.WEB_APP,
                    created_at=datetime(2024, 1, 1, tzinfo=UTC),
                )
            )
        for app_id, message_id, source in (
            ("app-1", "first", FeedbackFromSource.USER),
            ("app-1", "first", FeedbackFromSource.ADMIN),
            ("other", "second", FeedbackFromSource.ADMIN),
        ):
            session.add(
                MessageFeedback(
                    app_id=app_id,
                    message_id=message_id,
                    conversation_id="conversation-1",
                    rating=FeedbackRating.LIKE,
                    from_source=source,
                )
            )
    result = AppStatisticQueryRepository(session_factory=sqlite_session_factory).get_user_satisfaction_rates(
        tenant_id="tenant-1", app_id="app-1", start_date=None, end_date=None, timezone="UTC"
    )
    assert result == (UserSatisfactionRateStatisticRecord("2024-01-01", 500.0),)

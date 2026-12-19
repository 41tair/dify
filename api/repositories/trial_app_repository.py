"""Query trial app eligibility and record account usage in independent sessions."""

from collections.abc import Sequence, Set
from typing import override

from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.orm import Session, sessionmaker

from models.agent import APP_BACKED_AGENT_SOURCES, Agent, AgentConfigSnapshot, AgentScope, AgentStatus
from models.model import AccountTrialAppRecord, App, AppMode, TrialApp
from repositories.agent.publish_visibility import workflow_callable_active_snapshot_filter
from services.entities.explore import (
    TrialAppAccessSnapshot,
    TrialAppRef,
    TrialAppUnavailableError,
    TrialAppUsageLimitExceededError,
)
from services.recommended_app_query_service import TrialAppQuery
from services.trial_app_access_service import TrialAppAccessQuery


class TrialAppRepository(TrialAppQuery, TrialAppAccessQuery):
    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory: sessionmaker[Session] = session_factory

    @override
    def existing_ids(self, app_ids: Sequence[str]) -> Set[str]:
        if not app_ids:
            return frozenset()

        runnable_agent_exists = (
            select(Agent.id)
            .join(
                AgentConfigSnapshot,
                and_(
                    AgentConfigSnapshot.tenant_id == Agent.tenant_id,
                    AgentConfigSnapshot.agent_id == Agent.id,
                    AgentConfigSnapshot.id == Agent.active_config_snapshot_id,
                ),
            )
            .where(
                Agent.tenant_id == App.tenant_id,
                Agent.status == AgentStatus.ACTIVE,
                or_(
                    and_(
                        Agent.app_id == App.id,
                        Agent.scope == AgentScope.ROSTER,
                        Agent.source.in_(APP_BACKED_AGENT_SOURCES),
                    ),
                    Agent.backing_app_id == App.id,
                ),
                workflow_callable_active_snapshot_filter(),
            )
            .correlate(App)
            .exists()
        )
        query = (
            select(TrialApp.app_id)
            .outerjoin(App, App.id == TrialApp.app_id)
            .where(
                TrialApp.app_id.in_(app_ids),
                or_(App.id.is_(None), App.mode != AppMode.AGENT, runnable_agent_exists),
            )
        )
        with self._session_factory() as session:
            return frozenset(session.scalars(query).all())

    @override
    def resolve(self, *, app_id: str, account_id: str) -> TrialAppAccessSnapshot | None:
        with self._session_factory() as session:
            row = session.execute(
                select(App.id, App.tenant_id, App.mode, TrialApp.trial_limit, AccountTrialAppRecord.count)
                .select_from(TrialApp)
                .join(App, App.id == TrialApp.app_id)
                .outerjoin(
                    AccountTrialAppRecord,
                    and_(
                        AccountTrialAppRecord.app_id == App.id,
                        AccountTrialAppRecord.account_id == account_id,
                    ),
                )
                .where(TrialApp.app_id == app_id)
            ).one_or_none()
            if row is None:
                return None

            resolved_app_id, tenant_id, app_mode, trial_limit, used_count = row
            return TrialAppAccessSnapshot(
                app=TrialAppRef(app_id=resolved_app_id, tenant_id=tenant_id, app_mode=app_mode),
                trial_limit=trial_limit,
                used_count=used_count,
            )

    def charge(self, *, app_id: str, account_id: str) -> None:
        """Lock the listing and commit one charge before provider I/O, rejecting missing or exhausted trials.

        The conditional increment takes SQLite's writer lock before checking for a missing counter.
        An unrecorded first use is allowed even when the configured limit is zero.
        """
        usage = AccountTrialAppRecord
        owner = (usage.app_id == app_id, usage.account_id == account_id)
        with self._session_factory.begin() as session:
            limit = session.scalar(select(TrialApp.trial_limit).where(TrialApp.app_id == app_id).with_for_update())
            if limit is None:
                raise TrialAppUnavailableError()
            connection = session.connection()
            result = connection.execute(update(usage).where(*owner, usage.count < limit).values(count=usage.count + 1))
            if not result.rowcount:
                if session.scalar(select(usage.id).where(*owner).with_for_update()) is not None:
                    raise TrialAppUsageLimitExceededError()
                session.add(AccountTrialAppRecord(app_id=app_id, account_id=account_id, count=1))

    def refund(self, *, app_id: str, account_id: str) -> None:
        """Reverse one committed charge for this account and app without undoing overlapping successes."""
        usage = AccountTrialAppRecord
        owner = (usage.app_id == app_id, usage.account_id == account_id)
        # Preserve concurrent successes and restore the first-use allowance.
        with self._session_factory.begin() as session:
            connection = session.connection()
            connection.execute(update(usage).where(*owner, usage.count > 0).values(count=usage.count - 1))
            connection.execute(delete(usage).where(*owner, usage.count == 0))

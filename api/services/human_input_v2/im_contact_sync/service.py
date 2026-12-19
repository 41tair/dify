"""Transport-neutral commands and queries for manual IM directory sync."""

from __future__ import annotations

import logging
from collections.abc import Callable

from pydantic import NaiveDatetime

from domain.human_input_v2.entities import IMSyncResultType, IMSyncRunStatus
from domain.human_input_v2.im_integration import (
    ActiveRunDecisionKind,
    IMSyncRun,
    SynchronizedIMIdentityPage,
    SyncResultPage,
)
from domain.human_input_v2.im_integration.sync_records import AccountIMSyncInitiator, IMSyncInitiator
from domain.human_input_v2.values import DirectoryScope, IMSyncRunId
from libs.datetime_utils import naive_utc_now
from libs.uuid_utils import uuidv7
from services.account_ports import AccountSnapshotQuery
from services.human_input_v2.im_contact_sync.contracts import IMSyncRunDispatcher, IMSyncRunSummary, IMSyncStore
from services.human_input_v2.im_contact_sync.errors import (
    IMSyncDispatchUnavailableError,
    IMSyncRevisionChangedError,
    IMSyncRunNotFoundError,
)

logger = logging.getLogger(__name__)


class IMSyncService:
    """Dispatch only committed runs and resolve the current initiator name outside the write."""

    def __init__(
        self,
        store: IMSyncStore,
        dispatcher: IMSyncRunDispatcher,
        *,
        account_query: AccountSnapshotQuery,
        clock: Callable[[], NaiveDatetime] = naive_utc_now,
        run_id_factory: Callable[[], IMSyncRunId] = lambda: IMSyncRunId(str(uuidv7())),
    ) -> None:
        """Inject persistence, dispatch and account lookup without starting work."""
        self._store = store
        self._dispatcher = dispatcher
        self._account_query = account_query
        self._clock = clock
        self._run_id_factory = run_id_factory

    def create_or_get_active_run(
        self,
        owner_scope: DirectoryScope,
        started_by: IMSyncInitiator,
    ) -> IMSyncRunSummary:
        """Create or reuse a run from one authenticated initiating identity.

        CE/SaaS supplies an Account ID; EE supplies a sys_users.id. Reusing an
        active run preserves its original initiator. Commit precedes dispatch;
        dispatch failure leaves the queued run available for retry. The returned
        display name is resolved from the Account after persistence, never stored.
        """
        decision = self._store.create_or_get_active_run(
            owner_scope, started_by, run_id=self._run_id_factory(), now=self._clock()
        )
        if decision.kind is ActiveRunDecisionKind.STALE_REVISION:
            raise IMSyncRevisionChangedError("IM Channel revision changed during sync run creation")
        if decision.run is None:
            raise RuntimeError("active run decision is missing its run")
        if decision.run.status is IMSyncRunStatus.QUEUED:
            try:
                self._dispatcher(decision.run.id, owner_scope)
            except Exception as error:
                logger.exception("Failed to dispatch IM Contact sync run, sync_run_id=%s", decision.run.id)
                raise IMSyncDispatchUnavailableError(
                    "IM synchronization dispatch is temporarily unavailable"
                ) from error
        return self._summarize_run(decision.run)

    def get_latest_run(self, owner_scope: DirectoryScope) -> IMSyncRunSummary:
        """Read the current Channel's latest run and resolve its Account name."""
        return self._summarize_run(self._load_latest_run(owner_scope))

    def _load_latest_run(self, owner_scope: DirectoryScope) -> IMSyncRun:
        """Load the current Channel's latest run or raise the existing not-found error."""
        run = self._store.latest(owner_scope)
        if run is None:
            raise IMSyncRunNotFoundError("IM Channel has no synchronization run")
        return run

    def list_latest_results(
        self,
        owner_scope: DirectoryScope,
        result_type: IMSyncResultType,
        *,
        page: int,
        limit: int,
    ) -> SyncResultPage:
        """Resolve the latest run or raise not-found before reading the requested result bucket."""
        latest_run = self._load_latest_run(owner_scope)
        return self._store.results(owner_scope, latest_run.id, result_type, page=page, limit=limit)

    def search_identities(
        self,
        owner_scope: DirectoryScope,
        *,
        keyword: str | None,
        page: int,
        limit: int,
    ) -> SynchronizedIMIdentityPage:
        """Return safe identities for the admitted directory, failing if no channel exists."""
        return self._store.search_identities(owner_scope, keyword=keyword, page=page, limit=limit)

    def load_run(self, sync_run_id: IMSyncRunId) -> IMSyncRun | None:
        """Load the worker's persisted execution or None after deletion."""
        return self._store.load_run(sync_run_id)

    def _summarize_run(self, run: IMSyncRun) -> IMSyncRunSummary:
        """Resolve only Account initiators; EE names stay empty."""
        if not isinstance(run.started_by, AccountIMSyncInitiator):
            return IMSyncRunSummary(run, "")
        account = self._account_query.get(str(run.started_by.account_id))
        return IMSyncRunSummary(run, account.name if account is not None else "")

"""Application ports and result values for manual IM directory sync."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from pydantic import NaiveDatetime

from domain.human_input_v2.entities import IMSyncResultType
from domain.human_input_v2.im_integration import (
    ActiveRunDecision,
    IMSyncRun,
    SynchronizedIMIdentityPage,
    SyncResultPage,
)
from domain.human_input_v2.im_integration.sync_records import IMSyncInitiator
from domain.human_input_v2.values import DirectoryScope, IMSyncRunId

type IMSyncRunDispatcher = Callable[[IMSyncRunId, DirectoryScope], None]


class IMSyncStore(Protocol):
    """Channel-bound control plane. Missing channels raise IMChannelNotConfiguredError.

    A channel lock and revision check serialize run creation. Return only after commit,
    so dispatch failures leave a durable queued run. Reads never expose a session.
    """

    def create_or_get_active_run(
        self, owner_scope: DirectoryScope, started_by: IMSyncInitiator, *, run_id: IMSyncRunId, now: NaiveDatetime
    ) -> ActiveRunDecision: ...
    def latest(self, owner_scope: DirectoryScope) -> IMSyncRun | None: ...
    def results(
        self, owner_scope: DirectoryScope, run_id: IMSyncRunId, result_type: IMSyncResultType, *, page: int, limit: int
    ) -> SyncResultPage: ...
    def search_identities(
        self, owner_scope: DirectoryScope, *, keyword: str | None, page: int, limit: int
    ) -> SynchronizedIMIdentityPage: ...
    def load_run(self, sync_run_id: IMSyncRunId) -> IMSyncRun | None:
        """Load a trusted worker run ID, returning None after removal."""
        ...


@dataclass(frozen=True, slots=True)
class IMSyncRunSummary:
    """A persisted run with its currently resolvable Dify Account name.

    The name is empty for EE sys_users and deleted Accounts. CE/SaaS never
    resolves EE administrator identities.
    """

    run: IMSyncRun
    initiator_display_name: str

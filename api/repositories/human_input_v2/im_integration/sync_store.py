"""Bounded IM directory operations over the existing channel control plane."""

from __future__ import annotations

from dataclasses import replace

from pydantic import NaiveDatetime
from sqlalchemy.orm import Session, sessionmaker

from domain.human_input_v2.entities import IMSyncResultType
from domain.human_input_v2.im_integration import (
    ActiveRunDecision,
    IMSyncRun,
    SynchronizedIMIdentityPage,
    SyncResultPage,
)
from domain.human_input_v2.im_integration.sync_records import IMSyncInitiator
from domain.human_input_v2.values import DeploymentScope, DirectoryScope, IMSyncRunId
from models.human_input_v2 import HumanInputIMSyncRun
from repositories.human_input_v2.contact_transactions import ChannelResolver
from repositories.human_input_v2.im_channel_repository import IMChannel
from repositories.human_input_v2.im_integration import SQLAlchemyIMControlPlaneRepository
from repositories.human_input_v2.sqlalchemy_contact_repository import SQLAlchemyContactRepository
from repositories.human_input_v2.sqlalchemy_im_binding_repository import SQLAlchemyIMBindingRepository
from repositories.human_input_v2.sqlalchemy_im_identity_repository import SQLAlchemyIMIdentityRepository
from services.human_input_v2.im_contact_sync.errors import (
    IMChannelNotConfiguredError,
)


class SQLAlchemyIMSyncStore:
    def __init__(self, sessions: sessionmaker[Session], resolve: ChannelResolver) -> None:
        """Retain the session factory and channel resolver for independently scoped operations."""
        self._session_factory = sessions
        self._channel_resolver = resolve

    def create_or_get_active_run(
        self, owner_scope: DirectoryScope, started_by: IMSyncInitiator, *, run_id: IMSyncRunId, now: NaiveDatetime
    ) -> ActiveRunDecision:
        """Resolve and lock the current channel in one transaction. Commit the decision before returning."""
        with self._session_factory() as session, session.begin():
            channel = self._require_channel(session, owner_scope)
            return SQLAlchemyIMControlPlaneRepository(session, channel).create_or_get_active_run(
                sync_run_id=run_id, started_by=started_by, now=now
            )

    def latest(self, owner_scope: DirectoryScope) -> IMSyncRun | None:
        """Read the owner's current channel and return its most recent run if present."""
        with self._session_factory() as session:
            channel = self._require_channel(session, owner_scope)
            return SQLAlchemyIMControlPlaneRepository(session, channel).load_latest_sync_run()

    def results(
        self, owner_scope: DirectoryScope, run_id: IMSyncRunId, result_type: IMSyncResultType, *, page: int, limit: int
    ) -> SyncResultPage:
        """Read one bucket of the selected run, retaining only avatars visible to the current owner."""
        with self._session_factory() as session:
            channel = self._require_channel(session, owner_scope)
            result_page = SQLAlchemyIMControlPlaneRepository(session, channel).page_sync_results(
                run_id,
                result_type,
                page=page,
                limit=limit,
            )
            return self._filter_result_avatars(session, owner_scope, result_page)

    @staticmethod
    def _filter_result_avatars(
        session: Session, owner_scope: DirectoryScope, result_page: SyncResultPage
    ) -> SyncResultPage:
        """Verify frozen uploads against the current contacts visible in the run's directory scope."""
        uploads = {
            result.id: snapshot
            for result in result_page.items
            if (snapshot := result.contact_snapshot) is not None
            and snapshot.avatar_file_id
            and not snapshot.avatar_file_id.startswith(("http://", "https://"))
        }
        if not uploads:
            return result_page

        contact_ids = [snapshot.contact_id for snapshot in uploads.values()]
        contacts = SQLAlchemyContactRepository(session)
        if isinstance(owner_scope, DeploymentScope):
            avatars_by_contact = contacts.get_organization_candidate_avatars(contact_ids)
        else:
            avatars_by_contact = {
                contact.id: contact.avatar_file_id
                for contact in contacts.get_contacts_by_ids(owner_scope.id, contact_ids)
            }
        items = []
        for result in result_page.items:
            snapshot = uploads.get(result.id)
            if snapshot is not None and avatars_by_contact.get(snapshot.contact_id) != snapshot.avatar_file_id:
                result = replace(result, contact_snapshot=replace(snapshot, avatar_file_id=None))
            items.append(result)
        return replace(result_page, items=tuple(items))

    def search_identities(
        self,
        owner_scope: DirectoryScope,
        *,
        keyword: str | None,
        page: int,
        limit: int,
    ) -> SynchronizedIMIdentityPage:
        """Return safe identities for the resolved channel using validated pagination."""
        with self._session_factory() as session:
            channel = self._require_channel(session, owner_scope)
            identities = SQLAlchemyIMIdentityRepository(session, channel.id)
            bindings = SQLAlchemyIMBindingRepository(session, channel.id)
            return SQLAlchemyIMControlPlaneRepository(session, channel).search_identities(
                identities,
                bindings,
                keyword=keyword,
                page=page,
                limit=limit,
            )

    def load_run(self, sync_run_id: IMSyncRunId) -> IMSyncRun | None:
        with self._session_factory() as session:
            record = session.get(HumanInputIMSyncRun, str(sync_run_id))
            if record is None:
                return None
            from repositories.human_input_v2.im_integration.mappers import sync_run_from_record

            return sync_run_from_record(record)

    def _require_channel(self, session: Session, owner_scope: DirectoryScope) -> IMChannel:
        channel = self._channel_resolver(session, owner_scope)
        if channel is None:
            raise IMChannelNotConfiguredError("Owner has no IM Channel")
        return channel

"""Composition for workspace Human Input contact and IM operations."""

from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from repositories.human_input_v2.contact_transactions import SQLAlchemyContactTransactions
from services.feature_service import FeatureService
from services.human_input_v2.im_contact_sync.binding_service import ContactIMBindingService
from services.human_input_v2.im_contact_sync.composition import build_im_sync_service, resolve_channel
from services.human_input_v2.im_contact_sync.service import IMSyncService
from services.human_input_v2.node_data_migration import HumanInputNodeDataMigrationService
from services.human_input_v2.workspace_contacts import WorkspaceContacts


@dataclass(frozen=True, slots=True)
class HumanInputContacts:
    directory: WorkspaceContacts
    migration: HumanInputNodeDataMigrationService
    binding_service: ContactIMBindingService
    sync_service: IMSyncService


def build_human_input_contacts(sessions: sessionmaker[Session]) -> HumanInputContacts:
    """Wire directory queries and atomic writes to the application database without opening a session."""
    transactions = SQLAlchemyContactTransactions(sessions, resolve_channel)
    return HumanInputContacts(
        directory=WorkspaceContacts(transactions, FeatureService.is_im_centrally_managed),
        migration=HumanInputNodeDataMigrationService(find_member_contacts=transactions.find_member_contacts),
        binding_service=ContactIMBindingService(transactions),
        sync_service=build_im_sync_service(session_maker=sessions),
    )

"""Bounded transactions over the existing Contact and IM repositories."""

from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager

from sqlalchemy.orm import Session, sessionmaker

from domain.human_input_v2.values import AccountId, DirectoryScope, TenantId
from repositories.human_input_v2.sqlalchemy_contact_repository import (
    SQLAlchemyContactIMBindingRepository,
    SQLAlchemyContactRepository,
)
from repositories.human_input_v2.sqlalchemy_im_binding_repository import SQLAlchemyIMBindingRepository
from repositories.human_input_v2.sqlalchemy_im_identity_repository import SQLAlchemyIMIdentityRepository
from services.human_input_v2.contact_contracts import ChannelBindings, Contact, ContactStores
from services.human_input_v2.im_channel_contracts import IMChannel

type ChannelResolver = Callable[[Session, DirectoryScope], IMChannel | None]


class SQLAlchemyContactTransactions:
    def __init__(self, sessions: sessionmaker[Session], resolve: ChannelResolver) -> None:
        """Retain the session factory and trusted channel resolver without opening a transaction."""
        self._sessions = sessions
        self._resolve = resolve

    def find_member_contacts(
        self, tenant_id: TenantId, account_ids: Sequence[AccountId]
    ) -> Mapping[AccountId, Contact]:
        """Read tenant members without IM resolution or provisioning and close the session before returning."""
        with self._sessions() as session, session.no_autoflush:
            return SQLAlchemyContactRepository(session).get_contacts_by_account_ids(tenant_id, account_ids)

    @contextmanager
    def open(self, scope: DirectoryScope, *, write: bool) -> Generator[ContactStores]:
        """Bind ports to one owner and session. Close reads and roll back on all failures."""
        with self._sessions() as session:
            channel = self._resolve(session, scope)
            contacts = SQLAlchemyContactRepository(session)
            yield ContactStores(
                contacts=contacts,
                enterprise=contacts,
                projections=SQLAlchemyContactIMBindingRepository(session, channel),
                channel=ChannelBindings(
                    channel.provider,
                    SQLAlchemyIMIdentityRepository(session, channel.id),
                    SQLAlchemyIMBindingRepository(session, channel.id),
                )
                if channel is not None
                else None,
            )
            if write:
                session.commit()

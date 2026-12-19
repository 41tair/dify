"""Read-only channel discovery using the same owner selection as contact synchronization."""

from sqlalchemy.orm import Session, sessionmaker

from domain.human_input_v2.entities import IMProvider
from domain.human_input_v2.values import DirectoryScope, WorkspaceScope
from repositories.human_input_v2.contact_transactions import ChannelResolver
from repositories.human_input_v2.email_channel.repository import SQLAlchemyEmailChannelRepository


class SQLAlchemyChannelDiscovery:
    def __init__(self, sessions: sessionmaker[Session], resolve: ChannelResolver) -> None:
        """Bind the shared IM owner resolver without loading any channel."""
        self._sessions = sessions
        self._resolve = resolve

    def availability(self, scope: DirectoryScope, include_email: bool) -> tuple[IMProvider | None, bool]:
        """Read the admitted directory and optional workspace email in one session. Never decrypt credentials."""
        with self._sessions() as session:
            im = self._resolve(session, scope)
            email = (
                include_email
                and isinstance(scope, WorkspaceScope)
                and SQLAlchemyEmailChannelRepository(session).load(scope.id) is not None
            )
            return (im.provider if im is not None else None), email

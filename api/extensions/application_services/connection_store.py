"""Bind the same live Guest migration switch to Web admission and all Connection writers."""

from sqlalchemy.orm import Session, sessionmaker

from configs import dify_config
from repositories.end_user_connection_repository import EndUserConnectionRepository


def guest_migration_enabled() -> bool:
    """Read the current Account Passport setting without opening a transaction."""
    return dify_config.WEBAPP_ACCOUNT_PASSPORT_ENABLED


def build_connection_store(*, session_factory: sessionmaker[Session]) -> EndUserConnectionRepository:
    """Compose the scoped store without opening a session or freezing the current deployment policy."""
    return EndUserConnectionRepository(session_factory=session_factory, migration_enabled=guest_migration_enabled)

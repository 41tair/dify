"""Tenant-scoped persistence for tool-generated file metadata."""

from collections.abc import Callable, Collection

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from models.tools import ToolFile
from repositories.file.file_grant_repository import find_file_row
from services.entities.file_access import StoredToolFile, ToolFileMetadata
from services.entities.file_grant_entities import FileKind


class ToolFileRepository:
    def __init__(self, *, session_factory: sessionmaker[Session]) -> None:
        self._sessions = session_factory

    def read_metadata(self, *, tenant_id: str, file_ids: Collection[str]) -> dict[str, ToolFileMetadata]:
        """Return the tenant's committed metadata in a fresh, independently owned read session.

        Missing or foreign file IDs are omitted. An empty collection performs
        no query. Closing the session leaves only detached metadata.
        """
        if not file_ids:
            return {}
        with self._sessions() as session:
            rows = session.execute(
                select(ToolFile.id, ToolFile.name, ToolFile.mimetype, ToolFile.size).where(
                    ToolFile.tenant_id == tenant_id,
                    ToolFile.id.in_(file_ids),
                )
            )
            return {
                file_id: ToolFileMetadata(id=file_id, name=name, mime_type=mime_type, size=size)
                for file_id, name, mime_type, size in rows
            }


def _stored_tool_file(row: ToolFile) -> StoredToolFile:
    """Copy a loaded record before the session closes, without resolving any relationships."""
    return StoredToolFile(
        id=row.id,
        tenant_id=row.tenant_id,
        user_id=row.user_id,
        conversation_id=row.conversation_id,
        file_key=row.file_key,
        name=row.name,
        mimetype=row.mimetype,
        size=row.size,
        original_url=row.original_url,
    )


def create_tool_file(
    sessions: Callable[[], Session],
    *,
    tenant_id: str,
    user_id: str,
    conversation_id: str | None,
    file_key: str,
    name: str,
    mimetype: str,
    size: int,
    original_url: str | None,
) -> StoredToolFile:
    """Publish a saved blob under a new primary key. Return detached facts only on successful commit."""
    with sessions() as session, session.begin():
        row = ToolFile(
            user_id=user_id,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            file_key=file_key,
            mimetype=mimetype,
            name=name,
            size=size,
            original_url=original_url,
        )
        session.add(row)
        session.flush()
        return _stored_tool_file(row)


def read_tool_file_key(sessions: Callable[[], Session], *, tenant_id: str, file_id: str) -> str | None:
    """Detach the requested key only when the ToolFile belongs to this tenant."""
    with sessions() as session:
        return session.scalar(select(ToolFile.file_key).where(ToolFile.tenant_id == tenant_id, ToolFile.id == file_id))


def read_runtime_tool_file(sessions: Callable[[], Session], *, file_id: str) -> StoredToolFile | None:
    """Resolve a trusted Graphon tool ID, closing the read before the runtime opens storage."""
    with sessions() as session:
        row = find_file_row(session, file_id=file_id, kind=FileKind.TOOL, tenant_id=None)
        return _stored_tool_file(row) if isinstance(row, ToolFile) else None


def discard_tool_files(sessions: Callable[[], Session], *, tenant_id: str, file_ids: Collection[str]) -> None:
    """Remove only known unreferenced uploads from this tenant after the owning write failed."""
    with sessions() as session, session.begin():
        session.execute(delete(ToolFile).where(ToolFile.tenant_id == tenant_id, ToolFile.id.in_(file_ids)))

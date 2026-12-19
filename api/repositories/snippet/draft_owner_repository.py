"""Resolves a snippet and its draft workflow inside a workspace."""

from typing import override

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from enums import WorkflowKind
from models.snippet import CustomizedSnippet
from repositories.workflow.draft_variable_repository import find_draft_workflow_id
from services.errors.snippet import SnippetNotFoundError
from services.workflow.draft_variables.contracts import DraftOwnerReader


class SQLAlchemySnippetDraftOwnerRepository(DraftOwnerReader):
    def __init__(self, *, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    @override
    def require_draft_owner(self, *, workspace_id: str, owner_id: str) -> None:
        with self._session_factory() as session:
            require_snippet_id(session, workspace_id=workspace_id, snippet_id=owner_id)

    @override
    def find_draft_workflow_id(self, *, workspace_id: str, owner_id: str) -> str | None:
        with self._session_factory() as session:
            snippet_id = require_snippet_id(session, workspace_id=workspace_id, snippet_id=owner_id)
            return find_draft_workflow_id(
                session, tenant_id=workspace_id, owner_id=snippet_id, kind=WorkflowKind.SNIPPET
            )


def require_snippet_id(session: Session, *, workspace_id: str, snippet_id: str, lock: bool = False) -> str:
    """Resolve a workspace owner, optionally serializing the first save before a draft exists."""
    query = select(CustomizedSnippet.id).where(
        CustomizedSnippet.id == snippet_id, CustomizedSnippet.tenant_id == workspace_id
    )
    found = session.scalar(query.with_for_update() if lock else query)
    if found is None:
        raise SnippetNotFoundError
    return found

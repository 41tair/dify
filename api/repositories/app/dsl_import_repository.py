"""Own the read Session for the openapi DSL import rules."""

from collections.abc import Generator, Mapping
from contextlib import contextmanager
from typing import override

from sqlalchemy.orm import Session, sessionmaker

from adapters.workflow.graph_credentials import credential_check
from graphon.variables import VariableBase
from machinery.context import RequestContext
from repositories.app.console_repository import require_console_app
from repositories.workflow.app_versions import read_dsl_revision
from repositories.workflow.version_repository import find_draft_workflow
from services.workflow.dsl_import import DslImportStore, DslImportTarget
from services.workflow.graph_check import ResourceCheck


class DslImportRepository(DslImportStore):
    def __init__(self, *, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    @override
    def load_target(self, context: RequestContext, app_id: str) -> DslImportTarget:
        """Resolve a visible workspace app before reading its owned draft and secret identifiers."""
        with self._session_factory() as session:
            app = require_console_app(session, context, app_id)
            draft = find_draft_workflow(session, tenant_id=context.active_workspace_id, app_id=app.id)
            revision = read_dsl_revision(draft) if draft else None
            return DslImportTarget(
                mode=app.mode,
                draft_token=revision.token if revision else None,
                stored_secret_ids=revision.secret_ids if revision else frozenset(),
            )

    @override
    @contextmanager
    def credential_check(self, workspace_id: str, environment: Mapping[str, VariableBase]) -> Generator[ResourceCheck]:
        with self._session_factory() as session:
            yield credential_check(workspace_id, environment, session)

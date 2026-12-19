from collections.abc import Sequence

import pytest
from sqlalchemy.orm import Session, sessionmaker

from core.helper import encrypter
from graphon.variables import SecretVariable, StringVariable, VariableBase
from machinery.context import RequestContext
from models.agent import Agent, AgentScope, AgentSource, AgentStatus
from models.model import App, AppMode
from models.workflow import Workflow, WorkflowType
from repositories.app.dsl_import_repository import DslImportRepository
from repositories.workflow.app_versions import read_dsl_revision
from services.app.console_service import ConsoleAppNotFoundError
from services.workflow.dsl_import import DslImportTarget

_CONTEXT = RequestContext("request-1", None, "account-1", "workspace-1")
_START: dict[str, object] = {"id": "start", "data": {"type": "start", "title": "Start", "variables": []}}


@pytest.fixture(autouse=True)
def _identity_secret_encryption(monkeypatch: pytest.MonkeyPatch) -> None:
    """Persist test secrets locally and detect unnecessary calls to the key provider."""
    monkeypatch.setattr(encrypter, "encrypt_token", lambda **kwargs: kwargs["token"])

    def unexpected_decryption(**_kwargs: object) -> str:
        raise AssertionError("DSL preflight must not decrypt stored secrets")

    monkeypatch.setattr(encrypter, "decrypt_token", unexpected_decryption)


def _add_app(session: Session, *, tenant_id: str = "workspace-1", mode: AppMode = AppMode.WORKFLOW) -> None:
    session.add(App(id="app-1", tenant_id=tenant_id, name="a", mode=mode, enable_site=True, enable_api=True))
    session.commit()


def _add_draft(session: Session, environment_variables: Sequence[VariableBase] = ()) -> Workflow:
    draft = Workflow.new(
        tenant_id="workspace-1",
        app_id="app-1",
        type=WorkflowType.WORKFLOW,
        version=Workflow.VERSION_DRAFT,
        graph='{"nodes": [], "edges": []}',
        features="{}",
        created_by="account-1",
        environment_variables=environment_variables,
        conversation_variables=[],
        rag_pipeline_variables=[],
    )
    session.add(draft)
    session.commit()
    return draft


def test_load_target_reads_the_draft_token_and_its_secret_ids(
    sqlite_session: Session, sqlite_session_factory: sessionmaker[Session]
) -> None:
    _add_app(sqlite_session, mode=AppMode.ADVANCED_CHAT)
    draft = _add_draft(
        sqlite_session,
        [
            SecretVariable(id="s-1", name="KEY", value="plain", selector=["env", "KEY"]),
            StringVariable(id="v-1", name="NAME", value="x", selector=["env", "NAME"]),
        ],
    )

    target = DslImportRepository(session_factory=sqlite_session_factory).load_target(_CONTEXT, "app-1")

    assert target == DslImportTarget(
        mode=AppMode.ADVANCED_CHAT, draft_token=read_dsl_revision(draft).token, stored_secret_ids=frozenset({"s-1"})
    )


def test_load_target_without_a_draft_has_no_token_and_no_secrets(
    sqlite_session: Session, sqlite_session_factory: sessionmaker[Session]
) -> None:
    _add_app(sqlite_session)

    target = DslImportRepository(session_factory=sqlite_session_factory).load_target(_CONTEXT, "app-1")

    assert target == DslImportTarget(mode=AppMode.WORKFLOW, draft_token=None, stored_secret_ids=frozenset())


def test_load_target_refuses_an_app_outside_the_workspace(
    sqlite_session: Session, sqlite_session_factory: sessionmaker[Session]
) -> None:
    _add_app(sqlite_session, tenant_id="workspace-2")

    with pytest.raises(ConsoleAppNotFoundError):
        DslImportRepository(session_factory=sqlite_session_factory).load_target(_CONTEXT, "app-1")


def test_load_target_refuses_a_hidden_workflow_agent(
    sqlite_session: Session, sqlite_session_factory: sessionmaker[Session]
) -> None:
    """A workflow-only backing app must remain invisible even in the admitted workspace."""
    _add_app(sqlite_session, mode=AppMode.AGENT)
    sqlite_session.add(
        Agent(
            tenant_id="workspace-1",
            name="Hidden",
            scope=AgentScope.WORKFLOW_ONLY,
            source=AgentSource.WORKFLOW,
            status=AgentStatus.ACTIVE,
            backing_app_id="app-1",
        )
    )
    sqlite_session.commit()

    with pytest.raises(ConsoleAppNotFoundError):
        DslImportRepository(session_factory=sqlite_session_factory).load_target(_CONTEXT, "app-1")


def test_credential_check_answers_inside_its_context(sqlite_session_factory: sessionmaker[Session]) -> None:
    with DslImportRepository(session_factory=sqlite_session_factory).credential_check("workspace-1", {}) as check:
        assert check(_START) is None

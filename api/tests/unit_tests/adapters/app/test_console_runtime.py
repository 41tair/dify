from collections.abc import Generator

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session, object_session, sessionmaker

from adapters.app.console_runtime import ConsoleRuntime
from enums.account import TenantAccountRole
from machinery.context import RequestContext
from models.account import Account, TenantAccountJoin
from models.agent import (
    AgentConfigDraftType,
    AgentConfigVersionKind,
    AgentDebugConversation,
    AgentSource,
    AgentStatus,
    AgentWorkingResourceStatus,
    AgentWorkspace,
    AgentWorkspaceBinding,
    AgentWorkspaceOwnerType,
)
from models.model import App, AppMode, Conversation
from tests.helpers.unit.agent_model_factories import (
    make_test_agent,
    make_test_agent_account,
    make_test_agent_app,
    make_test_agent_conversation,
)
from tests.helpers.unit.model_factories import make_tenant

_CONTEXT = RequestContext("req", None, "account-1", "tenant-1")


@pytest.fixture(autouse=True)
def workspace(sqlite_session: Session) -> None:
    sqlite_session.add_all(
        [
            make_test_agent_account(),
            make_test_agent_app(mode=AppMode.AGENT),
            make_tenant(),
            TenantAccountJoin(account_id="account-1", tenant_id="tenant-1", role=TenantAccountRole.EDITOR),
        ]
    )
    sqlite_session.commit()


@pytest.mark.parametrize("draft_type", [AgentConfigDraftType.DRAFT, AgentConfigDraftType.DEBUG_BUILD])
def test_prepare_agent_chat_uses_distinct_backing_app_for_debug_mapping(
    sqlite_session: Session, sqlite_session_factory: sessionmaker[Session], draft_type: AgentConfigDraftType
) -> None:
    """Commit the backing App's debug conversation before generating against the admitted App."""
    session = sqlite_session
    backing_app = make_test_agent_app(app_id="backing-app-1", mode=AppMode.AGENT)
    agent = make_test_agent(source=AgentSource.AGENT_APP, app_id="app-1")
    agent.backing_app_id = backing_app.id
    previous = make_test_agent(agent_id="archived", source=AgentSource.AGENT_APP, app_id="app-1")
    previous.status = AgentStatus.ARCHIVED
    session.add_all([previous, backing_app, agent])
    session.commit()

    def generate(**kwargs: object) -> dict[str, object]:
        app, account, dispatch = kwargs["app_model"], kwargs["user"], kwargs["session"]
        assert isinstance(app, App)
        assert isinstance(account, Account)
        assert isinstance(dispatch, Session)
        assert app.id == "app-1"
        assert account.current_tenant_id == "tenant-1"
        assert object_session(app) is None
        assert object_session(account) is None
        assert not dispatch.in_transaction()
        assert kwargs["streaming"] is True
        with sqlite_session_factory() as persisted:
            mapping = persisted.scalars(select(AgentDebugConversation)).one()
            assert (mapping.tenant_id, mapping.agent_id, mapping.account_id, mapping.draft_type) == (
                agent.tenant_id,
                agent.id,
                "account-1",
                draft_type,
            )
            assert mapping.app_id == backing_app.id
            conversation = persisted.get_one(Conversation, mapping.conversation_id)
            assert conversation.app_id == backing_app.id
            assert conversation.from_account_id == "account-1"
            assert kwargs["args"] == {
                "query": "hello",
                "conversation_id": conversation.id,
                "draft_type": draft_type,
                "response_mode": "streaming",
            }
        return {"generated": True}

    def collect_resources(**_kwargs: object) -> None:
        pytest.fail("A new debug conversation has no prior binding to collect")

    runtime = ConsoleRuntime(
        session_factory=sqlite_session_factory,
        preview_enabled=lambda: True,
        generate=generate,
        collect_resources=collect_resources,
    )
    response = runtime.generate_for_app(
        _CONTEXT,
        "app-1",
        modes=(AppMode.AGENT,),
        args={"query": "hello", "draft_type": draft_type},
        blocking_requested=False,
    ).output
    assert response == {"generated": True}


class TestAgentPreviewRotation:
    @staticmethod
    def _seed_preview_binding(session: Session, *, app_id: str) -> tuple[AgentDebugConversation, str]:
        """Persist one editor's Preview and its active Conversation-owned Binding."""
        agent = make_test_agent(source=AgentSource.AGENT_APP, app_id="app-1")
        previous = make_test_agent_conversation(conversation_id="old-conversation")
        previous.app_id = app_id
        workspace = AgentWorkspace(
            tenant_id=agent.tenant_id,
            app_id=app_id,
            owner_type=AgentWorkspaceOwnerType.CONVERSATION,
            owner_id=previous.id,
            owner_scope_key="root",
            backend_workspace_ref="backend-workspace-1",
        )
        binding = AgentWorkspaceBinding(
            tenant_id=agent.tenant_id,
            app_id=app_id,
            workspace_id=workspace.id,
            agent_config_version_id="snapshot-1",
            agent_config_version_kind=AgentConfigVersionKind.SNAPSHOT,
            backend_binding_ref="backend-binding-1",
            agent_id=agent.id,
        )
        previous.agent_workspace_binding_id = binding.id
        mapping = AgentDebugConversation(
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            app_id=app_id,
            account_id="account-1",
            draft_type=AgentConfigDraftType.DRAFT,
            conversation_id=previous.id,
        )
        session.add_all([agent, previous, workspace, binding, mapping])
        session.commit()
        return mapping, binding.id

    def test_rotate_preview_conversation_retires_exact_binding(
        self, sqlite_session: Session, sqlite_session_factory: sessionmaker[Session]
    ) -> None:
        """Retire the prior App's owner-scoped Binding, then publish collection before generation."""
        session = sqlite_session
        mapping, binding_id = self._seed_preview_binding(session, app_id="old-app")
        events: list[str] = []
        event.listen(sqlite_session_factory, "after_commit", lambda _session: events.append("commit"))

        def collect_resources(*, tenant_id: str, binding_ids: tuple[str, ...]) -> None:
            assert tenant_id == "tenant-1"
            assert binding_ids == (binding_id,)
            events.append("enqueue")

        def generate(**kwargs: object) -> dict[str, object]:
            assert kwargs["session"] is not session
            events.append("generate")
            return {"generated": True}

        runtime = ConsoleRuntime(
            session_factory=sqlite_session_factory,
            preview_enabled=lambda: True,
            generate=generate,
            collect_resources=collect_resources,
        )
        response = runtime.generate_for_app(
            _CONTEXT,
            "app-1",
            modes=(AppMode.AGENT,),
            args={"draft_type": AgentConfigDraftType.DRAFT},
            blocking_requested=False,
        ).output
        session.expire_all()
        assert response == {"generated": True}
        assert mapping.app_id == "app-1"
        assert mapping.conversation_id != "old-conversation"
        assert session.get_one(Conversation, mapping.conversation_id).app_id == "app-1"
        assert session.get_one(AgentWorkspaceBinding, binding_id).status == AgentWorkingResourceStatus.RETIRED
        assert events == ["commit", "enqueue", "generate", "commit"]

    def test_preview_rotation_commit_failure_rolls_back_before_enqueue(
        self, sqlite_session: Session, sqlite_session_factory: sessionmaker[Session]
    ) -> None:
        """A failed commit rolls back both the conversation mapping and Binding retirement."""
        session = sqlite_session
        mapping, binding_id = self._seed_preview_binding(session, app_id="app-1")
        event.listen(
            sqlite_session_factory,
            "before_commit",
            lambda _session: (_ for _ in ()).throw(RuntimeError("commit failed")),
        )
        collection_calls: list[tuple[str, tuple[str, ...]]] = []

        def collect_resources(*, tenant_id: str, binding_ids: tuple[str, ...]) -> None:
            collection_calls.append((tenant_id, binding_ids))

        def generate(**_kwargs: object) -> dict[str, object]:
            pytest.fail("Generation must not start after a failed Preview commit")

        runtime = ConsoleRuntime(
            session_factory=sqlite_session_factory,
            preview_enabled=lambda: True,
            generate=generate,
            collect_resources=collect_resources,
        )
        with pytest.raises(RuntimeError, match="commit failed"):
            runtime.generate_for_app(
                _CONTEXT,
                "app-1",
                modes=(AppMode.AGENT,),
                args={"draft_type": AgentConfigDraftType.DRAFT},
                blocking_requested=False,
            )
        session.expire_all()
        assert session.get_one(AgentDebugConversation, mapping.id).conversation_id == "old-conversation"
        assert session.get_one(AgentWorkspaceBinding, binding_id).status == AgentWorkingResourceStatus.ACTIVE
        assert set(session.scalars(select(Conversation.id))) == {"old-conversation"}
        assert collection_calls == []


def test_commit_failure_closes_undelivered_debug_stream(
    sqlite_session: Session, sqlite_session_factory: sessionmaker[Session]
) -> None:
    """Only the generation transaction fails. The already committed debug mapping remains reusable."""
    sqlite_session.add(make_test_agent(source=AgentSource.AGENT_APP, app_id="app-1"))
    sqlite_session.commit()
    closed: list[bool] = []

    def stream() -> Generator[str]:
        try:
            yield "ready"
            yield "reply"
        finally:
            closed.append(True)

    def fail_commit(_session: Session) -> None:
        raise RuntimeError("dispatch commit failed")

    def generate(*, session: Session, **_kwargs: object) -> Generator[str]:
        event.listen(session, "before_commit", fail_commit)
        response = stream()
        next(response)
        return response

    runtime = ConsoleRuntime(
        session_factory=sqlite_session_factory,
        preview_enabled=lambda: True,
        generate=generate,
        collect_resources=lambda **_kwargs: None,
    )
    with pytest.raises(RuntimeError, match="dispatch commit failed"):
        runtime.generate_for_app(
            _CONTEXT,
            "app-1",
            modes=(AppMode.AGENT,),
            args={"draft_type": AgentConfigDraftType.DEBUG_BUILD},
            blocking_requested=False,
        )
    assert closed == [True]
    assert sqlite_session.scalars(select(AgentDebugConversation)).one().agent_id == "agent-1"

"""Agent debugger draft ownership and version selection."""

from sqlalchemy import event, select
from sqlalchemy.orm import Session

from adapters.app.debug_config import resolve_debug_draft
from models.agent import Agent, AgentConfigDraft, AgentConfigDraftType, AgentConfigSnapshot, AgentScope, AgentSource
from models.agent_config_entities import AgentSoulConfig
from tests.helpers.unit.agent_model_factories import make_test_agent, make_test_agent_snapshot


def _resolve_agent_agent(*, scope: AgentScope = AgentScope.ROSTER, active_snapshot_id: str = "snap-1") -> Agent:
    agent = make_test_agent(
        tenant_id="t1",
        scope=scope,
        source=AgentSource.AGENT_APP,
        app_id="app-1" if scope == AgentScope.ROSTER else None,
    )
    agent.active_config_snapshot_id = active_snapshot_id
    agent.active_config_is_published = True
    agent.active_config_has_model = True
    return agent


def _resolve_agent_snapshot() -> AgentConfigSnapshot:
    return make_test_agent_snapshot(tenant_id="t1", snapshot_id="snap-1")


class TestResolveDebugDraft:
    def test_missing_shared_draft_is_created_with_supplied_session(self, sqlite_session: Session) -> None:
        agent = _resolve_agent_agent()
        sqlite_session.add_all([agent, _resolve_agent_snapshot()])
        sqlite_session.commit()
        flush_count = 0

        def _record_flush(_session: Session, _context: object) -> None:
            nonlocal flush_count
            flush_count += 1

        event.listen(sqlite_session, "after_flush", _record_flush)

        draft = resolve_debug_draft(
            tenant_id="t1",
            agent=agent,
            draft_type=None,
            draft_id=None,
            account_id=None,
            session=sqlite_session,
        )

        assert draft.draft_type == AgentConfigDraftType.DRAFT
        assert draft.base_snapshot_id == "snap-1"
        assert sqlite_session.scalar(select(AgentConfigDraft).where(AgentConfigDraft.id == draft.id)) is draft
        assert flush_count == 1

    def test_stale_workflow_only_shared_draft_is_rebased_to_active_snapshot(self, sqlite_session: Session) -> None:
        agent = _resolve_agent_agent(scope=AgentScope.WORKFLOW_ONLY, active_snapshot_id="snap-2")
        draft = AgentConfigDraft(
            id="draft-1",
            tenant_id="t1",
            agent_id="agent-1",
            draft_type=AgentConfigDraftType.DRAFT,
            account_id=None,
            draft_owner_key="",
            base_snapshot_id="snap-1",
            home_snapshot_id="home-1",
            config_snapshot=AgentSoulConfig.model_validate({"prompt": {"system_prompt": "old"}}),
        )
        active_snapshot = AgentConfigSnapshot(
            id="snap-2",
            tenant_id="t1",
            agent_id="agent-1",
            version=2,
            config_snapshot=AgentSoulConfig.model_validate({"prompt": {"system_prompt": "new"}}),
            home_snapshot_id="home-2",
            created_by="creator-1",
        )
        sqlite_session.add_all([agent, draft, active_snapshot])
        sqlite_session.commit()
        flush_count = 0

        def _record_flush(_session: Session, _context: object) -> None:
            nonlocal flush_count
            flush_count += 1

        event.listen(sqlite_session, "after_flush", _record_flush)

        resolved = resolve_debug_draft(
            tenant_id="t1",
            agent=agent,
            draft_type=None,
            account_id=None,
            session=sqlite_session,
        )

        assert resolved is draft
        assert resolved.id == "draft-1"
        assert resolved.base_snapshot_id == "snap-2"
        assert resolved.home_snapshot_id == "home-2"
        assert resolved.config_snapshot_dict["prompt"]["system_prompt"] == "new"
        assert flush_count == 1

    def test_build_draft_is_not_rebased_to_active_snapshot(self, sqlite_session: Session) -> None:
        agent = _resolve_agent_agent(scope=AgentScope.WORKFLOW_ONLY, active_snapshot_id="snap-2")
        draft = AgentConfigDraft(
            id="build-draft-1",
            tenant_id="t1",
            agent_id="agent-1",
            draft_type=AgentConfigDraftType.DEBUG_BUILD,
            account_id="account-1",
            draft_owner_key="account-1",
            base_snapshot_id="snap-1",
            home_snapshot_id="home-build",
            config_snapshot=AgentSoulConfig.model_validate({"prompt": {"system_prompt": "build edit"}}),
        )
        sqlite_session.add_all([agent, draft])
        sqlite_session.commit()

        resolved = resolve_debug_draft(
            tenant_id="t1",
            agent=agent,
            draft_type=AgentConfigDraftType.DEBUG_BUILD.value,
            account_id="account-1",
            session=sqlite_session,
        )

        assert resolved is draft
        assert resolved.base_snapshot_id == "snap-1"
        assert resolved.config_snapshot_dict["prompt"]["system_prompt"] == "build edit"
        assert not sqlite_session.dirty

    def test_build_draft_uses_exact_draft_id(self, sqlite_session: Session) -> None:
        agent = _resolve_agent_agent(scope=AgentScope.WORKFLOW_ONLY, active_snapshot_id="snap-2")
        draft = AgentConfigDraft(
            id="exact-build-draft",
            tenant_id="t1",
            agent_id="agent-1",
            draft_type=AgentConfigDraftType.DEBUG_BUILD,
            account_id="account-1",
            draft_owner_key="account-1",
            base_snapshot_id="snap-1",
            home_snapshot_id="home-build",
            config_snapshot=AgentSoulConfig(),
        )
        newer_decoy = AgentConfigDraft(
            id="newer-build-draft",
            tenant_id="t1",
            agent_id="agent-1",
            draft_type=AgentConfigDraftType.DEBUG_BUILD,
            account_id="account-1",
            draft_owner_key="account-1-decoy",
            base_snapshot_id="snap-2",
            home_snapshot_id="home-decoy",
            config_snapshot=AgentSoulConfig(prompt={"system_prompt": "decoy"}),
        )
        sqlite_session.add_all([agent, draft, newer_decoy])
        sqlite_session.commit()

        resolved = resolve_debug_draft(
            tenant_id="t1",
            agent=agent,
            draft_type=AgentConfigDraftType.DEBUG_BUILD.value,
            draft_id="exact-build-draft",
            account_id="account-1",
            session=sqlite_session,
        )

        assert resolved is draft
        assert resolved.id == "exact-build-draft"

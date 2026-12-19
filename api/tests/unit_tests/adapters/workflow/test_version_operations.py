"""Exercise both sides of the draft restoration commit boundary."""

from collections.abc import Iterable

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from events.app_event import app_draft_workflow_was_synced
from extensions.ext_application_services import ApplicationServices
from machinery.context import AppRequestContext
from models import App, AppMode, Workflow
from services.agent.workflow_publish_service import WorkflowAgentPublishService
from services.workflow.version_contracts import RevisionKind
from tests.helpers.unit.model_factories import make_app, make_workflow


@pytest.mark.parametrize("fail_binding", [True, False])
def test_restore_publishes_effects_only_after_bindings_commit(
    sqlite_session: Session,
    sqlite_session_factory: sessionmaker[Session],
    application_service_graph: ApplicationServices,
    monkeypatch: pytest.MonkeyPatch,
    fail_binding: bool,
) -> None:
    """A failed binding copy rolls back the already flushed draft. Success retires before notifying."""
    owner = make_app(mode=AppMode.ADVANCED_CHAT)
    source = make_workflow(workflow_id="historical", version="v1", graph={"nodes": [], "edges": []})
    draft = make_workflow(workflow_id="draft", graph={"nodes": [], "edges": [], "viewport": {"x": 1}})
    old_graph = draft.graph
    assert old_graph != source.graph
    sqlite_session.add_all([owner, source, draft])
    sqlite_session.commit()
    scope = AppRequestContext(tenant_id=owner.tenant_id, app_id=owner.id)
    effects: list[str] = []

    def copy_bindings(**_kwargs: object) -> set[str]:
        if fail_binding:
            raise ValueError("cannot bind")
        return {"old-agent"}

    def retire(*, tenant_id: str, agent_ids: Iterable[str], account_id: str) -> None:
        assert (tenant_id, set(agent_ids), account_id) == (owner.tenant_id, {"old-agent"}, "editor")
        with sqlite_session_factory() as session:
            assert session.scalar(select(Workflow.graph).where(Workflow.id == draft.id)) == source.graph
        effects.append("retire")

    def notify(sender: App, synced_draft_workflow: Workflow) -> None:
        assert sender.id == owner.id
        assert synced_draft_workflow.id == draft.id
        effects.append("notify")

    monkeypatch.setattr(WorkflowAgentPublishService, "restore_agent_node_bindings_to_draft", copy_bindings)
    monkeypatch.setattr(application_service_graph.workflow_agent_retirement, "retire_unowned", retire)
    restore = application_service_graph.workflow_versions.restore
    with app_draft_workflow_was_synced.connected_to(notify):
        if fail_binding:
            with pytest.raises(ValueError, match="cannot bind"):
                restore(scope, source.id, "editor", RevisionKind.GRAPH)
        else:
            restore(scope, source.id, "editor", RevisionKind.GRAPH)
    sqlite_session.refresh(draft)
    assert draft.graph == (old_graph if fail_binding else source.graph)
    assert effects == ([] if fail_binding else ["retire", "notify"])

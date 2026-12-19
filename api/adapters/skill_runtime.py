"""Resolve runtime Skill configurations and validate pending workflow snapshots."""

from typing import Protocol

from dify_agent.layers.config import DifyConfigSkillConfig
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from adapters.skills import skill_archive_codec
from core.db.session_factory import session_factory
from extensions.ext_storage import storage
from repositories.agent.agent_skill_bindings import read_workspace_skill_sources
from services.agent.config_assets_store import WorkspaceSkillSelection
from services.agent.workspace_skills import resolve_workspace_skills


class RuntimeAgentSkillConfigsLoader(Protocol):
    """Callable protocol for loading runtime skill configs bound to an Agent."""

    def __call__(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        config_snapshot_id: str | None,
    ) -> list[DifyConfigSkillConfig]: ...


def workflow_skill_names(session: Session, *, tenant_id: str, agent_id: str, config_snapshot_id: str) -> set[str]:
    """Resolve staged snapshot bindings in the publisher's transaction without committing them."""
    selection = WorkspaceSkillSelection(
        tenant_id=tenant_id, agent_id=agent_id, include_draft=False, config_snapshot_id=config_snapshot_id
    )
    sources = read_workspace_skill_sources(session, selection)
    return {
        skill.identity.name
        for skill, _ in resolve_workspace_skills(sources, load_archive=storage.load_once, codec=skill_archive_codec())
    }


def load_runtime_agent_skill_configs(
    *, tenant_id: str, agent_id: str, config_snapshot_id: str | None
) -> list[DifyConfigSkillConfig]:
    """Use draft bindings for Build Draft and snapshot bindings otherwise, always with published content."""
    from extensions.application_services.agent import build_workspace_skill_reader

    selection = WorkspaceSkillSelection(
        tenant_id=tenant_id,
        agent_id=agent_id,
        include_draft=config_snapshot_id is None,
        config_snapshot_id=config_snapshot_id,
    )
    reader = build_workspace_skill_reader(database_client=session_factory.create_session)
    try:
        return [
            DifyConfigSkillConfig(
                name=item.identity.name,
                description=item.identity.description or "",
                size=item.source.archive_size,
                mime_type="application/zip",
            )
            for item in reader.list_skills(selection)
        ]
    except OperationalError as exc:
        if "no such table: agent_skill_bindings" not in str(exc.orig):
            raise
        return []

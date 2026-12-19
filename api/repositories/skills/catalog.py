"""Workspace-scoped catalog queries and projections shared with the Skill editor."""

from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, load_only

from domain.skills import SkillFileKind, SkillFileStorage, SkillIdentity
from libs.helper import escape_like_pattern
from models.account import Account
from models.agent import Agent, AgentScope, AgentSource, WorkflowAgentBindingType, WorkflowAgentNodeBinding
from models.model import App
from models.skill import AgentSkillBinding, Skill, SkillDraftFile, SkillVersion
from repositories.agent.agent_skill_bindings import reference_counts
from repositories.tag_repository import skill_tag_counts, skill_tags_by_id, tagged_skill_ids
from services.skills.contracts import (
    BoundSkill,
    Draft,
    DraftFile,
    Publication,
    SkillManagementServiceError,
    SkillServiceErrorCode,
)


def draft_file(row: SkillDraftFile) -> DraftFile:
    """Detach the row before ZIP encoding or reading binary storage."""
    return DraftFile(
        row.path, row.kind, row.storage, row.mime_type, row.content_text, row.tool_file_id, row.size, row.hash
    )


def draft_snapshot(skill: Skill, files: list[SkillDraftFile]) -> Draft:
    """Preserve the draft identity and files together for export or publication."""
    return Draft(
        SkillIdentity(skill.name, skill.display_name, skill.description), tuple(draft_file(file) for file in files)
    )


def latest_publication(session: Session, skill: Skill) -> SkillVersion | None:
    """Resolve the publication pointer only within the already scoped Skill."""
    if skill.latest_published_version_id is None:
        return None
    return session.scalar(
        select(SkillVersion).where(
            SkillVersion.id == skill.latest_published_version_id, SkillVersion.skill_id == skill.id
        )
    )


def skill_record(session: Session, skill: Skill, *, tags: list[str], accounts: dict[str, Account]) -> dict[str, Any]:
    """Read the current publication and counters for a single Skill in a caller-owned transaction."""
    count = reference_counts(session, tenant_id=skill.tenant_id, skill_ids=[skill.id]).get(skill.id, 0)
    return serialize_skill(
        skill, tags=tags, accounts=accounts, reference_count=count, latest=latest_publication(session, skill)
    )


def skill_with_files(session: Session, *, tenant_id: str, skill_id: str) -> dict[str, Any]:
    """Return the editable draft from this session, including any staged restoration."""
    skill = require_skill(session, tenant_id=tenant_id, skill_id=skill_id)
    files = session.scalars(
        select(SkillDraftFile).where(SkillDraftFile.skill_id == skill.id).order_by(SkillDraftFile.path)
    )
    tags = skill_tags_by_id(session, tenant_id=tenant_id, skill_ids=[skill.id])
    return {
        **skill_record(session, skill, tags=tags.get(skill.id, []), accounts=skill_accounts(session, skill=skill)),
        "files": [serialize_file(file) for file in files],
    }


def serialize_skill(
    skill: Skill,
    *,
    tags: list[str],
    reference_count: int,
    latest: SkillVersion | None,
    accounts: dict[str, Account] | None = None,
) -> dict[str, Any]:
    """Project a scoped Skill using the preloaded publication and reference count."""
    accounts = accounts or {}
    created_by_account = accounts.get(skill.created_by or "")
    updated_by_account = accounts.get(skill.updated_by or "")
    latest_published_version_number = latest.version_number if latest else None
    latest_published_at = int(latest.created_at.timestamp()) if latest else None
    return {
        "id": skill.id,
        "name": skill.name,
        "display_name": skill.display_name,
        "icon": skill.icon,
        "description": skill.description,
        "tags": tags,
        "name_manually_edited": skill.name_manually_edited,
        "visibility": skill.visibility,
        "latest_published_version_id": skill.latest_published_version_id,
        "latest_published_version_number": latest_published_version_number,
        "latest_published_at": latest_published_at,
        "reference_count": reference_count,
        "created_by": skill.created_by,
        "created_by_name": created_by_account.name if created_by_account else None,
        "updated_by": skill.updated_by,
        "updated_by_name": updated_by_account.name if updated_by_account else None,
        "created_at": int(skill.created_at.timestamp()),
        "updated_at": int(skill.updated_at.timestamp()),
    }


def accounts_by_id(session: Session, *, account_ids: list[str]) -> dict[str, Account]:
    """Index accounts referenced by the selected workspace records."""
    unique_account_ids = list(dict.fromkeys(account_ids))
    if not unique_account_ids:
        return {}
    accounts = session.scalars(select(Account).where(Account.id.in_(unique_account_ids)))
    return {account.id: account for account in accounts}


def skill_accounts(session: Session, *, skill: Skill) -> dict[str, Account]:
    """Load the creator and editor for this Skill."""
    return accounts_by_id(
        session,
        account_ids=[account_id for account_id in (skill.created_by, skill.updated_by) if account_id],
    )


def serialize_file(file: SkillDraftFile) -> dict[str, Any]:
    """Return public draft metadata with inline content only for text files."""
    return {
        "id": file.id,
        "path": file.path,
        "kind": file.kind.value,
        "storage": file.storage.value if file.storage is not None else None,
        "mime_type": file.mime_type,
        "content": file.content_text if file.storage == SkillFileStorage.TEXT else None,
        "tool_file_id": file.tool_file_id,
        "size": file.size,
        "hash": file.hash,
    }


def serialize_version(
    version: SkillVersion,
    *,
    accounts: dict[str, Account] | None = None,
    latest_version_id: str | None = None,
) -> dict[str, Any]:
    """Return publication metadata and whether it is the selected latest version."""
    accounts = accounts or {}
    published_by_account = accounts.get(version.published_by or "")
    return {
        "id": version.id,
        "skill_id": version.skill_id,
        "version_number": version.version_number,
        "version_name": version.version_name,
        "publish_note": version.publish_note,
        "hash_code": version.hash_code,
        "archive_size": version.archive_size,
        "published_by": version.published_by,
        "published_by_name": published_by_account.name if published_by_account else None,
        "is_latest": latest_version_id == version.id,
        "created_at": int(version.created_at.timestamp()),
    }


def require_skill(session: Session, *, tenant_id: str, skill_id: str, lock: bool = False) -> Skill:
    """Return a workspace Skill or raise the same error for absent and foreign IDs."""
    stmt = select(Skill).where(Skill.tenant_id == tenant_id, Skill.id == skill_id)
    skill = session.scalar(stmt.with_for_update() if lock else stmt)
    if skill is None:
        raise SkillManagementServiceError(SkillServiceErrorCode.SKILL_NOT_FOUND, "skill not found", status_code=404)
    return skill


def require_version(session: Session, *, skill_id: str, version_id: str) -> SkillVersion:
    """Return a version owned by the scoped Skill or fail with a version error."""
    version = session.scalar(
        select(SkillVersion).where(SkillVersion.skill_id == skill_id, SkillVersion.id == version_id)
    )
    if version is None:
        raise SkillManagementServiceError(
            SkillServiceErrorCode.SKILL_VERSION_NOT_FOUND, "skill version not found", status_code=404
        )
    return version


def draft_file_stats(session: Session, *, skill_ids: list[str]) -> dict[str, tuple[int, datetime | None]]:
    """Count files and latest draft edits for the scoped Skill IDs."""
    if not skill_ids:
        return {}
    rows = session.execute(
        select(SkillDraftFile.skill_id, func.count(), func.max(SkillDraftFile.updated_at))
        .where(SkillDraftFile.skill_id.in_(skill_ids), SkillDraftFile.kind == SkillFileKind.FILE)
        .group_by(SkillDraftFile.skill_id)
    )
    return {skill_id: (file_count, latest_draft_updated_at) for skill_id, file_count, latest_draft_updated_at in rows}


def serialize_agent_binding_skill(
    *,
    binding: AgentSkillBinding,
    skill: Skill,
    tags: list[str],
    version: SkillVersion | None,
    file_stat: tuple[int, datetime | None],
) -> BoundSkill:
    """Detach binding metadata and flag legacy identities for later archive resolution."""
    file_count, latest_draft_updated_at = file_stat
    latest_published_at = int(version.created_at.timestamp()) if version is not None else None
    has_unpublished_draft = (
        version is None
        or latest_draft_updated_at is None
        or latest_draft_updated_at.replace(tzinfo=None) > version.created_at.replace(tzinfo=None)
    )
    legacy_id = None
    if version is None:
        name = skill.name
        display_name = skill.display_name
        description = skill.description
    else:
        manifest = version.manifest
        identity = SkillIdentity.from_manifest(
            name=manifest.name, display_name=manifest.display_name, description=manifest.description
        )
        if identity is None:
            legacy_id = version.archive_tool_file_id
        identity = identity or SkillIdentity(skill.name, skill.display_name, skill.description)
        name, display_name, description = identity.name, identity.display_name, identity.description
    return BoundSkill(
        {
            "id": skill.id,
            "priority": binding.priority,
            "name": name,
            "display_name": display_name,
            "icon": skill.icon,
            "description": description,
            "tags": tags,
            "status": "draft" if has_unpublished_draft else "published",
            "file_count": file_count,
            "latest_published_version_id": skill.latest_published_version_id,
            "latest_published_at": latest_published_at,
            "updated_at": int(skill.updated_at.timestamp()),
        },
        legacy_id,
    )


def workflow_agent_node_references_by_agent_id(
    session: Session,
    *,
    tenant_id: str,
    agent_ids: list[str],
) -> dict[str, dict[str, Any]]:
    """Select the first ordered workflow reference for each workspace Agent."""
    if not agent_ids:
        return {}
    rows = list(
        session.execute(
            select(WorkflowAgentNodeBinding, Agent, App)
            .join(Agent, Agent.id == WorkflowAgentNodeBinding.agent_id)
            .join(App, App.id == WorkflowAgentNodeBinding.app_id)
            .where(
                WorkflowAgentNodeBinding.tenant_id == tenant_id,
                WorkflowAgentNodeBinding.agent_id.in_(agent_ids),
                WorkflowAgentNodeBinding.binding_type.in_(
                    [WorkflowAgentBindingType.INLINE_AGENT, WorkflowAgentBindingType.ROSTER_AGENT]
                ),
                Agent.tenant_id == tenant_id,
                App.tenant_id == tenant_id,
            )
            .order_by(App.name.asc(), Agent.name.asc(), WorkflowAgentNodeBinding.node_id.asc())
        )
    )
    references: dict[str, dict[str, Any]] = {}
    for binding, agent, app in rows:
        node_name = agent.name or binding.node_id
        references.setdefault(
            agent.id,
            {
                "type": "workflow_agent_node",
                "agent_id": agent.id,
                "agent_icon": agent.icon,
                "agent_icon_background": agent.icon_background,
                "agent_icon_type": agent.icon_type,
                "app_id": binding.app_id,
                "name": node_name,
                "display_name": f"{node_name} ({app.name})",
                "workflow_id": binding.workflow_id,
                "workflow_name": app.name,
                "workflow_icon": app.icon,
                "workflow_icon_background": app.icon_background,
                "workflow_icon_type": app.icon_type,
                "workflow_version": binding.workflow_version,
                "node_id": binding.node_id,
                "node_name": node_name,
            },
        )
    return references


class SkillCatalogRepository:
    """Open an independent read session for each catalog operation and return detached data."""

    def __init__(self, sessions: Callable[[], Session]) -> None:
        """Bind a read session factory without acquiring a connection."""
        self._sessions = sessions

    def list_skills(
        self,
        *,
        tenant_id: str,
        keyword: str | None = None,
        page: int = 1,
        limit: int = 20,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Filter and page workspace Skills with their latest version, tags and direct usage."""
        with self._sessions() as session:
            stmt = select(Skill).where(Skill.tenant_id == tenant_id).order_by(Skill.updated_at.desc())
            if keyword:
                like = f"%{escape_like_pattern(keyword.strip())}%"
                stmt = stmt.where(
                    (Skill.name.ilike(like, escape="\\"))
                    | (Skill.display_name.ilike(like, escape="\\"))
                    | (Skill.description.ilike(like, escape="\\"))
                )
            if tags:
                stmt = stmt.where(Skill.id.in_(tagged_skill_ids(tenant_id=tenant_id, tags=tags)))
            total = session.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0
            offset = (page - 1) * limit
            page_rows = session.execute(
                stmt.add_columns(SkillVersion)
                .outerjoin(
                    SkillVersion,
                    (SkillVersion.id == Skill.latest_published_version_id) & (SkillVersion.skill_id == Skill.id),
                )
                .options(load_only(SkillVersion.version_number, SkillVersion.created_at))
                .offset(offset)
                .limit(limit)
            ).all()
            page_skills = [skill for skill, _ in page_rows]
            ref_counts = reference_counts(
                session,
                tenant_id=tenant_id,
                skill_ids=[skill.id for skill in page_skills],
            )
            accounts = accounts_by_id(
                session,
                account_ids=[
                    account_id
                    for skill in page_skills
                    for account_id in (skill.created_by, skill.updated_by)
                    if account_id
                ],
            )
            tags_by_skill_id = skill_tags_by_id(
                session,
                tenant_id=tenant_id,
                skill_ids=[skill.id for skill in page_skills],
            )
            return {
                "data": [
                    serialize_skill(
                        skill,
                        latest=version,
                        tags=tags_by_skill_id.get(skill.id, []),
                        reference_count=ref_counts.get(skill.id, 0),
                        accounts=accounts,
                    )
                    for skill, version in page_rows
                ],
                "has_more": offset + len(page_skills) < total,
                "limit": limit,
                "page": page,
                "total": total,
            }

    def list_tags(self, *, tenant_id: str) -> dict[str, Any]:
        """List workspace Skill tags and their usage counts."""
        with self._sessions() as session:
            return {"data": skill_tag_counts(session, tenant_id=tenant_id)}

    def get_skill(self, *, tenant_id: str, skill_id: str) -> dict[str, Any]:
        """Read an editable Skill with its draft files."""
        with self._sessions() as session:
            return skill_with_files(session, tenant_id=tenant_id, skill_id=skill_id)

    def describe_skill(self, *, tenant_id: str, skill_id: str) -> dict[str, Any]:
        """Fetch metadata and the current publication without loading draft files or version history."""
        with self._sessions() as session:
            skill = require_skill(session, tenant_id=tenant_id, skill_id=skill_id)
            latest = latest_publication(session, skill)
            accounts = accounts_by_id(
                session,
                account_ids=[
                    a for a in (skill.created_by, skill.updated_by, latest.published_by if latest else None) if a
                ],
            )
            tags = skill_tags_by_id(session, tenant_id=tenant_id, skill_ids=[skill.id])
            count = reference_counts(session, tenant_id=tenant_id, skill_ids=[skill.id]).get(skill.id, 0)
            return {
                **serialize_skill(
                    skill, tags=tags.get(skill.id, []), accounts=accounts, reference_count=count, latest=latest
                ),
                "latest_version": serialize_version(
                    latest, accounts=accounts, latest_version_id=skill.latest_published_version_id
                )
                if latest
                else None,
            }

    def draft(self, *, tenant_id: str, skill_id: str) -> Draft:
        """Detach the current workspace draft for ZIP export."""
        with self._sessions() as session:
            skill = require_skill(session, tenant_id=tenant_id, skill_id=skill_id)
            files = list(session.scalars(select(SkillDraftFile).where(SkillDraftFile.skill_id == skill.id)))
            return draft_snapshot(skill, files)

    def file(self, *, tenant_id: str, skill_id: str, path: str) -> DraftFile:
        """Read one scoped entry, rejecting directories and missing paths."""
        with self._sessions() as session:
            skill = require_skill(session, tenant_id=tenant_id, skill_id=skill_id)
            file = session.scalar(
                select(SkillDraftFile).where(
                    SkillDraftFile.skill_id == skill.id,
                    SkillDraftFile.path == path,
                )
            )
            if file is None or file.kind != SkillFileKind.FILE:
                raise SkillManagementServiceError("skill_file_not_found", "skill file was not found", status_code=404)
            return draft_file(file)

    def list_versions(self, *, tenant_id: str, skill_id: str) -> dict[str, Any]:
        """Return the selected Skill history in descending publication order."""
        with self._sessions() as session:
            skill = require_skill(session, tenant_id=tenant_id, skill_id=skill_id)
            versions = list(
                session.scalars(
                    select(SkillVersion)
                    .where(SkillVersion.skill_id == skill.id)
                    .order_by(SkillVersion.version_number.desc())
                )
            )
            accounts = accounts_by_id(
                session,
                account_ids=[version.published_by for version in versions if version.published_by],
            )
            return {
                "data": [
                    serialize_version(
                        version,
                        accounts=accounts,
                        latest_version_id=skill.latest_published_version_id,
                    )
                    for version in versions
                ]
            }

    def publication(self, *, tenant_id: str, skill_id: str, version_id: str | None) -> Publication:
        """Select a specific version or the latest publication, never a draft."""
        with self._sessions() as session:
            skill = require_skill(session, tenant_id=tenant_id, skill_id=skill_id)
            if version_id is not None:
                version = require_version(session, skill_id=skill.id, version_id=version_id)
            else:
                if skill.latest_published_version_id is None:
                    raise SkillManagementServiceError("skill_not_published", "skill is not published", status_code=404)
                version = latest_publication(session, skill)
                if version is None:
                    raise SkillManagementServiceError(
                        "skill_not_published", "skill published version is missing", status_code=404
                    )
            return Publication(version.manifest.name, version.archive_tool_file_id, version.version_number)

    def version_detail(self, *, tenant_id: str, skill_id: str, version_id: str) -> tuple[dict[str, Any], str]:
        """Read publisher details only for the editor, returning the archive ID from the same row."""
        with self._sessions() as session:
            skill = require_skill(session, tenant_id=tenant_id, skill_id=skill_id)
            version = require_version(session, skill_id=skill.id, version_id=version_id)
            version_payload = serialize_version(
                version,
                accounts=accounts_by_id(
                    session,
                    account_ids=[version.published_by] if version.published_by else [],
                ),
                latest_version_id=skill.latest_published_version_id,
            )
            return version_payload, version.archive_tool_file_id

    def list_agent_bindings(
        self,
        *,
        tenant_id: str,
        agent_id: str,
    ) -> list[BoundSkill]:
        """Return ordered Skill metadata for the selected Agent in this workspace."""
        with self._sessions() as session:
            rows = list(
                session.execute(
                    select(AgentSkillBinding, Skill, SkillVersion)
                    .join(Skill, Skill.id == AgentSkillBinding.skill_id)
                    .outerjoin(
                        SkillVersion,
                        (SkillVersion.id == Skill.latest_published_version_id) & (SkillVersion.skill_id == Skill.id),
                    )
                    .where(
                        AgentSkillBinding.tenant_id == tenant_id,
                        AgentSkillBinding.agent_id == agent_id,
                        Skill.tenant_id == tenant_id,
                    )
                    .order_by(AgentSkillBinding.priority, AgentSkillBinding.created_at, AgentSkillBinding.id)
                )
            )
            skill_ids = [skill.id for _binding, skill, _version in rows]
            file_stats = draft_file_stats(session, skill_ids=skill_ids)
            tags_by_skill_id = skill_tags_by_id(session, tenant_id=tenant_id, skill_ids=skill_ids)
            return [
                serialize_agent_binding_skill(
                    binding=binding,
                    skill=skill,
                    tags=tags_by_skill_id.get(skill.id, []),
                    version=version,
                    file_stat=file_stats.get(skill.id, (0, None)),
                )
                for binding, skill, version in rows
            ]

    def list_skill_references(self, *, tenant_id: str, skill_id: str) -> dict[str, Any]:
        """Return direct Skill consumers for the editor Referenced by panel."""
        with self._sessions() as session:
            skill = require_skill(session, tenant_id=tenant_id, skill_id=skill_id)
            binding_rows = list(
                session.execute(
                    select(AgentSkillBinding, Agent)
                    .join(Agent, Agent.id == AgentSkillBinding.agent_id)
                    .where(
                        AgentSkillBinding.tenant_id == tenant_id,
                        AgentSkillBinding.skill_id == skill.id,
                        Agent.tenant_id == tenant_id,
                    )
                    .order_by(Agent.name)
                )
            )
            agent_ids = [agent.id for _binding, agent in binding_rows]
            workflow_refs = workflow_agent_node_references_by_agent_id(
                session,
                tenant_id=tenant_id,
                agent_ids=agent_ids,
            )

            references: list[dict[str, Any]] = []
            for _binding, agent in binding_rows:
                node_refs = workflow_refs.get(agent.id)
                workflow_only = agent.source == AgentSource.WORKFLOW or agent.scope == AgentScope.WORKFLOW_ONLY
                if not workflow_only or not node_refs:
                    references.append(
                        {
                            "type": "agent",
                            "agent_id": agent.id,
                            "agent_icon": agent.icon,
                            "agent_icon_background": agent.icon_background,
                            "agent_icon_type": agent.icon_type,
                            "name": agent.name,
                            "display_name": agent.name,
                        }
                    )
                if node_refs:
                    references.append(node_refs)
            references.sort(key=lambda item: (0 if item["type"] == "agent" else 1, str(item["display_name"])))
            return {"data": references}

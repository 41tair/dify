"""Atomic workspace Skill edits. No archive, storage or model calls run in a transaction."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import yaml
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from domain.skills import SkillFileKind, SkillFileStorage, SkillIdentity
from libs.datetime_utils import naive_utc_now
from models.account import Tenant
from models.skill import AgentSkillBinding, Skill, SkillDraftFile, SkillVersion
from models.tools import ToolFile
from repositories.agent.agent_skill_bindings import (
    reference_counts,
    replace_agent_skill_bindings,
)
from repositories.skills.catalog import (
    accounts_by_id,
    draft_file,
    draft_snapshot,
    require_skill,
    require_version,
    serialize_file,
    serialize_version,
    skill_accounts,
    skill_record,
)
from repositories.tag_repository import delete_skill_tag_bindings, replace_skill_tag_bindings, skill_tags_by_id
from services.skills.archives import FRONTMATTER_RE as _FRONTMATTER_RE
from services.skills.archives import SKILL_MD as _SKILL_MD
from services.skills.archives import (
    SkillArchiveCodec,
    build_skill_md,
    parse_frontmatter,
    sync_skill_md_text,
)
from services.skills.commands import (
    AssistantDraft,
    DraftNameConflictError,
    PublishSource,
    Replacement,
    Revision,
    SkillCreatePayload,
    SkillDraftFileOperationPayload,
    SkillDraftTreeItemPayload,
    SkillDraftTreePayload,
    SkillMetadataPayload,
    SkillPublishPayload,
    SkillVersionUpdatePayload,
    UploadedVersion,
)
from services.skills.contracts import (
    DraftFile,
    SkillErrorDetail,
    SkillManagementServiceError,
    SkillServiceErrorCode,
    normalize_tags,
)
from services.skills.draft import (
    UNTITLED_DISPLAY_NAME,
    UNTITLED_SKILL_DESCRIPTION,
    UNTITLED_SKILL_NAME_PREFIX,
    DraftMetadata,
    apply_draft_file_operation_to_items,
    build_initial_skill_md,
    validate_draft_tree,
)


def _revision(skill: Skill) -> Revision:
    """Capture the precise edit timestamp and active version of an authorized Skill."""
    return Revision(skill.updated_at, skill.latest_published_version_id)


def _check_revision(skill: Skill, revision: Revision) -> None:
    """Reject a stale upload when an intervening edit or publication changed the target."""
    if _revision(skill) != revision:
        raise SkillManagementServiceError(
            "skill_conflict",
            "skill has been modified by another user",
            status_code=409,
            details={
                "current_updated_at": int(skill.updated_at.timestamp()),
                "expected_updated_at": int(revision.updated_at.timestamp()),
            },
        )


def _metadata(skill: Skill) -> DraftMetadata:
    """Detach the fields the draft validator may change."""
    return DraftMetadata(skill.name, skill.display_name, skill.description, skill.name_manually_edited)


_MAX_SKILLS_PER_WORKSPACE = 500


@dataclass(frozen=True, slots=True)
class SkillEditorRepository:
    """Lock the owning Skill for edits and use unique names and version numbers as final guards."""

    sessions: Callable[[], Session]
    codec: SkillArchiveCodec

    @contextmanager
    def _write(self, *, import_name: str | None = None, editing: bool = False) -> Generator[Session]:
        """Commit a completed mutation once. Translate uniqueness races after rolling back the entire edit."""
        try:
            with self.sessions() as session, session.begin():
                yield session
        except IntegrityError as exc:
            cause = str(exc.orig)
            if "skill_tenant_name_unique" not in cause and "skills.tenant_id, skills.name" not in cause:
                raise
            if editing:
                match = re.search(r"Key \(tenant_id, name\)=\([^,]+,\s*([^)]+)\) already exists", cause)
                raise DraftNameConflictError(match.group(1) if match else None) from exc
            details: dict[str, Any] = {SkillErrorDetail.NAME: import_name} if import_name is not None else {}
            raise SkillManagementServiceError(
                SkillServiceErrorCode.SKILL_NAME_CONFLICT, "skill name already exists", details=details
            ) from exc

    def _build_draft_rows_from_tree(
        self, session: Session, *, skill: Skill, payload: SkillDraftTreePayload, strict_frontmatter: bool = True
    ) -> list[SkillDraftFile]:
        """Validate the pending tree and enforce the scoped unique name before staging the edit."""
        state = _metadata(skill)
        entries = validate_draft_tree(
            skill=state, payload=payload, strict_frontmatter=strict_frontmatter, codec=self.codec
        )
        if state.name != skill.name and not strict_frontmatter:
            self._ensure_skill_name_available(
                session, tenant_id=skill.tenant_id, current_skill_id=skill.id, name=state.name
            )
        skill.name = state.name
        skill.name_manually_edited = state.name_manually_edited
        skill.description = state.description
        skill.display_name = state.display_name
        return [
            SkillDraftFile(
                skill_id=skill.id,
                path=file.path,
                kind=file.kind,
                storage=file.storage,
                mime_type=file.mime_type,
                content_text=file.content_text,
                tool_file_id=file.tool_file_id,
                size=file.size,
                hash=file.hash,
            )
            for file in entries
        ]

    def create_skill(self, *, tenant_id: str, user_id: str, payload: SkillCreatePayload) -> dict[str, Any]:
        """Create the named or placeholder Skill, its tags and initial draft together in this workspace."""
        with self._write() as session:
            self._lock_workspace(session, tenant_id=tenant_id)
            self._enforce_workspace_skill_limit(session, tenant_id=tenant_id)
            skill_name = payload.name or self._generate_untitled_skill_name(session, tenant_id=tenant_id)
            display_name = payload.display_name or (UNTITLED_DISPLAY_NAME if payload.name is None else skill_name)
            description = payload.description or ("" if payload.name is None else UNTITLED_SKILL_DESCRIPTION)
            skill = Skill(
                tenant_id=tenant_id,
                name=skill_name,
                display_name=display_name,
                icon=payload.icon,
                description=description,
                name_manually_edited=payload.name is not None,
                created_by=user_id,
                updated_by=user_id,
            )
            session.add(skill)
            session.flush()
            self._sync_skill_tag_bindings(
                session,
                tenant_id=tenant_id,
                user_id=user_id,
                skill_id=skill.id,
                tags=payload.tags,
            )
            initial_skill_md = build_initial_skill_md(skill=_metadata(skill))
            initial_skill_md_bytes = initial_skill_md.encode("utf-8")
            draft_file = SkillDraftFile(
                skill_id=skill.id,
                path=_SKILL_MD,
                kind=SkillFileKind.FILE,
                storage=SkillFileStorage.TEXT,
                mime_type="text/markdown",
                content_text=initial_skill_md,
                size=len(initial_skill_md_bytes),
                hash=hashlib.sha256(initial_skill_md_bytes).hexdigest(),
            )
            session.add(draft_file)
            session.flush()
            files = [serialize_file(draft_file)]
            return {
                **skill_record(session, skill, tags=payload.tags, accounts=skill_accounts(session, skill=skill)),
                "files": files,
            }

    def update_metadata(
        self,
        *,
        tenant_id: str,
        user_id: str,
        skill_id: str,
        payload: SkillMetadataPayload,
    ) -> dict[str, Any]:
        """Update an existing workspace skill after checking the supplied revision.

        Renames persist the display name in both the skill and its text draft in
        one transaction, preserving the skill identifier. Missing skills, stale
        revisions, or invalid frontmatter fail before committing any changes.
        """
        with self._write() as session:
            skill = require_skill(session, tenant_id=tenant_id, skill_id=skill_id, lock=True)
            self._check_expected_updated_at(skill, payload.expected_updated_at)
            if payload.display_name is not None:
                skill.display_name = payload.display_name
                self._sync_draft_display_name(session, skill=skill)
            if payload.icon is not None:
                skill.icon = payload.icon
            if payload.tags is not None:
                self._sync_skill_tag_bindings(
                    session,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    skill_id=skill.id,
                    tags=payload.tags,
                )
            skill.updated_by = user_id
            session.flush()
            session.refresh(skill)
            tags_by_skill_id = skill_tags_by_id(session, tenant_id=tenant_id, skill_ids=[skill.id])
            return skill_record(
                session,
                skill,
                tags=tags_by_skill_id.get(skill.id, []),
                accounts=skill_accounts(session, skill=skill),
            )

    def replace_draft_tree(
        self,
        *,
        tenant_id: str,
        user_id: str,
        skill_id: str,
        payload: SkillDraftTreePayload,
    ) -> dict[str, Any]:
        """Replace all draft files only if the supplied revision is still current."""
        with self._write() as session:
            skill = require_skill(session, tenant_id=tenant_id, skill_id=skill_id, lock=True)
            self._check_expected_updated_at(skill, payload.expected_updated_at)
            files = self._build_draft_rows_from_tree(session, skill=skill, payload=payload, strict_frontmatter=False)
            self._replace_draft_rows(session, skill=skill, files=files, user_id=user_id)
            return self._serialize_skill_with_files(session, tenant_id=tenant_id, skill=skill, files=files)

    def _serialize_skill_with_files(
        self,
        session: Session,
        *,
        tenant_id: str,
        skill: Skill,
        files: list[SkillDraftFile],
    ) -> dict[str, Any]:
        """Return the validated draft and account labels before the session closes."""
        return {
            **skill_record(
                session,
                skill,
                tags=skill_tags_by_id(session, tenant_id=tenant_id, skill_ids=[skill.id]).get(skill.id, []),
                accounts=skill_accounts(session, skill=skill),
            ),
            "files": [serialize_file(file) for file in sorted(files, key=lambda item: item.path)],
        }

    @staticmethod
    def _replace_draft_rows(session: Session, *, skill: Skill, files: list[SkillDraftFile], user_id: str) -> None:
        """Stage a validated full tree and its edit timestamp in the caller transaction."""
        session.execute(delete(SkillDraftFile).where(SkillDraftFile.skill_id == skill.id))
        session.flush()
        for file in files:
            session.add(file)
        skill.updated_by = user_id
        skill.updated_at = naive_utc_now()
        session.flush()

    def apply_draft_file_operation(
        self,
        *,
        tenant_id: str,
        user_id: str,
        skill_id: str,
        payload: SkillDraftFileOperationPayload,
    ) -> dict[str, Any]:
        """Apply one draft file operation while preserving full-tree validation invariants."""
        with self._write(editing=True) as session:
            skill = require_skill(session, tenant_id=tenant_id, skill_id=skill_id, lock=True)
            existing_files = list(
                session.scalars(
                    select(SkillDraftFile).where(SkillDraftFile.skill_id == skill.id).order_by(SkillDraftFile.path)
                )
            )
            try:
                self._check_expected_updated_at(skill, payload.expected_updated_at)
            except SkillManagementServiceError as exc:
                current_file = next((file for file in existing_files if file.path == payload.path), None)
                if current_file is not None:
                    details = {
                        "current_file_hash": current_file.hash,
                        "current_file_path": current_file.path,
                        "current_file_updated_at": int(skill.updated_at.timestamp()),
                    }
                    if current_file.content_text is not None:
                        details["current_file_content"] = current_file.content_text
                    exc.details.update(details)
                raise
            draft_items = self._draft_payload_items_from_rows(existing_files)
            updated_items = apply_draft_file_operation_to_items(draft_items, payload)
            files = self._build_draft_rows_from_tree(
                session,
                skill=skill,
                payload=SkillDraftTreePayload(files=updated_items),
                strict_frontmatter=False,
            )
            existing_files_by_path = {file.path: file for file in existing_files}
            next_paths = {file.path for file in files}
            for existing_path, existing_file in existing_files_by_path.items():
                if existing_path not in next_paths:
                    session.delete(existing_file)
            for file in files:
                draft_file = existing_files_by_path.get(file.path)
                if draft_file is None:
                    session.add(file)
                else:
                    draft_file.kind = file.kind
                    draft_file.storage = file.storage
                    draft_file.mime_type = file.mime_type
                    draft_file.content_text = file.content_text
                    draft_file.tool_file_id = file.tool_file_id
                    draft_file.size = file.size
                    draft_file.hash = file.hash
            skill.updated_by = user_id
            skill.updated_at = naive_utc_now()
            session.flush()
            return {
                **skill_record(
                    session,
                    skill,
                    tags=skill_tags_by_id(session, tenant_id=tenant_id, skill_ids=[skill.id]).get(skill.id, []),
                    accounts=skill_accounts(session, skill=skill),
                ),
                "files": [serialize_file(file) for file in sorted(files, key=lambda item: item.path)],
            }

    def update_version(
        self,
        *,
        tenant_id: str,
        skill_id: str,
        version_id: str,
        payload: SkillVersionUpdatePayload,
    ) -> dict[str, Any]:
        """Update the scoped publication label and note without replacing its archive."""
        with self._write() as session:
            skill = require_skill(session, tenant_id=tenant_id, skill_id=skill_id, lock=True)
            version = require_version(session, skill_id=skill.id, version_id=version_id)
            version.version_name = self._version_name_from_payload(payload.version_name)
            version.publish_note = payload.publish_note
            session.flush()
            session.refresh(version)
            return serialize_version(
                version,
                accounts=accounts_by_id(
                    session,
                    account_ids=[version.published_by] if version.published_by else [],
                ),
                latest_version_id=skill.latest_published_version_id,
            )

    def delete_version(self, *, tenant_id: str, user_id: str, skill_id: str, version_id: str) -> dict[str, Any]:
        """Delete only the scoped version and repoint the latest publication if necessary."""
        with self._write() as session:
            skill = require_skill(session, tenant_id=tenant_id, skill_id=skill_id, lock=True)
            version = require_version(session, skill_id=skill.id, version_id=version_id)
            was_latest = skill.latest_published_version_id == version.id
            session.delete(version)
            session.flush()
            replacement = None
            latest_published_version_id = skill.latest_published_version_id
            if was_latest:
                replacement = session.scalar(
                    select(SkillVersion)
                    .where(SkillVersion.skill_id == skill.id)
                    .order_by(SkillVersion.version_number.desc())
                    .limit(1)
                )
                skill.latest_published_version_id = replacement.id if replacement is not None else None
                latest_published_version_id = skill.latest_published_version_id
                skill.updated_by = user_id
            session.flush()
            return {
                "id": version_id,
                "deleted": True,
                "latest_published_version_id": latest_published_version_id,
            }

    def duplicate_skill(self, *, tenant_id: str, user_id: str, skill_id: str) -> dict[str, Any]:
        """Create an unpublished copy of the current saved draft."""
        with self._write() as session:
            source = require_skill(session, tenant_id=tenant_id, skill_id=skill_id, lock=True)
            self._lock_workspace(session, tenant_id=tenant_id)
            self._enforce_workspace_skill_limit(session, tenant_id=tenant_id)
            new_name = self._next_copy_name(session, tenant_id=tenant_id, source_name=source.name)
            duplicate = Skill(
                tenant_id=tenant_id,
                name=new_name,
                display_name=f"{source.display_name} (copy)",
                icon=source.icon,
                description=source.description,
                name_manually_edited=True,
                created_by=user_id,
                updated_by=user_id,
            )
            session.add(duplicate)
            session.flush()
            duplicate_id = duplicate.id
            self._sync_skill_tag_bindings(
                session,
                tenant_id=tenant_id,
                user_id=user_id,
                skill_id=duplicate.id,
                tags=skill_tags_by_id(session, tenant_id=tenant_id, skill_ids=[source.id]).get(source.id, []),
            )
            source_draft_files = list(
                session.scalars(select(SkillDraftFile).where(SkillDraftFile.skill_id == source.id))
            )
            files = [self._copy_draft_file(file, skill_id=duplicate_id) for file in source_draft_files]
            for file in files:
                if file.path == _SKILL_MD and file.content_text is not None:
                    synced_content = sync_skill_md_text(duplicate, file.content_text)
                    file.content_text = synced_content
                    file.size = len(synced_content.encode("utf-8"))
                    file.hash = hashlib.sha256(synced_content.encode("utf-8")).hexdigest()
                session.add(file)
            session.flush()
            session.refresh(duplicate)
            duplicate_tags = skill_tags_by_id(session, tenant_id=tenant_id, skill_ids=[duplicate.id]).get(
                duplicate.id, []
            )
            return {
                **skill_record(
                    session, duplicate, tags=duplicate_tags, accounts=skill_accounts(session, skill=duplicate)
                ),
                "files": [serialize_file(file) for file in sorted(files, key=lambda item: item.path)],
            }

    def delete_skill(self, *, tenant_id: str, skill_id: str, confirmation_name: str | None = None) -> dict[str, Any]:
        """Check the name confirmation for referenced Skills before removing scoped metadata and draft bindings."""
        with self._write() as session:
            skill = require_skill(session, tenant_id=tenant_id, skill_id=skill_id, lock=True)
            reference_count = reference_counts(session, tenant_id=tenant_id, skill_ids=[skill.id]).get(skill.id, 0)
            if reference_count > 0 and confirmation_name != skill.display_name:
                raise SkillManagementServiceError(
                    "skill_delete_confirmation_required",
                    "skill is referenced and requires name confirmation",
                    status_code=409,
                )

            session.execute(
                delete(AgentSkillBinding).where(
                    AgentSkillBinding.tenant_id == tenant_id, AgentSkillBinding.skill_id == skill.id
                )
            )
            session.execute(delete(SkillVersion).where(SkillVersion.skill_id == skill.id))
            session.execute(delete(SkillDraftFile).where(SkillDraftFile.skill_id == skill.id))
            delete_skill_tag_bindings(session, workspace_id=tenant_id, skill_id=skill.id)
            session.delete(skill)
            return {"id": skill_id, "deleted": True}

    def replace_agent_bindings(
        self, *, tenant_id: str, user_id: str, agent_id: str, skill_ids: list[str]
    ) -> dict[str, Any]:
        """Commit only the selected Agent's draft bindings, leaving published snapshots intact."""
        with self._write() as session:
            return replace_agent_skill_bindings(
                session, tenant_id=tenant_id, user_id=user_id, agent_id=agent_id, skill_ids=skill_ids
            )

    def preflight_import(self, *, tenant_id: str, name: str) -> None:
        """Reject a full workspace or existing name before storing any uploaded binaries."""
        with self.sessions() as session:
            self._enforce_workspace_skill_limit(session, tenant_id=tenant_id)
            self._reject_taken_skill_name(session, tenant_id=tenant_id, name=name)

    def insert_draft(
        self, *, tenant_id: str, user_id: str, identity: SkillIdentity, payload: SkillDraftTreePayload
    ) -> dict[str, Any]:
        """Recheck capacity and create metadata and files atomically after uploads."""
        with self._write(import_name=identity.name) as session:
            self._lock_workspace(session, tenant_id=tenant_id)
            self._enforce_workspace_skill_limit(session, tenant_id=tenant_id)
            skill = Skill(
                tenant_id=tenant_id,
                name=identity.name,
                display_name=identity.display_name,
                description=identity.description[:1024],
                icon="📄",
                name_manually_edited=True,
                created_by=user_id,
                updated_by=user_id,
            )
            session.add(skill)
            session.flush()
            files = self._build_draft_rows_from_tree(session, skill=skill, payload=payload)
            session.add_all(files)
            session.flush()
            return self._serialize_skill_with_files(session, tenant_id=tenant_id, skill=skill, files=files)

    def prepare_replacement(self, *, tenant_id: str, skill_id: str, expected_updated_at: int | None) -> Replacement:
        """Check the wire revision before parsing, then detach reuse candidates and the precise revision."""
        with self.sessions() as session:
            skill = require_skill(session, tenant_id=tenant_id, skill_id=skill_id)
            self._check_expected_updated_at(skill, expected_updated_at)
            return Replacement(skill.name, _revision(skill), self._reuse_candidate_ids(session, skill=skill))

    def replace_archive(
        self,
        *,
        tenant_id: str,
        user_id: str,
        skill_id: str,
        revision: Revision,
        payload: SkillDraftTreePayload,
        display_name: str | None,
        restore_version_id: str | None,
    ) -> dict[str, Any]:
        """Revalidate ownership and revision after upload. Replace only the draft in this transaction."""
        with self._write() as session:
            skill = require_skill(session, tenant_id=tenant_id, skill_id=skill_id, lock=True)
            _check_revision(skill, revision)
            if restore_version_id is not None:
                require_version(session, skill_id=skill.id, version_id=restore_version_id)
            if display_name is not None:
                skill.display_name = display_name
            files = self._build_draft_rows_from_tree(session, skill=skill, payload=payload)
            self._replace_draft_rows(session, skill=skill, files=files, user_id=user_id)
            if restore_version_id is not None:
                files.sort(key=lambda row: row.path)
            return self._serialize_skill_with_files(session, tenant_id=tenant_id, skill=skill, files=files)

    def prepare_publication(self, *, tenant_id: str, skill_id: str) -> PublishSource:
        """Detach one complete draft for validation and binary reads outside SQL."""
        with self.sessions() as session:
            skill = require_skill(session, tenant_id=tenant_id, skill_id=skill_id)
            files = list(session.scalars(select(SkillDraftFile).where(SkillDraftFile.skill_id == skill.id)))
            return PublishSource(_revision(skill), draft_snapshot(skill, files), skill.name_manually_edited)

    def publish(
        self, *, tenant_id: str, skill_id: str, user_id: str, upload: UploadedVersion, payload: SkillPublishPayload
    ) -> dict[str, Any]:
        """Lock and recheck the draft, then allocate a version and advance its publication pointer atomically."""
        with self._write() as session:
            skill = require_skill(session, tenant_id=tenant_id, skill_id=skill_id, lock=True)
            _check_revision(skill, upload.revision)
            skill.name = upload.identity.name
            skill.display_name = upload.identity.display_name
            skill.description = upload.identity.description
            skill.name_manually_edited = upload.name_manually_edited
            version_number = (
                session.scalar(select(func.max(SkillVersion.version_number)).where(SkillVersion.skill_id == skill.id))
                or 0
            ) + 1
            version = SkillVersion(
                skill_id=skill.id,
                version_number=version_number,
                version_name=self._version_name_from_payload(payload.version_name),
                publish_note=payload.publish_note,
                manifest=upload.manifest,
                archive_tool_file_id=upload.file_id,
                hash_code=self._generate_version_hash_code(
                    skill_id=skill.id, version_number=version_number, archive_digest=upload.digest
                ),
                archive_size=upload.size,
                published_by=user_id,
            )
            session.add(version)
            session.flush()
            skill.latest_published_version_id = version.id
            skill.updated_by = user_id
            return serialize_version(version, latest_version_id=version.id)

    def assistant_draft(self, *, tenant_id: str, skill_id: str) -> tuple[AssistantDraft, list[DraftFile]]:
        """Only read text entries for the model. Return no session or lazy attributes."""
        with self.sessions() as session:
            skill = require_skill(session, tenant_id=tenant_id, skill_id=skill_id)
            files = session.scalars(
                select(SkillDraftFile)
                .where(
                    SkillDraftFile.skill_id == skill.id,
                    SkillDraftFile.kind == SkillFileKind.FILE,
                    SkillDraftFile.storage == SkillFileStorage.TEXT,
                )
                .order_by(SkillDraftFile.path)
            )
            return AssistantDraft(
                skill.name,
                skill.display_name,
                skill.description,
                skill.name_manually_edited,
                skill.latest_published_version_id,
                skill.id,
            ), [draft_file(row) for row in files]

    @staticmethod
    def _lock_workspace(session: Session, *, tenant_id: str) -> None:
        """Serialize capacity checks for creations in an existing workspace."""
        session.scalar(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update())

    @staticmethod
    def _sync_skill_tag_bindings(
        session: Session,
        *,
        tenant_id: str,
        user_id: str,
        skill_id: str,
        tags: list[str],
    ) -> None:
        """Normalize supplied names and stage their bindings in the current workspace transaction."""
        normalized_tags = normalize_tags(tags)
        replace_skill_tag_bindings(
            session,
            workspace_id=tenant_id,
            actor_id=user_id,
            skill_id=skill_id,
            names=normalized_tags,
        )

    @staticmethod
    def _check_expected_updated_at(skill: Skill, expected_updated_at: int | None) -> None:
        """Reject a stale editor timestamp when the client supplied a revision."""
        if expected_updated_at is None:
            return
        current_updated_at = int(skill.updated_at.timestamp())
        if current_updated_at != expected_updated_at:
            raise SkillManagementServiceError(
                "skill_conflict",
                "skill has been modified by another user",
                status_code=409,
                details={
                    "current_updated_at": current_updated_at,
                    "expected_updated_at": expected_updated_at,
                },
            )

    @staticmethod
    def _enforce_workspace_skill_limit(session: Session, *, tenant_id: str) -> None:
        """Reject new drafts at capacity without changing the workspace."""
        skill_count = session.scalar(select(func.count()).select_from(Skill).where(Skill.tenant_id == tenant_id))
        if skill_count is not None and skill_count >= _MAX_SKILLS_PER_WORKSPACE:
            raise SkillManagementServiceError("skill_limit_exceeded", "workspace skill limit exceeded")

    @staticmethod
    def _reject_taken_skill_name(session: Session, *, tenant_id: str, name: str) -> None:
        """Report the existing workspace identifier for duplicate import names."""
        taken_id = session.scalar(select(Skill.id).where(Skill.tenant_id == tenant_id, Skill.name == name).limit(1))
        if taken_id is not None:
            raise SkillManagementServiceError(
                SkillServiceErrorCode.SKILL_NAME_CONFLICT,
                "skill name already exists",
                details={SkillErrorDetail.SKILL_ID: taken_id},
            )

    @staticmethod
    def _generate_version_hash_code(*, skill_id: str, version_number: int, archive_digest: str) -> str:
        """Bind the published identifier to the Skill, version number and archive digest."""
        payload = f"{skill_id}:{version_number}:{archive_digest}".encode()
        return hashlib.sha256(payload).hexdigest()

    @staticmethod
    def _version_name_from_payload(version_name: str | None) -> str:
        """Trim a supplied version name to the storage limit or return an empty name."""
        explicit_name = (version_name or "").strip()
        return explicit_name[:128]

    @staticmethod
    def _copy_draft_file(file: SkillDraftFile, *, skill_id: str) -> SkillDraftFile:
        """Prepare an unsaved entry for the duplicate while sharing the original file reference."""
        return SkillDraftFile(
            skill_id=skill_id,
            path=file.path,
            kind=file.kind,
            storage=file.storage,
            mime_type=file.mime_type,
            content_text=file.content_text,
            tool_file_id=file.tool_file_id,
            size=file.size,
            hash=file.hash,
        )

    @staticmethod
    def _next_copy_name(session: Session, *, tenant_id: str, source_name: str) -> str:
        """Select an unused copy suffix from the locked workspace."""
        names = set(session.scalars(select(Skill.name).where(Skill.tenant_id == tenant_id)))
        candidate = f"{source_name}-copy"
        if candidate not in names:
            return candidate
        suffix = 2
        while True:
            candidate = f"{source_name}-copy-{suffix}"
            if candidate not in names:
                return candidate
            suffix += 1

    @staticmethod
    def _generate_untitled_skill_name(session: Session, *, tenant_id: str) -> str:
        """Allocate an unused placeholder name within the locked workspace."""
        names = set(session.scalars(select(Skill.name).where(Skill.tenant_id == tenant_id)))
        while True:
            candidate = f"{UNTITLED_SKILL_NAME_PREFIX}-{uuid4().hex[:8]}"
            if candidate not in names:
                return candidate

    @staticmethod
    def _ensure_skill_name_available(
        session: Session,
        *,
        tenant_id: str,
        current_skill_id: str,
        name: str,
    ) -> None:
        """Reject an edit if another Skill in the same workspace already has the proposed name."""
        with session.no_autoflush:
            existing_id = session.scalar(
                select(Skill.id)
                .where(
                    Skill.tenant_id == tenant_id,
                    Skill.id != current_skill_id,
                    Skill.name == name,
                )
                .limit(1)
            )
        if existing_id is not None:
            raise SkillManagementServiceError(
                "skill_name_conflict",
                f'Skill name "{name}" already exists. Please choose a different name.',
                details={"name": name},
            )

    @staticmethod
    def _reuse_candidate_ids(session: Session, *, skill: Skill) -> dict[tuple[str, int], tuple[str, ...]]:
        """Draft rows whose tool file exists in the skill's tenant with the size the row claims."""
        rows = session.execute(
            select(SkillDraftFile.hash, SkillDraftFile.size, SkillDraftFile.tool_file_id)
            .join(ToolFile, ToolFile.id == SkillDraftFile.tool_file_id)
            .where(
                SkillDraftFile.skill_id == skill.id,
                SkillDraftFile.storage == SkillFileStorage.TOOL_FILE,
                SkillDraftFile.hash != "",
                ToolFile.tenant_id == skill.tenant_id,
                ToolFile.size == SkillDraftFile.size,
            )
        ).all()
        candidates: dict[tuple[str, int], tuple[str, ...]] = {}
        for row in rows:
            key = (row.hash, row.size)
            candidates[key] = (*candidates.get(key, ()), row.tool_file_id)
        return candidates

    @staticmethod
    def _draft_payload_items_from_rows(files: list[SkillDraftFile]) -> list[SkillDraftTreeItemPayload]:
        """Convert loaded draft rows to detached items for full-tree validation."""
        return [
            SkillDraftTreeItemPayload(
                path=file.path,
                kind=file.kind,
                storage=file.storage,
                mime_type=file.mime_type,
                content=file.content_text if file.storage == SkillFileStorage.TEXT else None,
                tool_file_id=file.tool_file_id,
                size=file.size,
                hash=file.hash,
            )
            for file in files
        ]

    def _sync_draft_display_name(self, session: Session, *, skill: Skill) -> None:
        """Stage the skill's display name in its draft without changing other metadata.

        The caller owns the transaction and must have checked the skill revision.
        Missing or non-text drafts are left alone; invalid frontmatter raises
        before changing the file. Existing body text is preserved verbatim.
        """
        file = session.scalar(
            select(SkillDraftFile).where(SkillDraftFile.skill_id == skill.id, SkillDraftFile.path == _SKILL_MD)
        )
        if file is None or file.content_text is None:
            return
        content = file.content_text
        match = _FRONTMATTER_RE.match(content)
        if match is None:
            content = (
                build_skill_md(name=skill.name, description=skill.description, display_name=skill.display_name, body="")
                + content
            )
        else:
            frontmatter = parse_frontmatter(content)
            metadata = frontmatter.get("metadata")
            if not isinstance(metadata, dict):
                metadata = {}
            metadata["display-name"] = skill.display_name
            frontmatter["metadata"] = metadata
            serialized = yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False).rstrip()
            content = f"---\n{serialized}\n---\n{content[match.end() :]}"
        file.content_text = content
        file.size = len(content.encode("utf-8"))
        file.hash = hashlib.sha256(content.encode("utf-8")).hexdigest()

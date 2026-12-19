"""Workspace Skill reads. Each catalog call ends before any storage access."""

import hashlib
from dataclasses import dataclass
from typing import Any, Protocol

from domain.skills import SkillFileStorage
from services.agent.workspace_skills import validate_skill_name
from services.skills.archives import ZIP_MIME_TYPE, SkillArchiveCodec, decode_text_payload, guess_mime_type
from services.skills.contracts import (
    BoundSkill,
    Draft,
    DraftFile,
    Publication,
    SkillArchive,
    SkillFileContent,
    SkillManagementServiceError,
    normalize_skill_file_path,
    normalize_tags,
)


class SkillCatalog(Protocol):
    """Resolve workspace-owned data and release the read session before returning."""

    def list_skills(
        self,
        *,
        tenant_id: str,
        keyword: str | None = None,
        page: int = 1,
        limit: int = 20,
        tags: list[str] | None = None,
    ) -> dict[str, Any]: ...
    def list_tags(self, *, tenant_id: str) -> dict[str, Any]: ...
    def get_skill(self, *, tenant_id: str, skill_id: str) -> dict[str, Any]: ...
    def describe_skill(self, *, tenant_id: str, skill_id: str) -> dict[str, Any]: ...
    def draft(self, *, tenant_id: str, skill_id: str) -> Draft: ...
    def file(self, *, tenant_id: str, skill_id: str, path: str) -> DraftFile: ...
    def list_versions(self, *, tenant_id: str, skill_id: str) -> dict[str, Any]: ...
    def version_detail(self, *, tenant_id: str, skill_id: str, version_id: str) -> tuple[dict[str, Any], str]: ...
    def publication(self, *, tenant_id: str, skill_id: str, version_id: str | None) -> Publication: ...
    def list_agent_bindings(self, *, tenant_id: str, agent_id: str) -> list[BoundSkill]: ...
    def list_skill_references(self, *, tenant_id: str, skill_id: str) -> dict[str, Any]: ...


class SkillFileReader(Protocol):
    def __call__(self, *, tenant_id: str, file_id: str, draft: bool = False) -> bytes:
        """Read a workspace-owned ToolFile, distinguishing missing drafts from missing archives."""
        ...


@dataclass(frozen=True, slots=True)
class SkillReads:
    catalog: SkillCatalog
    codec: SkillArchiveCodec
    read_file: SkillFileReader

    def list_skills(
        self,
        *,
        tenant_id: str,
        keyword: str | None = None,
        page: int = 1,
        limit: int = 20,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Apply the same tag limits and normalization used by the editor before listing."""
        return self.catalog.list_skills(
            tenant_id=tenant_id, keyword=keyword, page=page, limit=limit, tags=normalize_tags(tags or [])
        )

    def get_version(self, *, tenant_id: str, skill_id: str, version_id: str) -> dict[str, Any]:
        """Read file details from exactly the archive selected by this version."""
        metadata, file_id = self.catalog.version_detail(tenant_id=tenant_id, skill_id=skill_id, version_id=version_id)
        payload = self.read_file(tenant_id=tenant_id, file_id=file_id)
        return {**metadata, "files": self.codec.version_files(payload)}

    def preview_file(
        self,
        *,
        tenant_id: str,
        skill_id: str,
        path: str,
        version_id: str | None = None,
    ) -> dict[str, Any]:
        """Expose text content only, rejecting binary previews with the established 415 response."""
        file = self.pull_file(tenant_id=tenant_id, skill_id=skill_id, path=path, version_id=version_id)
        if file.content is None:
            raise SkillManagementServiceError(
                "skill_file_preview_unsupported",
                "skill file is not text-previewable",
                status_code=415,
            )
        return {
            "path": file.path,
            "mime_type": file.mime_type,
            "content": file.content,
            "size": file.size,
            "hash": file.hash,
        }

    def pull_file(
        self,
        *,
        tenant_id: str,
        skill_id: str,
        path: str,
        version_id: str | None = None,
    ) -> SkillFileContent:
        """Resolve one draft or versioned Skill file as bytes for preview/download."""
        normalized_path = normalize_skill_file_path(path)
        if version_id:
            version = self.catalog.publication(tenant_id=tenant_id, skill_id=skill_id, version_id=version_id)
            archive = self.read_file(tenant_id=tenant_id, file_id=version.file_id)
            return self.codec.file_content(archive, path=normalized_path)

        file = self.catalog.file(tenant_id=tenant_id, skill_id=skill_id, path=normalized_path)
        mime_type = file.mime_type or guess_mime_type(file.path)
        filename = file.path.rsplit("/", 1)[-1]
        decoded_content: str | None
        if file.storage == SkillFileStorage.TEXT:
            decoded_content = file.content_text or ""
            payload = decoded_content.encode("utf-8")
        elif file.storage == SkillFileStorage.TOOL_FILE and file.tool_file_id is not None:
            payload = self.read_file(draft=True, tenant_id=tenant_id, file_id=file.tool_file_id)
            decoded_content = decode_text_payload(file.path, payload)
        else:
            raise SkillManagementServiceError("invalid_skill_file", "skill file storage is invalid")
        return SkillFileContent(
            filename=filename,
            path=file.path,
            mime_type=mime_type,
            payload=payload,
            content=decoded_content,
            size=len(payload),
            hash=hashlib.sha256(payload).hexdigest(),
        )

    def export_archive(self, *, tenant_id: str, skill_id: str, version_id: str | None = None) -> SkillArchive:
        """Export the saved draft unless a particular immutable publication was requested."""
        if version_id is None:
            draft = self.catalog.draft(tenant_id=tenant_id, skill_id=skill_id)
            payload, _ = self.codec.build_archive(
                draft=draft,
                load_binary=lambda file_id: self.read_file(tenant_id=tenant_id, file_id=file_id, draft=True),
            )
            return SkillArchive(f"{draft.identity.name}.zip", ZIP_MIME_TYPE, payload)
        return self._published_archive(tenant_id=tenant_id, skill_id=skill_id, version_id=version_id)

    def pull_published_archive(self, *, tenant_id: str, skill_id: str) -> SkillArchive:
        """Serve the current published bytes to the internal runtime without accepting a draft selector."""
        return self._published_archive(tenant_id=tenant_id, skill_id=skill_id, version_id=None)

    def _published_archive(self, *, tenant_id: str, skill_id: str, version_id: str | None) -> SkillArchive:
        """Name downloads from the selected publication. Unusable historical names fall back to the Skill ID."""
        version = self.catalog.publication(tenant_id=tenant_id, skill_id=skill_id, version_id=version_id)
        suffix = f"-v{version.version_number}" if version_id is not None else ""
        payload = self.read_file(tenant_id=tenant_id, file_id=version.file_id)
        name = version.name
        if not name:
            identity = self.codec.read_legacy_identity(payload)
            name = identity.name if identity else None
        try:
            filename = validate_skill_name(name) if name else skill_id
        except ValueError:
            filename = skill_id
        return SkillArchive(f"{filename}{suffix}.zip", ZIP_MIME_TYPE, payload)

    def list_agent_bindings(self, *, tenant_id: str, agent_id: str) -> dict[str, Any]:
        """Resolve missing legacy identities after detaching the ordered binding facts."""
        skills = self.catalog.list_agent_bindings(tenant_id=tenant_id, agent_id=agent_id)
        data = []
        for skill in skills:
            row = skill.metadata
            if skill.legacy_archive_id is not None:
                try:
                    payload = self.read_file(tenant_id=tenant_id, file_id=skill.legacy_archive_id)
                except SkillManagementServiceError:
                    identity = None
                else:
                    identity = self.codec.read_legacy_identity(payload)
                if identity is not None:
                    row = {
                        **row,
                        "name": identity.name,
                        "display_name": identity.display_name,
                        "description": identity.description,
                    }
            data.append(row)
        return {"agent_id": agent_id, "skill_ids": [row["id"] for row in data], "data": data}

    def list_tags(self, *, tenant_id: str) -> dict[str, Any]:
        """Return the workspace tag filters including counts."""
        return self.catalog.list_tags(tenant_id=tenant_id)

    def get_skill(self, *, tenant_id: str, skill_id: str) -> dict[str, Any]:
        """Expose the saved draft and files to the editor."""
        return self.catalog.get_skill(tenant_id=tenant_id, skill_id=skill_id)

    def describe_skill(self, *, tenant_id: str, skill_id: str) -> dict[str, Any]:
        """Expose the current identity and latest publication without draft files."""
        return self.catalog.describe_skill(tenant_id=tenant_id, skill_id=skill_id)

    def list_versions(self, *, tenant_id: str, skill_id: str) -> dict[str, Any]:
        """Return all versions of the selected workspace Skill, newest first."""
        return self.catalog.list_versions(tenant_id=tenant_id, skill_id=skill_id)

    def list_skill_references(self, *, tenant_id: str, skill_id: str) -> dict[str, Any]:
        """List direct consumers within the selected workspace."""
        return self.catalog.list_skill_references(tenant_id=tenant_id, skill_id=skill_id)

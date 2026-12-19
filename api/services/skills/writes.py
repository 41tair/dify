"""Workspace Skill mutations with detached uploads and transaction-scoped publication."""

from __future__ import annotations

import hashlib
import io
import logging
import posixpath
import re
import zipfile
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol

from domain.skills import SkillFileKind, SkillFileStorage, SkillIdentity
from libs.archive_writer import is_os_junk
from services.entities.file_access import StoredToolFile
from services.skills.archives import SKILL_MD as _SKILL_MD
from services.skills.archives import ZIP_MIME_TYPE as _ZIP_MIME_TYPE
from services.skills.archives import (
    SkillArchiveCodec,
    decode_text_payload,
    display_name_from_frontmatter,
    guess_mime_type,
    normalize_newlines,
    parse_frontmatter,
    size_text,
)
from services.skills.commands import (
    PublishSource,
    Replacement,
    Revision,
    SkillAuthoringEditor,
    SkillCreatePayload,
    SkillDraftFileCheckItemPayload,
    SkillDraftFileCheckPayload,
    SkillDraftFileOperationPayload,
    SkillDraftTreeItemPayload,
    SkillDraftTreePayload,
    SkillImportPayload,
    SkillMetadataPayload,
    SkillOverwritePayload,
    SkillPublishPayload,
    SkillRestorePayload,
    SkillVersionUpdatePayload,
    UploadedVersion,
)
from services.skills.contracts import (
    Draft,
    SkillFileReader,
    SkillManagementServiceError,
    SkillServiceErrorCode,
    SkillSource,
    normalize_skill_file_path,
)
from services.skills.draft import (
    DraftMetadata,
    require_frontmatter_description,
    require_frontmatter_name,
    sync_skill_metadata_from_skill_md,
)

logger = logging.getLogger(__name__)
_MAX_AGENT_SKILLS = 20
_FILE_EXTENSION_RE = re.compile(r"\.[A-Za-z0-9][A-Za-z0-9._+-]*\Z")


@dataclass(frozen=True, slots=True)
class _BinaryArchiveEntry:
    path: str
    payload: bytes


@dataclass(frozen=True, slots=True)
class _SkillArchiveContents:
    """Directories and text files are final draft items; binaries still need a stored tool file."""

    entries: tuple[SkillDraftTreeItemPayload | _BinaryArchiveEntry, ...]
    metadata: dict[str, Any]
    skill_md_content: str


@dataclass(frozen=True, slots=True)
class _SkillPackage:
    contents: _SkillArchiveContents
    name: str
    description: str


@dataclass(slots=True)
class _ToolFileUploads:
    """Tool files one request stores or reuses.

    ``candidate_ids`` maps a draft row's claimed ``(sha256, size)`` to its tool file ids. The claim is
    client-set, so ``stored_digests`` caches the sha256 of each candidate's real bytes (None if unreadable).
    """

    tenant_id: str
    user_id: str
    candidate_ids: Mapping[tuple[str, int], tuple[str, ...]] = field(default_factory=dict)
    stored_digests: dict[str, str | None] = field(default_factory=dict)
    created: list[StoredToolFile] = field(default_factory=list)


class SkillEditor(SkillAuthoringEditor, Protocol):
    """Scope mutations to the workspace, lock targets and commit each change before returning.

    Imports must enforce capacity and unique names. Replacement and publication recheck
    the exact revision selected before storage. Failed mutations leave no staged rows.
    """

    def create_skill(self, *, tenant_id: str, user_id: str, payload: SkillCreatePayload) -> dict[str, Any]: ...
    def update_metadata(
        self, *, tenant_id: str, user_id: str, skill_id: str, payload: SkillMetadataPayload
    ) -> dict[str, Any]: ...
    def replace_draft_tree(
        self, *, tenant_id: str, user_id: str, skill_id: str, payload: SkillDraftTreePayload
    ) -> dict[str, Any]: ...
    def update_version(
        self, *, tenant_id: str, skill_id: str, version_id: str, payload: SkillVersionUpdatePayload
    ) -> dict[str, Any]: ...
    def delete_version(self, *, tenant_id: str, user_id: str, skill_id: str, version_id: str) -> dict[str, Any]: ...
    def duplicate_skill(self, *, tenant_id: str, user_id: str, skill_id: str) -> dict[str, Any]: ...
    def delete_skill(
        self, *, tenant_id: str, skill_id: str, confirmation_name: str | None = None
    ) -> dict[str, Any]: ...

    """Validate cardinality and preserve caller order when replacing only draft membership."""

    def replace_agent_bindings(
        self, *, tenant_id: str, user_id: str, agent_id: str, skill_ids: list[str]
    ) -> dict[str, Any]: ...
    def preflight_import(self, *, tenant_id: str, name: str) -> None: ...
    def insert_draft(
        self, *, tenant_id: str, user_id: str, identity: SkillIdentity, payload: SkillDraftTreePayload
    ) -> dict[str, Any]: ...
    def prepare_replacement(self, *, tenant_id: str, skill_id: str, expected_updated_at: int | None) -> Replacement: ...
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
    ) -> dict[str, Any]: ...
    def prepare_publication(self, *, tenant_id: str, skill_id: str) -> PublishSource: ...
    def publish(
        self, *, tenant_id: str, skill_id: str, user_id: str, upload: UploadedVersion, payload: SkillPublishPayload
    ) -> dict[str, Any]: ...


class SkillUploadWriter(Protocol):
    def create_file_by_raw(
        self, *, user_id: str, tenant_id: str, conversation_id: None, file_binary: bytes, mimetype: str, filename: str
    ) -> StoredToolFile:
        """Store a new workspace file and return its committed reference."""
        ...


class DiscardUploads(Protocol):
    def __call__(self, *, tenant_id: str, files: list[StoredToolFile]) -> None:
        """Discard only files created for the failed request after SQL rollback."""
        ...


@dataclass(frozen=True, slots=True)
class SkillWrites:
    editor: SkillEditor
    catalog: SkillSource
    codec: SkillArchiveCodec
    max_archive_bytes: Callable[[], int]
    uploads: SkillUploadWriter
    read_file: SkillFileReader
    discard: DiscardUploads
    accepts_size: Callable[[str, int], bool]

    def create_skill(self, *, tenant_id: str, user_id: str, payload: SkillCreatePayload) -> dict[str, Any]:
        """Create the named or placeholder Skill, its tags and initial draft together in this workspace."""
        return self.editor.create_skill(tenant_id=tenant_id, user_id=user_id, payload=payload)

    def update_metadata(
        self, *, tenant_id: str, user_id: str, skill_id: str, payload: SkillMetadataPayload
    ) -> dict[str, Any]:
        """Update an existing workspace skill after checking the supplied revision."""
        return self.editor.update_metadata(tenant_id=tenant_id, user_id=user_id, skill_id=skill_id, payload=payload)

    def replace_draft_tree(
        self, *, tenant_id: str, user_id: str, skill_id: str, payload: SkillDraftTreePayload
    ) -> dict[str, Any]:
        """Replace all draft files only if the supplied revision is still current."""
        return self.editor.replace_draft_tree(tenant_id=tenant_id, user_id=user_id, skill_id=skill_id, payload=payload)

    def apply_draft_file_operation(
        self, *, tenant_id: str, user_id: str, skill_id: str, payload: SkillDraftFileOperationPayload
    ) -> dict[str, Any]:
        """Apply one draft file operation while preserving full-tree validation invariants."""
        return self.editor.apply_draft_file_operation(
            tenant_id=tenant_id, user_id=user_id, skill_id=skill_id, payload=payload
        )

    def update_version(
        self, *, tenant_id: str, skill_id: str, version_id: str, payload: SkillVersionUpdatePayload
    ) -> dict[str, Any]:
        """Update the scoped publication label and note without replacing its archive."""
        return self.editor.update_version(
            tenant_id=tenant_id, skill_id=skill_id, version_id=version_id, payload=payload
        )

    def delete_version(self, *, tenant_id: str, user_id: str, skill_id: str, version_id: str) -> dict[str, Any]:
        """Delete only the scoped version and repoint the latest publication if necessary."""
        return self.editor.delete_version(
            tenant_id=tenant_id, user_id=user_id, skill_id=skill_id, version_id=version_id
        )

    def duplicate_skill(self, *, tenant_id: str, user_id: str, skill_id: str) -> dict[str, Any]:
        """Create an unpublished copy of the current saved draft."""
        return self.editor.duplicate_skill(tenant_id=tenant_id, user_id=user_id, skill_id=skill_id)

    def delete_skill(self, *, tenant_id: str, skill_id: str, confirmation_name: str | None = None) -> dict[str, Any]:
        """Check the name confirmation for referenced Skills before removing scoped metadata and draft bindings."""
        return self.editor.delete_skill(tenant_id=tenant_id, skill_id=skill_id, confirmation_name=confirmation_name)

    def upload_file(
        self,
        *,
        tenant_id: str,
        user_id: str,
        filename: str,
        content: bytes,
        mime_type: str,
    ) -> dict[str, Any]:
        """Store one draft file payload as a ToolFile for later ``upsert_tool_file`` operations."""
        extension = posixpath.splitext(filename)[1].lstrip(".").lower()
        if not self.accepts_size(extension, len(content)):
            raise SkillManagementServiceError(
                "skill_assistant_attachment_too_large",
                "Skill Builder attachment exceeds the configured file size limit",
                status_code=413,
            )
        tool_file = self.uploads.create_file_by_raw(
            user_id=user_id,
            tenant_id=tenant_id,
            conversation_id=None,
            file_binary=content,
            mimetype=mime_type or guess_mime_type(filename),
            filename=filename,
        )
        return {
            "id": tool_file.id,
            "name": tool_file.name,
            "mime_type": tool_file.mimetype,
            "size": tool_file.size,
            "hash": hashlib.sha256(content).hexdigest(),
        }

    def check_draft_files(
        self,
        *,
        tenant_id: str,
        skill_id: str,
        payload: SkillDraftFileCheckPayload,
    ) -> dict[str, Any]:
        """Validate candidate draft file uploads without persisting files."""
        existing_files = self.catalog.draft(tenant_id=tenant_id, skill_id=skill_id).files
        existing_file_paths = {file.path for file in existing_files if file.kind == SkillFileKind.FILE}
        batch_paths: set[str] = set()
        data: dict[str, dict[str, Any]] = {}

        for item in payload.files:
            item_result = self._check_draft_file_candidate(
                item=item,
                existing_file_paths=existing_file_paths,
                batch_paths=batch_paths,
            )
            batch_paths.add(item_result["path"])
            data[item.filename] = item_result

        return {
            "data": data,
        }

    def replace_agent_bindings(
        self,
        *,
        tenant_id: str,
        user_id: str,
        agent_id: str,
        skill_ids: list[str],
    ) -> dict[str, Any]:
        """Reject oversized or duplicate selections before replacing draft Agent membership."""
        if len(skill_ids) > _MAX_AGENT_SKILLS:
            raise SkillManagementServiceError("too_many_agent_skills", "agent skill binding limit exceeded")
        if len(set(skill_ids)) != len(skill_ids):
            raise SkillManagementServiceError("duplicate_skill_binding", "skill binding list contains duplicates")
        return self.editor.replace_agent_bindings(
            tenant_id=tenant_id, user_id=user_id, agent_id=agent_id, skill_ids=skill_ids
        )

    @classmethod
    def _check_draft_file_candidate(
        cls,
        *,
        item: SkillDraftFileCheckItemPayload,
        existing_file_paths: set[str],
        batch_paths: set[str],
    ) -> dict[str, Any]:
        """Check one proposed upload against existing and pending paths without writing files."""
        raw_path = item.path or item.filename
        try:
            path = normalize_skill_file_path(raw_path)
        except ValueError:
            path = raw_path.strip().replace("\\", "/") or item.filename
            path = path.lstrip("/")
            return cls._build_file_check_result(
                item=item,
                path=path,
                error={"code": "invalid_file_path", "message": "skill file path is invalid"},
            )

        filename = posixpath.basename(path)
        extension = cls._file_extension(filename)

        if not filename or filename in {".", ".."}:
            return cls._build_file_check_result(
                item=item,
                path=path,
                error={"code": "invalid_filename", "message": "filename is invalid"},
            )
        elif filename != item.filename and "/" in item.filename.replace("\\", "/"):
            return cls._build_file_check_result(
                item=item,
                path=path,
                error={"code": "invalid_filename", "message": "filename must not include path separators"},
            )

        if extension is None:
            return cls._build_file_check_result(
                item=item,
                path=path,
                error={"code": "missing_file_extension", "message": "file extension is required"},
            )
        elif not _FILE_EXTENSION_RE.fullmatch(extension):
            return cls._build_file_check_result(
                item=item,
                path=path,
                error={"code": "invalid_file_extension", "message": "file extension is invalid"},
            )

        duplicate_in_draft = path in existing_file_paths
        duplicate_in_batch = path in batch_paths
        if duplicate_in_draft:
            return cls._build_file_check_result(
                item=item,
                path=path,
                error={"code": "file_already_exists", "message": "file already exists in the draft"},
            )
        if duplicate_in_batch:
            return cls._build_file_check_result(
                item=item,
                path=path,
                error={"code": "duplicate_file_path", "message": "file path is duplicated in this batch"},
            )

        return cls._build_file_check_result(
            item=item,
            path=path,
        )

    @classmethod
    def _build_file_check_result(
        cls,
        *,
        item: SkillDraftFileCheckItemPayload,
        path: str,
        error: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Build a response for one proposed path, including applicable rejection details."""
        filename = posixpath.basename(path)
        extension = cls._file_extension(filename)
        return {
            "errors": [error] if error else [],
            "extension": extension or "",
            "filename": filename,
            "mime_type": item.mime_type or guess_mime_type(path),
            "path": path,
            "size": item.size,
        }

    @staticmethod
    def _file_extension(filename: str) -> str | None:
        """Extract the supported filename suffix, or return None if there is no valid suffix."""
        if filename in {"", ".", ".."}:
            return None
        suffix = posixpath.splitext(filename)[1]
        return suffix or None

    def publish_skill(
        self, *, tenant_id: str, user_id: str, skill_id: str, payload: SkillPublishPayload
    ) -> dict[str, Any]:
        """Validate and upload one snapshot, then atomically activate it only if the draft is still current."""
        source = self.editor.prepare_publication(tenant_id=tenant_id, skill_id=skill_id)
        current = source.draft.identity
        state = DraftMetadata(current.name, current.display_name, current.description, source.name_manually_edited)
        skill_md = next((entry for entry in source.draft.files if entry.path == _SKILL_MD), None)
        if skill_md is not None and skill_md.content_text is not None:
            sync_skill_metadata_from_skill_md(skill=state, content=skill_md.content_text)
        identity = state.identity()
        archive, manifest = self.codec.build_archive(
            draft=Draft(identity, source.draft.files),
            load_binary=lambda file_id: self.read_file(tenant_id=tenant_id, file_id=file_id, draft=True),
        )
        manifest = manifest.model_copy(
            update={"name": identity.name, "display_name": identity.display_name, "description": identity.description}
        )
        pending = _ToolFileUploads(tenant_id=tenant_id, user_id=user_id)
        with self._discard_uploads_on_failure(uploads=pending):
            stored = self.uploads.create_file_by_raw(
                user_id=user_id,
                tenant_id=tenant_id,
                conversation_id=None,
                file_binary=archive,
                mimetype=_ZIP_MIME_TYPE,
                filename=f"{identity.name}.zip",
            )
            pending.created.append(stored)
            uploaded = UploadedVersion(
                source.revision,
                identity,
                state.name_manually_edited,
                manifest,
                stored.id,
                hashlib.sha256(archive).hexdigest(),
                len(archive),
            )
            return self.editor.publish(
                tenant_id=tenant_id, user_id=user_id, skill_id=skill_id, upload=uploaded, payload=payload
            )

    def import_folder(
        self, *, tenant_id: str, user_id: str, skill_id: str | None, content: bytes, expected_updated_at: int | None
    ) -> dict[str, Any]:
        """Create or replace a saved draft from a validated folder without publishing it."""
        if skill_id is None:
            return self.import_skill(
                tenant_id=tenant_id, user_id=user_id, payload=SkillImportPayload(content=content, filename="skill.zip")
            )
        return self.overwrite_skill(
            tenant_id=tenant_id,
            user_id=user_id,
            skill_id=skill_id,
            payload=SkillOverwritePayload(content=content, expected_updated_at=expected_updated_at),
        )

    def import_skill(self, *, tenant_id: str, user_id: str, payload: SkillImportPayload) -> dict[str, Any]:
        """Validate a new package and check workspace rules before storing the first binary."""
        package = self._read_skill_package(payload.content)
        identity = SkillIdentity(
            package.name,
            display_name_from_frontmatter(metadata=package.contents.metadata, name=package.name),
            package.description,
        )
        self.editor.preflight_import(tenant_id=tenant_id, name=package.name)
        uploads = _ToolFileUploads(tenant_id=tenant_id, user_id=user_id)
        with self._discard_uploads_on_failure(uploads=uploads):
            tree = self._store_archive_entries(package.contents, uploads=uploads)
            return self.editor.insert_draft(tenant_id=tenant_id, user_id=user_id, identity=identity, payload=tree)

    def overwrite_skill(
        self, *, tenant_id: str, user_id: str, skill_id: str, payload: SkillOverwritePayload
    ) -> dict[str, Any]:
        """Check the workspace, revision and package name in order before replacing the draft."""
        target = self.editor.prepare_replacement(
            tenant_id=tenant_id, skill_id=skill_id, expected_updated_at=payload.expected_updated_at
        )
        package = self._read_skill_package(payload.content)
        if package.name != target.name:
            raise SkillManagementServiceError(
                SkillServiceErrorCode.SKILL_NAME_MISMATCH,
                "skill package name does not match the existing skill",
                details={"expected": target.name, "got": package.name},
            )
        return self._replace_archive(
            tenant_id=tenant_id,
            user_id=user_id,
            skill_id=skill_id,
            target=target,
            contents=package.contents,
            display_name=display_name_from_frontmatter(metadata=package.contents.metadata, name=package.name),
            restore_version_id=None,
        )

    def restore_version(
        self, *, tenant_id: str, user_id: str, skill_id: str, payload: SkillRestorePayload
    ) -> dict[str, Any]:
        """Read one authorized publication and restore its files without switching the active version."""
        target = self.editor.prepare_replacement(tenant_id=tenant_id, skill_id=skill_id, expected_updated_at=None)
        version = self.catalog.publication(tenant_id=tenant_id, skill_id=skill_id, version_id=payload.version_id)
        archive = self.read_file(tenant_id=tenant_id, file_id=version.file_id)
        contents = self._read_skill_archive(archive_bytes=archive)
        return self._replace_archive(
            tenant_id=tenant_id,
            user_id=user_id,
            skill_id=skill_id,
            target=target,
            contents=contents,
            display_name=None,
            restore_version_id=payload.version_id,
        )

    def _replace_archive(
        self,
        *,
        tenant_id: str,
        user_id: str,
        skill_id: str,
        target: Replacement,
        contents: _SkillArchiveContents,
        display_name: str | None,
        restore_version_id: str | None,
    ) -> dict[str, Any]:
        """Resolve reusable binaries outside SQL and commit the replacement only against the selected revision."""
        uploads = _ToolFileUploads(tenant_id=tenant_id, user_id=user_id, candidate_ids=target.candidates)
        with self._discard_uploads_on_failure(uploads=uploads):
            tree = self._store_archive_entries(contents, uploads=uploads)
            return self.editor.replace_archive(
                tenant_id=tenant_id,
                user_id=user_id,
                skill_id=skill_id,
                revision=target.revision,
                payload=tree,
                display_name=display_name,
                restore_version_id=restore_version_id,
            )

    @contextmanager
    def _discard_uploads_on_failure(self, *, uploads: _ToolFileUploads) -> Generator[None]:
        """Preserve the original failure even if best-effort removal of new objects fails."""
        try:
            yield
        except Exception:
            if uploads.created:
                try:
                    self.discard(tenant_id=uploads.tenant_id, files=uploads.created)
                except Exception:
                    logger.exception("Failed to discard new Skill files for tenant %s", uploads.tenant_id)
            raise

    @staticmethod
    def _strip_single_root(paths: list[str]) -> dict[str, str]:
        """Unwrap one unambiguous package directory and discard entries outside it."""
        if not paths or _SKILL_MD in paths:
            return {path: path for path in paths}
        # Identify the root by the unique top-level `<root>/SKILL.md`, rather than
        # requiring every path to share one first segment: tools like macOS Finder's
        # "Compress" add a sibling `__MACOSX/` metadata folder that must not defeat
        # stripping of the real skill folder. Entries outside the detected root
        # (like `__MACOSX/...`) are dropped rather than passed through, matching
        # skill_package_service._normalize_members(ignore_outside_selected_root=True).
        skill_md_roots = {
            path.split("/", 1)[0] for path in paths if path.count("/") == 1 and path.endswith(f"/{_SKILL_MD}")
        }
        if len(skill_md_roots) != 1:
            return {path: path for path in paths}
        root = next(iter(skill_md_roots))
        prefix = f"{root}/"
        # The explicit wrapper directory represents the new root, not a draft item.
        return {path: path.removeprefix(prefix) for path in paths if path.startswith(prefix)}

    def _read_skill_package(self, content: bytes) -> _SkillPackage:
        """Read an uploaded skill zip and validate the name and description in its SKILL.md."""
        max_bytes = self.max_archive_bytes()
        if len(content) > max_bytes:
            raise SkillManagementServiceError(
                SkillServiceErrorCode.ARCHIVE_TOO_LARGE, f"skill archive is over {size_text(max_bytes)}"
            )
        contents = self._read_skill_archive(archive_bytes=content)
        return _SkillPackage(
            contents=contents,
            name=require_frontmatter_name(contents.metadata, content=contents.skill_md_content),
            description=require_frontmatter_description(contents.metadata, content=contents.skill_md_content),
        )

    def _read_skill_archive(self, *, archive_bytes: bytes) -> _SkillArchiveContents:
        """Check ZIP limits before decoding any member. Defer storage until validation succeeds."""
        try:
            with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
                infos = [
                    info
                    for info in self.codec.validate_archive_limits(archive)
                    if not is_os_junk(normalize_skill_file_path(info.filename.strip("/")))
                ]
                raw_paths = [normalize_skill_file_path(info.filename.strip("/")) for info in infos]
                path_map = self._strip_single_root(raw_paths)
                if _SKILL_MD not in set(path_map.values()):
                    raise SkillManagementServiceError("missing_skill_md", "Skill package must contain SKILL.md")
                entries: list[SkillDraftTreeItemPayload | _BinaryArchiveEntry] = []
                metadata: dict[str, Any] = {}
                skill_md_content = ""
                for info in infos:
                    raw_path = normalize_skill_file_path(info.filename.strip("/"))
                    if raw_path in path_map:
                        path = normalize_skill_file_path(path_map[raw_path])
                        if info.is_dir():
                            entries.append(SkillDraftTreeItemPayload(path=path, kind=SkillFileKind.DIRECTORY))
                        else:
                            payload = archive.read(info)
                            text = decode_text_payload(path, payload)
                            if path == _SKILL_MD:
                                if text is None:
                                    raise SkillManagementServiceError("invalid_skill_md", "SKILL.md must be UTF-8 text")
                                text = normalize_newlines(text)
                                metadata = parse_frontmatter(text)
                                skill_md_content = text
                            if text is None:
                                entries.append(_BinaryArchiveEntry(path=path, payload=payload))
                            else:
                                entries.append(
                                    SkillDraftTreeItemPayload(
                                        path=path,
                                        storage=SkillFileStorage.TEXT,
                                        mime_type=guess_mime_type(path),
                                        content=text,
                                    )
                                )
        except zipfile.BadZipFile as exc:
            raise SkillManagementServiceError("invalid_skill_package", "skill package must be a valid zip") from exc
        return _SkillArchiveContents(entries=tuple(entries), metadata=metadata, skill_md_content=skill_md_content)

    def _store_archive_entries(
        self, contents: _SkillArchiveContents, *, uploads: _ToolFileUploads
    ) -> SkillDraftTreePayload:
        """Map validated archive entries to draft items and record every new binary."""
        items: list[SkillDraftTreeItemPayload] = []
        for entry in contents.entries:
            if isinstance(entry, _BinaryArchiveEntry):
                items.append(self._store_binary_entry(entry, uploads=uploads))
            else:
                items.append(entry)
        return SkillDraftTreePayload(files=items)

    def _store_binary_entry(
        self, entry: _BinaryArchiveEntry, *, uploads: _ToolFileUploads
    ) -> SkillDraftTreeItemPayload:
        """Reuse verified bytes or save a new tenant-owned object with its actual size and hash."""
        digest = hashlib.sha256(entry.payload).hexdigest()
        size = len(entry.payload)
        mime_type = guess_mime_type(entry.path)
        tool_file_id = self._reusable_tool_file_id(uploads, digest=digest, size=size)
        if tool_file_id is None:
            tool_file = self.uploads.create_file_by_raw(
                user_id=uploads.user_id,
                tenant_id=uploads.tenant_id,
                conversation_id=None,
                file_binary=entry.payload,
                mimetype=mime_type,
                filename=entry.path.rsplit("/", 1)[-1],
            )
            uploads.created.append(tool_file)
            tool_file_id = tool_file.id
        return SkillDraftTreeItemPayload(
            path=entry.path,
            storage=SkillFileStorage.TOOL_FILE,
            mime_type=mime_type,
            tool_file_id=tool_file_id,
            size=size,
            hash=digest,
        )

    def _reusable_tool_file_id(self, uploads: _ToolFileUploads, *, digest: str, size: int) -> str | None:
        """Return a candidate only when its stored bytes match the requested digest."""
        for candidate_id in uploads.candidate_ids.get((digest, size), ()):
            if candidate_id not in uploads.stored_digests:
                uploads.stored_digests[candidate_id] = self._stored_tool_file_digest(
                    tenant_id=uploads.tenant_id, tool_file_id=candidate_id
                )
            if uploads.stored_digests[candidate_id] == digest:
                return candidate_id
        return None

    def _stored_tool_file_digest(self, *, tenant_id: str, tool_file_id: str) -> str | None:
        """Read a reuse candidate in its tenant. Unavailable files force a new upload."""
        try:
            payload = self.read_file(draft=True, tenant_id=tenant_id, file_id=tool_file_id)
        except Exception:
            # Reuse is only an optimization; an unreadable candidate means storing a fresh copy.
            logger.warning("Skill draft tool file %s could not be read for reuse", tool_file_id, exc_info=True)
            return None
        return hashlib.sha256(payload).hexdigest()

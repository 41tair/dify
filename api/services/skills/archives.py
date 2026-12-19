"""Shared SKILL.md and ZIP rules for draft exports, publication and Agent reads."""

from __future__ import annotations

import hashlib
import io
import mimetypes
import re
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

import yaml
from yaml.error import MarkedYAMLError

from domain.skills import SkillFileKind, SkillFileStorage, SkillIdentity, SkillVersionManifest, SkillVersionManifestFile
from services.skills.contracts import (
    Draft,
    SkillFileContent,
    SkillManagementServiceError,
    SkillServiceErrorCode,
    normalize_skill_file_path,
)


class SkillMetadata(Protocol):
    @property
    def name(self) -> str: ...
    @property
    def display_name(self) -> str: ...
    @property
    def description(self) -> str: ...


SKILL_MD = "SKILL.md"
ZIP_MIME_TYPE = "application/zip"
FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n)?", re.DOTALL)


def size_text(size_bytes: int) -> str:
    """Format whole MiB limits without rounding smaller configured byte budgets."""
    if size_bytes % (1024 * 1024):
        return f"{size_bytes} bytes"
    return f"{size_bytes // (1024 * 1024)} MiB"


def normalize_newlines(content: str) -> str:
    """Normalize Windows/Mac newlines so SKILL.md frontmatter parsing is stable."""
    return content.replace("\r\n", "\n").replace("\r", "\n")


def parse_frontmatter(content: str) -> dict[str, Any]:
    """Decode SKILL.md metadata or report malformed YAML with its source line."""
    content = normalize_newlines(content)
    match = FRONTMATTER_RE.match(content)
    if match is None:
        return {}
    try:
        payload = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError as exc:
        line = None
        if isinstance(exc, MarkedYAMLError) and exc.problem_mark is not None:
            line = exc.problem_mark.line + 2
        raise SkillManagementServiceError(
            "invalid_skill_md",
            f"SKILL.md frontmatter YAML is invalid: {exc}",
            details={"path": SKILL_MD, "line": line},
        ) from exc
    if not isinstance(payload, dict):
        raise SkillManagementServiceError("invalid_skill_md", "SKILL.md frontmatter must be a mapping")
    if not all(isinstance(key, str) for key in payload):
        raise SkillManagementServiceError(
            "invalid_skill_md",
            "SKILL.md frontmatter keys must be strings",
            details={"path": SKILL_MD},
        )
    return payload


def display_name_from_frontmatter(*, metadata: dict[str, Any], name: str) -> str:
    """Use the declared display name or derive one from the published name."""
    custom_metadata = metadata.get("metadata")
    if isinstance(custom_metadata, dict):
        display_name = custom_metadata.get("display-name") or custom_metadata.get("display_name")
        if isinstance(display_name, str) and display_name.strip():
            return display_name.strip()[:128]
    return " ".join(part.capitalize() for part in name.split("-"))[:128]


def guess_mime_type(path: str) -> str:
    """Infer the MIME type from the file path with a binary fallback."""
    return mimetypes.guess_type(path)[0] or "application/octet-stream"


def decode_text_payload(path: str, payload: bytes) -> str | None:
    """Return previewable UTF-8 text or None for binary content."""
    mime_type = guess_mime_type(path)
    text_extensions = (".md", ".py", ".js", ".json", ".yaml", ".yml", ".csv", ".txt")
    if mime_type.startswith("text/") or path.endswith(text_extensions):
        try:
            return payload.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if b"\x00" in payload[:1024]:
        return None
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        return None


def sync_skill_md_text(skill: SkillMetadata, content: str) -> str:
    """Apply the supplied identity while preserving custom metadata and the document body."""
    body = FRONTMATTER_RE.sub("", content, count=1)
    metadata = parse_frontmatter(content)
    custom_metadata = metadata.get("metadata")
    if not isinstance(custom_metadata, dict):
        custom_metadata = {}
    return build_skill_md(
        name=skill.name,
        description=skill.description,
        display_name=skill.display_name,
        body=body,
        custom_metadata=custom_metadata,
    )


def build_skill_md(
    *,
    name: str,
    description: str,
    display_name: str,
    body: str,
    custom_metadata: dict[str, Any] | None = None,
) -> str:
    """Serialize a Skill identity and Markdown body to canonical frontmatter."""
    metadata = {
        **(custom_metadata or {}),
        "display-name": display_name,
    }
    frontmatter = yaml.safe_dump(
        {
            "name": name,
            "description": description,
            "metadata": metadata,
        },
        allow_unicode=True,
        sort_keys=False,
    )
    return f"---\n{frontmatter}---\n{body.lstrip()}"


@dataclass(frozen=True, slots=True)
class SkillArchiveCodec:
    """Validate ZIP metadata against the supplied limits before reading any member."""

    max_entries: int
    max_uncompressed_bytes: int

    def too_many_files_error(self) -> SkillManagementServiceError:
        """Report the applicable entry limit for draft or archive validation."""
        return SkillManagementServiceError(
            SkillServiceErrorCode.TOO_MANY_FILES,
            f"skill has more than {self.max_entries} files",
        )

    def skill_too_large_error(self) -> SkillManagementServiceError:
        """Report the applicable uncompressed size limit for the supplied package."""
        return SkillManagementServiceError(
            SkillServiceErrorCode.SKILL_TOO_LARGE,
            f"skill is over {size_text(self.max_uncompressed_bytes)} uncompressed",
        )

    def validate_archive_limits(self, archive: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
        """Validate ZIP metadata before any member is decompressed or persisted."""
        infos = archive.infolist()
        if len(infos) > self.max_entries:
            raise self.too_many_files_error()

        total_uncompressed = 0
        for info in infos:
            if info.file_size < 0 or info.compress_size < 0:
                raise SkillManagementServiceError("invalid_skill_package", "skill package has invalid ZIP metadata")

            total_uncompressed += info.file_size
            if total_uncompressed > self.max_uncompressed_bytes:
                raise self.skill_too_large_error()

            if not info.is_dir() and info.file_size and info.compress_size == 0:
                raise SkillManagementServiceError("invalid_skill_package", "skill package has invalid ZIP metadata")
        return infos

    def read_legacy_identity(self, payload: bytes) -> SkillIdentity | None:
        """Recover the published identity from the supplied archive, or None for unavailable metadata."""
        try:
            with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                self.validate_archive_limits(archive)
                content = archive.read(SKILL_MD).decode("utf-8")
            frontmatter = parse_frontmatter(content)
        except (OSError, RuntimeError, ValueError, KeyError, zipfile.BadZipFile, SkillManagementServiceError):
            return None

        name = frontmatter.get("name")
        if not isinstance(name, str) or not name:
            return None
        description = frontmatter.get("description")
        return SkillIdentity(
            name,
            display_name_from_frontmatter(metadata=frontmatter, name=name),
            description if isinstance(description, str) else "",
        )

    def normalize_published_archive(self, archive_bytes: bytes, identity: SkillIdentity) -> bytes:
        """Align a readable runtime archive with its published identity, leaving invalid bytes unchanged."""
        name, display_name, description = identity.name, identity.display_name, identity.description
        try:
            with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
                self.validate_archive_limits(archive)
                skill_md = archive.read(SKILL_MD).decode("utf-8")
                frontmatter_match = FRONTMATTER_RE.match(skill_md)
                if frontmatter_match is None:
                    return archive_bytes
                frontmatter = parse_frontmatter(skill_md)
                current_name = frontmatter.get("name")
                current_description = frontmatter.get("description")
                current_display_name = display_name_from_frontmatter(metadata=frontmatter, name=str(current_name))
                if current_name == name and current_description == description and current_display_name == display_name:
                    return archive_bytes

                metadata = frontmatter.get("metadata")
                if not isinstance(metadata, dict):
                    metadata = {}
                frontmatter["name"] = name
                frontmatter["description"] = description
                metadata["display-name"] = display_name
                frontmatter["metadata"] = metadata
                serialized_frontmatter = yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False).rstrip()
                normalized_skill_md = (
                    f"---\n{serialized_frontmatter}\n---\n\n"
                    f"{skill_md[frontmatter_match.end() :].lstrip(chr(10) + chr(13))}"
                )

                output = io.BytesIO()
                with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as normalized_archive:
                    for info in archive.infolist():
                        payload = (
                            normalized_skill_md.encode("utf-8") if info.filename == SKILL_MD else archive.read(info)
                        )
                        normalized_archive.writestr(info.filename, payload)
                return output.getvalue()
        except (OSError, UnicodeDecodeError, ValueError, KeyError, zipfile.BadZipFile, SkillManagementServiceError):
            return archive_bytes

    def version_files(self, archive_bytes: bytes) -> list[dict[str, Any]]:
        """List non-directory archive members in path order with hashes and optional text."""
        try:
            with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
                infos = self.validate_archive_limits(archive)
                files: list[dict[str, Any]] = []
                for info in sorted((item for item in infos if not item.is_dir()), key=lambda item: item.filename):
                    path = normalize_skill_file_path(info.filename.strip("/"))
                    payload = archive.read(info)
                    mime_type = guess_mime_type(path)
                    content = decode_text_payload(path, payload)
                    files.append(
                        {
                            "id": None,
                            "path": path,
                            "kind": SkillFileKind.FILE.value,
                            "storage": SkillFileStorage.TEXT.value
                            if content is not None
                            else SkillFileStorage.TOOL_FILE.value,
                            "mime_type": mime_type,
                            "content": content,
                            "tool_file_id": None,
                            "size": len(payload),
                            "hash": hashlib.sha256(payload).hexdigest(),
                        }
                    )
                return files
        except zipfile.BadZipFile as exc:
            raise SkillManagementServiceError("invalid_skill_package", "skill package must be a valid zip") from exc

    def file_content(self, archive_bytes: bytes, *, path: str) -> SkillFileContent:
        """Return the normalized archive member or raise the same missing-file error as draft reads."""
        try:
            with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
                infos = self.validate_archive_limits(archive)
                for info in infos:
                    if not info.is_dir() and normalize_skill_file_path(info.filename.strip("/")) == path:
                        payload = archive.read(info)
                        mime_type = guess_mime_type(path)
                        return SkillFileContent(
                            filename=path.rsplit("/", 1)[-1],
                            path=path,
                            mime_type=mime_type,
                            payload=payload,
                            content=decode_text_payload(path, payload),
                            size=len(payload),
                            hash=hashlib.sha256(payload).hexdigest(),
                        )
        except zipfile.BadZipFile as exc:
            raise SkillManagementServiceError("invalid_skill_package", "skill package must be a valid zip") from exc
        raise SkillManagementServiceError("skill_file_not_found", "skill file was not found", status_code=404)

    def build_archive(
        self,
        *,
        draft: Draft,
        load_binary: Callable[[str], bytes],
    ) -> tuple[bytes, SkillVersionManifest]:
        """Write the draft only within current ZIP limits, including directories and normalized frontmatter."""
        skill, files = draft.identity, draft.files
        file_entries = [file for file in files if file.kind == SkillFileKind.FILE]
        if not any(file.path == SKILL_MD and file.storage == SkillFileStorage.TEXT for file in file_entries):
            raise SkillManagementServiceError("missing_skill_md", "skill must contain SKILL.md")
        if len(files) > self.max_entries:
            raise self.too_many_files_error()
        if sum(file.size or 0 for file in file_entries) > self.max_uncompressed_bytes:
            raise self.skill_too_large_error()
        output = io.BytesIO()
        written = 0
        manifest_files: list[SkillVersionManifestFile] = []
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for file in sorted(files, key=lambda item: item.path):
                if file.kind == SkillFileKind.DIRECTORY:
                    archive.writestr(f"{file.path.rstrip('/')}/", b"")
                else:
                    if file.storage == SkillFileStorage.TEXT:
                        if file.content_text is None:
                            raise SkillManagementServiceError(
                                "invalid_skill_file", "text draft file is missing content"
                            )
                        if file.path == SKILL_MD:
                            payload = sync_skill_md_text(skill, file.content_text).encode("utf-8")
                        else:
                            payload = file.content_text.encode("utf-8")
                    elif file.storage == SkillFileStorage.TOOL_FILE and file.tool_file_id is not None:
                        payload = load_binary(file.tool_file_id)
                    else:
                        raise SkillManagementServiceError("invalid_skill_file", "draft file storage is invalid")
                    # A draft can understate ToolFile sizes. SKILL.md may also grow when metadata is synced.
                    written += len(payload)
                    if written > self.max_uncompressed_bytes:
                        raise self.skill_too_large_error()
                    archive.writestr(file.path, payload)
                    manifest_files.append(
                        SkillVersionManifestFile(
                            path=file.path,
                            mime_type=file.mime_type,
                            size=len(payload),
                            hash=hashlib.sha256(payload).hexdigest(),
                        )
                    )
        archive_bytes = output.getvalue()
        return archive_bytes, SkillVersionManifest(files=manifest_files)

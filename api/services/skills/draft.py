"""Pure draft edits, strict publication metadata and incremental Builder autosave."""

from __future__ import annotations

import hashlib
import posixpath
import re
from dataclasses import dataclass
from typing import Any

import yaml

from domain.skills import SkillFileKind, SkillFileStorage, SkillIdentity, validate_skill_name
from services.skills.archives import FRONTMATTER_RE as _FRONTMATTER_RE
from services.skills.archives import SKILL_MD as _SKILL_MD
from services.skills.archives import (
    SkillArchiveCodec,
    build_skill_md,
    guess_mime_type,
    normalize_newlines,
    parse_frontmatter,
    sync_skill_md_text,
)
from services.skills.commands import (
    SkillDraftFileOperation,
    SkillDraftFileOperationPayload,
    SkillDraftTreeItemPayload,
    SkillDraftTreePayload,
)
from services.skills.contracts import (
    DraftFile,
    SkillManagementServiceError,
)

MAX_SKILL_DESCRIPTION_LENGTH = 1024
UNTITLED_DISPLAY_NAME = "Untitled skill"
UNTITLED_SKILL_NAME_PREFIX = "untitled-skill"
UNTITLED_SKILL_DESCRIPTION = "Describe what this Skill does and when an Agent should use it."
EMPTY_SKILL_DRAFT_CONTENT = "<!-- dify-skill-empty-draft -->\n"
UNTITLED_SKILL_MD_BODY = """# Untitled skill

Describe what this Skill does, when an Agent should use it, and any step-by-step instructions it must follow.
"""


def validate_skill_description(description: str) -> str:
    """Validate SKILL.md frontmatter description."""
    normalized = description.strip()
    if not normalized:
        raise ValueError("skill description must not be blank")
    if len(normalized) > MAX_SKILL_DESCRIPTION_LENGTH:
        raise ValueError(f"skill description must be at most {MAX_SKILL_DESCRIPTION_LENGTH} characters")
    return normalized


@dataclass(slots=True)
class DraftMetadata:
    """Mutable draft identity while validating one write, never an attached ORM row."""

    name: str
    display_name: str
    description: str
    name_manually_edited: bool

    def identity(self) -> SkillIdentity:
        """Freeze the validated identity for publication."""
        return SkillIdentity(self.name, self.display_name, self.description)


def name_from_display_name(display_name: str) -> str:
    """Derive a bounded, valid slug from an editor display name."""
    base = re.sub(r"[^a-z0-9]+", "-", display_name.strip().lower()).strip("-")
    if not base:
        base = UNTITLED_SKILL_NAME_PREFIX
    return validate_skill_name(base[:64].strip("-") or UNTITLED_SKILL_NAME_PREFIX)


def frontmatter_field_line(content: str, field: str) -> int:
    """Locate the field in normalized frontmatter, defaulting to the first metadata line."""
    match = _FRONTMATTER_RE.match(normalize_newlines(content))
    if match is None:
        return 2
    frontmatter_start_line = 2
    for offset, line in enumerate(match.group(1).splitlines()):
        if re.match(rf"^{re.escape(field)}\s*:", line):
            return frontmatter_start_line + offset
    return frontmatter_start_line


def require_frontmatter_name(frontmatter: dict[str, Any], *, content: str) -> str:
    """Return the validated package name or report the offending frontmatter field."""
    line = frontmatter_field_line(content, "name")
    name = frontmatter.get("name")
    if not isinstance(name, str) or not name.strip():
        raise SkillManagementServiceError(
            "missing_skill_name",
            "SKILL.md frontmatter name is required",
            details={"path": _SKILL_MD, "field": "name", "line": line},
        )
    try:
        return validate_skill_name(name)
    except ValueError as exc:
        raise SkillManagementServiceError(
            "invalid_skill_name",
            str(exc),
            details={"path": _SKILL_MD, "field": "name", "line": line},
        ) from exc


def require_frontmatter_description(frontmatter: dict[str, Any], *, content: str) -> str:
    """Validate the package description and include the source line on failure."""
    line = frontmatter_field_line(content, "description")
    description = frontmatter.get("description")
    if not isinstance(description, str) or not description.strip():
        raise SkillManagementServiceError(
            "missing_skill_description",
            "SKILL.md frontmatter description is required",
            details={"path": _SKILL_MD, "field": "description", "line": line},
        )
    try:
        return validate_skill_description(description)
    except ValueError as exc:
        raise SkillManagementServiceError(
            "invalid_skill_description",
            str(exc),
            details={"path": _SKILL_MD, "field": "description", "line": line},
        ) from exc


def display_name_override_from_frontmatter(metadata: dict[str, Any]) -> str | None:
    """Return an explicit metadata display name when present."""
    custom_metadata = metadata.get("metadata")
    if not isinstance(custom_metadata, dict):
        return None
    display_name = custom_metadata.get("display-name") or custom_metadata.get("display_name")
    if not isinstance(display_name, str) or not display_name.strip():
        return None
    return display_name.strip()[:128]


def sync_skill_metadata_from_skill_md(
    *,
    skill: DraftMetadata,
    content: str,
    parsed_frontmatter: dict[str, Any] | None = None,
    validated_name: str | None = None,
) -> None:
    """Require a valid Skill name and description before updating publication metadata."""
    frontmatter = parsed_frontmatter or parse_frontmatter(content)
    name = validated_name or require_frontmatter_name(frontmatter, content=content)
    if name != skill.name:
        skill.name_manually_edited = True
    skill.name = name
    skill.description = require_frontmatter_description(frontmatter, content=content)
    display_name = display_name_from_draft_skill_md(frontmatter=frontmatter, content=content)
    if display_name is not None:
        skill.display_name = display_name


def is_placeholder_skill_name(name: str) -> bool:
    """Recognize names allocated by the workspace for unnamed drafts."""
    return name.startswith(f"{UNTITLED_SKILL_NAME_PREFIX}-")


def display_name_from_draft_skill_md(*, frontmatter: dict[str, Any], content: str) -> str | None:
    """Resolve an explicit display name or a heading for an untitled draft."""
    display_name = display_name_override_from_frontmatter(frontmatter)
    if display_name is not None and display_name != UNTITLED_DISPLAY_NAME:
        return display_name
    name = frontmatter.get("name")
    if display_name is None and not (isinstance(name, str) and name.strip().startswith(UNTITLED_SKILL_NAME_PREFIX)):
        return None

    heading = first_markdown_heading(content)
    if heading is None or heading == UNTITLED_DISPLAY_NAME:
        return None
    return heading[:128]


def first_markdown_heading(content: str) -> str | None:
    """Return the first level-one heading outside frontmatter, if any."""
    body = _FRONTMATTER_RE.sub("", content, count=1)
    match = re.search(r"(?m)^#\s+(.+?)\s*$", body)
    if match is None:
        return None
    heading = match.group(1).strip()
    return heading or None


def replace_or_insert_frontmatter_display_name(content: str, display_name: str) -> str:
    """Update the display name in an existing frontmatter block while retaining the body."""
    match = _FRONTMATTER_RE.match(content)
    if match is None:
        return content

    frontmatter = match.group(1)
    escaped_display_name = yaml.safe_dump(
        display_name,
        allow_unicode=True,
        default_flow_style=True,
        sort_keys=False,
    ).splitlines()[0]
    if re.search(r"(?m)^\s*(display-name|display_name)\s*:", frontmatter):
        next_frontmatter = re.sub(
            r"(?m)^(\s*)(display-name|display_name)\s*:.*$",
            lambda match: f"{match.group(1)}display-name: {escaped_display_name}",
            frontmatter,
            count=1,
        )
    elif re.search(r"(?m)^metadata\s*:\s*$", frontmatter):
        next_frontmatter = re.sub(
            r"(?m)^metadata\s*:\s*$",
            f"metadata:\n  display-name: {escaped_display_name}",
            frontmatter,
            count=1,
        )
    else:
        next_frontmatter = f"{frontmatter}\nmetadata:\n  display-name: {escaped_display_name}"

    return f"---\n{next_frontmatter}\n---\n{content[match.end() :]}"


def build_initial_skill_md(*, skill: DraftMetadata) -> str:
    """Return an empty placeholder for an untitled draft or canonical SKILL.md for a named Skill."""
    is_untitled_draft = not skill.name_manually_edited and skill.display_name == UNTITLED_DISPLAY_NAME
    if is_untitled_draft:
        return EMPTY_SKILL_DRAFT_CONTENT

    return build_skill_md(
        name=skill.name,
        description=skill.description,
        display_name=skill.display_name,
        body="",
    )


def apply_draft_file_operation_to_items(
    items: list[SkillDraftTreeItemPayload],
    payload: SkillDraftFileOperationPayload,
) -> list[SkillDraftTreeItemPayload]:
    """Apply the requested change in memory and return the complete tree for validation."""
    items_by_path = {item.path: item for item in items}
    if payload.operation == SkillDraftFileOperation.UPSERT_TEXT:
        items_by_path[payload.path] = SkillDraftTreeItemPayload(
            path=payload.path,
            kind=SkillFileKind.FILE,
            storage=SkillFileStorage.TEXT,
            mime_type=payload.mime_type or guess_mime_type(payload.path),
            content=payload.content or "",
        )
        return list(items_by_path.values())

    if payload.operation == SkillDraftFileOperation.UPSERT_TOOL_FILE:
        items_by_path[payload.path] = SkillDraftTreeItemPayload(
            path=payload.path,
            kind=SkillFileKind.FILE,
            storage=SkillFileStorage.TOOL_FILE,
            mime_type=payload.mime_type or guess_mime_type(payload.path),
            tool_file_id=payload.tool_file_id,
            size=payload.size,
            hash=payload.hash,
        )
        return list(items_by_path.values())

    if payload.operation == SkillDraftFileOperation.MKDIR:
        if payload.path in items_by_path or any(item.path.startswith(f"{payload.path}/") for item in items):
            raise SkillManagementServiceError("file_path_conflict", "target path already exists")
        items_by_path[payload.path] = SkillDraftTreeItemPayload(
            path=payload.path,
            kind=SkillFileKind.DIRECTORY,
        )
        return list(items_by_path.values())

    if payload.operation == SkillDraftFileOperation.RENAME:
        assert payload.target_path is not None
        return rename_draft_payload_items(items, source_path=payload.path, target_path=payload.target_path)

    if payload.operation == SkillDraftFileOperation.DELETE:
        return delete_draft_payload_items(items, path=payload.path)

    raise SkillManagementServiceError("invalid_file_operation", "unsupported skill draft file operation")


def rename_draft_payload_items(
    items: list[SkillDraftTreeItemPayload],
    *,
    source_path: str,
    target_path: str,
) -> list[SkillDraftTreeItemPayload]:
    """Move a path and its children, rejecting missing sources, self-moves and collisions."""
    if target_path.startswith(f"{source_path}/"):
        raise SkillManagementServiceError("file_path_conflict", "cannot move a directory into itself")
    source_prefix = f"{source_path}/"
    target_prefix = f"{target_path}/"
    moving = [item for item in items if item.path == source_path or item.path.startswith(source_prefix)]
    if not moving:
        raise SkillManagementServiceError("skill_file_not_found", "skill draft file was not found", status_code=404)
    if any(item.path == target_path or item.path.startswith(target_prefix) for item in items):
        raise SkillManagementServiceError("file_path_conflict", "target path already exists")

    renamed: list[SkillDraftTreeItemPayload] = []
    for item in items:
        if item.path == source_path:
            new_path = target_path
        elif item.path.startswith(source_prefix):
            new_path = f"{target_path}/{item.path.removeprefix(source_prefix)}"
        else:
            new_path = item.path
        renamed.append(item.model_copy(update={"path": new_path}) if item.path != new_path else item)
    return renamed


def delete_draft_payload_items(
    items: list[SkillDraftTreeItemPayload],
    *,
    path: str,
) -> list[SkillDraftTreeItemPayload]:
    """Return the remaining entries after removing an existing path and its descendants."""
    prefix = f"{path}/"
    if not any(item.path == path or item.path.startswith(prefix) for item in items):
        raise SkillManagementServiceError("skill_file_not_found", "skill draft file was not found", status_code=404)
    return [item for item in items if item.path != path and not item.path.startswith(prefix)]


def sync_skill_metadata_from_draft_skill_md(*, skill: DraftMetadata, content: str) -> None:
    """Best-effort metadata sync for editor autosave.

    Draft saves must accept temporarily incomplete frontmatter while the user
    is editing. Strict validation still runs on import and publish.
    """
    try:
        frontmatter = parse_frontmatter(content)
    except SkillManagementServiceError:
        return
    name = frontmatter.get("name")
    display_name = display_name_override_from_frontmatter(frontmatter)
    if isinstance(name, str) and name.strip():
        try:
            validated_name = validate_skill_name(name)
        except ValueError:
            validated_name = None
        if validated_name is not None:
            auto_generated_name = False
            if not skill.name_manually_edited and display_name is not None and display_name != UNTITLED_DISPLAY_NAME:
                generated_name = name_from_display_name(display_name)
                validated_name = generated_name
                auto_generated_name = True
            if validated_name != skill.name and not auto_generated_name:
                skill.name_manually_edited = True
            skill.name = validated_name
    description = frontmatter.get("description")
    if isinstance(description, str) and description.strip():
        skill.description = description.strip()[:1024]
    if display_name is not None:
        skill.display_name = display_name


def normalize_untitled_draft_skill_md_name(*, skill: DraftMetadata, content: str) -> str:
    """Replace placeholder builder names with the generated display-name slug.

    Skill Builder starts from an untitled draft. Some models preserve the
    placeholder ``name: untitled-skill-*`` while correctly generating a
    meaningful ``metadata.display-name``. Normalize the file before it is
    saved so the editor, detail payload, and future export all show the same
    generated kebab-case name.
    """
    if not is_placeholder_skill_name(skill.name):
        return content

    try:
        frontmatter = parse_frontmatter(content)
    except SkillManagementServiceError:
        return content

    name = frontmatter.get("name")
    if not isinstance(name, str) or not name.strip():
        return content
    try:
        validated_name = validate_skill_name(name)
    except ValueError:
        return content
    display_name = display_name_from_draft_skill_md(frontmatter=frontmatter, content=content)
    if display_name is None:
        return content

    generated_name = name_from_display_name(display_name)
    next_content = content
    if display_name != display_name_override_from_frontmatter(frontmatter):
        next_content = replace_or_insert_frontmatter_display_name(next_content, display_name)
    if generated_name == validated_name:
        return next_content
    return re.sub(r"(?m)^name:\s*.*$", f"name: {generated_name}", next_content, count=1)


def validate_draft_tree(
    *,
    skill: DraftMetadata,
    codec: SkillArchiveCodec,
    payload: SkillDraftTreePayload,
    sync_frontmatter_name: bool = True,
    strict_frontmatter: bool = True,
) -> list[DraftFile]:
    """Validate paths and sizes before persisting a tree and its pending identity."""
    entries_by_path: dict[str, SkillDraftTreeItemPayload] = {}
    for item in payload.files:
        if item.path in entries_by_path:
            raise SkillManagementServiceError("duplicate_file_path", f"duplicate skill file path: {item.path}")
        entries_by_path[item.path] = item

    skill_md = entries_by_path.get(_SKILL_MD)
    if skill_md is None or skill_md.kind != SkillFileKind.FILE or skill_md.storage != SkillFileStorage.TEXT:
        raise SkillManagementServiceError("missing_skill_md", "skill must contain text SKILL.md")
    skill_md_content = skill_md.content or ""
    previous_skill_name = skill.name
    if not strict_frontmatter and sync_frontmatter_name:
        skill_md_content = normalize_untitled_draft_skill_md_name(skill=skill, content=skill_md_content)
        entries_by_path[_SKILL_MD] = skill_md.model_copy(update={"content": skill_md_content})
    if strict_frontmatter:
        frontmatter = parse_frontmatter(skill_md_content)
        frontmatter_name = require_frontmatter_name(frontmatter, content=skill_md_content)
        if sync_frontmatter_name:
            sync_skill_metadata_from_skill_md(
                skill=skill,
                content=skill_md_content,
                parsed_frontmatter=frontmatter,
                validated_name=frontmatter_name,
            )
    elif sync_frontmatter_name:
        sync_skill_metadata_from_draft_skill_md(skill=skill, content=skill_md_content)
        if not skill.name_manually_edited and skill.name != previous_skill_name:
            skill_md_content = re.sub(r"(?m)^name:\s*.*$", f"name: {skill.name}", skill_md_content, count=1)
            entries_by_path[_SKILL_MD] = skill_md.model_copy(update={"content": skill_md_content})

    file_paths = {path for path, item in entries_by_path.items() if item.kind == SkillFileKind.FILE}
    for path in file_paths:
        for other_path in entries_by_path:
            if other_path != path and other_path.startswith(f"{path}/"):
                raise SkillManagementServiceError(
                    "file_path_conflict",
                    f"file path conflicts with child entry: {path}",
                )

    for path in list(entries_by_path):
        parent = posixpath.dirname(path)
        while parent and parent != ".":
            existing = entries_by_path.get(parent)
            if existing is not None and existing.kind != SkillFileKind.DIRECTORY:
                raise SkillManagementServiceError(
                    "file_path_conflict",
                    f"parent path is not a directory: {parent}",
                )
            if existing is None:
                entries_by_path[parent] = SkillDraftTreeItemPayload(
                    path=parent,
                    kind=SkillFileKind.DIRECTORY,
                )
            parent = posixpath.dirname(parent)

    if len(entries_by_path) > codec.max_entries:
        raise codec.too_many_files_error()

    rows: list[DraftFile] = []
    total_size = 0
    for item in entries_by_path.values():
        content_text = item.content
        file_size = item.size
        file_hash = item.hash
        if item.kind == SkillFileKind.FILE and item.storage == SkillFileStorage.TEXT:
            if item.path == _SKILL_MD and strict_frontmatter:
                content_text = sync_skill_md_text(skill, content_text or "")
            content_bytes = (content_text or "").encode("utf-8")
            file_size = len(content_bytes)
            file_hash = hashlib.sha256(content_bytes).hexdigest()
            total_size += file_size
        elif item.kind == SkillFileKind.FILE:
            total_size += file_size or 0

        rows.append(
            DraftFile(
                path=item.path,
                kind=item.kind,
                storage=item.storage,
                mime_type=item.mime_type,
                content_text=content_text,
                tool_file_id=item.tool_file_id,
                size=file_size,
                hash=file_hash,
            )
        )

    if total_size > codec.max_uncompressed_bytes:
        raise codec.skill_too_large_error()
    return rows

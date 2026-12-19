"""Stream Skill Builder events and apply validated edits without retaining a session across model calls."""

from __future__ import annotations

import logging
import re
from collections.abc import Generator
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import uuid4

import yaml

from domain.skills import validate_skill_name
from services.skills.archives import FRONTMATTER_RE as _FRONTMATTER_RE
from services.skills.archives import SKILL_MD as _SKILL_MD
from services.skills.archives import (
    build_skill_md,
    parse_frontmatter,
)
from services.skills.commands import (
    AssistantDraft,
    DraftNameConflictError,
    SkillAssistActionPlan,
    SkillAssistActionResult,
    SkillAssistAttachmentPayload,
    SkillAssistDraftOperationPayload,
    SkillAssistHistoryMessagePayload,
    SkillAssistModelPayload,
    SkillAuthoringEditor,
    SkillDraftFileOperation,
    SkillDraftFileOperationPayload,
    assistant_error_message,
    is_name_confirmation_suggestion,
)
from services.skills.contracts import (
    DraftFile,
    SkillManagementServiceError,
)
from services.skills.draft import (
    EMPTY_SKILL_DRAFT_CONTENT,
    MAX_SKILL_DESCRIPTION_LENGTH,
    UNTITLED_SKILL_DESCRIPTION,
    UNTITLED_SKILL_MD_BODY,
    is_placeholder_skill_name,
    name_from_display_name,
)

logger = logging.getLogger(__name__)


_MAX_ASSISTANT_CONTEXT_CHARS = 60_000


class SkillPlanner(Protocol):
    def generate(
        self,
        *,
        tenant_id: str,
        context: str,
        authoring_stage: str,
        message_id: str,
        message: str,
        attachments: list[SkillAssistAttachmentPayload],
        history: list[SkillAssistHistoryMessagePayload],
        model_payload: SkillAssistModelPayload | None,
        target_path: str | None,
    ) -> Generator[dict[str, Any], None, SkillAssistActionResult]:
        """Stream reasoning for the supplied text and attachments, then return a validated plan."""
        ...


@dataclass(frozen=True, slots=True)
class SkillAssistant:
    editor: SkillAuthoringEditor
    planner: SkillPlanner

    @staticmethod
    def _progress(*, message_id: str, stage: str) -> dict[str, str]:
        """Emit a progress event with the same ID as the following message."""
        return {"event": "skill_assistant_progress", "id": message_id, "stage": stage}

    def create_assistant_action_stream(
        self,
        *,
        tenant_id: str,
        user_id: str,
        skill_id: str,
        message: str,
        attachments: list[SkillAssistAttachmentPayload] | None = None,
        history: list[SkillAssistHistoryMessagePayload] | None = None,
        model_payload: SkillAssistModelPayload | None = None,
        target_path: str | None = None,
    ) -> Generator[dict[str, Any]]:
        """Stream Skill Builder text and apply model-requested draft file operations."""

        message_id = str(uuid4())

        def generate() -> Generator[dict[str, Any]]:
            """Emit the plan before edits, then report the last saved detail or one terminal error."""
            try:
                yield self._progress(message_id=message_id, stage="reading_draft")
                yield self._progress(message_id=message_id, stage="generating_plan")
                skill, files = self.editor.assistant_draft(tenant_id=tenant_id, skill_id=skill_id)
                authoring_stage = self._assistant_authoring_stage(skill=skill, files=files, history=history)
                result = yield from self.planner.generate(
                    tenant_id=tenant_id,
                    context=self._build_assistant_context(skill=skill, files=files),
                    authoring_stage=authoring_stage,
                    message_id=message_id,
                    message=message,
                    attachments=attachments or [],
                    history=history or [],
                    model_payload=model_payload,
                    target_path=target_path,
                )
                plan = result.plan
                if not plan.suggested_name or not plan.suggested_display_name:
                    history_name, history_display_name = self._latest_assistant_suggested_identity(history)
                    plan = plan.model_copy(
                        update={
                            "suggested_name": plan.suggested_name or history_name,
                            "suggested_display_name": plan.suggested_display_name or history_display_name,
                        }
                    )
                plan = self._constrain_progressive_assistant_plan(
                    plan=plan,
                    stage=authoring_stage,
                    skill=skill,
                    files=files,
                )
                if plan.suggested_name or plan.suggested_display_name:
                    yield {
                        "event": "skill_assistant_name_suggestion",
                        "id": message_id,
                        "name": plan.suggested_name,
                        "display_name": plan.suggested_display_name,
                    }
                reply = plan.reply.strip() or "Done."
                yield {
                    "event": "message",
                    "id": message_id,
                    "answer": reply,
                }
                suggestions = [
                    suggestion.strip()
                    for suggestion in (plan.suggestions or [])
                    if suggestion.strip() and not is_name_confirmation_suggestion(suggestion)
                ]
                if suggestions:
                    yield {
                        "event": "skill_assistant_suggestions",
                        "id": message_id,
                        "suggestions": suggestions[:3],
                    }

                detail: dict[str, Any] | None = None
                applied_operations: list[dict[str, str]] = []
                if plan.operations:
                    yield self._progress(message_id=message_id, stage="applying_changes")
                for operation in plan.operations:
                    content = self._sanitize_assistant_operation_content(operation)
                    detail = self.editor.apply_draft_file_operation(
                        tenant_id=tenant_id,
                        user_id=user_id,
                        skill_id=skill_id,
                        payload=SkillDraftFileOperationPayload(
                            operation=SkillDraftFileOperation(operation.operation),
                            path=operation.path,
                            content=content,
                            mime_type=operation.mime_type,
                        ),
                    )
                    applied_operations.append({"operation": operation.operation, "path": operation.path})

                if detail is not None:
                    yield self._progress(message_id=message_id, stage="updating_editor")
                    yield {
                        "event": "skill_detail_updated",
                        "id": message_id,
                        "detail": detail,
                        "operations": applied_operations,
                    }
                yield {"event": "message_end", "id": message_id}
            except SkillManagementServiceError as exc:
                payload: dict[str, Any] = {
                    "event": "error",
                    "id": message_id,
                    "code": exc.code,
                    "message": exc.message,
                    "status": exc.status_code,
                }
                if isinstance(exc, DraftNameConflictError) and exc.details:
                    payload["details"] = exc.details
                yield payload
            except Exception as exc:
                logger.exception("skill_assistant_action_failed skill_id=%s", skill_id)
                yield {
                    "event": "error",
                    "id": message_id,
                    "code": "skill_assistant_failed",
                    "message": assistant_error_message(
                        exc,
                        fallback="the Skill Authoring assistant could not apply its response",
                    ),
                    "status": 422,
                }

        return generate()

    @staticmethod
    def _latest_assistant_suggested_identity(
        history: list[SkillAssistHistoryMessagePayload] | None,
    ) -> tuple[str | None, str | None]:
        """Return the latest suggested names from assistant history when present."""
        for item in reversed(history or []):
            if item.role == "assistant" and (item.suggested_name or item.suggested_display_name):
                return item.suggested_name, item.suggested_display_name
        return None, None

    @classmethod
    def _sanitize_assistant_operation_content(cls, operation: SkillAssistDraftOperationPayload) -> str | None:
        """Strip stray Skill frontmatter from Markdown resources while preserving the entry point."""
        content = operation.content
        if operation.operation != "upsert_text" or content is None or operation.path == _SKILL_MD:
            return content

        if not operation.path.endswith((".md", ".markdown")):
            return content

        match = _FRONTMATTER_RE.match(content)
        if match is None:
            return content

        try:
            frontmatter = yaml.safe_load(match.group(1)) or {}
        except yaml.YAMLError:
            return content
        if not isinstance(frontmatter, dict):
            return content

        skill_frontmatter_keys = {"name", "description", "metadata"}
        if not any(key in frontmatter for key in skill_frontmatter_keys):
            return content

        return content[match.end() :].lstrip("\r\n")

    @staticmethod
    def _assistant_authoring_stage(
        *,
        skill: AssistantDraft,
        files: list[DraftFile],
        history: list[SkillAssistHistoryMessagePayload] | None = None,
    ) -> str:
        """Return the progressive stage for a newly created, untitled Skill."""
        if skill.latest_published_version_id is not None or skill.name_manually_edited:
            return "existing_skill"

        skill_md = next((file for file in files if file.path == _SKILL_MD), None)
        content = ""
        if skill_md is not None and skill_md.content_text is not None:
            content = skill_md.content_text
        has_description = bool(skill.description.strip() and skill.description.strip() != UNTITLED_SKILL_DESCRIPTION)
        body = _FRONTMATTER_RE.sub("", content, count=1).strip()
        has_body = bool(body and body not in {EMPTY_SKILL_DRAFT_CONTENT.strip(), UNTITLED_SKILL_MD_BODY.strip()})
        has_resources = any(file.path != _SKILL_MD for file in files)

        if not has_description:
            return "scenario"
        if not has_body:
            return "workflow"
        if not has_resources:
            if SkillAssistant._conversation_declined_resources(history or []):
                return "finalize"
            return "resources"
        return "finalize"

    @staticmethod
    def _conversation_declined_resources(history: list[SkillAssistHistoryMessagePayload]) -> bool:
        """Advance to naming after the user explicitly declines extra resources."""
        for index in range(len(history) - 1, 0, -1):
            current = history[index]
            previous = history[index - 1]
            if current.role == "user" and previous.role == "assistant":
                assistant_text = previous.content.lower()
                user_text = current.content.strip().lower()
                asked_for_resources = any(
                    marker in assistant_text
                    for marker in ("resource", "script", "template", "reference", "资源", "脚本", "模板", "参考")
                )
                declined = bool(
                    re.search(r"\b(?:no|none|not needed|don't)\b", user_text)
                    or any(marker in user_text for marker in ("无需", "不需要", "不用", "没有"))
                )
                if asked_for_resources and declined:
                    return True
        return False

    @classmethod
    def _constrain_progressive_assistant_plan(
        cls,
        *,
        plan: SkillAssistActionPlan,
        stage: str,
        skill: AssistantDraft,
        files: list[DraftFile],
    ) -> SkillAssistActionPlan:
        """Keep edits appropriate to the current authoring stage and preserve an existing Skill."""
        if stage == "existing_skill":
            return plan

        skill_md = next((file for file in files if file.path == _SKILL_MD), None)
        current_content = EMPTY_SKILL_DRAFT_CONTENT
        if skill_md is not None and skill_md.content_text is not None:
            current_content = skill_md.content_text
        operations: list[SkillAssistDraftOperationPayload] = []
        for operation in plan.operations:
            if operation.path == _SKILL_MD and operation.operation == "upsert_text":
                content = operation.content or current_content
                if stage == "scenario":
                    content = cls._assistant_description_only_skill_md(
                        skill=skill,
                        current_content=current_content,
                        candidate_content=content,
                    )
                else:
                    content = cls._preserve_assistant_skill_identity(
                        skill=skill,
                        current_content=current_content,
                        candidate_content=content,
                    )
                if plan.suggested_name or plan.suggested_display_name:
                    content = cls._apply_assistant_suggested_identity(
                        skill=skill,
                        content=content,
                        suggested_name=plan.suggested_name,
                        suggested_display_name=plan.suggested_display_name,
                    )
                operations.append(operation.model_copy(update={"content": content}))
            elif stage == "resources" and operation.path != _SKILL_MD:
                operations.append(operation)

        if (plan.suggested_name or plan.suggested_display_name) and not any(
            operation.path == _SKILL_MD for operation in operations
        ):
            operations.append(
                SkillAssistDraftOperationPayload(
                    operation="upsert_text",
                    path=_SKILL_MD,
                    mime_type="text/markdown",
                    content=cls._apply_assistant_suggested_identity(
                        skill=skill,
                        content=current_content,
                        suggested_name=plan.suggested_name,
                        suggested_display_name=plan.suggested_display_name,
                    ),
                )
            )

        logger.info(
            "skill_assistant_plan_constrained skill_id=%s stage=%s suggested_name=%s "
            "suggested_display_name=%s operations=%s",
            skill.id,
            stage,
            plan.suggested_name,
            plan.suggested_display_name,
            [operation.path for operation in operations],
        )
        return plan.model_copy(update={"operations": operations})

    @classmethod
    def _apply_assistant_suggested_identity(
        cls,
        *,
        skill: AssistantDraft,
        content: str,
        suggested_name: str | None,
        suggested_display_name: str | None,
    ) -> str:
        """Materialize a model-proposed identity for an untitled Builder draft."""
        if not is_placeholder_skill_name(skill.name):
            return content

        name_candidate = suggested_name or (
            name_from_display_name(suggested_display_name) if suggested_display_name else None
        )
        if not name_candidate:
            return content

        try:
            name = validate_skill_name(name_candidate)
        except ValueError:
            return content

        display_name = suggested_display_name or name.replace("-", " ").title()
        try:
            frontmatter = parse_frontmatter(content)
        except SkillManagementServiceError:
            body = "" if content.strip() == EMPTY_SKILL_DRAFT_CONTENT.strip() else content.strip()
            return build_skill_md(
                name=name,
                description=skill.description,
                display_name=display_name,
                body=body,
            )
        metadata = frontmatter.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}
        frontmatter["name"] = name
        metadata["display-name"] = display_name[:128]
        frontmatter["metadata"] = metadata
        serialized = yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False).rstrip()
        frontmatter_match = _FRONTMATTER_RE.match(content)
        if frontmatter_match is None:
            return build_skill_md(
                name=name,
                description=skill.description,
                display_name=display_name,
                body=content.strip(),
            )
        body = content[frontmatter_match.end() :].lstrip("\r\n")
        return f"---\n{serialized}\n---\n\n{body}" if body else f"---\n{serialized}\n---\n"

    @classmethod
    def _assistant_description_only_skill_md(
        cls,
        *,
        skill: AssistantDraft,
        current_content: str,
        candidate_content: str,
    ) -> str:
        """Limit the initial proposal to a description and the current draft identity."""
        try:
            frontmatter = parse_frontmatter(candidate_content)
        except SkillManagementServiceError:
            return current_content
        description = frontmatter.get("description")
        if not isinstance(description, str) or not description.strip():
            return current_content
        return build_skill_md(
            name=skill.name,
            description=description.strip()[:MAX_SKILL_DESCRIPTION_LENGTH],
            display_name=skill.display_name,
            body=EMPTY_SKILL_DRAFT_CONTENT,
        )

    @classmethod
    def _preserve_assistant_skill_identity(
        cls,
        *,
        skill: AssistantDraft,
        current_content: str,
        candidate_content: str,
    ) -> str:
        """Keep established draft names when applying generated Markdown."""
        try:
            frontmatter_match = _FRONTMATTER_RE.match(candidate_content)
            if frontmatter_match is None:
                return current_content
            frontmatter = parse_frontmatter(candidate_content)
        except SkillManagementServiceError:
            return current_content

        metadata = frontmatter.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}
        metadata["display-name"] = skill.display_name
        frontmatter["name"] = skill.name
        frontmatter["metadata"] = metadata
        serialized = yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False).rstrip()
        body = candidate_content[frontmatter_match.end() :].lstrip("\r\n")
        return f"---\n{serialized}\n---\n\n{body}" if body else f"---\n{serialized}\n---\n"

    @staticmethod
    def _build_assistant_context(*, skill: AssistantDraft, files: list[DraftFile]) -> str:
        """Build a bounded, text-only Skill draft snapshot for assistant context."""
        sections = [
            f"Skill name: {skill.name}",
            f"Display name: {skill.display_name}",
            f"Description: {skill.description}",
            "Files:",
        ]
        remaining = _MAX_ASSISTANT_CONTEXT_CHARS - sum(len(section) + 1 for section in sections)
        for file in files:
            content = file.content_text or ""
            if file.path == _SKILL_MD and content.strip() == EMPTY_SKILL_DRAFT_CONTENT.strip():
                content = "[empty draft; SKILL.md has no content yet]"
            header = f"\n--- {file.path} ---\n"
            if remaining <= len(header):
                return "\n".join(sections)
            available_content = remaining - len(header)
            if len(content) > available_content:
                content = f"{content[:available_content]}\n[TRUNCATED]"
            sections.append(f"{header}{content}")
            remaining -= len(header) + len(content)
        return "\n".join(sections)

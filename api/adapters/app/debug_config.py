"""Resolve debugger overrides and Agent draft bindings in the generator's preparation transaction."""

from collections.abc import Mapping
from contextlib import nullcontext
from typing import Any

from sqlalchemy.orm import Session

from adapters.app.model_config import validate_model_config
from enums.app import AppMode
from models.agent import Agent, AgentConfigDraft, AgentConfigDraftType
from models.model import AppModelConfigDict
from repositories.agent.agent_drafts import get_or_create_agent_draft
from repositories.agent.agent_roster_queries import find_agent_draft
from runtime_contracts.agent_app import AgentAppGeneratorError
from runtime_contracts.generation import InvokeFrom
from services.agent.build_session_store import AgentBuildAgentNotFoundError, AgentBuildBaseUnavailableError
from services.agent.errors import AgentNotFoundError, AgentVersionNotFoundError


def debugger_override(
    *, session: Session, tenant_id: str, app_mode: AppMode, invoke_from: InvokeFrom, config: Mapping[str, Any] | None
) -> AppModelConfigDict | None:
    """Validate an explicitly supplied debugger configuration before file parsing.

    Missing and empty settings keep the published configuration. Only chat modes expose retrieval details.
    """
    if not config:
        return None
    if invoke_from != InvokeFrom.DEBUGGER:
        raise ValueError("Only in App debug mode can override model config")
    override = validate_model_config(
        tenant_id=tenant_id, app_mode=app_mode, config=config, session_scope=lambda: nullcontext(session)
    )
    if app_mode in (AppMode.CHAT, AppMode.AGENT_CHAT):
        override["retriever_resource"] = {"enabled": True}
    return override


def resolve_debug_draft(
    *,
    session: Session,
    tenant_id: str,
    agent: Agent,
    draft_type: object,
    account_id: str | None,
    draft_id: str | None = None,
) -> AgentConfigDraft:
    """Seed or rebase a shared draft under lock, or read the editor's exact or newest build draft.

    Only the caller commits. Missing build references never fall back to a shared draft.
    """
    if draft_type != AgentConfigDraftType.DEBUG_BUILD.value:
        try:
            return get_or_create_agent_draft(
                session=session,
                tenant_id=tenant_id,
                agent=agent,
                draft_type=AgentConfigDraftType.DRAFT,
                account_id=None,
                created_by=agent.updated_by or agent.created_by,
            )
        except AgentBuildAgentNotFoundError as exc:
            raise AgentNotFoundError() from exc
        except AgentBuildBaseUnavailableError as exc:
            raise AgentVersionNotFoundError() from exc
    if not account_id:
        raise AgentAppGeneratorError("Build draft requires an account user")
    draft = find_agent_draft(
        session,
        tenant_id=tenant_id,
        agent_id=agent.id,
        draft_type=AgentConfigDraftType.DEBUG_BUILD,
        account_id=account_id,
        draft_id=draft_id,
    )
    if draft is None:
        raise AgentAppGeneratorError("Agent build draft not found")
    return draft

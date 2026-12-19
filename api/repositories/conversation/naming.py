"""Short-lived reads and guarded writes for first-message conversation titles."""

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from models.model import App, AppMode, Conversation
from repositories.conversation_access import require_web_message_access
from services.entities.conversation_entities import FirstMessageNameTarget


def _target_conversation(target: FirstMessageNameTarget) -> Select[tuple[Conversation]]:
    return (
        select(Conversation)
        .join(App, App.id == Conversation.app_id)
        .where(
            Conversation.id == target.conversation_id,
            Conversation.app_id == target.app_id,
            App.tenant_id == target.tenant_id,
            Conversation.mode != AppMode.COMPLETION,
        )
    )


def can_name_conversation(session: Session, target: FirstMessageNameTarget) -> bool:
    """Reject missing apps, foreign workspaces and completions before consulting the cache or a provider."""
    return session.scalar(_target_conversation(target).with_only_columns(Conversation.id)) is not None


def save_initial_name(session: Session, target: FirstMessageNameTarget, name: str) -> None:
    """Fence Web ownership before any snapshot reads and recheck app membership in the write transaction."""
    if target.web_end_user_id is not None:
        require_web_message_access(
            session,
            tenant_id=target.tenant_id,
            app_id=target.app_id,
            end_user_id=target.web_end_user_id,
            conversation_id=target.conversation_id,
        )
    conversation = session.scalar(_target_conversation(target))
    if conversation is not None:
        conversation.name = name

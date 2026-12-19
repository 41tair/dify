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
            Conversation.is_deleted.is_(False),
        )
    )


def read_initial_name(session: Session, target: FirstMessageNameTarget) -> str | None:
    """Snapshot a live conversation's title before consulting the cache or a provider."""
    query = _target_conversation(target).with_only_columns(Conversation.name)
    if target.web_end_user_id is not None:
        query = query.where(Conversation.from_end_user_id == target.web_end_user_id)
    return session.scalar(query)


def save_initial_name(session: Session, target: FirstMessageNameTarget, name: str, *, expected_name: str) -> None:
    """Fence Web ownership and preserve a title that changed during external calls."""
    if target.web_end_user_id is not None:
        require_web_message_access(
            session,
            tenant_id=target.tenant_id,
            app_id=target.app_id,
            end_user_id=target.web_end_user_id,
            conversation_id=target.conversation_id,
        )
    conversation = session.scalar(_target_conversation(target).with_for_update(of=Conversation))
    if conversation is not None and conversation.name == expected_name:
        conversation.name = name

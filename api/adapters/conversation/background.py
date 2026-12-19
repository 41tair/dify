"""Schedule the best-effort first-message title without retaining a request or an ORM instance."""

import hashlib
import logging
from threading import Timer
from typing import cast

from dify_trace_sdk.emitter import TraceScope
from flask import Flask, current_app
from werkzeug.local import LocalProxy

from adapters.conversation import naming
from configs import dify_config
from core.app.entities.app_invoke_entities import (
    AdvancedChatAppGenerateEntity,
    AgentChatAppGenerateEntity,
    ChatAppGenerateEntity,
)
from enums.app import AppMode
from extensions.ext_redis import redis_client
from libs import session_factory
from repositories.conversation.naming import read_initial_name, save_initial_name
from repositories.conversation_access import ConversationAccessDeniedError
from runtime_contracts.generation import InvokeFrom
from runtime_contracts.web_execution import EndUserBusyError
from services.entities.conversation_entities import FirstMessageNameTarget

logger = logging.getLogger(__name__)


def schedule_first_message_name(
    *,
    entity: ChatAppGenerateEntity | AgentChatAppGenerateEntity | AdvancedChatAppGenerateEntity,
    conversation_id: str,
    query: str,
    message_id: str | None,
) -> Timer:
    """Snapshot the generation's identity and trace before submitting the existing one-second timer."""
    guard_web_actor = (
        isinstance(entity, ChatAppGenerateEntity)
        and entity.app_config.app_mode == AppMode.CHAT
        and entity.invoke_from == InvokeFrom.WEB_APP
        and dify_config.WEBAPP_ACCOUNT_PASSPORT_ENABLED
    )
    target = FirstMessageNameTarget(
        tenant_id=entity.app_config.tenant_id,
        app_id=entity.app_config.app_id,
        conversation_id=conversation_id,
        web_end_user_id=entity.user_id if guard_web_actor else None,
    )
    thread = Timer(
        1,
        name_first_message,
        kwargs={
            "flask_app": cast(LocalProxy[Flask], current_app)._get_current_object(),
            "target": target,
            "query": query,
            "message_id": message_id,
            "trace_scope": entity.trace_scope,
        },
    )
    thread.daemon = True
    thread.start()
    return thread


def name_first_message(
    *,
    flask_app: Flask,
    target: FirstMessageNameTarget,
    query: str,
    message_id: str | None,
    trace_scope: TraceScope | None,
) -> None:
    """Release the initial read before external I/O and discard late titles after an ownership change."""
    with flask_app.app_context():
        with session_factory.create_session() as session:
            initial_name = read_initial_name(session, target)
            if initial_name is None:
                return

        query_hash = hashlib.md5(query.encode()).hexdigest()[:16]
        cache_key = f"conv_name:{target.conversation_id}:{query_hash}"
        cached_name = redis_client.get(cache_key)
        if cached_name:
            name = cached_name.decode("utf-8")
        else:
            try:
                name = naming.generate_conversation_name(
                    target.tenant_id,
                    query,
                    target.conversation_id,
                    message_id=message_id,
                    trace_scope=trace_scope,
                )
                redis_client.setex(cache_key, 3600, name)
            except Exception:
                if dify_config.DEBUG:
                    logger.exception("generate conversation name failed, conversation_id: %s", target.conversation_id)
                name = query[:47] + "..." if len(query) > 50 else query
        try:
            with session_factory.create_session() as session, session.begin():
                save_initial_name(session, target, name, expected_name=initial_name)
        except (ConversationAccessDeniedError, EndUserBusyError):
            logger.info(
                "Discarded title after conversation ownership changed, conversation_id=%s", target.conversation_id
            )

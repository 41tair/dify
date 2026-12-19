"""Compose conversation and message operations from their application ports."""

from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from adapters.conversation.feedback import publish_feedback
from adapters.conversation.message_queries import ExecutionExtraContentReader, MessageFileResolver
from adapters.conversation.more_like_this import MessageMoreLikeThisGenerator
from adapters.conversation.naming import DefaultModelConversationNameGenerator
from adapters.conversation.suggested_questions import SuggestedQuestionsGenerator
from adapters.conversation.suggested_questions_query import SuggestedQuestionsQuery
from factories.variable_factory import build_conversation_variable_from_mapping
from models.utils.file_input_compat import restore_input_files
from repositories.conversation_repository import ConversationRepository
from repositories.message_repository import MessageRepository
from repositories.saved_message_repository import SQLAlchemySavedMessageRepository
from repositories.sqlalchemy_execution_extra_content_repository import SQLAlchemyExecutionExtraContentRepository
from services.conversation_command_service import ConversationCommandService
from services.conversation_name_service import ConversationNameService
from services.conversation_query_service import ConversationQueryService
from services.conversation_service import ConversationService
from services.conversation_variable_command_service import ConversationVariableCommandService, ConversationVariableStore
from services.knowledge.retrieval.retrieval import KnowledgeRetriever
from services.message_feedback_service import MessageFeedbackService, MessageFeedbackStore
from services.message_more_like_this_service import MessageMoreLikeThisService
from services.message_query_service import MessageQueryService
from services.message_suggested_questions_service import MessageSuggestedQuestions, MessageSuggestedQuestionsService
from services.saved_message_service import SavedMessageStore
from services.tracing.scopes import TraceScopes
from tasks.collect_agent_resources_task import enqueue_agent_resource_collection


def build_message_feedback(repository: MessageFeedbackStore) -> MessageFeedbackService:
    """Send feedback telemetry only once the repository has committed the user rating."""
    return MessageFeedbackService(repository=repository, publish=publish_feedback)


def build_conversation_variable_commands(*, variables: ConversationVariableStore) -> ConversationVariableCommandService:
    """Reconstruct validated variable values under the deployment's existing size limit."""
    return ConversationVariableCommandService(
        variables=variables, build_variable=build_conversation_variable_from_mapping
    )


def _collect_agent_workspaces(*, tenant_id: str, agent_workspace_ids: tuple[str, ...]) -> None:
    """Enqueue physical collection of committed RETIRED Agent workspaces of a tenant."""
    enqueue_agent_resource_collection(tenant_id=tenant_id, workspace_ids=agent_workspace_ids)


@dataclass(frozen=True, slots=True)
class ConversationServices:
    names: ConversationNameService
    commands: ConversationCommandService
    queries: ConversationQueryService
    saved_messages: SavedMessageStore
    message_queries: MessageQueryService
    more_like_this: MessageMoreLikeThisService
    suggested_questions: MessageSuggestedQuestions


def build_conversation_services(
    *,
    database_client: sessionmaker[Session],
    conversations: ConversationRepository,
    messages: MessageRepository,
    trace_scopes: TraceScopes,
    knowledge_retrieval: KnowledgeRetriever,
) -> ConversationServices:
    """Use the same repositories and attachment resolver across history, naming and regeneration."""
    message_files = MessageFileResolver()
    return ConversationServices(
        names=ConversationNameService(
            conversations=conversations, generate_name=DefaultModelConversationNameGenerator(trace_scopes=trace_scopes)
        ),
        commands=ConversationCommandService(
            conversations=conversations,
            enqueue_delete_cleanup=ConversationService.enqueue_delete_cleanup,
            collect_agent_workspaces=_collect_agent_workspaces,
        ),
        queries=ConversationQueryService(
            conversations=conversations, restore_inputs=restore_input_files, files=message_files
        ),
        saved_messages=SQLAlchemySavedMessageRepository(session_factory=database_client),
        message_queries=MessageQueryService(
            messages=messages,
            files=message_files,
            extra_contents=ExecutionExtraContentReader(
                repository=SQLAlchemyExecutionExtraContentRepository(session_maker=database_client),
                session_factory=database_client,
            ),
        ),
        more_like_this=MessageMoreLikeThisService(
            repository=messages,
            generator=MessageMoreLikeThisGenerator(
                session_factory=database_client, knowledge_retrieval=knowledge_retrieval
            ),
        ),
        suggested_questions=MessageSuggestedQuestionsService(
            queries=SuggestedQuestionsQuery(session_factory=database_client, repository=messages),
            generator=SuggestedQuestionsGenerator(trace_scopes=trace_scopes),
        ),
    )

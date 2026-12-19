"""Compose conversation and message operations from their application ports."""

from adapters.message_feedback import publish_feedback
from factories.variable_factory import build_conversation_variable_from_mapping
from services.conversation_variable_command_service import ConversationVariableCommandService, ConversationVariableStore
from services.message_feedback_service import MessageFeedbackService, MessageFeedbackStore


def build_message_feedback(repository: MessageFeedbackStore) -> MessageFeedbackService:
    """Send feedback telemetry only once the repository has committed the user rating."""
    return MessageFeedbackService(repository=repository, publish=publish_feedback)


def build_conversation_variable_commands(*, variables: ConversationVariableStore) -> ConversationVariableCommandService:
    """Reconstruct validated variable values under the deployment's existing size limit."""
    return ConversationVariableCommandService(
        variables=variables, build_variable=build_conversation_variable_from_mapping
    )

from services.errors.base import BaseServiceError


class LastConversationNotExistsError(BaseServiceError):
    pass


class ConversationNotExistsError(BaseServiceError):
    pass


class ConversationCompletedError(Exception):
    pass


class ConversationVariableNotExistsError(BaseServiceError):
    pass


class ConversationVariableTypeMismatchError(BaseServiceError):
    pass


class ConversationNameRequiredError(ValueError):
    """A manual rename must provide a name."""


class ConversationVariableAppNotFoundError(Exception):
    """The app is unavailable to this workspace or has an unsupported mode."""


class ConversationVariableNotFoundError(Exception):
    pass


class GenerationScopeMismatchError(ValueError):
    """The admitted app and end user belong to different app or tenant scopes."""

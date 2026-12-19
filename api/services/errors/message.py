from services.errors.base import BaseServiceError


class MessageActorNotFoundError(LookupError):
    """The account is missing, or the end user is outside the admitted app and tenant scope."""


class FeedbackRatingRequiredError(BaseServiceError):
    """Feedback cannot be revoked because no feedback exists for this source."""


class FirstMessageNotExistsError(BaseServiceError):
    pass


class LastMessageNotExistsError(BaseServiceError):
    pass


class MessageNotExistsError(BaseServiceError):
    pass


class SuggestedQuestionsAfterAnswerDisabledError(BaseServiceError):
    pass


class MoreLikeThisNotCompletionError(ValueError):
    """The current app mode cannot regenerate a completion."""


class MoreLikeThisConfigNotFoundError(LookupError):
    """The source message's historical model configuration is unavailable."""

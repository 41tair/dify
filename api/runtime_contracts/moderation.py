"""Public error bodies shared by blocking and streaming generation responses."""

from pydantic import JsonValue

from domain.app.errors import ModerationInvocationError


def moderation_error_spec(error_code: str) -> tuple[int, str]:
    """Return the same status and code for documentation, blocking responses and stream events."""
    if error_code == "moderation_unavailable":
        return 503, "moderation_unavailable"
    return 400, "moderation_rejected"


def moderation_error_response(error: ModerationInvocationError) -> tuple[dict[str, JsonValue], int]:
    """Render only the public invocation message after the app has considered replacement replies."""
    status, code = moderation_error_spec(error.error_code)
    return {"code": code, "status": status, "message": str(error)}, status

"""Deployment settings shared by all public App parameter readers."""

from configs import dify_config
from constants import DEFAULT_FILE_NUMBER_LIMITS
from services.app.parameters import AppParameterLimits, WebLoginSettings


def app_parameter_limits() -> AppParameterLimits:
    """Read the current upload settings and return a fresh plain snapshot for one projection."""
    return AppParameterLimits(
        file_count=DEFAULT_FILE_NUMBER_LIMITS,
        system={
            "image_file_size_limit": dify_config.UPLOAD_IMAGE_FILE_SIZE_LIMIT,
            "video_file_size_limit": dify_config.UPLOAD_VIDEO_FILE_SIZE_LIMIT,
            "audio_file_size_limit": dify_config.UPLOAD_AUDIO_FILE_SIZE_LIMIT,
            "file_size_limit": dify_config.UPLOAD_FILE_SIZE_LIMIT,
            "workflow_file_upload_limit": dify_config.WORKFLOW_FILE_UPLOAD_LIMIT,
        },
    )


def web_login_settings() -> WebLoginSettings:
    """Preserve deployment prefixes when exposing the console URL to Web clients."""
    return {
        "allow_anonymous_end_user_auth": dify_config.END_USER_AUTH_ALLOW_ANONYMOUS,
        "account_login_enabled": dify_config.WEBAPP_ACCOUNT_PASSPORT_ENABLED,
        "console_web_url": dify_config.CONSOLE_WEB_URL.rstrip("/"),
    }

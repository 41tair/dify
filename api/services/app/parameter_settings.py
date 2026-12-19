"""Read the current deployment limits and sign-in settings for public App parameters."""

from configs import dify_config
from services.app.parameters import SystemParametersDict, WebLoginSettings


class DeploymentParameterSettings:
    @staticmethod
    def system_parameters() -> SystemParametersDict:
        """Return a fresh upload-limit snapshot so consumers cannot mutate shared configuration."""
        return {
            "image_file_size_limit": dify_config.UPLOAD_IMAGE_FILE_SIZE_LIMIT,
            "video_file_size_limit": dify_config.UPLOAD_VIDEO_FILE_SIZE_LIMIT,
            "audio_file_size_limit": dify_config.UPLOAD_AUDIO_FILE_SIZE_LIMIT,
            "file_size_limit": dify_config.UPLOAD_FILE_SIZE_LIMIT,
            "workflow_file_upload_limit": dify_config.WORKFLOW_FILE_UPLOAD_LIMIT,
        }

    @staticmethod
    def web_login() -> WebLoginSettings:
        """Expose the trusted Console base with deployment prefixes intact for Web clients only."""
        return {
            "allow_anonymous_end_user_auth": dify_config.END_USER_AUTH_ALLOW_ANONYMOUS,
            "account_login_enabled": dify_config.WEBAPP_ACCOUNT_PASSPORT_ENABLED,
            "console_web_url": dify_config.CONSOLE_WEB_URL.rstrip("/"),
        }

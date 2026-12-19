"""Deployment settings shared by all public App parameter readers."""

from configs import dify_config
from constants import DEFAULT_FILE_NUMBER_LIMITS
from services.app.parameters import AppParameterLimits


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

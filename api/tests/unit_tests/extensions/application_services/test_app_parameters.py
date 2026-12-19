import pytest

from constants import DEFAULT_FILE_NUMBER_LIMITS
from extensions.application_services.app_parameters import app_parameter_limits
from tests.helpers.unit.config_override import apply_config_overrides


def test_app_parameter_limits_read_deployment_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    apply_config_overrides(
        monkeypatch,
        UPLOAD_IMAGE_FILE_SIZE_LIMIT=1,
        UPLOAD_VIDEO_FILE_SIZE_LIMIT=2,
        UPLOAD_AUDIO_FILE_SIZE_LIMIT=3,
        UPLOAD_FILE_SIZE_LIMIT=4,
        WORKFLOW_FILE_UPLOAD_LIMIT=5,
    )
    limits = app_parameter_limits()
    assert limits.file_count == DEFAULT_FILE_NUMBER_LIMITS
    assert limits.system == {
        "image_file_size_limit": 1,
        "video_file_size_limit": 2,
        "audio_file_size_limit": 3,
        "file_size_limit": 4,
        "workflow_file_upload_limit": 5,
    }

import base64
import json

import pytest

from controllers.console.human_input_v2 import config_version
from domain.human_input_v2.email_channel import EmailConfigurationSnapshot
from domain.human_input_v2.values import EmailProviderId, IMChannelId


def test_email_config_version_round_trips_the_owner_native_snapshot() -> None:
    snapshot = EmailConfigurationSnapshot(EmailProviderId("email-1"), 3)

    encoded = config_version.encode_email_config_version(snapshot)

    assert config_version.decode_email_config_version(encoded, snapshot.configuration_id) == snapshot


def test_im_config_version_round_trips_channel_id_and_numeric_version() -> None:
    channel_id = IMChannelId("channel-1")

    encoded = config_version.encode_im_config_version(channel_id, 5)

    assert config_version.decode_im_config_version(encoded, channel_id) == 5


@pytest.mark.parametrize(
    "encoded",
    [
        "not-base64",
        "",
    ],
)
def test_config_version_rejects_malformed_values(encoded: str) -> None:
    with pytest.raises(config_version.InvalidConfigVersionError):
        config_version.decode_im_config_version(encoded, IMChannelId("channel-1"))


def test_config_version_rejects_another_kind_or_resource_identity() -> None:
    email_snapshot = EmailConfigurationSnapshot(EmailProviderId("email-1"), 1)
    encoded = config_version.encode_email_config_version(email_snapshot)

    with pytest.raises(config_version.InvalidConfigVersionError):
        config_version.decode_email_config_version(encoded, EmailProviderId("email-2"))
    with pytest.raises(config_version.InvalidConfigVersionError):
        config_version.decode_im_config_version(encoded, IMChannelId("email-1"))


@pytest.mark.parametrize(("version", "revision"), [(True, 1), (1.0, 1), (1, True), (1, 1.0), (1, 0)])
def test_config_version_requires_integer_format_and_revision(version: int | float, revision: int | float) -> None:
    channel_id = IMChannelId("channel-1")
    payload = json.dumps([version, "im", channel_id, revision]).encode()
    encoded = base64.urlsafe_b64encode(payload).decode("ascii")
    with pytest.raises(config_version.InvalidConfigVersionError):
        config_version.decode_im_config_version(encoded, channel_id)

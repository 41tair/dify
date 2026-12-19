import pytest

from domain.conversation.more_like_this import MoreLikeThisConfigManager


def test_more_like_this_convert_and_validate() -> None:
    config, keys = MoreLikeThisConfigManager.validate_and_set_defaults({})
    assert config["more_like_this"]["enabled"] is False
    assert keys == ["more_like_this"]

    assert MoreLikeThisConfigManager.convert({"more_like_this": {"enabled": True}}) is True
    assert MoreLikeThisConfigManager.convert({"more_like_this": {"enabled": False}}) is False
    with pytest.raises(
        ValueError,
        match=("more_like_this must be of dict type and enabled in more_like_this must be of boolean type"),
    ):
        MoreLikeThisConfigManager.validate_and_set_defaults({"more_like_this": "bad"})

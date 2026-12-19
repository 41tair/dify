import pytest

from domain.human_input.recipients import (
    HumanInputSurface,
    RecipientType,
    get_preferred_form_token,
    is_recipient_type_allowed_for_surface,
)


# Token surfaces (SERVICE_API, OPENAPI) may act only on public web-app forms;
# CONSOLE may act on internal console/backstage forms. OPENAPI mirrors SERVICE_API
# today but is pinned independently because the two are expected to diverge.
@pytest.mark.parametrize(
    ("recipient_type", "surface", "allowed"),
    [
        (RecipientType.STANDALONE_WEB_APP, HumanInputSurface.SERVICE_API, True),
        (RecipientType.CONSOLE, HumanInputSurface.SERVICE_API, False),
        (RecipientType.BACKSTAGE, HumanInputSurface.SERVICE_API, False),
        (RecipientType.EMAIL_MEMBER, HumanInputSurface.SERVICE_API, False),
        (RecipientType.STANDALONE_WEB_APP, HumanInputSurface.OPENAPI, True),
        (RecipientType.CONSOLE, HumanInputSurface.OPENAPI, False),
        (RecipientType.BACKSTAGE, HumanInputSurface.OPENAPI, False),
        (RecipientType.CONSOLE, HumanInputSurface.CONSOLE, True),
        (RecipientType.BACKSTAGE, HumanInputSurface.CONSOLE, True),
        (RecipientType.STANDALONE_WEB_APP, HumanInputSurface.CONSOLE, False),
    ],
)
def test_recipient_type_allowed_per_surface(
    recipient_type: RecipientType, surface: HumanInputSurface, allowed: bool
) -> None:
    assert is_recipient_type_allowed_for_surface(recipient_type, surface) is allowed


def test_preferred_form_token_uses_shared_priority_order() -> None:
    recipients = [
        (RecipientType.STANDALONE_WEB_APP, "web-token"),
        (RecipientType.CONSOLE, "console-token"),
        (RecipientType.BACKSTAGE, "backstage-token"),
    ]

    assert get_preferred_form_token(recipients) == "backstage-token"


def test_preferred_form_token_skips_prioritized_type_with_empty_token() -> None:
    # An empty token is not actionable: the highest-priority recipient that
    # actually carries a token wins, not the highest-priority type.
    recipients = [
        (RecipientType.BACKSTAGE, ""),
        (RecipientType.CONSOLE, "console-token"),
    ]

    assert get_preferred_form_token(recipients) == "console-token"

"""HITL response tokens are selected from existing recipients on the requested surface only."""

from collections.abc import Sequence
from enum import StrEnum
from operator import itemgetter
from typing import NamedTuple


class ApprovalChannel(StrEnum):
    """Where a paused human input form can be approved, surfaced to API callers."""

    EMAIL = "email"
    IM = "im"
    WEB_APP = "web_app"
    CONSOLE = "console"


class RecipientType(StrEnum):
    # Second value = the approval channel this recipient maps to (surfaced in `approval_channels`).
    EMAIL_MEMBER = "email_member", ApprovalChannel.EMAIL
    EMAIL_EXTERNAL = "email_external", ApprovalChannel.EMAIL
    INSTANT_MESSAGE = "instant_message", ApprovalChannel.IM
    # STANDALONE_WEB_APP is used by the standalone web app.
    #
    # It's not used while running workflows / chatflows containing HumanInput
    # node inside console.
    STANDALONE_WEB_APP = "standalone_web_app", ApprovalChannel.WEB_APP
    # CONSOLE is used while running workflows / chatflows containing HumanInput
    # node inside console. (E.G. running installed apps or debugging workflows / chatflows)
    CONSOLE = "console", ApprovalChannel.CONSOLE
    # BACKSTAGE is used for backstage input inside console.
    BACKSTAGE = "backstage", ApprovalChannel.CONSOLE

    _approval_channel: ApprovalChannel

    def __new__(cls, value: str, approval_channel: ApprovalChannel) -> "RecipientType":
        member = str.__new__(cls, value)
        member._value_ = value
        member._approval_channel = approval_channel
        return member

    @property
    def approval_channel(self) -> ApprovalChannel:
        return self._approval_channel


class HumanInputSurface(StrEnum):
    """The access entry receiving a form response, independent of the run's origin."""

    SERVICE_API = "service_api"
    CONSOLE = "console"
    OPENAPI = "openapi"
    WEB_APP = "web_app"


# Web App, Service API and OpenAPI responses expose only web-app recipients.
# The public form endpoint also accepts email links; its admission rules are separate.
ALLOWED_RECIPIENT_TYPES_BY_SURFACE: dict[HumanInputSurface, frozenset[RecipientType]] = {
    HumanInputSurface.SERVICE_API: frozenset({RecipientType.STANDALONE_WEB_APP}),
    HumanInputSurface.CONSOLE: frozenset({RecipientType.CONSOLE, RecipientType.BACKSTAGE}),
    HumanInputSurface.OPENAPI: frozenset({RecipientType.STANDALONE_WEB_APP}),
    HumanInputSurface.WEB_APP: frozenset({RecipientType.STANDALONE_WEB_APP}),
}

# A single HITL form can have multiple recipient records; this shared priority
# chooses a token after the response surface has restricted the recipients.
_RECIPIENT_TOKEN_PRIORITY: dict[RecipientType, int] = {
    RecipientType.BACKSTAGE: 0,
    RecipientType.CONSOLE: 1,
    RecipientType.STANDALONE_WEB_APP: 2,
}


def is_recipient_type_allowed_for_surface(
    recipient_type: RecipientType | None,
    surface: HumanInputSurface,
) -> bool:
    """For an explicit surface, reject missing recipients and other delivery types without I/O."""
    if recipient_type is None:
        return False
    return recipient_type in ALLOWED_RECIPIENT_TYPES_BY_SURFACE[surface]


def get_preferred_form_token(
    recipients: Sequence[tuple[RecipientType, str]],
) -> str | None:
    """Choose the first nonempty token at the highest allowed priority, or None if none qualify."""
    candidates = (
        (priority, token)
        for recipient_type, token in recipients
        if token and (priority := _RECIPIENT_TOKEN_PRIORITY.get(recipient_type)) is not None
    )
    best = min(candidates, key=itemgetter(0), default=None)
    return best[1] if best else None


class FormDisposition(NamedTuple):
    """How a paused form resolves for one API surface.

    A form's recipients split into those the surface may act on (yielding a resume
    `form_token`) and those it may not (their channels named in `approval_channels`
    so the caller is told where approval actually happens instead).
    """

    form_token: str | None
    approval_channels: list[ApprovalChannel]


def disposition_for_surface(
    recipients: Sequence[tuple[RecipientType, str]],
    *,
    surface: HumanInputSurface,
) -> FormDisposition:
    """Select from existing recipients for an explicit response entry, without I/O.

    Only nonempty tokens allowed by the surface are actionable; an empty allowed
    subset yields no token. Other recipients contribute approval channels.
    """
    allowed = ALLOWED_RECIPIENT_TYPES_BY_SURFACE[surface]
    actionable = [(recipient_type, token) for recipient_type, token in recipients if recipient_type in allowed]
    return FormDisposition(
        form_token=get_preferred_form_token(actionable),
        approval_channels=sorted(
            {recipient_type.approval_channel for recipient_type, _ in recipients if recipient_type not in allowed}
        ),
    )


def allows_public_link(recipient_type: RecipientType | None) -> bool:
    """Admit email and web links plus the temporary backstage links used by pause details (#46236)."""
    return recipient_type in {
        RecipientType.STANDALONE_WEB_APP,
        RecipientType.EMAIL_MEMBER,
        RecipientType.EMAIL_EXTERNAL,
        RecipientType.BACKSTAGE,
    }

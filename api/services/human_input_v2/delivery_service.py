"""Determine and send initial notifications for committed recipients.

The runtime invokes this after the form service commits first initialization,
and waits for the recorded result before deciding whether delivery succeeded.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from smtplib import SMTPException
from typing import assert_never
from urllib.parse import quote

import httpx
from pydantic import SecretStr, ValidationError

from domain.human_input.delivery import EmailDeliveryConfig
from domain.human_input_v2.delivery import (
    Delivery,
    DeliveryAttempt,
    DeliveryAttemptCreateParams,
    DeliveryCreateParams,
    DeliveryStatus,
    EmailTargetSnapshot,
    IMMessageType,
    IMUserTargetSnapshot,
    InitiatorSnapshot,
    SubmissionAuthType,
    TargetSnapshot,
)
from domain.human_input_v2.entities import DebugChannel
from domain.human_input_v2.form import Form
from domain.human_input_v2.im_protocols import IMProviderAdapter
from domain.human_input_v2.im_provider import (
    CorrelationToken,
    DynamicCardMessagingError,
    MessageAccepted,
    MessageSendingError,
)
from domain.human_input_v2.recipients import (
    ContactRecipientSubject,
    EmailRecipientSubject,
    EndUserRecipientSubject,
    Initiator,
    Recipient,
)
from domain.human_input_v2.values import ContactId, TenantId
from services.human_input_v2.contact_contracts import Contact, ContactType
from services.human_input_v2.delivery_contracts import DeliveryTransactions, IMTarget
from services.human_input_v2.email_channel_contracts import (
    EmailClient,
    EmailProviderOperationError,
    EmailProviderValidationError,
)
from services.human_input_v2.im_channel_contracts import IMChannel
from services.human_input_v2.im_credential_codec import IMCredentialError

logger = logging.getLogger(__name__)
_CONSOLE_FORM_PAGE_PATH = "/human-input"
_PUBLIC_V2_FORM_PAGE_PATH = "/form-v2"
_LEGACY_FORM_PAGE_PATH = "/form"


@dataclass(frozen=True, slots=True)
class ResolvedMessageTemplate:
    """Notification text resolved for the initial delivery round.

    The body retains the single Request URL slot for the delivery-specific URL.
    Actual approval content and actions come from Form.resolved_form instead.
    """

    subject: str = field(repr=False)
    body: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class RecipientDeliveryResult:
    """Results for one recipient, including its usable initiator entry if any.

    attempts contains only actual sends; skipped channels do not fabricate
    successful attempts. form_token is present only for a usable Current
    Initiator interaction surface, never for an Email or IM notification.
    """

    attempts: tuple[DeliveryAttempt, ...]
    form_token: SecretStr | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class _InitiatorTarget:
    pass


@dataclass(frozen=True, slots=True)
class _EmailTarget:
    email: str


type _DeliveryTarget = _InitiatorTarget | _EmailTarget | IMTarget


@dataclass(frozen=True, slots=True)
class _RecipientContext:
    form: Form
    recipient: Recipient
    auth_type: SubmissionAuthType
    targets: tuple[_DeliveryTarget, ...]


class HumanInputDeliveryService:
    """Determine and send deliveries for a committed initialization round.

    Accept only detached, committed inputs. Provider I/O runs without an open
    database transaction; creating deliveries and recording attempts use this
    service's own short transactions.
    No caller-owned Session or transaction participates in this operation.
    """

    def __init__(
        self,
        *,
        transactions: DeliveryTransactions,
        email_client: EmailClient | None,
        adapter: Callable[[TenantId, IMChannel], IMProviderAdapter],
        encrypt_token: Callable[[str, str], str],
        request_url: Callable[[SecretStr, SubmissionAuthType], str],
    ) -> None:
        self._transactions = transactions
        self._email_client = email_client
        self._adapter = adapter
        self._encrypt_token = encrypt_token
        self._request_url = request_url

    def deliver(
        self,
        *,
        form: Form,
        recipient: Recipient,
        message_template: ResolvedMessageTemplate,
        debug_channels: tuple[DebugChannel, ...] | None = None,
    ) -> RecipientDeliveryResult:
        """Commit chosen deliveries before sending, and record each actual result.

        During form initialization, recipient configurations that resolve to the
        same subject produce one recipient within that form. Deliver to distinct
        recipients separately, even when they share a delivery address.
        SubmissionAuthType governs authentication;
        message_type records the IM presentation chosen by capability assessment.
        A provider error records failure; it never silently changes card to link.
        Form and workflow state do not cancel delivery. Submission eligibility
        and card state synchronization belong to their respective owners.
        """
        return self.deliver_many(
            form=form,
            recipients=(recipient,),
            message_template=message_template,
            debug_channels=debug_channels,
        )[0]

    def deliver_many(
        self,
        *,
        form: Form,
        recipients: Sequence[Recipient],
        message_template: ResolvedMessageTemplate,
        debug_channels: tuple[DebugChannel, ...] | None = None,
    ) -> tuple[RecipientDeliveryResult, ...]:
        """Send a committed form's recipients using one round-scoped current view.

        Require every recipient to belong to the supplied tenant and form.
        Reload membership, visible Contacts, Channel, effective Bindings and
        Identities before any send; unavailable subjects yield empty results.
        Return one result per input in input order, preserving independent
        deliveries and attempts even for shared addresses or provider users.
        Empty input performs no I/O. Invalid membership raises
        HumanInputDeliveryError before sending.

        The prepared view is local to this call, never cached between rounds.
        It selects notification endpoints, not submission authority: submission
        owners still recheck current authorization. No read transaction or lock
        spans credential/provider I/O; each delivery and attempt keeps its own
        short write transaction, including when other sends fail.
        """
        contexts = self._load_contexts(form, recipients)
        return tuple(self._deliver_context(context, message_template, debug_channels) for context in contexts)

    def _deliver_context(
        self,
        context: _RecipientContext | None,
        message_template: ResolvedMessageTemplate,
        debug_channels: tuple[DebugChannel, ...] | None,
    ) -> RecipientDeliveryResult:
        """Send a detached context outside its read transaction and persist outcomes.

        An unavailable subject returns no attempts or initiator token. Provider
        failures retain recorded attempts without cancelling other targets.
        """
        if context is None:
            return RecipientDeliveryResult((), None)
        form = context.form
        initiator_form_token = None
        if debug_channels is None and any(isinstance(target, _InitiatorTarget) for target in context.targets):
            token = SecretStr(secrets.token_urlsafe(32))
            ciphertext = self._encrypt_token(str(form.tenant_id), token.get_secret_value())
            self._prepare_delivery(
                context, InitiatorSnapshot(protected_form_token=ciphertext), context.auth_type, token
            )
            initiator_form_token = token

        attempts: list[DeliveryAttempt] = []
        for target in context.targets:
            match target:
                case _InitiatorTarget():
                    continue
                case IMTarget():
                    if debug_channels is not None and not any(
                        value.value == target.channel.provider.value for value in debug_channels
                    ):
                        continue
                    attempt = self._deliver_im(context, target, message_template)
                case _EmailTarget():
                    if debug_channels is not None and DebugChannel.EMAIL not in debug_channels:
                        continue
                    attempt = self._deliver_email(context, target, message_template)
                case _:
                    assert_never(target)
            if attempt is not None:
                attempts.append(attempt)
        if not attempts and initiator_form_token is None:
            self._warn(context, "recipient_no_available_channel")
        return RecipientDeliveryResult(tuple(attempts), initiator_form_token)

    def _load_contexts(self, form: Form, recipients: Sequence[Recipient]) -> tuple[_RecipientContext | None, ...]:
        """Reload owner-scoped facts and detach contexts before any external I/O.

        Inputs are committed form/recipient snapshots. Reject missing recipient
        membership, preserve input order and omit unavailable subject targets.
        Reads use one service-owned transaction with session-bound repositories;
        they do not lock state across sends or confer submission authority.
        """
        if not recipients:
            return ()
        facts = self._transactions.load(form, recipients)
        return tuple(
            self._resolve_context(form, recipient, facts.contacts, facts.im_targets, facts.available_end_users)
            for recipient in facts.recipients
        )

    @staticmethod
    def _resolve_context(
        form: Form,
        recipient: Recipient,
        contacts: Mapping[ContactId, Contact],
        im_targets: Mapping[ContactId, IMTarget],
        available_end_users: set[str],
    ) -> _RecipientContext | None:
        """Choose notification targets and authentication from already scoped facts.

        Return None for unavailable subjects. This performs no I/O and does not
        re-resolve frozen recipient sources or grant submission authority.
        """
        email = None
        targets: list[_DeliveryTarget] = []
        auth_type = SubmissionAuthType.EMAIL_OTP
        match recipient.subject:
            case ContactRecipientSubject(contact_id):
                contact = contacts.get(contact_id)
                if contact is None:
                    logger.warning("Human Input contact unavailable: form_id=%s recipient_id=%s", form.id, recipient.id)
                    return None
                email = contact.email
                if contact.type != ContactType.EXTERNAL:
                    auth_type = SubmissionAuthType.CONSOLE
                    if any(isinstance(source, Initiator) for source in recipient.sources):
                        targets.append(_InitiatorTarget())
                    im_target = im_targets.get(contact_id)
                    if im_target is not None:
                        targets.append(im_target)
            case EmailRecipientSubject(address):
                email = address.value
            case EndUserRecipientSubject(end_user_id):
                if end_user_id not in available_end_users:
                    return None
                if any(isinstance(source, Initiator) for source in recipient.sources):
                    targets.append(_InitiatorTarget())
                auth_type = SubmissionAuthType.WEB_APP
            case _:
                assert_never(recipient.subject)
        if email:
            targets.append(_EmailTarget(email))
        return _RecipientContext(form, recipient, auth_type, tuple(targets))

    def _prepare_delivery(
        self,
        context: _RecipientContext,
        target: TargetSnapshot,
        auth_type: SubmissionAuthType,
        token: SecretStr,
    ) -> Delivery:
        return self._transactions.create(
            context.form,
            DeliveryCreateParams(
                recipient_id=context.recipient.id,
                token_hash=hashlib.sha256(token.get_secret_value().encode()).hexdigest(),
                auth_type=auth_type,
                target_snapshot=target,
            ),
        )

    def _deliver_im(
        self, context: _RecipientContext, target: IMTarget, template: ResolvedMessageTemplate
    ) -> DeliveryAttempt | None:
        channel = target.channel
        user_id = target.user_id
        try:
            adapter = self._adapter(context.form.tenant_id, channel)
        except IMCredentialError:
            self._warn(context, "im_credentials_unavailable")
            return None
        try:
            card = adapter.dynamic_card_messaging
            message_type = (
                IMMessageType.CARD
                if card is not None and card.assess(context.form.resolved_form).representable
                else IMMessageType.LINK
            )
            auth_type = SubmissionAuthType.IM if message_type == IMMessageType.CARD else context.auth_type
            token = SecretStr(secrets.token_urlsafe(32))
            snapshot = IMUserTargetSnapshot(
                im_provider=channel.provider,
                im_tenant_id=channel.provider_tenant_id,
                im_provider_user_id=user_id,
                im_binding_id=target.binding_id,
                message_type=message_type,
            )
            delivery = self._prepare_delivery(context, snapshot, auth_type, token)
            try:
                if message_type == IMMessageType.CARD:
                    assert card is not None
                    result = card.send_card(
                        user_id, context.form.resolved_form, CorrelationToken(token.get_secret_value())
                    )
                else:
                    body = template.body.replace(
                        EmailDeliveryConfig.URL_PLACEHOLDER, self._request_url(token, auth_type)
                    )
                    result = adapter.messaging.send_text(user_id, body, subject=template.subject)
            except DynamicCardMessagingError:
                result = MessageSendingError("The provider could not send the assessed card")
            message_locator = None
            if isinstance(result, MessageAccepted):
                message_locator = result.locator
                outcome = DeliveryAttemptCreateParams(
                    DeliveryStatus.SUCCEEDED, None, {"accepted": True, "message_locator": str(result.locator)}
                )
            else:
                outcome = DeliveryAttemptCreateParams(
                    DeliveryStatus.FAILED, "IM provider did not confirm acceptance", {"accepted": False}
                )
            return self._transactions.record(delivery, outcome, message_locator=message_locator)
        finally:
            adapter.close()

    def _deliver_email(
        self, context: _RecipientContext, target: _EmailTarget, template: ResolvedMessageTemplate
    ) -> DeliveryAttempt | None:
        client = self._email_client
        if client is None:
            self._warn(context, "email_channel_unavailable")
            return None
        try:
            snapshot = EmailTargetSnapshot(email_address=target.email)
        except ValidationError:
            self._warn(context, "invalid_email")
            return None
        token = generate_form_link_token()
        delivery = self._prepare_delivery(context, snapshot, context.auth_type, token)
        body = template.body.replace(EmailDeliveryConfig.URL_PLACEHOLDER, self._request_url(token, context.auth_type))
        html = EmailDeliveryConfig.render_markdown_body(body)
        try:
            client.send(to=target.email, subject=template.subject, html=html)
        except (EmailProviderOperationError, EmailProviderValidationError, SMTPException, OSError, httpx.RequestError):
            outcome = DeliveryAttemptCreateParams(
                DeliveryStatus.FAILED, "Email provider did not confirm acceptance", {"accepted": False}
            )
        else:
            outcome = DeliveryAttemptCreateParams(DeliveryStatus.SUCCEEDED, None, {"accepted": True})
        return self._transactions.record(delivery, outcome, message_locator=None)

    @staticmethod
    def _warn(context: _RecipientContext, reason: str) -> None:
        logger.warning(
            "Human Input channel skipped: tenant_id=%s form_id=%s recipient_id=%s reason=%s",
            context.form.tenant_id,
            context.form.id,
            context.recipient.id,
            reason,
        )


def generate_form_link_token() -> SecretStr:
    """Generate a 256-bit token that stays literal in a Markdown message."""
    return SecretStr(secrets.token_hex(32))


def build_form_request_url(
    token: SecretStr, auth_type: SubmissionAuthType, *, console_web_url: str, app_web_url: str
) -> str:
    """Select the form entry point from its authentication contract."""
    if auth_type == SubmissionAuthType.CONSOLE:
        base_url = console_web_url
        page_path = _CONSOLE_FORM_PAGE_PATH
        required_setting = "CONSOLE_WEB_URL"
    else:
        base_url = app_web_url
        page_path = _PUBLIC_V2_FORM_PAGE_PATH if auth_type == SubmissionAuthType.EMAIL_OTP else _LEGACY_FORM_PAGE_PATH
        required_setting = "APP_WEB_URL"
    if not base_url:
        raise ValueError(f"{required_setting} is required for Human Input approval links")
    return f"{base_url.rstrip('/')}{page_path}/{quote(token.get_secret_value(), safe='')}"

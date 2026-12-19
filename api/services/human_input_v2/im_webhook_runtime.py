"""Compose authenticated IM intake and durable card approval processing."""

import logging
from collections.abc import Callable
from traceback import extract_tb

from pydantic import ValidationError

from domain.human_input_v2.entities import IMProvider
from domain.human_input_v2.im_credentials import IMProviderCredentials
from domain.human_input_v2.im_message_inbox import IMInboxRecord, InboxPersistenceError
from domain.human_input_v2.im_protocols import IMCardEventDecoder, IMProviderAdapter
from domain.human_input_v2.im_provider import (
    IMCardEventDecodingError,
    UnrecognizedIMEvent,
    WebhookRequest,
    WebhookResponse,
)
from domain.human_input_v2.values import IMChannelId, TenantId, WorkspaceScope
from services.human_input_v2.form_errors import HumanInputFormError, HumanInputFormErrorCode
from services.human_input_v2.im_channel_contracts import IMChannel, IMWebhookChannelRoute, WebhookId
from services.human_input_v2.im_credential_codec import IMCredentialCodec, IMCredentialError
from services.human_input_v2.im_message_inbox.sink import IMMessageInboxSink
from services.human_input_v2.submission_contracts import IMFormActor
from services.human_input_v2.submission_service import HumanInputSubmissionService

logger = logging.getLogger(__name__)


class IMWebhookIngressService:
    """Resolve current routing before recovering Provider credentials."""

    def __init__(
        self,
        *,
        lookup: Callable[[WebhookId], IMWebhookChannelRoute | None],
        credentials: Callable[[TenantId], IMCredentialCodec],
        adapter: Callable[[IMProviderCredentials], IMProviderAdapter],
        sink: Callable[[IMChannel], IMMessageInboxSink],
        maximum_bytes: Callable[[], int],
    ) -> None:
        self._lookup = lookup
        self._credentials = credentials
        self._adapter = adapter
        self._sink = sink
        self.maximum_bytes = maximum_bytes

    def handle(self, webhook_id: WebhookId, request: WebhookRequest) -> WebhookResponse:
        try:
            route = self._lookup(webhook_id)
            if route is None:
                return WebhookResponse(404, (), b"")
            if not isinstance(route.scope, WorkspaceScope):
                # Deployment credential provisioning has an independent owner.
                # Never decrypt a deployment envelope with a workspace key.
                raise IMCredentialError("Deployment IM credentials are unavailable")
            credentials = self._credentials(route.scope.id).load(
                route.channel.provider, route.channel.encrypted_credentials
            )
            adapter = self._adapter(credentials)
            try:
                handler = adapter.create_webhook_handler(self._sink(route.channel))
                if handler is None:
                    return WebhookResponse(404, (), b"")
                return handler.handle(request)
            finally:
                adapter.close()
        except (InboxPersistenceError, ValidationError, IMCredentialError, OSError) as error:
            # SDK and database exception text can retain credentials or callback
            # values. Log the type and source frames without messages or locals.
            logger.exception(
                "IM webhook unavailable webhook_id=%s error_type=%s\n%s",
                webhook_id,
                type(error).__name__,
                "".join(
                    f'  File "{frame.filename}", line {frame.lineno}, in {frame.name}\n'
                    for frame in extract_tb(error.__traceback__)
                ),
                exc_info=False,
            )
            return WebhookResponse(503, (), b"")


class IMCardSubmissionConsumer:
    """Authorize the saved delivery against the authenticated Provider actor."""

    def __init__(
        self, *, submissions: HumanInputSubmissionService, decoder: Callable[[IMProvider], IMCardEventDecoder | None]
    ) -> None:
        self._submission_service = submissions
        self._decoder = decoder

    def consume(self, record: IMInboxRecord) -> None:
        decoder = self._decoder(record.event.provider)
        if decoder is None:
            return
        try:
            card = decoder.decode(record.event)
        except IMCardEventDecodingError:
            logger.warning("Rejected IM card record_id=%s reason=invalid_card_payload", record.record_id)
            return
        if isinstance(card, UnrecognizedIMEvent):
            return
        actor = IMFormActor(
            channel_id=IMChannelId(str(record.channel_id)),
            provider=record.event.provider,
            provider_tenant_id=record.event.provider_tenant_id,
            provider_user_id=card.provider_user_id,
        )
        try:
            self._submission_service.submit_im_form(
                actor=actor,
                form_token=card.correlation_token,
                action=card.action_id,
                inputs=card.inputs,
                ip_address=record.request_ip_address,
            )
        except HumanInputFormError as error:
            if error.code is HumanInputFormErrorCode.WORKFLOW_NOT_ACTIVE:
                # A card can be clicked before the pause checkpoint commits.
                # Let the existing Celery retry policy wait for that checkpoint.
                raise
            logger.warning(
                "Rejected IM approval record_id=%s channel_id=%s reason=%s",
                record.record_id,
                actor.channel_id,
                error.code.value,
            )

"""Bind provider and broker I/O to the application database and form transactions."""

from datetime import UTC, datetime
from functools import partial

from sqlalchemy.orm import Session, sessionmaker

from adapters.human_input_v2.im_provider.factory import build_im_provider_adapter, card_decoder
from adapters.human_input_v2.im_tenant_credential_cipher import TenantBoundCredentialCipher
from adapters.human_input_v2.inbox_metrics import OpenTelemetryIMInboxMetrics
from configs import dify_config
from extensions.ext_key_provider import key_provider_manager
from repositories.human_input_v2.im_message_inbox.storage import IMInboxStorage
from repositories.human_input_v2.sqlalchemy_im_channel_repository import read_webhook_route
from services.human_input_v2.im_channel_contracts import IMChannel
from services.human_input_v2.im_credential_codec import IMCredentialCodec
from services.human_input_v2.im_message_inbox.processor import IMInboxProcessor
from services.human_input_v2.im_message_inbox.sink import IMMessageInboxSink
from services.human_input_v2.im_webhook_runtime import IMCardSubmissionConsumer, IMWebhookIngressService
from services.human_input_v2.submission_service import HumanInputSubmissionService


def publish_inbox_record(record_id: str) -> None:
    from tasks.im_message_inbox_tasks import process_im_message_inbox_record

    process_im_message_inbox_record.apply_async(args=(record_id,), retry=False)


def build_human_input_webhooks(
    sessions: sessionmaker[Session], submissions: HumanInputSubmissionService
) -> tuple[IMWebhookIngressService, IMInboxProcessor]:
    storage = IMInboxStorage(sessions)

    def clock() -> datetime:
        return datetime.now(UTC)

    def sink(channel: IMChannel) -> IMMessageInboxSink:
        return IMMessageInboxSink(
            channel_id=channel.id,
            expected_provider=channel.provider,
            expected_provider_tenant_id=channel.provider_tenant_id,
            repository=storage,
            clock=clock,
            metrics=OpenTelemetryIMInboxMetrics(),
            publish=publish_inbox_record,
        )

    return IMWebhookIngressService(
        lookup=partial(read_webhook_route, sessions),
        credentials=lambda tenant_id: IMCredentialCodec(
            TenantBoundCredentialCipher(key_provider_manager.provider, str(tenant_id))
        ),
        adapter=build_im_provider_adapter,
        sink=sink,
        maximum_bytes=lambda: dify_config.WEBHOOK_REQUEST_BODY_MAX_SIZE,
    ), IMInboxProcessor(
        repository=storage,
        consumer=IMCardSubmissionConsumer(submissions=submissions, decoder=card_decoder),
        clock=clock,
    )

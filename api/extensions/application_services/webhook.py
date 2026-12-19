"""Compose native webhook delivery with the existing trigger services."""

import time

from configs import dify_config
from extensions.application_services.trigger import TriggerServices
from models.utils.trigger_endpoint import generate_webhook_trigger_endpoint
from services.trigger.webhook_service import WebhookRequestService


def build_webhook_requests(triggers: TriggerServices) -> WebhookRequestService:
    """Share the configured trigger stores, file owner and debug listeners across webhook requests."""
    return WebhookRequestService(
        webhooks=triggers.webhooks,
        files=triggers.webhook_files,
        dispatch_debug=triggers.debug.dispatch_webhook_debug,
        execution_url=generate_webhook_trigger_endpoint,
        body_limit=lambda: dify_config.WEBHOOK_REQUEST_BODY_MAX_SIZE,
        now=time.time,
    )

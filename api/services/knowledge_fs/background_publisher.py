"""Publish bounded locators using Dify's configured Celery broker, TLS and Redis namespace."""

from datetime import UTC, datetime

from celery import current_app

from services.knowledge_fs.background_contract import (
    DELIVERY_TASK,
    DOCUMENT_QUEUE,
    MAINTENANCE_QUEUE,
    PRIORITY_DOCUMENT_QUEUE,
    BackgroundJobPayload,
)


def check_background_publisher_ready() -> None:
    """Probe the configured connection once without sending a task or retrying."""
    transport_options = dict(current_app.conf.broker_transport_options or {})
    transport_options.update(socket_connect_timeout=3, socket_timeout=3)
    with current_app.connection_for_write(connect_timeout=3, transport_options=transport_options) as connection:
        connection.ensure_connection(max_retries=0, timeout=3)


def publish_background_job(job: BackgroundJobPayload, priority: bool) -> None:
    """Publish one admitted locator with stable id, ETA and no automatic retries."""
    queue = MAINTENANCE_QUEUE
    if job.type == "document.compile":
        queue = PRIORITY_DOCUMENT_QUEUE if priority else DOCUMENT_QUEUE
    current_app.send_task(
        DELIVERY_TASK,
        kwargs={"delivery": job.model_dump(mode="json", exclude={"run_after"})},
        task_id=str(job.id),
        queue=queue,
        eta=datetime.fromtimestamp(job.run_after / 1000, tz=UTC) if job.run_after is not None else None,
        retry=False,
    )

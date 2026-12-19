"""Bounded Redis serialization of first-draft creation for one Workflow App."""

import logging
from collections.abc import Generator
from contextlib import contextmanager

from redis.exceptions import RedisError
from redis.lock import Lock
from sqlalchemy.orm import Session

from extensions.ext_redis import RedisClientWrapper, redis_client
from services.errors.workflow_service import WorkflowDraftInitializationBusyError

logger = logging.getLogger(__name__)

_DRAFT_CREATION_LEASE_SECONDS = 60
_DRAFT_CREATION_WAIT_SECONDS = 60


@contextmanager
def lock_draft_creation(*, tenant_id: str, app_id: str, session: Session) -> Generator[None]:
    """Serialize a missing draft using a short Redis lease for its admitted App.

    The caller owns commit or rollback within this scope. Contention or Redis
    failure aborts the save.
    """
    with draft_creation_lease(redis_client, tenant_id=tenant_id, app_id=app_id):
        try:
            yield
        except BaseException:
            session.rollback()
            raise


@contextmanager
def draft_creation_lease(redis: RedisClientWrapper, *, tenant_id: str, app_id: str) -> Generator[None]:
    """Wait outside SQL transactions. The caller must commit or roll back before leaving the lease."""
    key = f"workflow:draft-create:{tenant_id}:{app_id}"

    try:
        lock: Lock = redis.lock(
            key,
            timeout=_DRAFT_CREATION_LEASE_SECONDS,
            blocking_timeout=_DRAFT_CREATION_WAIT_SECONDS,
        )
        if not lock.acquire():
            raise WorkflowDraftInitializationBusyError()
    except RedisError as exc:
        raise WorkflowDraftInitializationBusyError() from exc

    try:
        yield
    finally:
        try:
            lock.release()
        except RedisError:
            logger.warning("Failed to release workflow draft creation lease: %s", key, exc_info=True)

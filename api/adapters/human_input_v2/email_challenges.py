"""Redis publication, attempt accounting and best-effort cleanup for email challenges."""

import logging
from typing import Annotated

from pydantic import Field, TypeAdapter, ValidationError
from redis.exceptions import RedisError

from extensions.ext_redis import RedisClientWrapper
from extensions.redis_names import serialize_redis_name
from libs.helper import RateLimiter
from services.human_input_v2.form_errors import EmailOtpError, OtpFailure
from services.human_input_v2.otp_contracts import (
    EmailOtpChallenge,
    EmailOtpSubject,
    ExternalContactChallenge,
    ExternalContactSubject,
    VerificationStatus,
)

logger = logging.getLogger(__name__)
_COOLDOWN_SECONDS = 60
_CHALLENGE_TTL_SECONDS = 600
_MAX_FAILED_ATTEMPTS = 5

_CHALLENGE_ADAPTER = TypeAdapter(EmailOtpChallenge)
_COUNTER_ADAPTER = TypeAdapter(Annotated[int, Field(ge=0)])


class RedisChallenges:
    """Keep the challenge and failed attempts in one Redis slot. Never expose command arguments."""

    def __init__(self, redis: RedisClientWrapper, limiter: RateLimiter) -> None:
        self._redis = redis
        self._limiter = limiter

    def acquire(self, delivery_id: str) -> int:
        """Reserve one delivery send or return the remaining cooldown in seconds."""
        try:
            return self._limiter.acquire(delivery_id, cooldown_seconds=_COOLDOWN_SECONDS)
        except RedisError:
            raise EmailOtpError(OtpFailure.UNAVAILABLE) from None

    def cleanup(self, delivery_id: str, challenge_token: str) -> None:
        """Best effort after commit or a failed send; never affects another challenge."""
        try:
            key = self._challenge_key(delivery_id, challenge_token)
            self._redis.delete(key, self._counter_key(key))
        except RedisError:
            # Redis errors can embed command arguments; do not log the exception.
            logger.warning("OTP cleanup failed: delivery_id=%s", delivery_id)

    @staticmethod
    def _challenge_key(delivery_id: str, token: str) -> str:
        # Keep the payload and counter in the same Redis Cluster slot.
        return "hitl:otp:challenge:{" + delivery_id + ":" + token + "}"

    @staticmethod
    def _counter_key(challenge_key: str) -> str:
        return f"{challenge_key}:failed_attempts"

    def create(self, delivery_id: str, token: str, challenge: EmailOtpChallenge) -> None:
        """Publish the proof and initial counter together with identical expiry."""
        try:
            # Publish the JSON and zero counter with their TTLs in one transaction.
            # Raw pipelines require physical names, unlike RedisClientWrapper commands.
            key = self._challenge_key(delivery_id, token)
            with self._redis.pipeline(transaction=True) as pipeline:
                pipeline.set(serialize_redis_name(key), challenge.model_dump_json(), ex=_CHALLENGE_TTL_SECONDS)
                pipeline.set(serialize_redis_name(self._counter_key(key)), 0, ex=_CHALLENGE_TTL_SECONDS)
                pipeline.execute()
        except (RedisError, ValidationError):
            raise EmailOtpError(OtpFailure.UNAVAILABLE) from None

    def verify(self, delivery_id: str, token: str, subject: EmailOtpSubject, otp: str) -> VerificationStatus:
        """Reject stale identities before charging a failed guess. Valid proof remains for a retry."""
        try:
            key = self._challenge_key(delivery_id, token)
            raw = self._redis.get(key)
            if raw is None:
                return VerificationStatus.EXPIRED
            counter_key = self._counter_key(key)
            raw_count = self._redis.get(counter_key)
            if raw_count is None or _COUNTER_ADAPTER.validate_json(raw_count) >= _MAX_FAILED_ATTEMPTS:
                return VerificationStatus.EXPIRED
            challenge = _CHALLENGE_ADAPTER.validate_json(raw)
            if challenge.type != subject.type or challenge.email != subject.email:
                return VerificationStatus.STALE
            if isinstance(challenge, ExternalContactChallenge) and (
                not isinstance(subject, ExternalContactSubject) or challenge.contact_id != subject.contact_id
            ):
                return VerificationStatus.STALE
            # A matching code is valid at these reads, even if another request later
            # removes the challenge. Counter exhaustion also blocks pending cleanup.
            if challenge.otp == otp:
                return VerificationStatus.VERIFIED
            failures = self._redis.incr_if_exists(counter_key)
            if failures is None:
                return VerificationStatus.EXPIRED
            if failures >= _MAX_FAILED_ATTEMPTS:
                self._redis.delete(key, counter_key)
                return VerificationStatus.STALE if failures == _MAX_FAILED_ATTEMPTS else VerificationStatus.EXPIRED
            return VerificationStatus.INVALID
        except (RedisError, ValidationError):
            raise EmailOtpError(OtpFailure.UNAVAILABLE) from None

    def remaining(self, delivery_id: str, token: str) -> int:
        """Read the current lifetime after mail delivery, treating missing proof as expired."""
        try:
            remaining = self._redis.ttl(self._challenge_key(delivery_id, token))
            if not isinstance(remaining, int):
                raise ValueError("Invalid Redis TTL response")
            return max(0, remaining)
        except (RedisError, ValidationError):
            raise EmailOtpError(OtpFailure.UNAVAILABLE) from None

    def retry_after(self, delivery_id: str) -> int:
        """Return the remaining delivery cooldown without spending a send."""
        try:
            return self._limiter.retry_after(delivery_id, cooldown_seconds=_COOLDOWN_SECONDS)
        except RedisError:
            raise EmailOtpError(OtpFailure.UNAVAILABLE) from None

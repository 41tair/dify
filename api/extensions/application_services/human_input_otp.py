"""Deployment mail and shared Redis composition for public email proof."""

from collections.abc import Callable
from functools import partial

from sqlalchemy.orm import Session

from adapters.human_input_v2.approval_mail import send_approval_code
from adapters.human_input_v2.email_challenges import RedisChallenges
from extensions.ext_mail import mail
from extensions.ext_redis import RedisClientWrapper
from libs.helper import RateLimiter
from repositories.human_input_v2.email_proof import EmailProofRecords
from services.human_input_v2.email_otp_service import EmailOtpService
from services.human_input_v2.otp_contracts import OtpMail


def compose_email_proof(
    *, session_factory: Callable[[], Session], redis: RedisClientWrapper, limiter: RateLimiter, mail: OtpMail
) -> EmailOtpService:
    """Bind SQL, delivery and challenge adapters without opening a connection."""
    return EmailOtpService(EmailProofRecords(session_factory), RedisChallenges(redis, limiter), mail)


def build_email_otp_service(
    sessions: Callable[[], Session], redis: RedisClientWrapper, language_code: str
) -> EmailOtpService:
    """Bind the request locale for email delivery; callers without a preference use English."""
    return compose_email_proof(
        session_factory=sessions,
        redis=redis,
        limiter=RateLimiter(prefix="hitl:otp:sends", max_attempts=5, time_window=3600, redis_client=redis),
        mail=OtpMail(available=mail.is_inited, send=partial(send_approval_code, language_code=language_code)),
    )

"""Shared Console and Web transport for an already admitted Account email change."""

from flask import request
from pydantic import BaseModel

from controllers.common.fields import SimpleResultDataResponse, SimpleResultResponse, VerificationTokenResponse
from controllers.console.auth.error import (
    EmailAlreadyInUseError,
    EmailChangeLimitError,
    EmailChangeRateLimitExceededError,
    EmailCodeError,
    InvalidEmailError,
    InvalidTokenError,
)
from controllers.console.error import (
    AccountInFreezeError,
    AccountNotFound,
    EmailDomainSuspendedError,
    EmailSendIpLimitError,
)
from libs.helper import EmailStr, extract_remote_ip
from machinery.context import AccountRequestContext, RequestContext
from services import account_errors
from services.account_change_email_service import AccountChangeEmailService
from services.entities.account_entities import AccountSnapshot


class ChangeEmailSendPayload(BaseModel):
    email: EmailStr
    language: str | None = None
    phase: str | None = None
    token: str | None = None


class ChangeEmailValidityPayload(BaseModel):
    email: EmailStr
    code: str
    token: str


class ChangeEmailResetPayload(BaseModel):
    new_email: EmailStr
    token: str


class CheckEmailUniquePayload(BaseModel):
    email: EmailStr


def send_change_email_code(
    service: AccountChangeEmailService, context: AccountRequestContext | RequestContext, args: ChangeEmailSendPayload
) -> SimpleResultDataResponse:
    """Send an admitted Account's challenge using the existing Console arguments and HTTP errors.

    The caller must validate admission and payload first. Challenge creation does not
    change the Account; service failures retain their existing Console responses.
    """
    ip_address = extract_remote_ip(request)
    try:
        token = service.send_code(
            context,
            requested_email=args.email,
            language=args.language,
            phase=args.phase,
            predecessor_token=args.token,
            ip_address=ip_address,
        )
    except account_errors.ChangeEmailSendIPLimitedError:
        raise EmailSendIpLimitError() from None
    except account_errors.ChangeEmailSendRateLimitError as error:
        raise EmailChangeRateLimitExceededError(error.retry_after_minutes) from None
    except account_errors.InvalidChangeEmailTokenError:
        raise InvalidTokenError() from None
    except account_errors.InvalidChangeEmailAddressError:
        raise InvalidEmailError() from None
    except account_errors.AccountNotFoundError:
        raise AccountNotFound() from None
    return SimpleResultDataResponse(result="success", data=token)


def verify_change_email_code(
    service: AccountChangeEmailService,
    context: AccountRequestContext | RequestContext,
    args: ChangeEmailValidityPayload,
) -> VerificationTokenResponse:
    """Verify an admitted Account's validated challenge using the existing Console error contract.

    Success promotes the verification token without changing identity; invalid codes
    and token state retain the service's security accounting and HTTP responses.
    """
    try:
        verification = service.verify_code(context, email=args.email, code=args.code, token=args.token)
    except account_errors.ChangeEmailVerificationLimitError:
        raise EmailChangeLimitError() from None
    except account_errors.InvalidChangeEmailTokenError:
        raise InvalidTokenError() from None
    except account_errors.InvalidChangeEmailAddressError:
        raise InvalidEmailError() from None
    except account_errors.InvalidChangeEmailCodeError:
        raise EmailCodeError() from None
    return VerificationTokenResponse(is_valid=True, email=verification.email, token=verification.token)


def reset_change_email(
    service: AccountChangeEmailService, context: AccountRequestContext | RequestContext, args: ChangeEmailResetPayload
) -> AccountSnapshot:
    """Reset an admitted Account's verified email with the existing Console behavior and errors.

    The caller supplies a validated payload and serializes the returned Account.
    Rejected verification or policy checks cannot update identity.
    """
    try:
        return service.reset(context, new_email=args.new_email, token=args.token)
    except account_errors.AccountEmailDomainSuspendedError:
        raise EmailDomainSuspendedError() from None
    except account_errors.AccountEmailFrozenError:
        raise AccountInFreezeError() from None
    except account_errors.AccountEmailAlreadyInUseError:
        raise EmailAlreadyInUseError() from None
    except account_errors.InvalidChangeEmailTokenError:
        raise InvalidTokenError() from None
    except account_errors.AccountNotFoundError:
        raise AccountNotFound() from None


def check_change_email_available(
    service: AccountChangeEmailService, context: AccountRequestContext | RequestContext, args: CheckEmailUniquePayload
) -> SimpleResultResponse:
    """Check an admitted caller's validated address using existing Console policy and errors.

    Availability checks leave Account and token state unchanged, including on failure.
    """
    try:
        service.ensure_available(args.email, account_id=context.account_id)
    except account_errors.AccountEmailDomainSuspendedError:
        raise EmailDomainSuspendedError() from None
    except account_errors.AccountEmailFrozenError:
        raise AccountInFreezeError() from None
    except account_errors.AccountEmailAlreadyInUseError:
        raise EmailAlreadyInUseError() from None
    return SimpleResultResponse(result="success")

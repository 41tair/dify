"""Render and send deployment-owned public approval codes."""

import logging
from smtplib import SMTPException

from jinja2 import TemplateError
from python_http_client.exceptions import HTTPError
from resend.exceptions import ResendError

from extensions.ext_mail import mail
from libs.email_i18n import EmailType, get_email_i18n_service
from services.human_input_v2.form_errors import EmailOtpError, OtpFailure

logger = logging.getLogger(__name__)


def send_approval_code(email: str, otp: str, *, language_code: str) -> None:
    """Render and send an issued code, translating delivery errors to the OTP contract."""
    # Provider exceptions may contain secrets; expose only the OTP failure code.
    try:
        content = get_email_i18n_service().render_email(
            EmailType.HUMAN_INPUT_APPROVAL_CODE, language_code, {"code": otp}
        )
        mail.send(to=email, subject=content.subject, html=content.html_content)
    except (SMTPException, OSError, HTTPError, ResendError, ValueError, KeyError, TemplateError):
        logger.warning("Human Input OTP mail delivery failed")
        raise EmailOtpError(OtpFailure.DELIVERY) from None

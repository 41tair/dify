"""Deployment restrictions on workspace Human Input channel management."""

from collections.abc import Callable
from functools import wraps
from http import HTTPStatus
from typing import Concatenate

from flask import Response, abort

from controllers.console.flask_admission import console_account_admission
from enums.account import TenantAccountRole
from machinery.context import RequestContext
from services.feature_service import FeatureService


def workspace_channel_admission[T, **P, R](
    *, email: bool = False
) -> Callable[[Callable[Concatenate[T, RequestContext, P], R]], Callable[Concatenate[T, P], R | Response]]:
    """Hide unsupported channel management before authentication, then require a workspace administrator."""

    def decorate(
        view: Callable[Concatenate[T, RequestContext, P], R],
    ) -> Callable[Concatenate[T, P], R | Response]:
        """Bind a management operation without evaluating deployment settings until request time."""
        admitted = console_account_admission(required_workspace_role=TenantAccountRole.is_privileged_role)(view)

        @wraps(admitted)
        def check_availability(self: T, /, *args: P.args, **kwargs: P.kwargs) -> R | Response:
            """Return 501 for unavailable tenant email or centrally managed IM before reading identity or payload."""
            if email and not FeatureService.use_tenant_scoped_email_config():
                abort(HTTPStatus.NOT_IMPLEMENTED)
            if FeatureService.is_im_centrally_managed():
                abort(HTTPStatus.NOT_IMPLEMENTED)
            return admitted(self, *args, **kwargs)

        return check_availability

    return decorate

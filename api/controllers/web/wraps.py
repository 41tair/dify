from collections.abc import Callable, Generator
from contextlib import contextmanager
from functools import wraps
from typing import Concatenate

from flask import request
from flask_restx import Resource
from werkzeug.exceptions import NotFound, Unauthorized

from constants import HEADER_NAME_APP_CODE
from controllers.web.error import (
    WebAppAccessServiceUnavailableError,
    WebAppAuthAccessDeniedError,
    WebAppAuthRequiredError,
    WebAppNotFoundError,
)
from extensions.ext_application_services import application_services
from libs.token import extract_webapp_cookie_token, extract_webapp_passport
from machinery.logging_context import set_identity_context
from services.entities.passport_entities import WebPassportApp, WebPassportEndUser, WebPassportIdentity
from services.web_passport_service import (
    WebPassportAccessDeniedError,
    WebPassportAuthenticationRequiredError,
    WebPassportNotFoundError,
    WebPassportUnauthorizedError,
    WebPassportUserNotFoundError,
)
from services.webapp_access_query_service import WebAppAccessAppNotFoundError, WebAppAccessUnavailableError


def validate_jwt_token[**P, R](
    view: Callable[Concatenate[WebPassportApp, WebPassportEndUser, P], R],
) -> Callable[P, R]:
    """Admit a protected resource before parsing its input. Failed admission never invokes the view."""

    @wraps(view)
    def decorated(*args: P.args, **kwargs: P.kwargs) -> R:
        """Inject the verified publication and actor without holding a read transaction."""
        identity = decode_web_passport()
        return view(identity.app, identity.end_user, *args, **kwargs)

    return decorated


@contextmanager
def web_app_access_errors() -> Generator[None]:
    """Translate app lookup failures at the WebApp authentication boundary."""
    try:
        yield
    except WebPassportAccessDeniedError as exc:
        raise WebAppAuthAccessDeniedError(str(exc) or None) from None
    except (WebAppAccessAppNotFoundError, WebPassportNotFoundError):
        raise WebAppNotFoundError() from None
    except WebPassportUserNotFoundError:
        raise NotFound() from None
    except WebPassportAuthenticationRequiredError:
        raise WebAppAuthRequiredError() from None
    except WebPassportUnauthorizedError as exc:
        raise Unauthorized(str(exc)) from None
    except WebAppAccessUnavailableError:
        raise WebAppAccessServiceUnavailableError() from None


def decode_web_passport(app_code: str | None = None, user_id: str | None = None) -> WebPassportIdentity:
    """Verify the request before setting logging identity. Preserve the grant for post-parse checks."""
    code = app_code or request.headers.get(HEADER_NAME_APP_CODE)
    with web_app_access_errors():
        identity = application_services().web_passport.resolve_identity(
            app_code=code,
            passport=extract_webapp_passport(code, request) if code else None,
            login_token=extract_webapp_cookie_token(request),
            user_id=user_id,
        )
    user = identity.end_user
    set_identity_context(tenant_id=user.tenant_id, user_id=user.id, user_type=user.type or "end_user")
    return identity


class WebApiResource(Resource):
    method_decorators = [validate_jwt_token]

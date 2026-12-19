from collections.abc import Callable, Generator
from contextlib import contextmanager
from enum import StrEnum, auto
from functools import wraps
from typing import Concatenate, Protocol, cast, overload

from flask import current_app, request
from flask_login import user_logged_in
from flask_restx.utils import merge
from pydantic import BaseModel
from werkzeug.exceptions import Forbidden, Unauthorized

from controllers.common.access_response import MISSING_BEARER_MESSAGE
from controllers.common.errors import InvalidArgumentError, UnauthorizedError
from controllers.common.resource_access_token_errors import resource_access_token_errors
from controllers.service_api.app import error as http_errors
from controllers.service_api.schema import (
    USER_FETCH_FROM_ATTR,
    USER_FORM_PARAM,
    USER_QUERY_PARAM,
    USER_REQUIRED_ATTR,
)
from extensions.ext_application_services import application_services
from libs.login import current_user
from machinery.context import AppRequestContext
from services.api_token_service import ApiTokenInvalidError, resolve_api_token
from services.app.service_api_admission import require_available_app
from services.app.service_api_contracts import (
    ServiceApiAppNotFoundError,
    ServiceApiAppRecord,
    ServiceApiEndUserAuthError,
    ServiceApiScope,
)
from services.auth.api_key_contracts import ServiceApiCredential
from services.entities.passport_entities import EndUserIdentity, WebPassportApp, WebPassportEndUser
from services.errors.app import AppAbnormalStatusError, AppApiDisabledError
from services.errors.app_model_config import AppModelConfigBrokenError
from services.errors.workspace import WorkspaceArchivedError, WorkspaceNotFoundError, WorkspaceOwnerNotFoundError
from services.knowledge_rate_limit_service import KnowledgeRateLimitExceededError, enforce_knowledge_rate_limit


class _TokenIdentity(Protocol):
    id: str
    tenant_id: str | None
    app_id: str | None


class _RestxDocumentedView(Protocol):
    """Callable view object carrying Flask-RESTX documentation metadata."""

    __apidoc__: dict[str, object]


class WhereisUserArg(StrEnum):
    """
    Enum for whereis_user_arg.
    """

    QUERY = auto()
    JSON = auto()
    FORM = auto()


class FetchUserArg(BaseModel):
    fetch_from: WhereisUserArg
    required: bool = False


APP_TOKEN_FORBIDDEN_RESPONSE = {
    403: "Forbidden - token scope, app, dataset, or workspace access denied",
}

DATASET_TOKEN_AUTH_RESPONSES = {
    401: "Unauthorized - invalid API token",
    403: "Forbidden - dataset API access or workspace access denied",
}


def document_app_token_contract(view_func: Callable[..., object], fetch_user_arg: FetchUserArg | None) -> None:
    doc: dict[str, object] = {"responses": APP_TOKEN_FORBIDDEN_RESPONSE}
    if fetch_user_arg is not None:
        setattr(view_func, USER_FETCH_FROM_ATTR, fetch_user_arg.fetch_from.name)
        setattr(view_func, USER_REQUIRED_ATTR, fetch_user_arg.required)
        match fetch_user_arg.fetch_from:
            case WhereisUserArg.QUERY:
                doc["params"] = {"user": {**USER_QUERY_PARAM, "required": fetch_user_arg.required}}
            case WhereisUserArg.FORM:
                doc["params"] = {"user": {**USER_FORM_PARAM, "required": fetch_user_arg.required}}
            case WhereisUserArg.JSON:
                pass

    cast(_RestxDocumentedView, view_func).__apidoc__ = cast(
        dict[str, object],
        merge(getattr(view_func, "__apidoc__", {}), doc),
    )


def resolve_service_api_app_token() -> ServiceApiScope:
    """Parse a bearer before resolving services. Preserve the native 401 for missing and invalid app keys."""
    token = extract_service_api_bearer_token()
    try:
        return application_services().service_api.admission.resolve_scope(token, request.headers.get("X-Dify-App-ID"))
    except ApiTokenInvalidError as error:
        raise UnauthorizedError(str(error)) from error


@contextmanager
def _app_token_scope() -> Generator[ServiceApiScope]:
    """Authenticate once and preserve the original routes' native errors during app admission."""
    with resource_access_token_errors():
        scope = resolve_service_api_app_token()
    try:
        yield scope
    except (
        ServiceApiAppNotFoundError,
        AppAbnormalStatusError,
        AppApiDisabledError,
        WorkspaceArchivedError,
    ) as error:
        raise Forbidden(str(error)) from error
    except WorkspaceNotFoundError as error:
        raise ValueError(str(error)) from error


def _login_service_api_owner(tenant_id: str) -> None:
    """Install an admitted app's unique workspace owner and signal login once. Fail before dispatch if absent."""
    services = application_services()
    try:
        owner_id = services.service_api.admission.require_owner(tenant_id, for_login=True)
    except WorkspaceOwnerNotFoundError as error:
        raise Unauthorized(str(error)) from error
    account = services.accounts.identity.get_account_for_workspace(owner_id, tenant_id)
    if account is None:
        raise Unauthorized("Tenant owner account not found or tenant is not active.")
    current_app.login_manager._update_request_context_with_user(account)  # type: ignore[attr-defined]
    user_logged_in.send(current_app._get_current_object(), user=current_user)  # type: ignore[attr-defined]


def service_api_resource_admission[T, **P, R](
    view: Callable[Concatenate[T, AppRequestContext, P], R],
) -> Callable[Concatenate[T, P], R]:
    """Admit a resource read with native errors and Owner login. Only the validated app scope reaches the view."""

    @wraps(view)
    def admitted(self: T, /, *args: P.args, **kwargs: P.kwargs) -> R:
        with _app_token_scope() as (tenant_id, app_id, credential):
            app = application_services().service_api.admission.get_service_api_app(
                app_id, tenant_id=tenant_id, credential=credential
            )
        _login_service_api_owner(app.tenant_id)
        return view(self, AppRequestContext(tenant_id=app.tenant_id, app_id=app.app_id), *args, **kwargs)

    document_app_token_contract(admitted, None)
    return admitted


def _generation_app() -> tuple[WebPassportApp, ServiceApiCredential]:
    """Snapshot the token-bound app before reading a body, retaining native admission errors."""
    with _app_token_scope() as (tenant_id, app_id, credential):
        app, record = application_services().service_api.load_generation_identity(tenant_id, app_id)
        require_available_app(record)
    return app, credential


def service_api_generation_admission[T, **P, R](
    view: Callable[Concatenate[T, WebPassportApp, WebPassportEndUser, P], R],
) -> Callable[Concatenate[T, P], R]:
    """Apply the JSON user contract and login once. Pass only detached generation values to the route."""
    fetch = FetchUserArg(fetch_from=WhereisUserArg.JSON, required=True)

    @wraps(view)
    def admitted(self: T, /, *args: P.args, **kwargs: P.kwargs) -> R:
        app, credential = _generation_app()
        actor, _, _ = resolve_service_api_end_user(
            tenant_id=app.tenant_id, app_id=app.id, credential=credential, fetch_user_arg=fetch
        )
        if actor.app_id != app.id or actor.tenant_id != app.tenant_id:
            raise Forbidden("End user does not belong to this app.")
        user = WebPassportEndUser.from_identity(actor)
        return view(self, app, user, *args, **kwargs)

    document_app_token_contract(admitted, fetch)
    return admitted


def service_api_run_admission[T, **P, R](
    view: Callable[Concatenate[T, WebPassportApp, P], R],
) -> Callable[Concatenate[T, P], R]:
    """Admit app-scoped run reads and signal the workspace owner login before reading the route."""

    @wraps(view)
    def admitted(self: T, /, *args: P.args, **kwargs: P.kwargs) -> R:
        app, _ = _generation_app()
        _login_service_api_owner(app.tenant_id)
        return view(self, app, *args, **kwargs)

    document_app_token_contract(admitted, None)
    return admitted


@overload
def validate_app_token[**P, R](view: Callable[P, R]) -> Callable[P, R]: ...


@overload
def validate_app_token[**P, R](
    view: None = None, *, fetch_user_arg: FetchUserArg | None = None
) -> Callable[[Callable[P, R]], Callable[P, R]]: ...


def validate_app_token[**P, R](
    view: Callable[P, R] | None = None, *, fetch_user_arg: FetchUserArg | None = None
) -> Callable[P, R] | Callable[[Callable[P, R]], Callable[P, R]]:
    """Preserve the original handler arguments, login signal and native errors without a request transaction."""

    def decorator(view_func: Callable[P, R]) -> Callable[P, R]:
        @wraps(view_func)
        def decorated_view(*args: P.args, **kwargs: P.kwargs) -> R:
            with _app_token_scope() as (tenant_id, app_id, credential):
                app_model, snapshot = application_services().service_api.load_app_identity(tenant_id, app_id)
                app = require_available_app(snapshot)
            kwargs["app_model"] = app_model
            if fetch_user_arg:
                kwargs["end_user"], _, _ = resolve_service_api_end_user(
                    tenant_id=app.tenant_id,
                    app_id=app.app_id,
                    credential=credential,
                    fetch_user_arg=fetch_user_arg,
                )
            else:
                _login_service_api_owner(app.tenant_id)

            return view_func(*args, **kwargs)

        document_app_token_contract(decorated_view, fetch_user_arg)
        return decorated_view

    if view is None:
        return decorator
    else:
        return decorator(view)


def resolve_service_api_end_user[M](
    *,
    tenant_id: str | None,
    app_id: str | None,
    credential: ServiceApiCredential,
    fetch_user_arg: FetchUserArg,
    parse: Callable[[], M] | None = None,
) -> tuple[EndUserIdentity, M | None, ServiceApiAppRecord]:
    """Run policy before reading input and finish validation before provisioning.

    A workflow can be republished during a slow upload. Reauthorize it after
    parsing and bind later configuration reads to the checked publication.
    """
    app = admit_service_api_app(
        tenant_id=tenant_id, app_id=app_id, for_end_user=True, credential=credential if parse is not None else None
    )
    match fetch_user_arg.fetch_from:
        case WhereisUserArg.QUERY:
            user_id = request.args.get("user")
        case WhereisUserArg.JSON:
            body = request.get_json()
            if not isinstance(body, dict):
                raise InvalidArgumentError("Expected a JSON object.")
            user_id = body.get("user")
            if parse is not None and "user" in body and not isinstance(user_id, str):
                raise InvalidArgumentError("Expected a string user identifier.")
        case WhereisUserArg.FORM:
            user_id = request.form.get("user")

    if not user_id and fetch_user_arg.required:
        raise ValueError("Arg user must be provided.")
    payload = parse() if parse is not None else None
    if parse is not None:
        app = admit_service_api_app(
            tenant_id=app.tenant_id, app_id=app.app_id, for_end_user=True, credential=credential
        )
    end_user = provision_service_api_end_user(
        tenant_id=app.tenant_id, app_id=app.app_id, user_id=str(user_id) if user_id else None
    )
    return end_user, payload, app


def admit_service_api_app(
    *,
    tenant_id: str | None,
    app_id: str | None,
    for_end_user: bool = False,
    credential: ServiceApiCredential | None = None,
) -> ServiceApiAppRecord:
    """Translate a scoped app or publication check into this surface's documented errors before login."""
    try:
        return application_services().service_api.admission.get_service_api_app(
            app_id, tenant_id=tenant_id, for_end_user=for_end_user, credential=credential
        )
    except AppModelConfigBrokenError:
        raise http_errors.AppUnavailableError() from None
    except ServiceApiAppNotFoundError as error:
        raise http_errors.AppNotFoundError() from error
    except AppAbnormalStatusError as error:
        raise http_errors.AppAbnormalStatusError() from error
    except AppApiDisabledError as error:
        raise http_errors.AppApiDisabledError() from error
    except WorkspaceNotFoundError as error:
        raise http_errors.WorkspaceNotFoundError() from error
    except WorkspaceArchivedError as error:
        raise http_errors.WorkspaceArchivedError() from error
    except ServiceApiEndUserAuthError as error:
        raise Forbidden(str(error)) from error


def provision_service_api_end_user(*, tenant_id: str, app_id: str, user_id: str | None) -> EndUserIdentity:
    """Provision and attach the caller only after policy and input validation succeed."""
    end_user = application_services().app_scoped_end_users.commands.get_or_create_end_user(tenant_id, app_id, user_id)
    current_app.login_manager._update_request_context_with_user(end_user)  # type: ignore
    user_logged_in.send(current_app._get_current_object(), user=end_user)  # type: ignore
    return end_user


def check_knowledge_rate_limit(api_token: _TokenIdentity) -> None:
    """Enforce the cloud knowledge request limit for the token's workspace."""
    if api_token.tenant_id is None:
        raise UnauthorizedError("Tenant id is required for this token.")
    try:
        enforce_knowledge_rate_limit(api_token.tenant_id)
    except KnowledgeRateLimitExceededError as error:
        raise Forbidden(str(error)) from error


def validate_and_get_api_token(scope: str | None = None) -> _TokenIdentity:
    """Validate a bearer for the requested scope or preserve the native unauthorized response."""
    try:
        return resolve_api_token(extract_service_api_bearer_token(), scope)
    except ApiTokenInvalidError as error:
        raise UnauthorizedError(str(error)) from error


def extract_service_api_bearer_token() -> str:
    auth_token = peek_service_api_bearer_token()
    if auth_token is None:
        raise UnauthorizedError(MISSING_BEARER_MESSAGE)
    return auth_token


def peek_service_api_bearer_token() -> str | None:
    # Match the Gateway's HTTP SP/HTAB parser for both API keys and resource
    # access tokens. Unicode whitespace must not bypass policy identity lookup.
    auth_header = request.headers.get("Authorization") or ""
    auth_parts = [part for part in auth_header.replace("\t", " ").split(" ") if part]
    if len(auth_parts) != 2 or auth_parts[0].lower() != "bearer":
        return None
    return auth_parts[1]

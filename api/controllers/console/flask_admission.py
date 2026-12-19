"""Flask adapter for Console API admission."""

from collections.abc import Callable, Sequence
from functools import wraps
from typing import Concatenate, Literal

from flask import Response, abort, request
from werkzeug.exceptions import Forbidden, Unauthorized

from controllers.common.errors import ForbiddenError
from controllers.common.rbac import RBAC_CHECKS_ATTR, RBACCheck, enforce_rbac_checks
from controllers.common.wraps import bearer_feature_required
from controllers.console.admin import admin_required
from controllers.console.workspace.error import AccountNotInitializedError
from controllers.console.wraps import (
    account_initialization_required,
    cloud_edition_billing_rate_limit_check,
    cloud_edition_billing_resource_check,
    console_capability_required,
    email_password_login_enabled,
    enable_change_email,
    enterprise_license_required,
    is_allow_transfer_owner,
    require_cloud_paid_plan,
    setup_required,
)
from enums.account import AccountStatus, TenantAccountRole
from extensions.application_services.rbac import rbac_admission
from extensions.ext_login import ACCOUNT_ONLY_ADMISSION_ATTR
from libs.login import (
    current_account_with_tenant,
    current_account_with_tenant_optional,
    login_required,
)
from libs.token import extract_console_cookie_token, is_admin_api_key_request
from machinery.context import AccountRequestContext, RequestContext
from machinery.errors import ActiveWorkspaceRequiredError
from machinery.logging_context import get_request_id, get_trace_id
from services.system_feature_service import SystemFeatureService


def _request_trace_id() -> str | None:
    """For a live Console request, prefer its logging trace and fall back to the caller's trace header."""
    return get_trace_id() or request.headers.get("X-Trace-Id")


def console_personal_account_admission[T, **P, R](
    view: Callable[Concatenate[T, AccountRequestContext, P], R],
) -> Callable[Concatenate[T, P], R | Response]:
    """Require an active browser account and CSRF, without an active workspace."""

    @wraps(view)
    def inject_account_context(self: T, /, *args: P.args, **kwargs: P.kwargs) -> R:
        account, _ = current_account_with_tenant_optional()
        if account is None or account.status != AccountStatus.ACTIVE:
            raise Unauthorized("Active account required.")
        context = AccountRequestContext(
            account_id=account.id, request_id=get_request_id(), trace_id=_request_trace_id()
        )
        return view(self, context, *args, **kwargs)

    authenticated = login_required(inject_account_context)

    @wraps(view)
    def require_browser_session(self: T, /, *args: P.args, **kwargs: P.kwargs) -> R | Response:
        # Generic Console login also admits admin-key impersonation. Personal
        # credentials must only be managed by the holder's browser session.
        if is_admin_api_key_request(request) or not extract_console_cookie_token(request):
            raise Unauthorized("Personal access tokens require a browser session.")
        return authenticated(self, *args, **kwargs)

    admitted = setup_required(require_browser_session)
    setattr(admitted, ACCOUNT_ONLY_ADMISSION_ATTR, True)
    return admitted


def console_resource_token_owner_required[**P, R](view: Callable[P, R]) -> Callable[P, R]:
    """After workspace admission and input validation, enforce the non-delegable owner policy.

    Ordinary role checks run before validation only when RBAC is disabled.
    No RBAC grant can authorize managing workspace machine credentials.
    """

    @wraps(view)
    def check_owner(*args: P.args, **kwargs: P.kwargs) -> R:
        if current_account_with_tenant().account.role != TenantAccountRole.OWNER:
            raise Forbidden("Only workspace owners may manage resource access tokens.")
        return view(*args, **kwargs)

    return check_owner


def console_account_only_identity[F: Callable[..., object]](view: F) -> F:
    """Resolve this view's signed-in account without requiring a current workspace."""
    setattr(view, ACCOUNT_ONLY_ADMISSION_ATTR, True)
    return view


def console_admin_admission[T, **P, R](
    view: Callable[Concatenate[T, P], R],
) -> Callable[Concatenate[T, P], R]:
    """Admit a configured admin API key without requiring a Console account."""

    return setup_required(admin_required(view))


def console_email_registration_admission[T, **P, R](
    view: Callable[Concatenate[T, P], R],
) -> Callable[Concatenate[T, P], R | Response]:
    """Apply the complete admission policy for anonymous email registration."""

    @wraps(view)
    def check_registration_features(self: T, /, *args: P.args, **kwargs: P.kwargs) -> R:
        if (
            not SystemFeatureService.is_email_password_login_enabled()
            or not SystemFeatureService.is_registration_allowed()
        ):
            abort(403)
        return view(self, *args, **kwargs)

    return setup_required(check_registration_features)


def require_workspace_role(allowed_roles: frozenset[TenantAccountRole]) -> None:
    """After app visibility, reject roles outside the declared set when RBAC is disabled."""
    if not rbac_admission.enabled and current_account_with_tenant().account.role not in allowed_roles:
        raise Forbidden()


def require_workspace_path(context: RequestContext, workspace_id: str) -> None:
    """Reject a validated workspace path outside the admitted workspace before parsing the payload."""
    if workspace_id != context.active_workspace_id:
        raise ForbiddenError()


def console_account_admission[T, **P, R](
    *,
    capability: Callable[[], bool] | None = None,
    require_change_email_enabled: bool = False,
    require_email_password_login: bool = False,
    require_paid_plan: bool = False,
    require_initialized: bool = True,
    initialize_after: Literal["role", "rbac"] | None = None,
    require_valid_enterprise_license: bool = False,
    require_owner_transfer_enabled: bool = False,
    billing_resource: str | None = None,
    billing_rate_limit: str | None = None,
    require_oauth_bearer_enabled: bool = False,
    allowed_roles: frozenset[TenantAccountRole] | None = None,
    required_workspace_role: Callable[[TenantAccountRole | None], bool] | None = None,
    rbac_checks: Sequence[RBACCheck] | None = None,
    require_active_workspace: bool = True,
) -> Callable[
    [Callable[Concatenate[T, RequestContext, P], R]],
    Callable[Concatenate[T, P], R | Response],
]:
    """Declare Console account admission and inject a stable RequestContext.

    Setup and login/CSRF precede workspace account initialization, deployment
    capability, license, feature and billing/rate-limit checks. Role and RBAC
    checks precede the paid plan check and context construction. For workspace-optional requests,
    initialization is checked when resolving the signed-in account.

    Model settings require the membership role before workspace resolution and initialization.
    With initialize_after the route selects whether initialization precedes or follows RBAC.
    Existing routes retain their ordinary initialization-first order.
    ``allowed_roles`` applies when RBAC is off. ``required_workspace_role`` is a mandatory
    workspace role check in either mode, before any RBAC grant or handler invocation.

    With ``require_active_workspace=False`` an account without a current workspace is admitted
    with an empty ``active_workspace_id``; role, RBAC and paid plan checks require a workspace.
    """
    if initialize_after not in (None, "role", "rbac"):
        raise ValueError("Unknown initialization order.")
    if initialize_after is not None and (not require_initialized or not require_active_workspace or not allowed_roles):
        raise ValueError("Delayed initialization requires a workspace role check and account initialization.")
    if not require_active_workspace and (
        allowed_roles is not None or required_workspace_role is not None or rbac_checks is not None or require_paid_plan
    ):
        raise ValueError("Workspace role and paid plan checks require an active workspace.")

    def decorator(
        view: Callable[Concatenate[T, RequestContext, P], R],
    ) -> Callable[Concatenate[T, P], R | Response]:
        if require_email_password_login:
            view = email_password_login_enabled(view)

        @wraps(view)
        def inject_request_context(self: T, /, *args: P.args, **kwargs: P.kwargs) -> R:
            """After earlier gates, authorize the caller and pass only a snapshot to the view."""
            if require_active_workspace and initialize_after is None:
                account_with_tenant = current_account_with_tenant()
                account = account_with_tenant.account
                tenant_id = account_with_tenant.tenant_id
            else:
                signed_in, current_tenant_id = current_account_with_tenant_optional()
                if signed_in is None:
                    raise Unauthorized()
                if require_initialized and initialize_after is None and signed_in.status == AccountStatus.UNINITIALIZED:
                    raise AccountNotInitializedError()
                account = signed_in
                tenant_id = current_tenant_id or ""
            if required_workspace_role is not None and not required_workspace_role(account.role):
                raise Forbidden()
            if allowed_roles is not None and not rbac_admission.enabled and account.role not in allowed_roles:
                raise Forbidden()
            if initialize_after is not None and not tenant_id:
                raise ActiveWorkspaceRequiredError()
            if initialize_after == "role" and account.status == AccountStatus.UNINITIALIZED:
                raise AccountNotInitializedError()
            if rbac_checks is not None:
                enforce_rbac_checks(
                    tenant_id=tenant_id,
                    account_id=account.id,
                    checks=rbac_checks,
                    path_args=kwargs,
                )
            if initialize_after == "rbac" and account.status == AccountStatus.UNINITIALIZED:
                raise AccountNotInitializedError()
            if require_paid_plan:
                require_cloud_paid_plan(tenant_id)
            request_context = RequestContext(
                account_id=account.id,
                active_workspace_id=tenant_id,
                request_id=get_request_id(),
                trace_id=_request_trace_id(),
            )
            return view(self, request_context, *args, **kwargs)

        if rbac_checks is not None:
            setattr(inject_request_context, RBAC_CHECKS_ATTR, rbac_checks)

        admitted: Callable[Concatenate[T, P], R | Response] = inject_request_context
        if billing_rate_limit is not None:
            admitted = cloud_edition_billing_rate_limit_check(billing_rate_limit)(admitted)
        if billing_resource is not None:
            admitted = cloud_edition_billing_resource_check(billing_resource)(admitted)
        if require_change_email_enabled:
            admitted = enable_change_email(admitted)
        if require_owner_transfer_enabled:
            admitted = is_allow_transfer_owner(admitted)
        if require_oauth_bearer_enabled:
            admitted = bearer_feature_required(admitted)
        if require_valid_enterprise_license:
            admitted = enterprise_license_required(admitted)
        if capability is not None:
            admitted = console_capability_required(capability)(admitted)
        if require_initialized and require_active_workspace and initialize_after is None:
            admitted = account_initialization_required(admitted)
        admitted = login_required(admitted)
        admitted = setup_required(admitted)
        if not require_active_workspace:
            setattr(admitted, ACCOUNT_ONLY_ADMISSION_ATTR, True)

        return admitted

    return decorator


def console_logged_in_workspace[T, **P, R](
    view: Callable[Concatenate[T, RequestContext, P], R],
) -> Callable[Concatenate[T, P], R | Response]:
    """For login-only routes, require the current workspace before parsing input without adding setup gates."""

    @wraps(view)
    def inject(self: T, /, *args: P.args, **kwargs: P.kwargs) -> R:
        """Pass only the authenticated identifiers and request metadata after workspace resolution."""
        account, tenant_id = current_account_with_tenant()
        return view(
            self,
            RequestContext(
                account_id=account.id,
                active_workspace_id=tenant_id,
                request_id=get_request_id(),
                trace_id=_request_trace_id(),
            ),
            *args,
            **kwargs,
        )

    return login_required(inject)


def console_initialized_workspace[T, **P, R](
    view: Callable[Concatenate[T, RequestContext, P], R],
) -> Callable[Concatenate[T, P], R | Response]:
    """For form submissions and reconnects, check initialization before login and CSRF, without a setup gate."""
    return account_initialization_required(console_logged_in_workspace(view))

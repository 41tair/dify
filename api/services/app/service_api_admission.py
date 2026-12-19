"""Authenticate app credentials and evaluate workspace and publication policy before identity creation."""

import json
from collections.abc import Callable, Mapping
from typing import Any, Protocol

from services.app.service_api_contracts import (
    ServiceApiAppNotFoundError,
    ServiceApiAppRecord,
    ServiceApiEndUserAuthError,
    ServiceApiScope,
)
from services.auth.api_key_contracts import ServiceApiCredential
from services.auth.resource_access_token_contracts import ResourceAccessTokenGrant, is_resource_access_token
from services.errors.app import AppAbnormalStatusError, AppApiDisabledError
from services.errors.app_model_config import AppModelConfigBrokenError
from services.errors.workspace import WorkspaceArchivedError, WorkspaceNotFoundError, WorkspaceOwnerNotFoundError
from services.workflow.tool_credentials import requires_end_user_connections


class ServiceApiQuery(Protocol):
    """Read scoped lifecycle and optional publication together. Close each read before returning."""

    def get_service_api_record(
        self,
        app_id: str,
        *,
        tenant_id: str | None = None,
        for_end_user: bool = False,
        credential: ServiceApiCredential | None = None,
    ) -> ServiceApiAppRecord | None: ...

    def get_service_api_owner_id(self, tenant_id: str, *, require_unique: bool) -> str | None:
        """Read an active owner ID or None. When required, fail on multiple matching identities."""
        ...


class AppGrants(Protocol):
    def resolve_app_for_service_api(self, *, token: str, requested_app_id: str | None) -> ResourceAccessTokenGrant:
        """Authenticate a resource token and return its single selected app or raise a grant error."""
        ...


def require_service_api_end_user_workflow_access(graph: Mapping[str, Any]) -> None:
    """Check a server-selected workflow graph before Service API execution.

    Reject any declared personal tool authentication, including incomplete
    settings, with ServiceApiEndUserAuthError. Otherwise return without changing
    state or resolving credentials. Callers must use the graph they will execute,
    including after version selection or reconstruction across task boundaries.
    """
    if requires_end_user_connections(graph):
        raise ServiceApiEndUserAuthError(
            "Service API end-user access is unavailable for apps that require EndUser authentication."
        )


def require_available_app(app: ServiceApiAppRecord | None) -> ServiceApiAppRecord:
    """Check a scoped snapshot in public error order. Reject missing or disabled apps before workspace failures."""
    if app is None:
        raise ServiceApiAppNotFoundError("The app no longer exists.")
    if app.status != "normal":
        raise AppAbnormalStatusError("The app's status is abnormal.")
    if not app.enable_api:
        raise AppApiDisabledError("The app's API service has been disabled.")
    if app.tenant_status is None:
        raise WorkspaceNotFoundError("Tenant does not exist.")
    if app.tenant_status == "archive":
        raise WorkspaceArchivedError("The workspace's status is archived.")
    return app


class ServiceApiAdmission:
    def __init__(self, *, apps: ServiceApiQuery, grants: AppGrants, app_key: Callable[[str], ServiceApiScope]) -> None:
        """Bind scoped readers. Constructing admission never loads or authenticates a caller."""
        self._apps = apps
        self._grants = grants
        self._app_key = app_key

    def resolve_scope(self, token: str, requested_app_id: str | None) -> ServiceApiScope:
        """Authenticate a parsed bearer once. Only resource grants accept a selector. Propagate credential errors."""
        if not is_resource_access_token(token):
            return self._app_key(token)
        grant = self._grants.resolve_app_for_service_api(token=token, requested_app_id=requested_app_id)
        return ServiceApiScope(
            grant.tenant_id,
            next(iter(grant.app_ids)),
            ServiceApiCredential(token_id=grant.token_id, is_resource_token=True),
        )

    def get_service_api_app(
        self,
        app_id: str | None,
        *,
        tenant_id: str | None = None,
        for_end_user: bool = False,
        credential: ServiceApiCredential | None = None,
    ) -> ServiceApiAppRecord:
        """Return an app admitted for Service API access, or raise a domain error.

        ``None`` means the API token no longer references an app. The repository
        closes its read session before this policy runs or an end user is provisioned.
        Credentials with a recorded ``tenant_id`` constrain the lookup to that
        workspace; ``None`` supports historical app keys without a tenant ID.
        """
        if app_id is None:
            raise ServiceApiAppNotFoundError("The app no longer exists.")
        app = self._apps.get_service_api_record(
            app_id, tenant_id=tenant_id, for_end_user=for_end_user, credential=credential
        )
        app = require_available_app(app)
        if for_end_user and app.workflow_id is not None:
            try:
                graph = json.loads(app.workflow_graph or "")
            except (ValueError, RecursionError):
                raise AppModelConfigBrokenError() from None
            if not isinstance(graph, dict) or not isinstance(graph.get("nodes", []), list):
                raise AppModelConfigBrokenError()
            require_service_api_end_user_workflow_access(graph)
            return app._replace(workflow_graph=None)
        return app

    def require_owner(self, tenant_id: str, *, for_login: bool = False) -> str:
        """Resolve the active owner of an admitted workspace. Login also requires an unambiguous identity."""
        owner = self._apps.get_service_api_owner_id(tenant_id, require_unique=for_login)
        if owner is None:
            raise WorkspaceOwnerNotFoundError("Tenant owner account not found or tenant is not active.")
        return owner

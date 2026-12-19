"""Console tag admission after account and request validation."""

from werkzeug.exceptions import Forbidden

from controllers.common.rbac import AgentId, RBACCheck, RBACPermission, Workspace, enforce_rbac_checks
from enums.account import TenantAccountRole
from extensions.application_services.rbac import rbac_admission
from extensions.ext_application_services import application_services
from libs.login import current_account_with_tenant
from machinery.context import RequestContext
from services.tag_application_service import TagKind, TagNotFoundError


def _require_legacy_editor(*, allow_dataset_editor: bool) -> TenantAccountRole:
    """For a signed-in member without RBAC, return an eligible role or deny before any lookup."""
    account, _ = current_account_with_tenant()
    role = account.role
    if role is None or not (
        TenantAccountRole.is_editing_role(role)
        or (allow_dataset_editor and TenantAccountRole.is_dataset_edit_role(role))
    ):
        raise Forbidden()
    return role


def require_tag_access(context: RequestContext, kind: TagKind, *, target_id: str | None = None) -> None:
    """Authorize a validated pool mutation or binding before any write.

    For Agent bindings the target must be a validated Agent ID. Editing
    that Agent and managing the shared workspace pool are separate grants.
    """
    if not rbac_admission.enabled:
        _require_legacy_editor(allow_dataset_editor=kind != TagKind.AGENT)
        return

    path_args = None
    if kind == TagKind.AGENT and target_id is not None:
        check = RBACCheck(RBACPermission.AGENT_EDIT, AgentId())
        path_args = {"agent_id": target_id}
    elif kind == TagKind.AGENT:
        check = RBACCheck(RBACPermission.AGENT_TAG_MANAGE, Workspace())
    elif kind == TagKind.SNIPPET:
        check = RBACCheck(RBACPermission.SNIPPETS_CREATE_AND_MODIFY, Workspace())
    else:
        return

    enforce_rbac_checks(
        tenant_id=context.active_workspace_id,
        account_id=context.account_id,
        checks=[check],
        path_args=path_args,
    )


def require_saved_tag_access(context: RequestContext, tag_id: str, *, allow_dataset_editor: bool) -> TagKind:
    """Authorize a workspace-owned tag and return the exact pool to constrain the write.

    Legacy denials precede lookup. A missing or foreign tag never reaches the
    mutation, and an Agent tag always requires an editor or a custom grant.
    """
    role = None if rbac_admission.enabled else _require_legacy_editor(allow_dataset_editor=allow_dataset_editor)
    saved_type = application_services().tags.get_tag_type(context, tag_id)
    if saved_type is None:
        raise TagNotFoundError()
    kind = TagKind(saved_type)
    if role is None:
        require_tag_access(context, kind)
    elif kind == TagKind.AGENT and not TenantAccountRole.is_editing_role(role):
        raise Forbidden()
    return kind

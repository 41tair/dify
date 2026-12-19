"""Compose app-scoped workflow presence and editor collaboration."""

from functools import partial

from adapters.workflow.collaboration import WorkflowSocketIO, authenticate_editor
from extensions.application_services.rbac import rbac_admission
from extensions.ext_redis import RedisClientWrapper
from extensions.ext_socketio import sio
from repositories.app.console_repository import ConsoleAppRepository
from repositories.workflow_collaboration_repository import WorkflowCollaborationRepository
from services.account.adapters import AccountIdentityGateway
from services.account_avatar_service import AccountAvatarService
from services.app.discovery_gateway import EnterpriseAppDiscoveryAccess
from services.feature_service import FeatureService
from services.workflow_collaboration_service import WorkflowCollaborationService


def build_workflow_collaboration(
    *,
    identity: AccountIdentityGateway,
    apps: ConsoleAppRepository,
    redis: RedisClientWrapper,
    avatars: AccountAvatarService,
) -> WorkflowCollaborationService:
    """Share console app visibility and current profile lookups with the editor transport."""
    return WorkflowCollaborationService(
        repository=WorkflowCollaborationRepository(redis),
        transport=WorkflowSocketIO(sio),
        authenticate=partial(authenticate_editor, identity=identity),
        apps=apps,
        avatars=avatars,
        visibility=EnterpriseAppDiscoveryAccess().visibility,
        admission=rbac_admission,
        entitled=FeatureService.can_use_workflow_collaboration,
    )

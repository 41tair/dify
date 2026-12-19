"""Console workflow publication wiring."""

from sqlalchemy.orm import Session, sessionmaker

from repositories.workflow.publication_repository import WorkflowPublicationRepository
from services.app.console_gateway import EnterpriseConsoleAppAccess
from services.feature_service import FeatureService
from services.rbac.members import MemberService
from services.workflow.draft import WorkflowDraftService
from services.workflow.publication import WorkflowPublicationService
from services.workflow_service import WorkflowService
from services.workflow_variable_reference_validator import advisory_variable_reference_warning


def build_workflow_publication(
    *,
    database_client: sessionmaker[Session],
    workflows: WorkflowService,
    drafts: WorkflowDraftService,
    members: MemberService,
) -> WorkflowPublicationService:
    """Reuse the workflow writer, committed draft effects and Console permissions for an application graph."""
    return WorkflowPublicationService(
        store=WorkflowPublicationRepository(database_client, workflows),
        drafts=drafts,
        authorize=FeatureService.authorize_workflow_publication,
        require_evaluation=FeatureService.require_workflow_evaluation_access,
        warning=advisory_variable_reference_warning,
        permissions=EnterpriseConsoleAppAccess(members=members).created_permissions,
    )

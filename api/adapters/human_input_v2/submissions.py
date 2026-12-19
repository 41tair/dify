"""File capabilities and committed approval side effects."""

import logging

from pydantic import JsonValue
from sqlalchemy.orm import Session, sessionmaker

from adapters.files.access import DatabaseFileAccessController
from context.file_access import get_current_file_access_scope, grant_upload_file_access
from domain.human_input_v2.form import Form
from domain.human_input_v2.values import TenantId
from factories.file_factory import build_from_mapping
from graphon.file import File, FileTransferMethod, FileUploadConfig
from graphon.variables.segments import ArrayFileSegment, FileSegment
from repositories.human_input_v2.sqlalchemy_form_repository import SQLAlchemyFormRepository
from runtime_contracts.file_reference import resolve_file_record_id

logger = logging.getLogger(__name__)


def build_submission_file(tenant_id: str, mapping: dict[str, JsonValue], config: FileUploadConfig) -> File:
    """Reconstruct one authorized file outside the approval transaction."""
    return build_from_mapping(
        mapping=mapping,
        tenant_id=tenant_id,
        config=config,
        strict_type_validation=True,
        access_controller=DatabaseFileAccessController(),
    )


def enqueue_card_updates(session_factory: sessionmaker[Session], form: Form) -> None:
    """Publish independent updates after acceptance without suppressing workflow resume."""
    from services.human_input_v2.im_card_service import HumanInputIMCardService

    try:
        HumanInputIMCardService(session_factory=session_factory).enqueue_updates(form)
    except Exception:
        # Card synchronization is an independent follow-up. A failure must
        # not change the accepted submission or suppress workflow resume.
        logger.exception(
            "Failed to fan out Human Input IM card updates tenant_id=%s form_id=%s",
            form.tenant_id,
            form.id,
        )


def enqueue_resume(form: Form) -> None:
    """Publish after commit and report broker failures distinctly from validation errors."""
    if form.workflow_run_id is not None:
        from tasks.app_generate.workflow_execute_task import resume_app_execution

        resume_app_execution.apply_async(kwargs={"payload": {"workflow_run_id": form.workflow_run_id}})


def grant_submitted_file_access(session_factory: sessionmaker[Session], *, app_id: str, workflow_run_id: str) -> None:
    """Restore accepted HITL file grants inside the initiating EndUser's scope.

    The caller supplies its authorized app and run before worker contexts
    are captured. Grant only persisted submissions in the current tenant,
    including earlier HITL steps across repeated pauses. Keep persistent
    file ownership and all unrelated grants unchanged. Account and absent
    scopes require no grants and perform no reads; read failures propagate
    without changing the scope.
    """
    scope = get_current_file_access_scope()
    if scope is None or not scope.requires_user_ownership:
        return

    with session_factory() as session:
        forms = SQLAlchemyFormRepository(session, TenantId(scope.tenant_id), app_id).get_submitted_forms(
            workflow_run_id=workflow_run_id
        )
    file_ids: set[str] = set()
    for form in forms:
        assert form.submission is not None, "Submitted form must contain its accepted submission"
        for segment in form.submission.normalized_submission_data.values():
            if isinstance(segment, FileSegment):
                files = [segment.value]
            elif isinstance(segment, ArrayFileSegment):
                files = segment.value
            else:
                files = []
            for file in files:
                if file.transfer_method in {FileTransferMethod.LOCAL_FILE, FileTransferMethod.REMOTE_URL}:
                    file_id = resolve_file_record_id(file.reference)
                    if file_id is not None:
                        file_ids.add(file_id)
    grant_upload_file_access(file_ids)

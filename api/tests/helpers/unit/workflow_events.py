"""Scoped workflow event fixtures shared by the three reconnect transports."""

from datetime import datetime

from sqlalchemy.orm import Session

from enums.creator import CreatorUserRole
from enums.invocation import WorkflowRunTriggeredFrom
from graphon.enums import WorkflowExecutionStatus
from models.workflow import WorkflowRun, WorkflowType

RUN_ID = "11111111-1111-1111-1111-111111111111"


def persist_run(
    session: Session,
    *,
    tenant_id: str = "tenant-1",
    app_id: str = "app-1",
    role: CreatorUserRole = CreatorUserRole.END_USER,
    creator: str = "eu-1",
    finished: bool = False,
) -> None:
    """Commit one original creator and the result fields before the independent event read."""
    run = WorkflowRun(
        id=RUN_ID,
        tenant_id=tenant_id,
        app_id=app_id,
        workflow_id="workflow-1",
        type=WorkflowType.WORKFLOW,
        triggered_from=WorkflowRunTriggeredFrom.APP_RUN,
        version="1",
        graph="{}",
        inputs="{}",
        outputs='{"answer":"done"}',
        status=WorkflowExecutionStatus.SUCCEEDED if finished else WorkflowExecutionStatus.RUNNING,
        elapsed_time=1.25,
        total_tokens=15,
        total_steps=2,
        created_by_role=role,
        created_by=creator,
        finished_at=datetime(2026, 1, 2) if finished else None,
    )
    run.created_at = datetime(2026, 1, 1)
    session.add(run)
    session.commit()

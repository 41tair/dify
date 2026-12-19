"""Scoped transitions for an evaluation run in its caller's transaction."""

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from domain.evaluation.evaluation_entity import EvaluationRunData
from libs.datetime_utils import naive_utc_now
from models.evaluation import EvaluationRun, EvaluationRunStatus
from services.errors.evaluation import EvaluationNotFoundError


def lock_run(session: Session, *, tenant_id: str, target_type: str, target_id: str, run_id: str) -> EvaluationRun:
    """Refresh the scoped run under the caller's row lock before a retry or cancellation."""
    run = session.scalar(
        select(EvaluationRun)
        .where(
            EvaluationRun.id == run_id,
            EvaluationRun.tenant_id == tenant_id,
            EvaluationRun.target_type == target_type,
            EvaluationRun.target_id == target_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if run is None:
        raise EvaluationNotFoundError("Evaluation run not found.")
    return run


def fail_pending_dispatch(session: Session, run: EvaluationRunData, *, task_id: str, error: str) -> None:
    """Only fail this attempt if no worker, cancellation or newer dispatch has taken ownership."""
    session.execute(
        update(EvaluationRun)
        .where(
            EvaluationRun.id == run.evaluation_run_id,
            EvaluationRun.tenant_id == run.tenant_id,
            EvaluationRun.target_type == run.target_type,
            EvaluationRun.target_id == run.target_id,
            EvaluationRun.celery_task_id == task_id,
            EvaluationRun.status == EvaluationRunStatus.PENDING,
        )
        .values(status=EvaluationRunStatus.FAILED, error=error, completed_at=naive_utc_now())
    )

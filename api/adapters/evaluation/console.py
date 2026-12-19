"""Use the shared evaluation engine in short sessions and detach all Console results."""

from collections.abc import Callable
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from domain.evaluation.config_entity import EvaluationFrameworkEnum
from domain.evaluation.evaluation_entity import (
    DefaultMetric,
    EvaluationCategory,
    EvaluationConfigData,
    EvaluationRunRequest,
)
from machinery.context import RequestContext
from models.account import Account
from models.evaluation import EvaluationRun
from repositories.evaluation.sources import require_target, workflow_app_names
from services.app.access import AppRunAccessFilter
from services.errors.base import NoPermissionError
from services.evaluation.console import EvaluationTarget
from services.evaluation_service import EvaluationService, EvaluationTemplateColumn
from services.workflow_service import WorkflowService


def _run(run: EvaluationRun) -> dict[str, Any]:
    """Materialize the pinned model and progress while the owning session is still open."""
    snapshot = run.config_snapshot_dict
    return {
        "id": run.id,
        "tenant_id": run.tenant_id,
        "target_type": run.target_type,
        "target_id": run.target_id,
        "target_workflow_version_id": run.target_workflow_version_id,
        "target_agent_config_snapshot_id": run.target_agent_config_snapshot_id,
        "evaluation_config_id": run.evaluation_config_id,
        "evaluation_model": snapshot.get("evaluation_model"),
        "evaluation_model_provider": snapshot.get("evaluation_model_provider"),
        "status": run.status,
        "dataset_file_id": run.dataset_file_id,
        "result_file_id": run.result_file_id,
        "total_items": run.total_items,
        "completed_items": run.completed_items,
        "failed_items": run.failed_items,
        "progress": run.progress,
        "metrics_summary": run.metrics_summary_dict,
        "error": run.error,
        "created_by": run.created_by,
        "started_at": run.started_at,
        "completed_at": run.completed_at,
        "created_at": run.created_at,
    }


def _account(account: Account | None) -> dict[str, str] | None:
    """Return only public account fields for an evaluator workflow creator or updater."""
    return None if account is None else {"id": account.id, "name": account.name, "email": account.email}


class EvaluationOperations:
    def __init__(
        self, session_factory: sessionmaker[Session], run_access: Callable[[str, str], AppRunAccessFilter | None]
    ) -> None:
        self._sessions = session_factory
        self._run_access = run_access

    def config(self, target: EvaluationTarget, data: EvaluationConfigData | None = None) -> dict[str, Any]:
        """Read or replace a scoped configuration, applying the Console metric filter before returning."""
        with self._sessions.begin() as session:
            args = (session, target.workspace_id, target.kind.value, target.id)
            config = (
                EvaluationService.get_evaluation_config(*args)
                if data is None
                else EvaluationService.save_evaluation_config(*args, target.context.account_id, data)
            )
            if config is None:
                return {}
            return {
                "evaluation_framework": config.evaluation_framework,
                "evaluation_model": config.evaluation_model,
                "evaluation_model_provider": config.evaluation_model_provider,
                "default_metrics": EvaluationService.serialize_console_default_metrics(config.default_metrics_list),
                "customized_metrics": config.customized_metrics_dict,
                "judgment_config": EvaluationService.serialize_console_judgment_config(config.judgment_config_dict),
            }

    def template(self, target: EvaluationTarget, data: EvaluationConfigData, language: str) -> tuple[bytes, str]:
        """Build a localized workbook from the authorized target's current input schema."""
        with self._sessions() as session:
            return EvaluationService.generate_dataset_template(
                require_target(session, target), target.kind.value, data, session, language=language
            )

    def columns(self, target: EvaluationTarget, data: EvaluationConfigData) -> list[EvaluationTemplateColumn]:
        """Read template columns with the same target restrictions as workbook generation."""
        with self._sessions() as session:
            return EvaluationService.get_dataset_column_names(
                require_target(session, target), target.kind.value, data, session
            )

    def start(self, target: EvaluationTarget, request: EvaluationRunRequest, data: bytes, name: str) -> dict[str, Any]:
        """Delegate configuration pinning and commit-before-dispatch to the shared run engine."""
        with self._sessions() as session:
            run = EvaluationService.start_evaluation_run(
                session=session,
                tenant_id=target.workspace_id,
                target_type=target.kind.value,
                target_id=target.id,
                account_id=target.context.account_id,
                dataset_file_content=data,
                dataset_filename=name,
                run_request=request,
            )
            return _run(run)

    def retry(self, target: EvaluationTarget, run_id: str, data: bytes, name: str) -> dict[str, Any]:
        """Let the engine lock and recheck the failed run and its checkpoints before dispatch."""
        with self._sessions() as session:
            run = EvaluationService.retry_evaluation_run(
                session=session,
                tenant_id=target.workspace_id,
                target_type=target.kind.value,
                target_id=target.id,
                account_id=target.context.account_id,
                dataset_file_content=data,
                dataset_filename=name,
                run_id=run_id,
            )
            return _run(run)

    def cancel(self, target: EvaluationTarget, run_id: str) -> dict[str, Any]:
        """Cancel only a running or pending record belonging to the admitted target."""
        with self._sessions() as session:
            return _run(
                EvaluationService.cancel_evaluation_run(
                    session, target.workspace_id, target.kind.value, target.id, run_id
                )
            )

    def logs(self, target: EvaluationTarget, page: int, page_size: int) -> tuple[list[dict[str, Any]], int]:
        """Return a detached page and its target-scoped total."""
        with self._sessions() as session:
            runs, total = EvaluationService.get_evaluation_runs(
                session, target.workspace_id, target.kind.value, target.id, page, page_size
            )
            return [_run(run) for run in runs], total

    def detail(self, target: EvaluationTarget, run_id: str, page: int, page_size: int) -> dict[str, Any]:
        """Read the run and its completed item page in the same scope."""
        with self._sessions() as session:
            args = (session, target.workspace_id, target.kind.value, target.id, run_id)
            run = EvaluationService.get_evaluation_run_detail(*args)
            items, total = EvaluationService.get_evaluation_run_items(*args, page, page_size)
            data = [
                {
                    "id": item.id,
                    "item_index": item.item_index,
                    "workflow_run_id": item.workflow_run_id,
                    "inputs": item.inputs_dict,
                    "expected_output": item.expected_output,
                    "actual_output": item.actual_output,
                    "metrics": item.metrics_list,
                    "judgment": item.judgment_dict,
                    "metadata": item.metadata_dict,
                    "error": item.error,
                    "overall_score": item.overall_score,
                }
                for item in items
            ]
            return {"run": _run(run), "items": {"data": data, "total": total, "page": page, "page_size": page_size}}

    def file(self, target: EvaluationTarget, file_id: str) -> dict[str, Any]:
        """Resolve the scoped run reference before exposing any file metadata."""
        with self._sessions() as session:
            upload = EvaluationService.get_evaluation_file(
                session=session,
                tenant_id=target.workspace_id,
                target_type=target.kind.value,
                target_id=target.id,
                file_id=file_id,
            )
            return {
                "id": upload.id,
                "name": upload.name,
                "size": upload.size,
                "extension": upload.extension,
                "mime_type": upload.mime_type,
                "created_at": upload.created_at,
            }

    @staticmethod
    def metrics(framework: EvaluationFrameworkEnum) -> dict[str, list[str]]:
        """Expose the same three Console categories for the selected framework."""
        return {
            category.value: EvaluationService.get_console_supported_metrics(category, framework)
            for category in (EvaluationCategory.LLM, EvaluationCategory.RETRIEVAL, EvaluationCategory.AGENT)
        }

    def defaults(self, target: EvaluationTarget, framework: EvaluationFrameworkEnum) -> list[DefaultMetric]:
        """Restrict published default metrics to those supported by the Console."""
        with self._sessions() as session:
            metrics = EvaluationService.get_default_metrics_with_nodes_for_published_target(
                require_target(session, target), target.kind.value, session, framework
            )
            return EvaluationService.filter_console_default_metrics(metrics)

    def nodes(self, target: EvaluationTarget, metrics: list[str]) -> dict[str, list[dict[str, str]]]:
        """Group target nodes by requested metrics, treating the empty list as unrestricted."""
        with self._sessions() as session:
            return EvaluationService.get_nodes_for_metrics(
                require_target(session, target), target.kind.value, session, metrics or None
            )

    @staticmethod
    def available_metrics(framework: EvaluationFrameworkEnum) -> list[str]:
        """List all selectable metrics for the requested framework."""
        return EvaluationService.get_available_metrics(framework)

    def workflows(
        self,
        context: RequestContext,
        *,
        page: int,
        limit: int,
        user_id: str | None,
        named_only: bool,
        keyword: str | None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Apply current user grants before pagination, resolving external grants before opening a session."""
        if user_id and user_id != context.account_id:
            raise NoPermissionError
        tenant_id = context.active_workspace_id
        access = self._run_access(tenant_id, context.account_id)
        with self._sessions() as session:
            workflows, has_more = WorkflowService(session_maker=self._sessions).list_published_evaluation_workflows(
                session=session,
                tenant_id=tenant_id,
                page=page,
                limit=limit,
                user_id=user_id,
                named_only=named_only,
                keyword=keyword,
                run_access=access,
            )
            names = workflow_app_names(session, tenant_id, {workflow.app_id for workflow in workflows})
            return [
                {
                    "id": workflow.id,
                    "app_id": workflow.app_id,
                    "app_name": names.get(workflow.app_id, ""),
                    "type": workflow.type.value,
                    "kind": workflow.resolved_kind.value,
                    "version": workflow.version,
                    "marked_name": workflow.marked_name,
                    "marked_comment": workflow.marked_comment,
                    "hash": workflow.unique_hash,
                    "created_by": _account(workflow.get_created_by_account(session=session)),
                    "created_at": workflow.created_at,
                    "updated_by": _account(workflow.get_updated_by_account(session=session)),
                    "updated_at": workflow.updated_at,
                }
                for workflow in workflows
            ], has_more

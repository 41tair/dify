from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from inspect import unwrap
from uuid import uuid4

import pytest
from flask import Flask
from sqlalchemy import text
from sqlalchemy.orm import Session

from controllers.console.app import workflow_app_log as workflow_app_log_module
from controllers.console.app import workflow_log_export
from controllers.console.app.error import AppNotFoundError
from enums.account import TenantAccountRole
from enums.app import AppMode
from enums.creator import CreatorUserRole
from extensions.ext_application_services import ApplicationServices
from graphon.enums import WorkflowExecutionStatus
from machinery.context import RequestContext
from models.agent import Agent, AgentScope, AgentSource, AgentStatus
from models.workflow import WorkflowAppLog, WorkflowAppLogCreatedFrom
from services.retention.log_export_access import LogExportAccess
from services.workflow_app_log_contracts import WorkflowLogScope
from tests.helpers.unit.model_factories import make_app


def test_workflow_app_log_query_parses_bool_and_datetime() -> None:
    query = workflow_app_log_module.WorkflowAppLogQuery.model_validate(
        {
            "detail": "true",
            "created_at__before": "2026-01-02T03:04:05Z",
            "page": "2",
            "limit": "10",
        }
    )

    assert query.detail is True
    assert query.created_at__before == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert query.page == 2
    assert query.limit == 10


def test_workflow_app_log_pagination_response_normalizes_nested_fields() -> None:
    created_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    response = workflow_app_log_module.WorkflowAppLogPaginationResponse.model_validate(
        {
            "page": 1,
            "limit": 20,
            "total": 1,
            "has_more": False,
            "data": [
                {
                    "id": "log-1",
                    "workflow_run": {
                        "id": "run-1",
                        "status": WorkflowExecutionStatus.SUCCEEDED,
                        "created_at": created_at,
                        "finished_at": created_at,
                    },
                    "details": {"trigger_metadata": {}},
                    "evaluation": [
                        {
                            "name": "faithfulness",
                            "value": 0.9,
                            "node_info": {"node_id": "llm-1", "type": "llm", "title": "Answer"},
                        }
                    ],
                    "created_by_account": {"id": "acc-1", "name": "acc", "email": "acc@example.com"},
                    "created_at": created_at,
                }
            ],
        }
    ).model_dump(mode="json")

    assert response["data"][0]["workflow_run"]["status"] == "succeeded"
    assert response["data"][0]["workflow_run"]["created_at"] == int(created_at.timestamp())
    assert response["data"][0]["created_at"] == int(created_at.timestamp())
    assert response["data"][0]["evaluation"][0]["nodeInfo"] == {
        "node_id": "llm-1",
        "type": "llm",
        "title": "Answer",
    }


@pytest.mark.parametrize(
    ("target", "mode"),
    [
        ("missing", AppMode.WORKFLOW),
        ("foreign", AppMode.WORKFLOW),
        ("disabled", AppMode.WORKFLOW),
        ("same-tenant", AppMode.CHAT),
        ("same-tenant", AppMode.ADVANCED_CHAT),
        ("same-tenant", AppMode.AGENT_CHAT),
        ("same-tenant", AppMode.COMPLETION),
        ("same-tenant", AppMode.AGENT),
        ("hidden", AppMode.AGENT),
        ("archived", AppMode.AGENT),
    ],
)
def test_console_logs_hide_unavailable_apps_before_validation_or_plan_checks(
    target: str, mode: AppMode, app: Flask, application_service_graph: ApplicationServices, sqlite_session: Session
) -> None:
    """A mismatched mode in this workspace and a hidden or foreign App have the same log-specific 404."""
    context = RequestContext("request", None, str(uuid4()), str(uuid4()))
    app_id = uuid4()
    if target != "missing":
        tenant_id = str(uuid4()) if target == "foreign" else context.active_workspace_id
        sqlite_session.add(make_app(app_id=str(app_id), tenant_id=tenant_id, mode=mode))
        if target in {"hidden", "archived"}:
            sqlite_session.add(
                Agent(
                    tenant_id=tenant_id,
                    name="Hidden",
                    scope=AgentScope.WORKFLOW_ONLY,
                    source=AgentSource.WORKFLOW,
                    status=AgentStatus.ARCHIVED if target == "archived" else AgentStatus.ACTIVE,
                    backing_app_id=str(app_id),
                )
            )
        sqlite_session.flush()
        if target == "disabled":
            sqlite_session.execute(text("UPDATE apps SET status='disabled' WHERE id=:id"), {"id": str(app_id)})
        sqlite_session.commit()
    app.extensions["application_services"] = replace(
        application_service_graph,
        log_export_access=LogExportAccess(lambda _: pytest.fail("An unavailable workflow must not reach billing")),
    )
    with app.test_request_context("/?page=0&keyword="):
        for resource in (
            workflow_app_log_module.WorkflowAppLogApi,
            workflow_app_log_module.WorkflowAppLogIdentityOptionsApi,
        ):
            with pytest.raises(AppNotFoundError) as error:
                unwrap(resource.get)(resource(), context, app_id)
            assert (error.value.code, error.value.error_code, error.value.description) == (
                404,
                "app_not_found",
                "Workflow app not found.",
            )
        with pytest.raises(AppNotFoundError) as export:
            workflow_log_export._resolve_log_export_scope(context, app_id, role=TenantAccountRole.OWNER)
        assert (export.value.code, export.value.description) == (404, "Workflow app not found.")


def test_visible_workflow_lists_repeated_identity_filters_and_returns_current_name(
    app: Flask, application_service_graph: ApplicationServices, sqlite_session: Session
) -> None:
    context = RequestContext("request", None, str(uuid4()), str(uuid4()))
    app_id = uuid4()
    workspace = context.active_workspace_id
    sqlite_session.add(
        make_app(app_id=str(app_id), tenant_id=workspace, mode=AppMode.WORKFLOW, name="Visible workflow")
    )
    first, second, other = [str(uuid4()) for _ in range(3)]
    for actor in (first, second, other):
        sqlite_session.add(
            WorkflowAppLog(
                tenant_id=workspace,
                app_id=str(app_id),
                workflow_id=str(uuid4()),
                workflow_run_id=str(uuid4()),
                created_from=WorkflowAppLogCreatedFrom.SERVICE_API,
                created_by_role=CreatorUserRole.END_USER,
                created_by=actor,
            )
        )
    sqlite_session.commit()
    app.extensions["application_services"] = application_service_graph
    assert application_service_graph.workflow_app_logs.get_log_scope(context, str(app_id)) == WorkflowLogScope(
        tenant_id=workspace, app_id=str(app_id), app_name="Visible workflow"
    )
    with app.test_request_context(f"/?page=1&limit=20&end_user_ids={first}&end_user_ids={second}"):
        resource = workflow_app_log_module.WorkflowAppLogApi()
        page = unwrap(resource.get)(resource, context, app_id)
    assert page["total"] == 2
    assert len(page["data"]) == 2
    assert page["has_more"] is False

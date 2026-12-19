"""Console REST endpoints for the Node Output Inspector (Stage 4 §8 / §10.3).

PRD §Node Output Inspector replaces the consumer-organized Variable Inspector
with a producer-organized view of each node's declared outputs and their
per-run status. This module exposes two parallel sets of three read-only
endpoints — one for ``/workflows/draft/runs/...`` (Composer test runs) and one
for ``/workflows/published/runs/...`` (real App API / webapp / webhook /
schedule / plugin triggers). Both sets share the same service code, the same
response shapes, and the same error codes; the URL is the *only* difference,
so the frontend can pick the right prefix based on which run-detail page the
user is on.

Decision D-1 (published Inspector deferred) was lifted 2026-05-26 — the
``published_run_inspector_not_implemented`` 404 code is therefore no longer
produced.

URLs follow the design doc and reuse the existing
``/apps/<uuid:app_id>/workflows/draft/...`` prefix from
:mod:`controllers.console.app.workflow_draft_variable`. The
``published`` prefix mirrors it shape-for-shape.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from uuid import UUID

from flask import Response
from flask_restx import Resource

from controllers.common.fields import EventStreamResponse
from controllers.common.rbac import PlainApp, RBACCheck
from controllers.common.schema import register_response_schema_models
from controllers.console import console_ns
from controllers.console.app.workflow_run_admission import workflow_run_app
from controllers.console.flask_admission import console_account_admission
from domain.rbac.permissions import RBACPermission
from extensions.ext_application_services import application_services
from libs.exception import BaseHTTPException, RelayedHTTPError
from libs.external_api import error_responses
from machinery.context import AppRequestContext, RequestContext
from services.workflow.node_output_inspector_service import (
    CheckResultView,
    NodeOutputInspectorError,
    NodeOutputsView,
    NodeOutputView,
    OutputPreviewView,
    WorkflowRunSnapshotView,
)

register_response_schema_models(
    console_ns,
    EventStreamResponse,
    CheckResultView,
    NodeOutputView,
    NodeOutputsView,
    WorkflowRunSnapshotView,
    OutputPreviewView,
)


def _scope(context: RequestContext, app_id: str) -> AppRequestContext:
    """Keep only the admitted tenant and app for reads after request teardown."""
    return AppRequestContext(tenant_id=context.active_workspace_id, app_id=app_id)


def _serve_snapshot(scope: AppRequestContext, run_id: UUID) -> dict:
    """Serialize the scoped graph or translate an unavailable run before returning a response."""
    try:
        return (
            application_services()
            .workflow_output_inspector.snapshot_workflow_run(scope=scope, workflow_run_id=str(run_id))
            .model_dump(mode="json")
        )
    except NodeOutputInspectorError as error:
        raise _inspector_not_found(error) from error


def _serve_node_detail(scope: AppRequestContext, run_id: UUID, node_id: str) -> dict:
    """Return one node in the stored graph or the inspector's typed 404."""
    try:
        return (
            application_services()
            .workflow_output_inspector.node_detail(scope=scope, workflow_run_id=str(run_id), node_id=node_id)
            .model_dump(mode="json")
        )
    except NodeOutputInspectorError as error:
        raise _inspector_not_found(error) from error


def _serve_output_preview(scope: AppRequestContext, run_id: UUID, node_id: str, output_name: str) -> dict:
    """Return the untruncated declared output or the corresponding typed 404."""
    try:
        return (
            application_services()
            .workflow_output_inspector.output_preview(
                scope=scope, workflow_run_id=str(run_id), node_id=node_id, output_name=output_name
            )
            .model_dump(mode="json")
        )
    except NodeOutputInspectorError as error:
        raise _inspector_not_found(error) from error


class _InspectorNotFound(BaseHTTPException):
    """404 that keeps the inspector's own error code and message.

    Without this the response body collapses to a generic ``not_found`` code and
    clients cannot tell ``workflow_run_not_found`` from ``node_not_in_workflow_run``.
    Each code the service raises is a subclass, so the contract documents it.
    """

    code = 404

    def __init__(self, error: NodeOutputInspectorError) -> None:
        super().__init__(description=str(error))


class WorkflowRunNotFoundError(_InspectorNotFound):
    error_code = "workflow_run_not_found"
    description = "Workflow run not found."


class NodeNotInWorkflowRunError(_InspectorNotFound):
    error_code = "node_not_in_workflow_run"
    description = "The node is not part of this workflow run."


class NodeOutputNotDeclaredError(_InspectorNotFound):
    error_code = "node_output_not_declared"
    description = "The node does not declare this output."


def _inspector_not_found(error: NodeOutputInspectorError) -> BaseHTTPException:
    """The 404 for an inspector error; a code the service adds later is relayed as is."""
    if error.code == WorkflowRunNotFoundError.error_code:
        return WorkflowRunNotFoundError(error)
    if error.code == NodeNotInWorkflowRunError.error_code:
        return NodeNotInWorkflowRunError(error)
    if error.code == NodeOutputNotDeclaredError.error_code:
        return NodeOutputNotDeclaredError(error)
    return RelayedHTTPError(status=404, error_code=error.code, message=str(error))


@console_ns.route("/apps/<uuid:app_id>/workflows/draft/runs/<uuid:run_id>/node-outputs")
class WorkflowDraftRunNodeOutputsApi(Resource):
    """Whole-run snapshot organized by producer node."""

    @error_responses(RelayedHTTPError, WorkflowRunNotFoundError)
    @console_ns.doc("get_workflow_draft_run_node_outputs")
    @console_ns.doc(description="Snapshot of every node's declared outputs for a draft workflow run.")
    @console_ns.doc(params={"app_id": "Application ID", "run_id": "Workflow run ID"})
    @console_ns.response(200, "Workflow run node outputs", console_ns.models[WorkflowRunSnapshotView.__name__])
    @console_ns.response(404, "Workflow run not found")
    @console_account_admission(rbac_checks=[RBACCheck(RBACPermission.APP_VIEW_LAYOUT, PlainApp())])
    @workflow_run_app()
    def get(self, context: RequestContext, app_id: str, run_id: UUID):
        return _serve_snapshot(_scope(context, app_id), run_id)


@console_ns.route("/apps/<uuid:app_id>/workflows/draft/runs/<uuid:run_id>/node-outputs/<string:node_id>")
class WorkflowDraftRunNodeOutputDetailApi(Resource):
    """One node's declared outputs + per-output status."""

    @error_responses(NodeNotInWorkflowRunError, RelayedHTTPError, WorkflowRunNotFoundError)
    @console_ns.doc("get_workflow_draft_run_node_output_detail")
    @console_ns.doc(description="One node's declared outputs for a draft workflow run.")
    @console_ns.doc(
        params={
            "app_id": "Application ID",
            "run_id": "Workflow run ID",
            "node_id": "Node ID inside the workflow graph",
        }
    )
    @console_ns.response(200, "Workflow run node output detail", console_ns.models[NodeOutputsView.__name__])
    @console_ns.response(404, "Workflow run / node not found")
    @console_account_admission(rbac_checks=[RBACCheck(RBACPermission.APP_VIEW_LAYOUT, PlainApp())])
    @workflow_run_app()
    def get(self, context: RequestContext, app_id: str, run_id: UUID, node_id: str):
        return _serve_node_detail(_scope(context, app_id), run_id, node_id)


@console_ns.route(
    "/apps/<uuid:app_id>/workflows/draft/runs/<uuid:run_id>/node-outputs/<string:node_id>/<string:output_name>/preview"
)
class WorkflowDraftRunNodeOutputPreviewApi(Resource):
    """Full value for one declared output (with signed URL for file refs)."""

    @error_responses(NodeNotInWorkflowRunError, NodeOutputNotDeclaredError, RelayedHTTPError, WorkflowRunNotFoundError)
    @console_ns.doc("get_workflow_draft_run_node_output_preview")
    @console_ns.doc(description="Full value for one declared output, including signed download URL for files.")
    @console_ns.doc(
        params={
            "app_id": "Application ID",
            "run_id": "Workflow run ID",
            "node_id": "Node ID inside the workflow graph",
            "output_name": "Declared output name as exposed by Composer",
        }
    )
    @console_ns.response(200, "Workflow run node output preview", console_ns.models[OutputPreviewView.__name__])
    @console_ns.response(404, "Workflow run / node / output not found")
    @console_account_admission(rbac_checks=[RBACCheck(RBACPermission.APP_VIEW_LAYOUT, PlainApp())])
    @workflow_run_app()
    def get(self, context: RequestContext, app_id: str, run_id: UUID, node_id: str, output_name: str):
        return _serve_output_preview(_scope(context, app_id), run_id, node_id, output_name)


# ──────────────────────────────────────────────────────────────────────────────
# SSE event stream — shared generator used by draft + published variants
# ──────────────────────────────────────────────────────────────────────────────


def _sse_envelope(event: str, data: dict | str, event_id: int) -> str:
    """Format one SSE record per D-5 ``{event, data, id}`` envelope.

    ``data`` is JSON-serialized when given as a dict; raw strings are
    forwarded unchanged so we can also emit ``:keepalive`` comment lines.
    """
    payload = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    return f"event: {event}\nid: {event_id}\ndata: {payload}\n\n"


def _stream_inspector_events(events: Iterator[tuple[str, dict[str, object]] | None]) -> Iterator[str]:
    """Frame application events with consecutive IDs and close the underlying iterator on disconnect."""
    event_id = 0
    try:
        for event in events:
            if event is None:
                yield ":keepalive\n\n"
            else:
                yield _sse_envelope(event[0], event[1], event_id)
                event_id += 1
    finally:
        close = getattr(events, "close", None)
        if close is not None:
            close()


def _serve_event_stream(scope: AppRequestContext, run_id: UUID) -> Response:
    """Establish the authorized snapshot before committing the HTTP stream status."""
    try:
        events = application_services().workflow_output_inspector.observe(scope, str(run_id))
    except NodeOutputInspectorError as error:
        raise _inspector_not_found(error) from error
    return Response(
        _stream_inspector_events(events),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


@console_ns.route("/apps/<uuid:app_id>/workflows/draft/runs/<uuid:run_id>/node-outputs/events")
class WorkflowDraftRunNodeOutputEventsApi(Resource):
    """SSE stream of inspector deltas for a draft run."""

    @error_responses(RelayedHTTPError, WorkflowRunNotFoundError)
    @console_ns.doc("stream_workflow_draft_run_node_output_events")
    @console_ns.doc(description="Server-Sent Events stream of inspector deltas for a draft workflow run.")
    @console_ns.doc(params={"app_id": "Application ID", "run_id": "Workflow run ID"})
    @console_ns.response(
        200,
        "Workflow run node output event stream",
        console_ns.models[EventStreamResponse.__name__],
    )
    @console_ns.response(404, "Workflow run not found")
    @console_account_admission(rbac_checks=[RBACCheck(RBACPermission.APP_VIEW_LAYOUT, PlainApp())])
    @workflow_run_app()
    def get(self, context: RequestContext, app_id: str, run_id: UUID):
        return _serve_event_stream(_scope(context, app_id), run_id)


# ──────────────────────────────────────────────────────────────────────────────
# Published-run endpoints — symmetric to the draft trio above
# ──────────────────────────────────────────────────────────────────────────────


@console_ns.route("/apps/<uuid:app_id>/workflows/published/runs/<uuid:run_id>/node-outputs")
class WorkflowPublishedRunNodeOutputsApi(Resource):
    """Whole-run snapshot for a *published* workflow run.

    Same response shape as the ``/draft/`` variant — frontend can multiplex
    based on which page (Composer test-run vs. Run History) is mounted.
    """

    @error_responses(RelayedHTTPError, WorkflowRunNotFoundError)
    @console_ns.doc("get_workflow_published_run_node_outputs")
    @console_ns.doc(description="Snapshot of every node's declared outputs for a published workflow run.")
    @console_ns.doc(params={"app_id": "Application ID", "run_id": "Workflow run ID"})
    @console_ns.response(200, "Workflow run node outputs", console_ns.models[WorkflowRunSnapshotView.__name__])
    @console_ns.response(404, "Workflow run not found")
    @console_account_admission(rbac_checks=[RBACCheck(RBACPermission.APP_VIEW_LAYOUT, PlainApp())])
    @workflow_run_app()
    def get(self, context: RequestContext, app_id: str, run_id: UUID):
        return _serve_snapshot(_scope(context, app_id), run_id)


@console_ns.route("/apps/<uuid:app_id>/workflows/published/runs/<uuid:run_id>/node-outputs/<string:node_id>")
class WorkflowPublishedRunNodeOutputDetailApi(Resource):
    """One node's declared outputs + per-output status (published run)."""

    @error_responses(NodeNotInWorkflowRunError, RelayedHTTPError, WorkflowRunNotFoundError)
    @console_ns.doc("get_workflow_published_run_node_output_detail")
    @console_ns.doc(description="One node's declared outputs for a published workflow run.")
    @console_ns.doc(
        params={
            "app_id": "Application ID",
            "run_id": "Workflow run ID",
            "node_id": "Node ID inside the workflow graph",
        }
    )
    @console_ns.response(200, "Workflow run node output detail", console_ns.models[NodeOutputsView.__name__])
    @console_ns.response(404, "Workflow run / node not found")
    @console_account_admission(rbac_checks=[RBACCheck(RBACPermission.APP_VIEW_LAYOUT, PlainApp())])
    @workflow_run_app()
    def get(self, context: RequestContext, app_id: str, run_id: UUID, node_id: str):
        return _serve_node_detail(_scope(context, app_id), run_id, node_id)


@console_ns.route(
    "/apps/<uuid:app_id>/workflows/published/runs/<uuid:run_id>"
    "/node-outputs/<string:node_id>/<string:output_name>/preview"
)
class WorkflowPublishedRunNodeOutputPreviewApi(Resource):
    """Full value for one declared output of a published run."""

    @error_responses(NodeNotInWorkflowRunError, NodeOutputNotDeclaredError, RelayedHTTPError, WorkflowRunNotFoundError)
    @console_ns.doc("get_workflow_published_run_node_output_preview")
    @console_ns.doc(description="Full value for one declared output of a published run.")
    @console_ns.doc(
        params={
            "app_id": "Application ID",
            "run_id": "Workflow run ID",
            "node_id": "Node ID inside the workflow graph",
            "output_name": "Declared output name as exposed by Composer",
        }
    )
    @console_ns.response(200, "Workflow run node output preview", console_ns.models[OutputPreviewView.__name__])
    @console_ns.response(404, "Workflow run / node / output not found")
    @console_account_admission(rbac_checks=[RBACCheck(RBACPermission.APP_VIEW_LAYOUT, PlainApp())])
    @workflow_run_app()
    def get(self, context: RequestContext, app_id: str, run_id: UUID, node_id: str, output_name: str):
        return _serve_output_preview(_scope(context, app_id), run_id, node_id, output_name)


@console_ns.route("/apps/<uuid:app_id>/workflows/published/runs/<uuid:run_id>/node-outputs/events")
class WorkflowPublishedRunNodeOutputEventsApi(Resource):
    """SSE stream of inspector deltas for a published run."""

    @error_responses(RelayedHTTPError, WorkflowRunNotFoundError)
    @console_ns.doc("stream_workflow_published_run_node_output_events")
    @console_ns.doc(description="Server-Sent Events stream of inspector deltas for a published workflow run.")
    @console_ns.doc(params={"app_id": "Application ID", "run_id": "Workflow run ID"})
    @console_ns.response(
        200,
        "Workflow run node output event stream",
        console_ns.models[EventStreamResponse.__name__],
    )
    @console_ns.response(404, "Workflow run not found")
    @console_account_admission(rbac_checks=[RBACCheck(RBACPermission.APP_VIEW_LAYOUT, PlainApp())])
    @workflow_run_app()
    def get(self, context: RequestContext, app_id: str, run_id: UUID):
        return _serve_event_stream(_scope(context, app_id), run_id)

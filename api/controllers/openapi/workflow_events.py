"""
OpenAPI bearer-authed workflow reconnect event stream endpoint.

GET /apps/<app_id>/runs/<run_id>/events
  — reconnect to the SSE stream for a paused/running workflow run.
"""

from __future__ import annotations

from collections.abc import Iterable

from flask_restx import Resource
from pydantic import BaseModel, Field
from werkzeug.exceptions import NotFound, UnprocessableEntity

from constants.oauth_bearer import Scope
from constants.personal_access_token import PersonalAccessTokenPolicy
from controllers.common.fields import EventStreamResponse
from controllers.common.workflow_events import event_frames
from controllers.openapi import openapi_ns
from controllers.openapi._contract import Example, Kind, endpoint
from controllers.openapi._errors import RunNotFound, require_uuid
from controllers.openapi.auth.admission import AppCallerContext
from controllers.openapi.auth.requirements import (
    CheckAppAccess,
    CheckAppApiEnabled,
    CheckScope,
    CheckSubject,
    CheckWorkspaceMember,
)
from controllers.openapi.auth.subjects import AccountSubject, ExternalSsoSubject
from controllers.openapi.human_input_form import with_form_hints
from domain.human_input.recipients import HumanInputSurface
from extensions.ext_application_services import application_services
from services.workflow.events import EventOptions, RunUnavailableError, UnsupportedEventModeError, event_mode


class WorkflowEventsQuery(BaseModel):
    include_state_snapshot: bool = Field(default=False, description="Whether to include workflow state snapshots")
    continue_on_pause: bool = Field(default=False, description="Whether to keep the event stream open on pause")


@openapi_ns.route("/apps/<string:app_id>/runs/<string:run_id>/events")
class OpenApiWorkflowEventsApi(Resource):
    @endpoint(
        op="get.run.event",
        context="app_caller",
        grant_scope=Scope.OPENAPI_WRITE,
        pat_policy=PersonalAccessTokenPolicy.RESOURCE_CALLS,
        kind=Kind.SSE,
        summary="Stream the events of a workflow run",
        examples=(
            Example(
                title="Follow the events of a workflow run by its run id",
                input={"app_id": "<app_id>", "run_id": "<workflow_run_id>"},
            ),
            Example(
                title="Keep the stream open across a human-input pause",
                input={"app_id": "<app_id>", "run_id": "<workflow_run_id>", "continue_on_pause": True},
            ),
        ),
        requirements=(
            CheckSubject(allowed=(AccountSubject, ExternalSsoSubject)),
            CheckAppApiEnabled(),
            CheckWorkspaceMember(),
            CheckScope(Scope.APPS_RUN),
            CheckAppAccess(),
        ),
        query=WorkflowEventsQuery,
        returns=(200, EventStreamResponse, "SSE event stream"),
    )
    def get(self, ctx: AppCallerContext, app_id: str, run_id: str, *, query: WorkflowEventsQuery) -> Iterable[str]:
        try:
            mode = event_mode(ctx.app_mode)
        except UnsupportedEventModeError:
            raise UnprocessableEntity("mode_not_supported_for_event_reconnect") from None
        run_id = require_uuid(run_id, not_found=RunNotFound)
        try:
            events = application_services().workflow_events.owned(
                ctx,
                caller_id=ctx.caller_id,
                caller_role=ctx.caller_role,
                mode=mode,
                surface=HumanInputSurface.OPENAPI,
                run_id=run_id,
                options=EventOptions(query.include_state_snapshot, query.continue_on_pause),
            )
        except RunUnavailableError:
            raise NotFound("Workflow run not found") from None
        return with_form_hints(event_frames(events), app_id=ctx.app_id)

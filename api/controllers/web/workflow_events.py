"""
Web App Workflow Resume APIs.
"""

from controllers.common.errors import InvalidArgumentError, NotFoundError
from controllers.common.fields import EventStreamResponse
from controllers.common.schema import register_response_schema_model
from controllers.common.workflow_events import event_options, event_response
from controllers.web import api, web_ns
from controllers.web.wraps import WebApiResource
from extensions.ext_application_services import application_services
from libs.external_api import error_responses
from machinery.context import AppRequestContext
from services.entities.passport_entities import WebPassportApp, WebPassportEndUser
from services.workflow.events import RunUnavailableError, UnsupportedEventModeError

register_response_schema_model(web_ns, EventStreamResponse)


class WorkflowEventsApi(WebApiResource):
    """API for getting workflow execution events after resume."""

    @error_responses(InvalidArgumentError)
    @web_ns.response(200, "SSE event stream", web_ns.models[EventStreamResponse.__name__])
    def get(self, app_model: WebPassportApp, end_user: WebPassportEndUser, task_id: str):
        """
        Get workflow execution events stream after resume.

        GET /api/workflow/<task_id>/events

        Returns Server-Sent Events stream.

        Requires a run owned by the current app and end user. Pending V1 forms
        expose only Web App recipient tokens; invalid ownership returns 404.
        """
        try:
            events = application_services().workflow_events.web(
                AppRequestContext(tenant_id=app_model.tenant_id, app_id=app_model.id),
                actor=end_user,
                mode=app_model.mode,
                run_id=task_id,
                options=event_options(),
            )
        except RunUnavailableError as error:
            raise NotFoundError(str(error)) from None
        except UnsupportedEventModeError:
            raise InvalidArgumentError(f"cannot subscribe to workflow run, workflow_run_id={task_id}") from None
        return event_response(events)


# Register the APIs
api.add_resource(WorkflowEventsApi, "/workflow/<string:task_id>/events")

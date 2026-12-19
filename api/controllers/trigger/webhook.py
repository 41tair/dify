import logging
from http import HTTPStatus

from flask import jsonify, request
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.wrappers import Response

from controllers.common.access_response import webhook_not_found_response
from controllers.trigger import bp
from controllers.trigger.webhook_request import WebhookRequestParser
from domain.workflow.webhook_inputs import WebhookRequestValidationError
from enums import QuotaType
from extensions.ext_application_services import application_services
from services.errors.app import QuotaExceededError
from services.trigger.webhook_contracts import NoWebhookListenerError, WebhookNotFoundError

logger = logging.getLogger(__name__)

_QUOTA_EXCEEDED_MESSAGES = {
    QuotaType.TRIGGER: "Trigger event quota exceeded. Please upgrade your plan.",
    QuotaType.WORKFLOW: "Workflow execution quota exceeded. Please upgrade your plan.",
}
_DEFAULT_QUOTA_EXCEEDED_MESSAGE = "Quota exceeded. Please upgrade your plan."


def _get_quota_exceeded_message(feature: str) -> str:
    try:
        quota_type = QuotaType(feature)
    except ValueError:
        return _DEFAULT_QUOTA_EXCEEDED_MESSAGE
    return _QUOTA_EXCEEDED_MESSAGES.get(quota_type, _DEFAULT_QUOTA_EXCEEDED_MESSAGE)


@bp.route("/webhook/<string:webhook_id>", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
def handle_webhook(webhook_id: str) -> Response | tuple[Response, int]:
    """Deliver a published webhook and return its receipt or the public failure response."""
    return _handle(webhook_id, debug=False)


@bp.route("/webhook-debug/<string:webhook_id>", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
def handle_webhook_debug(webhook_id: str) -> Response | tuple[Response, int]:
    """Deliver a draft webhook to listeners, reporting a conflict when none are waiting."""
    return _handle(webhook_id, debug=True)


def _handle(webhook_id: str, *, debug: bool) -> Response | tuple[Response, int]:
    """Pass a lazy HTTP reader to one use case and preserve each route's error contract."""
    try:
        receipt = application_services().webhook_requests.handle(
            webhook_id=webhook_id, debug=debug, read=WebhookRequestParser(request).read
        )
        return jsonify(receipt.body), receipt.status_code
    except WebhookRequestValidationError as error:
        return jsonify({"error": "Bad Request", "message": str(error)}), HTTPStatus.BAD_REQUEST
    except NoWebhookListenerError as error:
        return jsonify(
            {
                "error": "No active debug listener",
                "message": (
                    "The webhook debug URL only works while the Variable Inspector is listening. "
                    "Use the published webhook URL to execute the workflow in Celery."
                ),
                "execution_url": error.execution_url,
            }
        ), HTTPStatus.CONFLICT
    except WebhookNotFoundError:
        return webhook_not_found_response()
    except RequestEntityTooLarge:
        raise
    except Exception as error:
        if not debug and isinstance(error, QuotaExceededError):
            return jsonify(
                {"error": "Too Many Requests", "message": _get_quota_exceeded_message(error.feature)}
            ), HTTPStatus.TOO_MANY_REQUESTS
        logger.exception("Webhook %sprocessing failed for %s", "debug " if debug else "", webhook_id)
        return jsonify(
            {"error": "Internal server error", "message": "An internal error has occurred."}
        ), HTTPStatus.INTERNAL_SERVER_ERROR

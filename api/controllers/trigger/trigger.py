import logging
import re
from functools import cache
from http import HTTPStatus

from flask import Response, jsonify, request

from controllers.common.access_response import plugin_endpoint_not_found_response
from controllers.trigger import bp
from extensions.ext_application_services import application_services
from libs.http_parser import serialize_request
from services.trigger.endpoint_contracts import (
    TriggerEndpointDispatchError,
    TriggerEndpointEventNotFoundError,
    TriggerEndpointLoadError,
    TriggerEndpointProviderNotFoundError,
    TriggerEndpointRequest,
    TriggerEndpointResponse,
)

logger = logging.getLogger(__name__)

UUID_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
UUID_MATCHER = re.compile(UUID_PATTERN)


_VALIDATION_ERROR_BODY = b"An internal error has occurred."
_VALIDATION_FAILURE = TriggerEndpointResponse(
    status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
    headers=(("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(_VALIDATION_ERROR_BODY)))),
    body=_VALIDATION_ERROR_BODY,
)


def _invalid_dispatch_response() -> tuple[Response, int]:
    """Return the client error without publishing plugin diagnostics."""
    return (
        jsonify({"error": "Endpoint processing failed", "message": "Invalid webhook request or plugin response."}),
        HTTPStatus.BAD_REQUEST,
    )


@bp.route("/plugin/<string:endpoint_id>", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
def trigger_endpoint(endpoint_id: str) -> Response | tuple[Response, int]:
    """Dispatch a valid endpoint ID; known provider rejections return a redacted 400."""
    if not UUID_MATCHER.match(endpoint_id):
        return plugin_endpoint_not_found_response()

    @cache
    def read_request() -> TriggerEndpointRequest:
        """Read once after capability lookup, keeping the wire bytes and draft log fields together."""
        return TriggerEndpointRequest(
            raw=serialize_request(request),
            method=request.method,
            url=request.url,
            headers=tuple(request.headers.items()),
            body=request.get_data(),
        )

    try:
        result = application_services().triggers.endpoints.process(endpoint_id, read_request, _VALIDATION_FAILURE)
        if result is None:
            logger.info("Endpoint not found for %s", endpoint_id)
            return plugin_endpoint_not_found_response()
        response = Response(result.body, status=result.status_code)
        # A plugin may omit Content-Type or return more than one Set-Cookie.
        response.headers.clear()
        response.headers.extend(result.headers)
        return response
    except TriggerEndpointProviderNotFoundError:
        return Response(status=HTTPStatus.NOT_FOUND, response="Trigger provider not found")
    except TriggerEndpointLoadError:
        logger.exception("Failed to load trigger subscription for endpoint %s", endpoint_id)
        return Response(status=HTTPStatus.INTERNAL_SERVER_ERROR, response="Failed to get subscription by endpoint")
    except TriggerEndpointEventNotFoundError:
        return (
            jsonify({"error": "Endpoint processing failed", "message": "Plugin returned an undeclared trigger event."}),
            HTTPStatus.BAD_REQUEST,
        )
    except TriggerEndpointDispatchError as error:
        logger.warning("Webhook dispatch failed for endpoint %s with plugin code %s", endpoint_id, error.code)
        if error.code > 0:
            return _invalid_dispatch_response()
        return jsonify({"error": "Internal server error"}), HTTPStatus.INTERNAL_SERVER_ERROR
    except ValueError:
        logger.exception("Invalid webhook request or plugin response for endpoint %s", endpoint_id)
        return _invalid_dispatch_response()
    except Exception:
        logger.exception("Webhook processing failed for %s", endpoint_id)
        return jsonify({"error": "Internal server error"}), HTTPStatus.INTERNAL_SERVER_ERROR

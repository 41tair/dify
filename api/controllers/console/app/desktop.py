"""Studio delivery and the isolated Desktop socket namespace."""

import logging
from typing import Any
from uuid import UUID

from flask import request
from flask_restx import Resource
from pydantic import BaseModel, Field, ValidationError
from werkzeug.exceptions import BadRequest, Unauthorized

from controllers.common.rbac import PlainApp, RBACCheck, RBACPermission
from controllers.common.schema import register_response_schema_models, register_schema_models
from controllers.console import bp, console_ns
from controllers.console.flask_admission import console_account_admission
from controllers.console.wraps import model_validate
from enums.account import TenantAccountRole
from extensions.ext_application_services import application_services
from extensions.ext_socketio import sio
from fields.base import ResponseModel
from libs.helper import dump_response
from machinery.context import RequestContext
from services.desktop import Device, Invocation

_ROLES = frozenset({TenantAccountRole.OWNER, TenantAccountRole.ADMIN, TenantAccountRole.EDITOR})
_CHECKS = (
    RBACCheck(RBACPermission.APP_RELEASE_AND_VERSION, PlainApp()),
    RBACCheck(RBACPermission.APP_TEST_AND_RUN, PlainApp()),
)


class DesktopSendPayload(BaseModel):
    device_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")


class DesktopListResponse(ResponseModel):
    devices: list[Device]


class DesktopSendResponse(ResponseModel):
    sent: bool


register_schema_models(console_ns, DesktopSendPayload)
register_response_schema_models(console_ns, DesktopListResponse, DesktopSendResponse)


@console_ns.route("/apps/<uuid:app_id>/desktop")
class DesktopApi(Resource):
    @console_ns.response(200, "Online desktops", console_ns.models[DesktopListResponse.__name__])
    @console_account_admission(allowed_roles=_ROLES, rbac_checks=_CHECKS)
    def get(self, context: RequestContext, app_id: UUID):
        """Given Studio publish access, return online device labels and socket IDs."""
        return dump_response(
            DesktopListResponse, {"devices": application_services().desktop.online(context.active_workspace_id)}
        )

    @console_ns.expect(console_ns.models[DesktopSendPayload.__name__])
    @console_ns.response(200, "Desktop saved the app", console_ns.models[DesktopSendResponse.__name__])
    @console_account_admission(allowed_roles=_ROLES, rbac_checks=_CHECKS)
    @model_validate(DesktopSendPayload)
    def post(self, payload: DesktopSendPayload, context: RequestContext, app_id: UUID):
        """Given Studio publish access and an online device, await a save acknowledgement."""
        try:
            application_services().desktop.send(
                context.active_workspace_id, context.account_id, str(app_id), payload.device_id
            )
        except ValueError as error:
            raise BadRequest(str(error)) from error
        return dump_response(DesktopSendResponse, {"sent": True})


@bp.post("/desktop/run")
def desktop_run():
    """Accept only a publication bearer and typed node inputs. Never accept executable configuration."""
    auth = request.authorization
    if not auth or auth.type != "bearer" or not auth.token:
        raise Unauthorized()
    try:
        invocation = Invocation.model_validate(request.get_json())
        return {"outputs": application_services().desktop.run(auth.token, invocation)}
    except PermissionError as error:
        raise Unauthorized("Please resend the published app from Studio") from error
    except ValidationError as error:
        raise BadRequest("Invalid desktop input") from error
    except Exception:
        logging.exception("Desktop node execution failed")
        return {"error": "Node execution failed. Check Dify logs."}, 422


@sio.on("connect", namespace="/desktop")
def connect(sid: str, environ: dict[str, Any], auth: object = None) -> bool:
    """Bind a valid host label to this server-issued SID. Invalid registrations are rejected."""
    return heartbeat(sid, auth)


@sio.on("heartbeat", namespace="/desktop")
def heartbeat(sid: str, data: object) -> bool:
    """Renew the caller's lease only. A socket cannot claim another device ID."""
    if not isinstance(data, dict):
        return False
    try:
        device = Device.model_validate({"id": sid, "name": data.get("name")})
    except ValidationError:
        return False
    with sio.app.app_context():
        return application_services().desktop.register(device)


@sio.on("disconnect", namespace="/desktop")
def disconnect(sid: str, reason: str = "") -> None:
    """Remove the disconnected socket. Reconnected devices have a different SID."""
    with sio.app.app_context():
        application_services().desktop.channel.disconnect(sid)

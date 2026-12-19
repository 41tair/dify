from flask import request
from flask_restx import Resource
from pydantic import BaseModel, Field

import services
from controllers.common import helpers
from controllers.common.errors import (
    BlockedFileExtensionError,
    FileTooLargeError,
    ForbiddenError,
    RemoteFileAccessDeniedError,
    RemoteFileInvalidResponseError,
    RemoteFileInvalidUrlError,
    RemoteFileNotFoundError,
    RemoteFileUnavailableError,
    RemoteFileUrlBlockedError,
    UnsupportedFileTypeError,
)
from controllers.common.file_upload import remote_file_errors
from controllers.common.schema import JsonResponseWithStatus, register_response_schema_models, register_schema_models
from controllers.console import console_ns
from controllers.console.flask_admission import console_account_admission, console_logged_in_workspace
from controllers.console.wraps import model_validate
from enums.creator import CreatorUserRole
from extensions.ext_application_services import application_services
from fields.file_fields import FileWithSignedUrl, RemoteFileInfo
from libs.external_api import error_responses
from libs.helper import dump_response
from machinery.context import RequestContext
from services.entities.remote_file import RemoteFileUploadResult
from services.entities.upload_file import FileUploadActor


class RemoteFileUploadPayload(BaseModel):
    url: str = Field(description="URL to fetch", json_schema_extra={"format": "uri"})


register_schema_models(console_ns, RemoteFileUploadPayload)
register_response_schema_models(console_ns, FileWithSignedUrl, RemoteFileInfo)


@console_ns.route("/remote-files/<path:url>")
class GetRemoteFileInfo(Resource):
    @error_responses(
        RemoteFileAccessDeniedError,
        RemoteFileInvalidResponseError,
        RemoteFileInvalidUrlError,
        RemoteFileNotFoundError,
        RemoteFileUnavailableError,
        RemoteFileUrlBlockedError,
    )
    @console_ns.doc(
        responses={
            400: "Invalid, blocked, or inaccessible remote file URL",
            404: "Remote file not found",
            502: "Remote file unavailable or returned an invalid response",
            500: "Internal server error",
        }
    )
    @console_ns.response(200, "Success", console_ns.models[RemoteFileInfo.__name__])
    @console_account_admission()
    def get(self, _request_context: RequestContext, url: str):
        decoded_url = helpers.decode_remote_url(url, request.query_string)
        with remote_file_errors():
            file_info = application_services().remote_files.fetch_info(url=decoded_url)
        return dump_response(
            RemoteFileInfo,
            {
                "file_type": file_info.content_type,
                "file_length": file_info.content_length if file_info.content_length is not None else 0,
            },
        )


def upload_remote_file(
    *,
    url: str,
    actor: FileUploadActor,
    tenant_id: str,
) -> RemoteFileUploadResult:
    """Upload for an admitted actor and tenant, translating failures to HTTP errors."""
    try:
        with remote_file_errors():
            return application_services().remote_files.upload_from_url(
                url=url,
                actor=actor,
                tenant_id=tenant_id,
            )
    except services.errors.file.FileTooLargeError as error:
        raise FileTooLargeError(description="File size exceeded.") from error
    except services.errors.file.UnsupportedFileTypeError as error:
        raise UnsupportedFileTypeError from error
    except services.errors.file.BlockedFileExtensionError as error:
        raise BlockedFileExtensionError() from error


@console_ns.route("/remote-files/upload")
class RemoteFileUpload(Resource):
    @error_responses(
        BlockedFileExtensionError,
        FileTooLargeError,
        RemoteFileAccessDeniedError,
        RemoteFileInvalidResponseError,
        RemoteFileInvalidUrlError,
        RemoteFileNotFoundError,
        RemoteFileUnavailableError,
        RemoteFileUrlBlockedError,
        UnsupportedFileTypeError,
    )
    @console_ns.doc(
        responses={
            400: "Invalid, blocked, or inaccessible remote file URL",
            404: "Remote file not found",
            413: "File too large",
            415: "Unsupported file type",
            422: "Request payload validation failed",
            502: "Remote file unavailable or returned an invalid response",
            500: "Internal server error",
        }
    )
    @console_ns.expect(console_ns.models[RemoteFileUploadPayload.__name__])
    @console_ns.response(201, "File uploaded successfully", console_ns.models[FileWithSignedUrl.__name__])
    @console_logged_in_workspace
    @model_validate(RemoteFileUploadPayload)
    def post(self, payload: RemoteFileUploadPayload, request_context: RequestContext) -> JsonResponseWithStatus:
        tenant_id = request_context.active_workspace_id
        if not tenant_id:
            raise ForbiddenError()
        remote_file = upload_remote_file(
            url=payload.url,
            actor=FileUploadActor(id=request_context.account_id, creator_role=CreatorUserRole.ACCOUNT),
            tenant_id=tenant_id,
        )
        return dump_response(FileWithSignedUrl, remote_file), 201

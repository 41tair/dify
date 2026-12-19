from flask_restx import Resource
from flask_restx.api import HTTPStatus

from controllers.common.errors import (
    BlockedFileExtensionError,
    FilenameNotExistsError,
    FileTooLargeError,
    NoFileUploadedError,
    TooManyFilesError,
    UnsupportedFileTypeError,
)
from controllers.common.file_upload import end_user_upload_errors, multipart_file
from controllers.common.schema import JsonResponseWithStatus, register_response_schema_models
from controllers.service_api import service_api_ns
from controllers.service_api.flask_admission import service_api_end_user_admission
from controllers.service_api.schema import multipart_file_params
from controllers.service_api.wraps import FetchUserArg, WhereisUserArg
from enums.creator import CreatorUserRole
from extensions.ext_application_services import application_services
from fields.file_fields import FileResponse
from libs.external_api import error_responses
from libs.helper import dump_response
from machinery.context import ServiceApiEndUserContext
from services.entities.upload_file import FileUploadActor

register_response_schema_models(service_api_ns, FileResponse)


@service_api_ns.route("/files/upload")
class FileApi(Resource):
    @error_responses(
        BlockedFileExtensionError,
        FilenameNotExistsError,
        FileTooLargeError,
        NoFileUploadedError,
        TooManyFilesError,
        UnsupportedFileTypeError,
    )
    @service_api_ns.doc(
        summary="Upload File",
        description=(
            "Upload a file for use when sending messages, enabling multimodal understanding of images, "
            "documents, audio, and video. Uploaded files are for use by the current end-user only."
        ),
        tags=["Files"],
        responses={
            201: "File uploaded successfully.",
            400: (
                "- `no_file_uploaded` : No file was provided in the request.\n"
                "- `too_many_files` : Only one file is allowed per request.\n"
                "- `filename_not_exists_error` : The uploaded file has no filename.\n"
                "- `file_extension_blocked` : The file extension is blocked for security reasons."
            ),
            413: "`file_too_large` : File size exceeded.",
            415: "`unsupported_file_type` : File type not allowed.",
        },
    )
    @service_api_ns.doc("upload_file")
    @service_api_ns.doc(description="Upload a file for use in conversations")
    @service_api_ns.doc(consumes=["multipart/form-data"], params=multipart_file_params(include_user=True))
    @service_api_ns.doc(
        responses={
            201: "File uploaded successfully",
            400: "Bad request - no file or invalid file",
            401: "Unauthorized - invalid API token",
            413: "File too large",
            415: "Unsupported file type",
        }
    )
    @service_api_end_user_admission(
        fetch_user_arg=FetchUserArg(fetch_from=WhereisUserArg.FORM), document_app_errors=False
    )
    @service_api_ns.response(HTTPStatus.CREATED, "File uploaded", service_api_ns.models[FileResponse.__name__])
    def post(self, context: ServiceApiEndUserContext) -> JsonResponseWithStatus:
        """Upload a file for use in conversations.

        Accepts a single file upload via multipart/form-data.
        """
        file, filename = multipart_file(require_mime=True)

        with end_user_upload_errors():
            upload_file = application_services().files.upload_file(
                filename=filename,
                content=file.stream.read(),
                mimetype=file.mimetype,
                actor=FileUploadActor(id=context.end_user_id, creator_role=CreatorUserRole.END_USER),
                tenant_id=context.tenant_id,
            )

        return dump_response(FileResponse, upload_file), 201

from flask import request

from constants import DOCUMENT_EXTENSIONS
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
from controllers.web import web_ns
from controllers.web.wraps import WebApiResource
from enums.creator import CreatorUserRole
from extensions.ext_application_services import application_services
from fields.file_fields import FileResponse
from libs.external_api import error_responses
from libs.helper import dump_response
from services.entities.passport_entities import WebPassportApp, WebPassportEndUser
from services.entities.upload_file import FileUploadActor

register_response_schema_models(web_ns, FileResponse)


@web_ns.route("/files/upload")
class FileApi(WebApiResource):
    @error_responses(
        BlockedFileExtensionError,
        FilenameNotExistsError,
        FileTooLargeError,
        NoFileUploadedError,
        TooManyFilesError,
        UnsupportedFileTypeError,
    )
    @web_ns.doc("upload_file")
    @web_ns.doc(description="Upload a file for use in web applications")
    @web_ns.doc(
        consumes=["multipart/form-data"],
        params={"file": {"description": "File to upload", "in": "formData", "type": "file", "required": True}},
    )
    @web_ns.doc(
        responses={
            201: "File uploaded successfully",
            400: (
                "- `no_file_uploaded` : No file was provided in the request.\n"
                "- `too_many_files` : Only one file is allowed per request.\n"
                "- `filename_not_exists_error` : The uploaded file has no filename.\n"
                "- `file_extension_blocked` : The file extension is blocked for security reasons."
            ),
            413: "`file_too_large` : File size exceeded.",
            415: "`unsupported_file_type` : File type not allowed.",
        }
    )
    @web_ns.response(201, "File uploaded successfully", web_ns.models[FileResponse.__name__])
    def post(self, app_model: WebPassportApp, end_user: WebPassportEndUser) -> JsonResponseWithStatus:
        """Upload a file for use in web applications.

        Accepts file uploads for use within web applications, supporting
        multiple file types with automatic validation and storage.

        Args:
            app_model: The associated application model
            end_user: The end user uploading the file

        Form Parameters:
            file: The file to upload (required)
            source: Optional source type (datasets or None)

        Returns:
            dict: File information including ID, URL, and metadata
            int: HTTP status code 201 for success

        Raises:
            NoFileUploadedError: No file provided in request
            TooManyFilesError: Multiple files provided (only one allowed)
            FilenameNotExistsError: File has no filename
            FileTooLargeError: File exceeds size limit
            UnsupportedFileTypeError: File type not supported
            BlockedFileExtensionError: File extension is blocked
        """
        file, filename = multipart_file(require_mime=False)

        source = request.form.get("source")
        if source not in ("datasets", None):
            source = None

        with end_user_upload_errors():
            upload_file = application_services().files.upload_file(
                filename=filename,
                content=file.stream.read(),
                mimetype=file.mimetype,
                actor=FileUploadActor(id=end_user.id, creator_role=CreatorUserRole.END_USER),
                tenant_id=app_model.tenant_id,
                allowed_extensions=frozenset(DOCUMENT_EXTENSIONS) if source == "datasets" else None,
            )

        return dump_response(FileResponse, upload_file), 201

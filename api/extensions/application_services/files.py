"""Wire public file capabilities to storage, token adapters and bounded metadata queries."""

import time

from sqlalchemy.orm import Session, sessionmaker

from adapters.files.signature import verify_plugin_file_signature, verify_tool_file_signature
from adapters.files.tool_file_manager import ToolFileManager
from configs import dify_config
from constants import IMAGE_EXTENSIONS
from extensions.ext_storage import storage
from repositories.file.file_grant_repository import FileGrantRepository
from repositories.file.plugin_file_upload_repository import SQLAlchemyPluginFileUploadOwnerRepository
from repositories.file.upload_file_delivery_repository import UploadFileDeliveryQueryRepository
from services.entities.file_grant_entities import FileGrantLimits
from services.file_grant_gateways import FileGrantFileGateway, FileGrantRemoteFileGateway, FileGrantTokenGateway
from services.file_grant_service import FileGrantService
from services.file_service import FileService
from services.plugin_file_upload_gateway import ToolFilePluginUploadGateway
from services.plugin_file_upload_service import PluginFileUploadService
from services.tool_file_download_service import ToolFileDownloadService
from services.upload_file_delivery_service import SignedUploadFileAccess, UploadFileDeliveryService


def build_file_grant_service(
    *, database_client: sessionmaker[Session], repository: FileGrantRepository, files: FileService
) -> FileGrantService:
    """Wire the file grant service to the shared file metadata repository."""
    return FileGrantService(
        repository=repository,
        files=FileGrantFileGateway(
            file_service=files,
            tool_files=ToolFileManager(sessions=database_client),
            storage=storage,
        ),
        remote_files=FileGrantRemoteFileGateway(),
        tokens=FileGrantTokenGateway(
            secret_key=dify_config.SECRET_KEY,
            external_files_url=dify_config.FILES_URL,
            internal_files_url=dify_config.INTERNAL_FILES_URL or dify_config.FILES_URL,
            content_token_ttl_seconds=dify_config.FILES_ACCESS_TIMEOUT,
            now=lambda: int(time.time()),
        ),
        limits=FileGrantLimits(
            file_size_limit=dify_config.UPLOAD_FILE_SIZE_LIMIT,
            image_file_size_limit=dify_config.UPLOAD_IMAGE_FILE_SIZE_LIMIT,
            audio_file_size_limit=dify_config.UPLOAD_AUDIO_FILE_SIZE_LIMIT,
            video_file_size_limit=dify_config.UPLOAD_VIDEO_FILE_SIZE_LIMIT,
            workflow_file_upload_limit=dify_config.WORKFLOW_FILE_UPLOAD_LIMIT,
            batch_count_limit=dify_config.UPLOAD_FILE_BATCH_LIMIT,
        ),
        now=lambda: int(time.time()),
    )


def build_tool_file_downloads(repository: FileGrantRepository) -> ToolFileDownloadService:
    """Reuse the signed content reader for tool downloads, without loading a workflow File."""
    return ToolFileDownloadService(files=repository, verify=verify_tool_file_signature, load_stream=storage.load_stream)


def build_plugin_file_uploads(database_client: sessionmaker[Session]) -> PluginFileUploadService:
    """Wire owner lookup and signature verification before tool storage."""
    return PluginFileUploadService(
        verify=verify_plugin_file_signature,
        owners=SQLAlchemyPluginFileUploadOwnerRepository(session_factory=database_client),
        files=ToolFilePluginUploadGateway(tool_files=ToolFileManager(sessions=database_client)),
    )


def build_upload_file_delivery(
    database_client: sessionmaker[Session], *, access: SignedUploadFileAccess
) -> UploadFileDeliveryService:
    """Bind ordinary and scoped delivery to the same metadata, storage and extension policy."""
    return UploadFileDeliveryService(
        files=UploadFileDeliveryQueryRepository(session_factory=database_client),
        storage=storage,
        access=access,
        image_extensions=IMAGE_EXTENSIONS,
    )

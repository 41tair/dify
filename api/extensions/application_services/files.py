"""Wire public file capabilities to storage, token adapters and bounded metadata queries."""

import secrets
import time
from datetime import timedelta

from sqlalchemy.orm import Session, sessionmaker

from adapters.files.remote_reader import RemoteFileReader
from adapters.files.signature import verify_plugin_file_signature, verify_tool_file_signature
from adapters.files.tool_file_manager import ToolFileManager
from configs import dify_config
from constants import IMAGE_EXTENSIONS
from extensions.ext_storage import storage
from graphon.file import helpers as file_helpers
from libs.datetime_utils import naive_utc_now
from repositories.file.file_grant_repository import FileGrantRepository
from repositories.file.plugin_file_upload_repository import SQLAlchemyPluginFileUploadOwnerRepository
from repositories.file.upload_file_delivery_repository import UploadFileDeliveryQueryRepository
from repositories.file_transfer_repository import SQLAlchemyFileTransferRepository
from services.entities.file_grant_entities import FileGrantLimits
from services.feature_service import FeatureService
from services.file_grant_gateways import FileGrantFileGateway, FileGrantRemoteFileGateway, FileGrantTokenGateway
from services.file_grant_service import FileGrantService
from services.file_service import FileService
from services.file_transfer import (
    BUSY_RETRY_AFTER,
    DOWNLOAD_LINK_LIFE,
    MAX_UNPACKED_FILES,
    UPLOAD_LINK_LIFE,
    FileTransferService,
    TransferLimits,
)
from services.file_upload_policy import configured_file_upload_policy
from services.plugin_file_upload_gateway import ToolFilePluginUploadGateway
from services.plugin_file_upload_service import PluginFileUploadService
from services.remote_file_service import RemoteFileService
from services.tool_file_download_service import ToolFileDownloadService
from services.upload_file_delivery_service import SignedUploadFileAccess, UploadFileDeliveryService

_TRANSFER_TOKEN_BYTES = 32


def build_file_transfer_service(*, database_client: sessionmaker[Session]) -> FileTransferService:
    """Bind one process-wide slot pool to the existing object store and tenant-independent transfer rows."""
    return FileTransferService(
        transfers=SQLAlchemyFileTransferRepository(session_factory=database_client),
        blobs=storage,
        limits=TransferLimits(
            ttl=timedelta(seconds=dify_config.FILE_TRANSFER_TTL_SECONDS),
            upload_link_life=UPLOAD_LINK_LIFE,
            download_link_life=DOWNLOAD_LINK_LIFE,
            max_bytes=dify_config.FILE_TRANSFER_MAX_BYTES,
            max_unpacked_bytes=dify_config.FILE_TRANSFER_MAX_BYTES,
            max_unpacked_files=MAX_UNPACKED_FILES,
            max_per_owner=dify_config.FILE_TRANSFER_MAX_PER_OWNER,
            max_active=dify_config.FILE_TRANSFER_MAX_ACTIVE,
            busy_retry_after=BUSY_RETRY_AFTER,
        ),
        now=naive_utc_now,
        new_token=lambda: secrets.token_urlsafe(_TRANSFER_TOKEN_BYTES),
    )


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


def build_remote_file_service(*, files: FileService) -> RemoteFileService:
    """Use the common outbound reader and sign persisted uploads with the deployment's file origin."""
    return RemoteFileService(
        files=files,
        source=RemoteFileReader(),
        sign_file=lambda *, upload_file_id: file_helpers.get_signed_file_url(upload_file_id=upload_file_id),
    )


def input_file_limits(max_bytes: int) -> dict[str, int]:
    """Read the current upload policy when preparing a transfer, without consulting a workspace plan."""
    return configured_file_upload_policy().input_file_limits(max_bytes=max_bytes)


def upload_limits(tenant_id: str) -> dict[str, int]:
    """Resolve public upload settings at request time, including the workspace's plan-specific limit."""
    return {
        "file_size_limit": dify_config.UPLOAD_FILE_SIZE_LIMIT,
        "knowledge_file_size_limit": FeatureService.get_knowledge_file_size_limit(tenant_id),
        "batch_count_limit": dify_config.UPLOAD_FILE_BATCH_LIMIT,
        "file_upload_limit": dify_config.BATCH_UPLOAD_LIMIT,
        "image_file_size_limit": dify_config.UPLOAD_IMAGE_FILE_SIZE_LIMIT,
        "video_file_size_limit": dify_config.UPLOAD_VIDEO_FILE_SIZE_LIMIT,
        "audio_file_size_limit": dify_config.UPLOAD_AUDIO_FILE_SIZE_LIMIT,
        "skill_file_size_limit": dify_config.UPLOAD_SKILL_FILE_SIZE_LIMIT,
        "workflow_file_upload_limit": dify_config.WORKFLOW_FILE_UPLOAD_LIMIT,
        "image_file_batch_limit": dify_config.IMAGE_FILE_BATCH_LIMIT,
        "single_chunk_attachment_limit": dify_config.SINGLE_CHUNK_ATTACHMENT_LIMIT,
        "attachment_image_file_size_limit": dify_config.ATTACHMENT_IMAGE_FILE_SIZE_LIMIT,
    }

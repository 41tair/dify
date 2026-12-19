"""Composition root for the Agent Knowledge Base (KnowledgeFS) public, console and inner use cases."""

import time
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from configs import dify_config
from extensions.ext_storage import storage
from libs.datetime_utils import utc_now
from repositories.knowledge_fs.query_image_file_repository import SQLAlchemyQueryImageFileRepository
from repositories.knowledge_fs.staged_upload_repository import SQLAlchemyStagedUploadRepository
from repositories.sqlalchemy_knowledge_fs_capability_issuance_auditor import (
    SQLAlchemyKnowledgeFSCapabilityIssuanceAuditor,
)
from services.feature_service import FeatureService
from services.file_scan import FileScanService
from services.file_service import UploadFileCreator
from services.knowledge_fs.app_bindings.adapters import ManagedAppBindings
from services.knowledge_fs.app_bindings.contracts import AppBindingRecords
from services.knowledge_fs.background_publisher import check_background_publisher_ready, publish_background_job
from services.knowledge_fs.background_service import BackgroundPublicationService
from services.knowledge_fs.buffered_upload_admission import DEFAULT_KNOWLEDGE_FS_BUFFERED_UPLOAD_ADMISSION
from services.knowledge_fs.capability_keys.adapters import ConfiguredPublicKeySource
from services.knowledge_fs.capability_keys.contracts import PublicKeySource
from services.knowledge_fs.control_space_commands import KnowledgeFSControlSpaceCommandService
from services.knowledge_fs.data_facade import KnowledgeFSDataFacade
from services.knowledge_fs.document_detail.adapters import ObjectStorageDocumentAssetStore, RemoteDocumentDetailGateway
from services.knowledge_fs.document_detail.application import DocumentDetailService
from services.knowledge_fs.documents.adapters import RemoteDocumentsGateway, StorageDocumentFileStore
from services.knowledge_fs.documents.application import DocumentsService
from services.knowledge_fs.download_service import KnowledgeFSDownloadService
from services.knowledge_fs.image_contracts import KnowledgeFSResolvedRemoteImage
from services.knowledge_fs.image_validation import QUERY_IMAGE_MAX_BYTES, detect_image_mime_type
from services.knowledge_fs.index_contracts import TextPayload, TextResult, VectorRequest, VectorResult
from services.knowledge_fs.index_gateway import run_text, run_vector
from services.knowledge_fs.initial_source_preview import KnowledgeFSInitialSourcePreviewService
from services.knowledge_fs.object_storage import KnowledgeFSObjectStorageService
from services.knowledge_fs.product_authorization import DifyKnowledgeFSProductRBACPort
from services.knowledge_fs.quality.adapters import RemoteQualityGateway
from services.knowledge_fs.quality.application import QualityService
from services.knowledge_fs.query_image_previews.adapters import UploadedQueryImagePreviews
from services.knowledge_fs.query_image_service import QueryImageService
from services.knowledge_fs.query_images import decode_workflow_query_image_grant
from services.knowledge_fs.remote_calls import KnowledgeFSFileRemoteCalls, KnowledgeFSRemoteCalls
from services.knowledge_fs.remote_images import load_remote_image
from services.knowledge_fs.retrieval.adapters import (
    RemoteRetrievalGateway,
    RemoteRetrievalStreams,
    UploadedQueryImageReferences,
)
from services.knowledge_fs.retrieval.application import RetrievalService
from services.knowledge_fs.runtime import KnowledgeFSRuntime, get_knowledge_fs_runtime
from services.knowledge_fs.service_api import KnowledgeFSServiceAPI
from services.knowledge_fs.service_query_image_upload import ServiceQueryImageUpload
from services.knowledge_fs.source_imports.adapters import CeleryImportFinisher, RemoteSourceImportsGateway
from services.knowledge_fs.source_imports.application import SourceImportsService
from services.knowledge_fs.source_previews.adapters import PluginDatasourcePreviews, RemotePreviewJobsGateway
from services.knowledge_fs.source_previews.application import SourcePreviewsService
from services.knowledge_fs.sources.adapters import (
    RemoteSourcesGateway,
    RemoteSyncPolicyRevisions,
    SourceImportReimports,
)
from services.knowledge_fs.sources.application import SourcesService
from services.knowledge_fs.space_access.adapters import CapabilitySpaceAccess, CapabilityWorkspaceAccess
from services.knowledge_fs.space_members.adapters import ControlPlaneSpaceMembers
from services.knowledge_fs.space_members.contracts import SpaceMemberRecords
from services.knowledge_fs.space_overview.adapters import AppBindingLinkedApps, RemoteSpaceOverviewGateway
from services.knowledge_fs.space_overview.application import SpaceOverviewService
from services.knowledge_fs.space_settings.adapters import RemoteSpaceSettingsGateway
from services.knowledge_fs.space_settings.application import SpaceSettingsService
from services.knowledge_fs.spaces.adapters import (
    CeleryInitialSourceImports,
    ControlPlaneSpaceDirectory,
    ControlPlaneSpaceRecords,
    ControlPlaneSpaceTags,
    RemoteSpaceMetadataGateway,
)
from services.knowledge_fs.spaces.application import SpacesService
from services.knowledge_fs.tidb_binding import lookup_binding
from services.knowledge_fs.tidy.adapters import RemoteTidyGateway
from services.knowledge_fs.tidy.application import TidyService
from services.knowledge_fs.uploads.adapters import (
    AdoptingKnowledgeObjectStore,
    FeatureServiceUploadSizeLimits,
    FileScanUploadScanner,
    FileServiceStagedFileStore,
    RemoteUploadsGateway,
    RuntimeKnowledgeFSReadiness,
)
from services.knowledge_fs.uploads.application import UploadsService
from services.knowledge_fs_capability import create_configured_knowledge_fs_capability_issuer
from services.system_feature_service import SystemFeatureService


@dataclass(frozen=True, slots=True)
class KnowledgeFSInnerServices:
    objects: KnowledgeFSObjectStorageService
    images: QueryImageService
    remote_image: Callable[[str], KnowledgeFSResolvedRemoteImage]
    text: Callable[[TextPayload, str, int | None], TextResult]
    vector: Callable[[VectorRequest, int | None], VectorResult]
    binding: Callable[[Callable[[], tuple[bytes, str]]], str]
    background: BackgroundPublicationService


def build_background_publication() -> BackgroundPublicationService:
    """Bind live rollout settings and Celery operations without opening a broker connection."""
    return BackgroundPublicationService(
        enabled=lambda: dify_config.KNOWLEDGE_FS_BACKGROUND_WORKER_ENABLED,
        uses_priority=SystemFeatureService.uses_subscription_task_queues,
        now=time.time,
        send=publish_background_job,
        probe=check_background_publisher_ready,
    )


def build_inner_services(
    *, objects: KnowledgeFSObjectStorageService, files: SQLAlchemyQueryImageFileRepository
) -> KnowledgeFSInnerServices:
    """Share console storage and file readers without opening a provider or broker at startup."""
    return KnowledgeFSInnerServices(
        objects=objects,
        images=QueryImageService(
            files=files,
            open_stream=storage.load_stream,
            verify_grant=decode_workflow_query_image_grant,
            detect_mime=detect_image_mime_type,
            max_bytes=QUERY_IMAGE_MAX_BYTES,
        ),
        remote_image=load_remote_image,
        text=run_text,
        vector=run_vector,
        binding=lookup_binding,
        background=build_background_publication(),
    )


@dataclass(frozen=True, slots=True)
class KnowledgeFSServices:
    filesystem: Callable[[], KnowledgeFSDataFacade]
    service_api: Callable[[], KnowledgeFSServiceAPI]
    inner: KnowledgeFSInnerServices
    app_bindings: AppBindingRecords
    capability_keys: PublicKeySource
    document_detail: DocumentDetailService
    documents: DocumentsService
    quality: QualityService
    retrieval: RetrievalService
    source_imports: SourceImportsService
    source_previews: SourcePreviewsService
    sources: SourcesService
    space_members: SpaceMemberRecords
    space_overview: SpaceOverviewService
    space_settings: SpaceSettingsService
    spaces: SpacesService
    tidy: TidyService
    uploads: UploadsService


def build_knowledge_fs_services(
    *, database_client: sessionmaker[Session], files: UploadFileCreator
) -> KnowledgeFSServices:
    """Wire the use cases without touching the KnowledgeFS deployment settings.

    The capability issuer and the remote client are resolved on each call, so a deployment
    without KnowledgeFS configured starts normally and fails only the requests that need it.
    """

    def load_runtime() -> KnowledgeFSRuntime:
        return get_knowledge_fs_runtime(database_client)

    space_access = CapabilitySpaceAccess(load_issuer=lambda: load_runtime().broker)
    query_image_files = SQLAlchemyQueryImageFileRepository(session_maker=database_client)
    remote = KnowledgeFSRemoteCalls(load_remote=lambda: load_runtime().remote)
    file_remote = KnowledgeFSFileRemoteCalls(load_remote=lambda: load_runtime().remote)
    object_storage = KnowledgeFSObjectStorageService(backend=storage)
    policy_revisions = RemoteSyncPolicyRevisions(remote=remote)
    source_imports = SourceImportsService(
        space_access=space_access,
        gateway=RemoteSourceImportsGateway(remote=remote),
        policy_revisions=policy_revisions,
        finisher=CeleryImportFinisher(),
    )
    images = ServiceQueryImageUpload(
        files=query_image_files,
        storage=storage,
        storage_type=lambda: dify_config.STORAGE_TYPE,
    )

    def service_api() -> KnowledgeFSServiceAPI:
        """Bind one admitted request to one runtime without exposing the broker to the transport."""
        runtime = load_runtime()
        return KnowledgeFSServiceAPI(runtime.service_api_authorization, runtime.facade, images)

    return KnowledgeFSServices(
        filesystem=lambda: load_runtime().facade,
        service_api=service_api,
        inner=build_inner_services(objects=object_storage, files=query_image_files),
        capability_keys=ConfiguredPublicKeySource(
            load_issuer=lambda: create_configured_knowledge_fs_capability_issuer(
                audit=SQLAlchemyKnowledgeFSCapabilityIssuanceAuditor(database_client)
            )
        ),
        app_bindings=ManagedAppBindings(load_management=lambda: load_runtime().app_bindings),
        document_detail=DocumentDetailService(
            space_access=space_access,
            gateway=RemoteDocumentDetailGateway(remote=remote),
            assets=ObjectStorageDocumentAssetStore(object_storage=object_storage),
        ),
        documents=DocumentsService(
            space_access=space_access,
            gateway=RemoteDocumentsGateway(remote=remote),
            files=StorageDocumentFileStore(downloads=KnowledgeFSDownloadService(object_storage=object_storage)),
        ),
        quality=QualityService(
            space_access=space_access,
            gateway=RemoteQualityGateway(remote=remote),
            query_image_previews=UploadedQueryImagePreviews(files=query_image_files),
        ),
        retrieval=RetrievalService(
            space_access=space_access,
            gateway=RemoteRetrievalGateway(remote=remote),
            streams=RemoteRetrievalStreams(load_remote=lambda: load_runtime().remote),
            query_images=UploadedQueryImageReferences(files=query_image_files),
            query_image_previews=UploadedQueryImagePreviews(files=query_image_files),
        ),
        source_imports=source_imports,
        source_previews=SourcePreviewsService(
            previews=PluginDatasourcePreviews(
                load_engine=lambda: KnowledgeFSInitialSourcePreviewService(database_client)
            ),
            workspace_access=CapabilityWorkspaceAccess(load_issuer=lambda: load_runtime().broker),
            jobs=RemotePreviewJobsGateway(remote=remote),
        ),
        sources=SourcesService(
            space_access=space_access,
            gateway=RemoteSourcesGateway(remote=remote),
            policy_revisions=policy_revisions,
            reimports=SourceImportReimports(source_imports=source_imports),
        ),
        space_members=ControlPlaneSpaceMembers(load_control_plane=lambda: load_runtime().control_plane),
        space_overview=SpaceOverviewService(
            space_access=space_access,
            gateway=RemoteSpaceOverviewGateway(remote=remote),
            linked_apps=AppBindingLinkedApps(load_counter=lambda: load_runtime().app_bindings),
        ),
        space_settings=SpaceSettingsService(
            space_access=space_access, gateway=RemoteSpaceSettingsGateway(remote=remote)
        ),
        spaces=SpacesService(
            directory=ControlPlaneSpaceDirectory(
                load_catalog=lambda: load_runtime().product,
                load_permissions=DifyKnowledgeFSProductRBACPort,
            ),
            records=ControlPlaneSpaceRecords(
                load_commands=lambda: KnowledgeFSControlSpaceCommandService(database_client),
                load_control_plane=lambda: load_runtime().control_plane,
            ),
            space_access=space_access,
            metadata=RemoteSpaceMetadataGateway(remote=remote),
            tags=ControlPlaneSpaceTags(load_tags=lambda: load_runtime().space_tags),
            initial_sources=CeleryInitialSourceImports(),
        ),
        tidy=TidyService(space_access=space_access, gateway=RemoteTidyGateway(remote=remote)),
        uploads=UploadsService(
            space_access=space_access,
            gateway=RemoteUploadsGateway(remote=remote, files=file_remote),
            staged_uploads=SQLAlchemyStagedUploadRepository(session_maker=database_client, storage=storage),
            files=FileServiceStagedFileStore(files=files),
            scanner=FileScanUploadScanner(load_scans=lambda: FileScanService(database_client)),
            objects=AdoptingKnowledgeObjectStore(object_storage=object_storage),
            admission=DEFAULT_KNOWLEDGE_FS_BUFFERED_UPLOAD_ADMISSION,
            size_limits=FeatureServiceUploadSizeLimits(
                knowledge_file_size_limit=FeatureService.get_knowledge_file_size_limit
            ),
            readiness=RuntimeKnowledgeFSReadiness(load_runtime=load_runtime),
            clock=utc_now,
        ),
    )

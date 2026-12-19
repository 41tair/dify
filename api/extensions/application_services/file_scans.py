"""Share one scan policy store while retaining separate authorization for each resource."""

from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from adapters.files.scanning.runtime import ScannerRuntime
from configs import dify_config
from repositories.file.file_scan_provider_repository import FileScanProviderRepository
from services.file_scan.policy_service import FileScanPolicyService
from services.file_scan.provider_service import FileScanProviderService
from services.file_scan.space_policy import SpaceScanNotFoundError, SpaceScanPolicies
from services.knowledge_fs.feature_service import get_knowledge_fs_features
from services.knowledge_fs.operations import KnowledgeFSProductPermission
from services.knowledge_fs.product_service import KnowledgeFSProductNotFoundError
from services.knowledge_fs.runtime import get_knowledge_fs_runtime


@dataclass(frozen=True, slots=True)
class FileScanServices:
    is_enabled: Callable[[], bool]
    policies: FileScanPolicyService
    providers: FileScanProviderService
    spaces: SpaceScanPolicies


def build_scan_providers(sessions: sessionmaker[Session]) -> FileScanProviderService:
    """Bind the workspace store and runtime without opening a session or contacting scanners."""
    return FileScanProviderService(providers=FileScanProviderRepository(sessions), runtime=ScannerRuntime())


def build_file_scans(sessions: sessionmaker[Session]) -> FileScanServices:
    """Bind the shared session factory without opening a session. Resolve KnowledgeFS only for space requests."""

    def authorize(tenant_id: str, account_id: str, space_id: str, permission: KnowledgeFSProductPermission) -> None:
        """Hide disabled or missing spaces and propagate permission failures before reading a policy."""
        if not get_knowledge_fs_features().enabled:
            raise SpaceScanNotFoundError()
        runtime = get_knowledge_fs_runtime(sessions)
        try:
            runtime.control_plane.authorize_space(
                tenant_id=tenant_id, account_id=account_id, control_space_id=space_id, permission=permission
            )
        except KnowledgeFSProductNotFoundError as error:
            raise SpaceScanNotFoundError() from error

    policies = FileScanPolicyService(sessions)
    return FileScanServices(
        is_enabled=lambda: dify_config.FILE_SCAN_ENABLED,
        policies=policies,
        providers=build_scan_providers(sessions),
        spaces=SpaceScanPolicies(policies=policies, authorize=authorize),
    )

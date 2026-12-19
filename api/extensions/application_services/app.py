"""Composition of App use cases."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from sqlalchemy.orm import Session, sessionmaker

from clients.plugin.auth import PluginCredentialAuthClient
from configs import dify_config
from core.plugin.plugin_service import PluginService
from enums import DeploymentEdition
from extensions.ext_storage import storage
from extensions.storage.storage_type import StorageType
from libs.datetime_utils import naive_utc_now
from models.model import App
from repositories.account.repository import SQLAlchemyAccountRepository
from repositories.agent.agent_app_repository import AgentAppRepository
from repositories.agent.agent_package_resources import SQLAlchemyAgentPackageResourceRepository
from repositories.app.api_key_repository import AppApiKeyRepository
from repositories.app.console_repository import ConsoleAppRepository
from repositories.app.dsl_import_repository import DslImportRepository
from repositories.app.enterprise_app_repository import EnterpriseAppRepository
from repositories.app.export_repository import AppExportRepository
from repositories.app_definition_query_repository import AppDefinitionQueryRepository
from repositories.end_user_connection_repository import EndUserConnectionRepository
from repositories.trigger.app_repository import SQLAlchemyAppTriggerRepository
from repositories.workflow.factory import WorkflowRepositoryFactory
from repositories.workspace.workspace_repository import WorkspaceRepository
from services.agent.package_resource import AgentPackageResourceImporter
from services.agent.package_store import RosterAgentPackageImportStore
from services.agent.roster_package import RosterAgentPackageExporter, RosterAgentPackageImporter
from services.agent.workspace_skills import WorkspaceSkillReader
from services.api_token_service import ApiTokenCache, resolve_app_key
from services.app.api_key_service import AppApiKeyService
from services.app.audio import provider_gateway as audio_provider_gateway
from services.app.audio.service import AppAudioService, AudioUserAccess
from services.app.console_gateway import AppLifecycleGateway, AppTransferGateway, EnterpriseConsoleAppAccess
from services.app.console_service import ConsoleAppService
from services.app.creators_platform_gateway import CreatorsPlatformGateway
from services.app.discovery_gateway import EnterpriseAppDiscoveryAccess
from services.app.enterprise_app_service import EnterpriseAppService
from services.app.export_service import AppExportService
from services.app.import_service import AppImportService
from services.app.parameter_settings import DeploymentParameterSettings
from services.app.query_service import AppDiscoveryService
from services.app.response_gateway import AppResponseGateway
from services.app.service_api_admission import ServiceApiAdmission
from services.app.service_api_contracts import ServiceApiAppRecord
from services.app_definition_query_service import AppDefinitionQueryService
from services.app_dsl_service import AppDslService
from services.app_package_service import AppPackageService
from services.app_service import AppService
from services.app_tracing_config_service import AppTracingConfigService
from services.end_user_connection_adapters import PluginApiKeyCredentialGateway
from services.end_user_connection_revision_adapters import PluginConnectionRevisions
from services.evaluation_service import EvaluationService
from services.feature_service import FeatureService
from services.feature_service_gateway import FeatureServiceGateway
from services.file_service import FileService
from services.oauth_server_service import OAuthServerService
from services.rbac.members import MemberService
from services.recommended_app_package_service import RecommendedAppPackageService
from services.resource_access_token_service import ResourceAccessTokenService
from services.system_feature_service import SystemFeatureService
from services.trigger.app_trigger_service import AppTriggerPublicationService, AppTriggerService
from services.trigger.app_trigger_store import AppTriggerStore
from services.web_app_runtime_query_service import WebAppRuntimeQueryService
from services.workflow.dsl_import import DslImportService


@dataclass(frozen=True, slots=True)
class ServiceApiServices:
    admission: ServiceApiAdmission
    load_app_identity: Callable[[str | None, str | None], tuple[App, ServiceApiAppRecord]]


def build_service_api_services(
    *, definitions: AppDefinitionQueryRepository, grants: ResourceAccessTokenService
) -> ServiceApiServices:
    """Share app and grant readers across both admission adapters without performing I/O."""
    return ServiceApiServices(
        admission=ServiceApiAdmission(apps=definitions, grants=grants, app_key=resolve_app_key),
        load_app_identity=definitions.get_service_api_identity,
    )


@dataclass(frozen=True, slots=True)
class AppServices:
    audio: AppAudioService
    imports: AppImportService
    exports: AppExportService
    dsl_imports: DslImportService
    discovery: AppDiscoveryService
    console: ConsoleAppService
    enterprise: EnterpriseAppService
    triggers: AppTriggerStore
    trigger_status: AppTriggerService
    create_trigger_publication_service: Callable[[Session], AppTriggerPublicationService]


def build_roster_agent_package_importer(
    *, database_client: sessionmaker[Session], repository: RosterAgentPackageImportStore
) -> RosterAgentPackageImporter:
    """Share Agent App persistence; wire resource records and post-commit effects separately."""
    return RosterAgentPackageImporter(
        store=repository,
        resources=AgentPackageResourceImporter(
            store=SQLAlchemyAgentPackageResourceRepository(
                database_client, storage_type=StorageType(dify_config.STORAGE_TYPE)
            ),
            storage_backend=storage,
        ),
        allow_premium_site_settings=FeatureService.can_import_premium_site_settings,
        notify_created=lambda event, account_id, agent_id: AppService.notify_created_app(
            event=event, account_id=account_id, backing_agent_id=agent_id
        ),
        cache_dependencies=lambda app_id, dependencies: AppDslService.cache_import_dependencies(
            app_id=app_id, dependencies=dependencies
        ),
    )


def build_app_services(
    *,
    database_client: sessionmaker[Session],
    oauth: OAuthServerService,
    recommended_packages: RecommendedAppPackageService,
    agent_packages: RosterAgentPackageExporter,
    workspace_skills: WorkspaceSkillReader,
    agent_repository: AgentAppRepository,
    repository: ConsoleAppRepository,
    definitions: AppDefinitionQueryRepository,
    webapp_access: AudioUserAccess,
    rbac_members: MemberService,
    tracing_configs: AppTracingConfigService,
) -> AppServices:
    transfers = AppTransferGateway(
        session_factory=database_client,
        dsl_factory=AppDslService,
        packages=AppPackageService(),
        agent_packages=agent_packages,
        workspace_skills=workspace_skills,
        agent_importer=build_roster_agent_package_importer(
            database_client=database_client, repository=agent_repository
        ),
        recommended_packages=recommended_packages,
    )
    triggers = SQLAlchemyAppTriggerRepository(session_factory=database_client)
    return AppServices(
        audio=AppAudioService(
            apps=repository,
            published=definitions,
            agents=agent_repository,
            provider=audio_provider_gateway,
            access=webapp_access,
        ),
        imports=AppImportService(accounts=SQLAlchemyAccountRepository(database_client), definitions=transfers),
        exports=AppExportService(
            apps=AppExportRepository(session_factory=database_client), serialize=AppDslService.serialize_export_data
        ),
        dsl_imports=DslImportService(store=DslImportRepository(session_factory=database_client)),
        discovery=AppDiscoveryService(
            apps=repository,
            workspaces=WorkspaceRepository(database_client),
            access=EnterpriseAppDiscoveryAccess(),
        ),
        console=ConsoleAppService(
            apps=repository,
            access=EnterpriseConsoleAppAccess(members=rbac_members),
            transfers=transfers,
            creators=CreatorsPlatformGateway(oauth=oauth),
            tracing=tracing_configs,
            lifecycle=AppLifecycleGateway(
                session_factory=database_client,
                stage_evaluation_cleanup=EvaluationService.stage_target_evaluation_cleanup,
            ),
        ),
        enterprise=EnterpriseAppService(
            apps=EnterpriseAppRepository(
                session_factory=database_client,
                app_web_url=dify_config.APP_WEB_URL,
                service_api_url=dify_config.SERVICE_API_URL,
            ),
            workflow_runs=WorkflowRepositoryFactory.create_api_workflow_run_repository(session_maker=database_client),
            now=naive_utc_now,
        ),
        triggers=triggers,
        trigger_status=AppTriggerService(triggers=triggers),
        # Retain the session only within the caller's publication transaction.
        create_trigger_publication_service=lambda session: AppTriggerPublicationService(
            sync_triggers=partial(triggers.sync_publication, session=session)
        ),
    )


def build_app_api_key_service(*, database_client: sessionmaker[Session]) -> AppApiKeyService:
    return AppApiKeyService(
        keys=AppApiKeyRepository(session_factory=database_client),
        cache=ApiTokenCache,
    )


def build_app_definitions(
    *,
    database_client: sessionmaker[Session],
    definitions: AppDefinitionQueryRepository,
) -> AppDefinitionQueryService:
    """Bind deployment settings and published connection readers without opening a database session."""
    return AppDefinitionQueryService(
        settings=DeploymentParameterSettings(),
        definitions=definitions,
        plugin_verified=PluginService.is_plugin_verified,
        plugin_readme=PluginService.fetch_plugin_readme,
        plugin_asset=AppResponseGateway.read_plugin_asset,
        connection_revisions=PluginConnectionRevisions(
            providers=PluginApiKeyCredentialGateway(auth=PluginCredentialAuthClient()),
            snapshots=EndUserConnectionRepository(session_factory=database_client),
        ),
        builtin_icon_url_prefix=(
            dify_config.CONSOLE_API_URL + "/console/api/workspaces/current/tool-provider/builtin/"
        ),
    )


def build_web_app_runtime(
    *,
    definitions: AppDefinitionQueryRepository,
    files: FileService,
    features: FeatureServiceGateway,
    deployment_edition: DeploymentEdition,
) -> WebAppRuntimeQueryService:
    """Compose public site reads using the existing definition repository and deployment capability."""
    return WebAppRuntimeQueryService(
        runtime=definitions,
        file_service=files,
        workspace_features=features.get_workspace_features,
        files_url=dify_config.FILES_URL,
        require_copyright_entitlement=SystemFeatureService.requires_webapp_copyright_entitlement(
            deployment_edition=deployment_edition
        ),
    )

"""Composition of App use cases."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from sqlalchemy.orm import Session, sessionmaker

from adapters.app.model_config import validate_model_config
from adapters.tools.agent_parameters import agent_tool_parameters
from adapters.webapp.parameters import app_parameter_limits, web_login_settings
from clients.plugin.auth import PluginCredentialAuthClient
from configs import dify_config
from core.plugin.plugin_service import PluginService
from enums import DeploymentEdition
from extensions.application_services.connection_store import build_connection_store
from extensions.application_services.rbac import rbac_admission
from extensions.ext_storage import storage
from extensions.storage.storage_type import StorageType
from libs.datetime_utils import naive_utc_now
from libs.helper import build_icon_url
from models.model import App, EndUser
from repositories.account.repository import SQLAlchemyAccountRepository
from repositories.agent.agent_app_repository import AgentAppRepository
from repositories.agent.agent_package_resources import SQLAlchemyAgentPackageResourceRepository
from repositories.app.api_key_repository import AppApiKeyRepository
from repositories.app.console_repository import ConsoleAppRepository
from repositories.app.dsl_import_repository import DslImportRepository
from repositories.app.enterprise_app_repository import EnterpriseAppRepository
from repositories.app.export_repository import AppExportRepository
from repositories.app.site_command_repository import AppSiteCommandRepository
from repositories.app_definition_query_repository import AppDefinitionQueryRepository
from repositories.app_scoped_end_user_repository import AppScopedEndUserRepo
from repositories.app_statistic_query_repository import AppStatisticQueryRepository
from repositories.message_repository import MessageRepository
from repositories.trigger.app_repository import SQLAlchemyAppTriggerRepository
from repositories.workflow.factory import WorkflowRepositoryFactory
from repositories.workspace.workspace_repository import WorkspaceRepository
from services.agent.classic_logs import ClassicAgentLogs
from services.agent.package_resource import AgentPackageResourceImporter
from services.agent.package_store import RosterAgentPackageImportStore
from services.agent.roster_package import RosterAgentPackageExporter, RosterAgentPackageImporter
from services.agent.workspace_skills import WorkspaceSkillReader
from services.agent_service import AgentService
from services.api_token_service import ApiTokenCache, resolve_app_key
from services.app.api_key_service import AppApiKeyService
from services.app.audio import provider_gateway as audio_provider_gateway
from services.app.audio.service import AppAudioService, AudioUserAccess
from services.app.console_admission import ConsoleAppAdmission
from services.app.console_gateway import AppLifecycleGateway, AppTransferGateway, EnterpriseConsoleAppAccess
from services.app.console_service import ConsoleAppService
from services.app.creators_platform_gateway import CreatorsPlatformGateway
from services.app.discovery_gateway import EnterpriseAppDiscoveryAccess
from services.app.enterprise_app_service import EnterpriseAppService
from services.app.export_service import AppExportService
from services.app.import_service import AppImportService
from services.app.model_config import AppModelConfigService
from services.app.query_service import AppDiscoveryService
from services.app.service_api_admission import ServiceApiAdmission
from services.app.service_api_contracts import ServiceApiAppRecord
from services.app.settings import AppSettingsService
from services.app_definition_query_service import AppDefinitionQuery, AppDefinitionQueryService
from services.app_dsl_service import AppDslService
from services.app_package_service import AppPackageService
from services.app_scoped_end_user_query_service import AppScopedEndUserQueryService
from services.app_scoped_end_user_service import AppScopedEndUserService
from services.app_service import AppService
from services.app_site_service import AppSiteService
from services.app_statistic_query import StatisticQueryService, WorkflowStatisticQuery
from services.app_tracing_config_service import AppTracingConfigService
from services.dsl_source import fetch_yaml_url
from services.end_user_connection_adapters import PluginApiKeyCredentialGateway
from services.end_user_connection_revision_adapters import PluginConnectionRevisions
from services.enterprise.enterprise_service import EnterpriseService
from services.entities.passport_entities import WebPassportApp
from services.evaluation_service import EvaluationService
from services.feature_service import FeatureService
from services.feature_service_gateway import FeatureServiceGateway
from services.file_service import FileService
from services.oauth_server_service import OAuthServerService
from services.plugin.catalog_service import PluginContent
from services.rbac.members import MemberService
from services.recommended_app_package_service import RecommendedAppPackageService
from services.resource_access_token_service import ResourceAccessTokenService
from services.system_feature_service import SystemFeatureService
from services.trigger.app_trigger_service import AppTriggerPublicationService, AppTriggerService
from services.trigger.app_trigger_store import AppTriggerStore
from services.web_app_runtime_query_service import WebAppRuntimeQueryService
from services.webapp_access_adapters import EnterpriseWebAppAccessPolicyGateway
from services.workflow.dsl_import import DslImportService
from services.workflow_test_credential_adapters import (
    BuilderToolCredentialQuery,
    DraftTestCredentialPlanner,
    WorkspaceTestCredentialGateway,
)
from services.workflow_test_credentials import BuilderTestAuthorization, WorkflowTestCredentialService

# Only handlers still accepting attached App models need this caller-owned session lookup.
load_console_app = ConsoleAppRepository.get_console_app_by_id


@dataclass(frozen=True, slots=True)
class ServiceApiServices:
    admission: ServiceApiAdmission
    load_generation_identity: Callable[[str | None, str | None], tuple[WebPassportApp, ServiceApiAppRecord]]
    load_app_identity: Callable[[str | None, str | None], tuple[App, ServiceApiAppRecord]]


def build_service_api_services(
    *, definitions: AppDefinitionQueryRepository, grants: ResourceAccessTokenService
) -> ServiceApiServices:
    """Share app and grant readers across both admission adapters without performing I/O."""
    return ServiceApiServices(
        admission=ServiceApiAdmission(apps=definitions, grants=grants, app_key=resolve_app_key),
        load_generation_identity=definitions.get_service_api_generation_identity,
        load_app_identity=definitions.get_service_api_identity,
    )


@dataclass(frozen=True, slots=True)
class AppServices:
    admission: ConsoleAppAdmission
    model_config: AppModelConfigService
    classic_logs: ClassicAgentLogs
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


def build_workflow_test_credentials(
    *, definitions: AppDefinitionQueryRepository, queries: BuilderToolCredentialQuery
) -> WorkflowTestCredentialService:
    """Share the existing owner-scoped readers for preflight and execution without performing any reads."""
    return WorkflowTestCredentialService(
        drafts=definitions,
        access=BuilderTestAuthorization(
            memberships=definitions, rbac_enabled=rbac_admission.enabled, permissions=rbac_admission.permissions
        ),
        planner=DraftTestCredentialPlanner(),
        credentials=WorkspaceTestCredentialGateway(queries=queries, auth=PluginCredentialAuthClient()),
    )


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
    messages: MessageRepository,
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
    dsl_imports = DslImportService(store=DslImportRepository(session_factory=database_client), fetch=fetch_yaml_url)
    return AppServices(
        admission=ConsoleAppAdmission(apps=repository),
        model_config=AppModelConfigService(
            store=repository,
            validate=partial(validate_model_config, session_scope=database_client),
            parameters=agent_tool_parameters,
        ),
        classic_logs=ClassicAgentLogs(reader=repository, tools=AgentService),
        audio=AppAudioService(
            apps=repository,
            published=definitions,
            agents=agent_repository,
            provider=audio_provider_gateway,
            access=webapp_access,
        ),
        imports=AppImportService(
            accounts=SQLAlchemyAccountRepository(database_client), definitions=transfers, rules=dsl_imports
        ),
        exports=AppExportService(
            apps=AppExportRepository(session_factory=database_client), serialize=AppDslService.serialize_export_data
        ),
        dsl_imports=dsl_imports,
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
            messages=messages,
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


def build_app_sites(*, database_client: sessionmaker[Session]) -> AppSiteService:
    return AppSiteService(sites=AppSiteCommandRepository(session_factory=database_client))


def build_app_settings(
    *, console: ConsoleAppService, repository: ConsoleAppRepository, sites: AppSiteService
) -> AppSettingsService:
    policy = EnterpriseWebAppAccessPolicyGateway(webapp_auth=EnterpriseService.WebAppAuth)
    return AppSettingsService(
        apps=console,
        queries=repository,
        sites=sites,
        write_access_mode=policy.update_access_mode,
        public_access_enabled=lambda: dify_config.WEBAPP_PUBLIC_ACCESS_ENABLED,
    )


def build_app_api_key_service(*, database_client: sessionmaker[Session]) -> AppApiKeyService:
    return AppApiKeyService(
        keys=AppApiKeyRepository(session_factory=database_client),
        cache=ApiTokenCache,
    )


@dataclass(frozen=True, slots=True)
class AppScopedEndUserServices:
    commands: AppScopedEndUserService[EndUser]
    queries: AppScopedEndUserQueryService


def build_app_definitions(
    *, database_client: sessionmaker[Session], definitions: AppDefinitionQuery, content: PluginContent
) -> AppDefinitionQueryService:
    """Bind the shared app reader and WebApp plugin callbacks without running any queries."""
    return AppDefinitionQueryService(
        parameter_limits=app_parameter_limits,
        web_login=web_login_settings,
        definitions=definitions,
        plugin_verified=PluginService.is_plugin_verified,
        plugin_readme=content.fetch_plugin_readme,
        plugin_asset=content.extract_asset,
        connection_revisions=PluginConnectionRevisions(
            providers=PluginApiKeyCredentialGateway(auth=PluginCredentialAuthClient()),
            snapshots=build_connection_store(session_factory=database_client),
        ),
        builtin_icon_url_prefix=(
            dify_config.CONSOLE_API_URL + "/console/api/workspaces/current/tool-provider/builtin/"
        ),
    )


def build_app_scoped_end_users(*, database_client: sessionmaker[Session]) -> AppScopedEndUserServices:
    """Use one scoped repository for user lookup and provisioning. Each operation owns its session."""
    end_users = AppScopedEndUserRepo(session_factory=database_client)
    return AppScopedEndUserServices(
        commands=AppScopedEndUserService(end_users=end_users),
        queries=AppScopedEndUserQueryService(end_users=end_users),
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
        form_icon=build_icon_url,
        runtime=definitions,
        file_service=files,
        workspace_features=features.get_workspace_features,
        files_url=dify_config.FILES_URL,
        require_copyright_entitlement=SystemFeatureService.requires_webapp_copyright_entitlement(
            deployment_edition=deployment_edition
        ),
    )


def build_app_statistics(
    *,
    database_client: sessionmaker[Session],
    admission: ConsoleAppAdmission,
    accounts: SQLAlchemyAccountRepository,
    workflows: WorkflowStatisticQuery,
) -> StatisticQueryService:
    """Reuse the admitted App and account readers and the configured SQL or logstore workflow backend."""
    return StatisticQueryService(
        admission=admission,
        get_account=accounts.get,
        messages=AppStatisticQueryRepository(session_factory=database_client),
        workflows=workflows,
    )

"""Composition root for application services used by transport adapters."""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from typing import cast

from flask import Flask, current_app
from sqlalchemy.orm import Session, sessionmaker

from adapters.app.generation import AppGenerateService
from adapters.explore_generation import AppGenerateServiceRuntime
from adapters.mcp_providers import MCPRemote
from adapters.openapi_runs import OpenApiGenerationRuntime, emit_app_run
from adapters.snippet.generation import SnippetGenerateService
from adapters.trigger.client import PluginTriggerClient
from adapters.webapp.parameters import app_parameter_limits
from clients.mcp.provider import MCPProviderEntity
from configs import dify_config
from core.db.session_factory import get_session_maker
from core.schemas.schema_manager import SchemaManager
from core.tools.entities.api_entities import ToolProviderApiEntity
from core.tools.tool_manager import ToolManager
from enums import DeploymentEdition
from extensions.application_services.account import AccountServices, build_account_services, build_console_login_handoff
from extensions.application_services.agent import (
    AgentAppServices,
    build_agent_app_repository,
    build_agent_app_services,
    build_agent_difyctl_pat_service,
    build_agent_llm_inner_service,
    build_agent_observability,
    build_agent_resource_collection_service,
    build_agent_sandbox_usage_service,
    build_agent_tool_inner_service,
    build_agent_version_service,
    build_workflow_composer,
    build_workspace_skill_reader,
)
from extensions.application_services.agent_retirement import build_workflow_agent_retirement_service
from extensions.application_services.app import (
    AppScopedEndUserServices,
    AppServices,
    ServiceApiServices,
    build_app_api_key_service,
    build_app_definitions,
    build_app_scoped_end_users,
    build_app_services,
    build_app_settings,
    build_app_sites,
    build_app_statistics,
    build_service_api_services,
    build_web_app_runtime,
    build_workflow_test_credentials,
)
from extensions.application_services.authorization_server import (
    AuthorizationServerServices,
    build_authorization_server_services,
)
from extensions.application_services.consumer import build_consumer_service
from extensions.application_services.conversation import build_conversation_variable_commands, build_message_feedback
from extensions.application_services.credentials import build_runtime_credentials
from extensions.application_services.data_sources import (
    DataSourceServices,
    build_data_source_credentials,
    build_data_source_services,
)
from extensions.application_services.datasets import build_dataset_dependencies
from extensions.application_services.draft_variables import DraftVariableServices, build_draft_variable_services
from extensions.application_services.end_user_connections import (
    build_end_user_connection_oauth,
    build_end_user_connection_preflight,
    build_end_user_connection_runtime,
    build_end_user_connection_selections,
    build_end_user_connections,
)
from extensions.application_services.evaluation import EvaluationServices, build_evaluations
from extensions.application_services.external_agents import ExternalAgentServices, build_external_agent_services
from extensions.application_services.file_scans import FileScanServices, build_file_scans
from extensions.application_services.files import (
    build_file_grant_service,
    build_file_transfer_service,
    build_plugin_file_uploads,
    build_remote_file_service,
    build_tool_file_downloads,
    build_upload_file_delivery,
    input_file_limits,
    upload_limits,
)
from extensions.application_services.generation import build_console_generation, build_instructions
from extensions.application_services.human_input_channels import build_human_input_channels
from extensions.application_services.human_input_contacts import HumanInputContacts, build_human_input_contacts
from extensions.application_services.human_input_delivery import build_form_uploads
from extensions.application_services.human_input_forms import (
    HumanInputCommands,
    HumanInputForms,
    build_human_input_forms,
)
from extensions.application_services.human_input_webhooks import build_human_input_webhooks
from extensions.application_services.inner_api import build_inner_api_services
from extensions.application_services.installation import build_installation_services
from extensions.application_services.installed_app import InstalledAppServices, build_installed_app_services
from extensions.application_services.knowledge import (
    KnowledgeServices,
    build_dataset_api_key_service,
    build_knowledge_services,
)
from extensions.application_services.knowledge_agent import (
    KnowledgeAgentServices,
    build_knowledge_agent_policy,
    build_knowledge_agent_services,
)
from extensions.application_services.knowledge_fs import KnowledgeFSServices, build_knowledge_fs_services
from extensions.application_services.mcp import build_app_mcp
from extensions.application_services.model_catalog import build_model_catalog
from extensions.application_services.model_settings import build_model_settings
from extensions.application_services.moderation import build_moderation_service
from extensions.application_services.personal_access_token import build_personal_access_token_service
from extensions.application_services.plugin import PluginManagement, build_plugin_catalog, build_plugin_management
from extensions.application_services.plugin_bridge import PluginBridge, build_plugin_bridge
from extensions.application_services.public_generation import build_public_generation
from extensions.application_services.rbac import RBACServices, build_rbac_services
from extensions.application_services.resource_access_token import build_resource_access_token_service
from extensions.application_services.retention import build_retention_services
from extensions.application_services.skills import build_skill_assistant, build_skill_reads, build_skill_writes
from extensions.application_services.snippet import build_snippets
from extensions.application_services.system import (
    build_code_based_extension_service,
    build_feature_queries,
    build_version_service,
)
from extensions.application_services.tools import (
    BuiltinTools,
    build_api_tools,
    build_builtin_tools,
    build_tool_providers,
    build_workflow_tools,
)
from extensions.application_services.tracing import TracingServices, build_tracing_services
from extensions.application_services.trial_app import TrialAppServices, build_trial_app_services
from extensions.application_services.trigger import TriggerServices, build_trigger_services
from extensions.application_services.web_admission import build_web_admission, build_web_migration, build_webapp_access
from extensions.application_services.webhook import build_webhook_requests
from extensions.application_services.workflow_collaboration import build_workflow_collaboration
from extensions.application_services.workflow_debug import build_workflow_debug
from extensions.application_services.workflow_draft import build_workflow_drafts
from extensions.application_services.workflow_publication import build_workflow_publication
from extensions.application_services.workflow_runs import build_workflow_runs
from extensions.application_services.workflow_versions import build_workflow_versions
from extensions.application_services.workspace import (
    WorkspaceServices,
    build_workspace_membership_services,
    build_workspace_services,
)
from extensions.ext_redis import RedisClientWrapper, redis_client
from extensions.ext_storage import storage
from extensions.tracing import bind_tracing
from libs.datetime_utils import naive_utc_now
from libs.helper import RateLimiter
from models.utils.file_input_compat import restore_input_files
from repositories.account.repository import SQLAlchemyAccountRepository
from repositories.account_activation_repository import SQLAlchemyAccountActivationRepository
from repositories.account_integration_repository import SQLAlchemyAccountIntegrationRepository
from repositories.agent.agent_roster_repository import SQLAlchemyAgentRosterRepository
from repositories.agent.agent_workspace_repository import AgentResourceCollectionRepository
from repositories.annotation_import_job_repository import RedisAnnotationImportJobRepository
from repositories.annotation_reply_job_repository import RedisAnnotationReplyJobRepository
from repositories.annotation_repository import AnnotationRepository
from repositories.api_based_extension_repository import APIBasedExtensionRepository
from repositories.app.console_repository import ConsoleAppRepository
from repositories.app.tracing_config_repository import SQLAlchemyAppTracingConfigRepository
from repositories.app.workflow_comment_repository import WorkflowCommentRepository
from repositories.app_definition_query_repository import AppDefinitionQueryRepository
from repositories.app_preview_query_repository import AppPreviewQueryRepository
from repositories.conversation.message_file_preview_repository import MessageFilePreviewQueryRepository
from repositories.conversation_repository import ConversationRepository
from repositories.conversation_variable_repository import ConversationVariableRepository
from repositories.credentials.query_repository import CredentialQueryRepository
from repositories.explore_banner_query_repository import ExploreBannerQueryRepository
from repositories.file.file_grant_repository import FileGrantRepository
from repositories.log_export_email_repository import LogExportEmailRepository
from repositories.message_repository import MessageRepository
from repositories.network_access_group_repository import SQLAlchemyNetworkAccessGroupAppRepository
from repositories.oauth.device_token_repository import SQLAlchemyOAuthDeviceTokenRepository
from repositories.oauth_server_repository import RedisOAuthServerTokenRepository, SQLAlchemyOAuthServerRepository
from repositories.recommended_app_catalog_repository import DatabaseRecommendedAppCatalogRepository
from repositories.run_job_result_repository import SQLAlchemyRunResultReader
from repositories.run_job_store import RedisRunJobStore
from repositories.saved_message_repository import SQLAlchemySavedMessageRepository
from repositories.snippet.store import SnippetRepository
from repositories.sqlalchemy_execution_extra_content_repository import SQLAlchemyExecutionExtraContentRepository
from repositories.step_by_step_tour_repository import SQLAlchemyStepByStepTourStateRepository
from repositories.tag_repository import TagRepository
from repositories.tools.mcp_providers import MCPProviders
from repositories.trial_app_repository import TrialAppRepository
from repositories.trigger.subscription_repository import TriggerSubscriptionRepository
from repositories.webapp_access_query_repository import WebAppAccessQueryRepository
from repositories.workflow.factory import WorkflowRepositoryFactory
from repositories.workflow_app_log_query_repository import WorkflowAppLogQueryRepository
from repositories.workspace.workspace_repository import WorkspaceRepository
from services.account.adapters import RedisInvitationTokenStore
from services.account.forgot_password_adapters import RedisForgotPasswordSecurityGateway
from services.account.forgot_password_service import (
    FORGOT_PASSWORD_SEND_RATE_LIMIT_MAX_ATTEMPTS,
    FORGOT_PASSWORD_SEND_RATE_LIMIT_PREFIX,
    FORGOT_PASSWORD_SEND_RATE_LIMIT_WINDOW_SECONDS,
)
from services.account.login_adapters import RedisConsoleAuthSecurityGateway
from services.account.login_handoff import ConsoleLoginHandoff
from services.account_password_hasher import DefaultAccountPasswordHasher
from services.agent.agent_tracing_config_service import AgentTracingConfigService
from services.agent.app_composer import redact_published_agent_composer
from services.agent.difyctl_pat_service import AgentDifyctlPatService
from services.agent.file_request_service import AgentFileRequestService
from services.agent.llm_inner_service import AgentLLMInnerService
from services.agent.log_command_service import AgentLogCommandService
from services.agent.observability_contracts import AgentLogExportFilters, AgentObservability
from services.agent.resource_collection_service import AgentResourceCollectionService
from services.agent.retirement_service import WorkflowAgentRetirementService
from services.agent.roster_package import RosterAgentPackageExporter
from services.agent.runtime_usage_service import SandboxUsageService
from services.agent.tool_inner_service import AgentToolInnerService
from services.agent.version_service import AgentVersionService
from services.agent.workflow_composer import WorkflowComposer
from services.annotation_command_service import AnnotationCommandService
from services.annotation_import_service import AnnotationImportLimits, AnnotationImportQuota, AnnotationImportService
from services.annotation_query import AnnotationQuery
from services.annotation_reply_service import AnnotationReplyService
from services.api_based_extension_adapters import APIBasedExtensionPingProbe, WorkspaceTokenCipher
from services.api_based_extension_application_service import APIBasedExtensionApplicationService
from services.app.advanced_prompt_template_service import AdvancedPromptTemplateService
from services.app.api_key_service import AppApiKeyService
from services.app.console_generation import ConsoleGeneration
from services.app.instructions import ConsoleInstructions
from services.app.mcp_runtime import AppMCPRuntime
from services.app.mcp_server_service import AppMCPServerService
from services.app.public_generation import PublicGenerationService
from services.app.settings import AppSettingsService
from services.app.workflow_comment_mention_gateway import CeleryWorkflowCommentMentionNotifier
from services.app.workflow_comment_service import WorkflowCommentService
from services.app_definition_query_service import AppDefinitionQueryService
from services.app_preview_details_adapters import AppPreviewDetailsRuntime
from services.app_preview_details_service import AppPreviewDetails
from services.app_preview_query_service import AppPreviewQueryService
from services.app_site_service import AppSiteService
from services.app_statistic_query import StatisticQueryService
from services.app_task_service import AppTaskControlService
from services.app_tracing_config_service import AppTracingConfigService
from services.billing_portal_service import BillingPortalService
from services.billing_service import BillingService
from services.code_based_extension_service import CodeBasedExtensionService
from services.compliance_download_service import ComplianceDownloadService
from services.consumer_service import ConsumerService
from services.conversation_command_service import ConversationCommandService
from services.conversation_name_generator import DefaultModelConversationNameGenerator
from services.conversation_name_service import ConversationNameService
from services.conversation_query_service import ConversationQueryService
from services.conversation_service import ConversationService
from services.conversation_variable_command_service import ConversationVariableCommandService
from services.conversation_variable_query import ConversationVariableQuery
from services.credentials.query import CredentialQuery
from services.credentials.runtime import RuntimeCredentialService
from services.data_source.auth.provider_gateway import DatasourceCredentialManagementAccess
from services.end_user_connections.execution import ConnectionExecutionService
from services.end_user_connections.management import ConnectionService
from services.end_user_connections.oauth import OAuthConnectionService
from services.end_user_connections.preflight import ConnectionPreflightService
from services.end_user_connections.runtime import ConnectionRuntimeService
from services.end_user_connections.selections import ConnectionSelectionService
from services.enterprise.enterprise_service import EnterpriseService
from services.entities.conversation_entities import ConsoleConversationLogFilters
from services.explore.runtime import ExploreTasks
from services.explore_banner_query_service import ExploreBannerQueryService
from services.feature_query_service import FeatureQueryService
from services.feature_service import FeatureService
from services.feature_service_gateway import FeatureServiceGateway
from services.file_adapters import build_file_service
from services.file_grant_service import FileGrantService
from services.file_request_service import FileRequestService
from services.file_service import FileService
from services.file_transfer import FileTransferService
from services.human_input_file_upload_service import HumanInputFileUploadService
from services.human_input_v2.file_upload_service import HumanInputV2FileUploadService
from services.human_input_v2.im_message_inbox.processor import IMInboxProcessor
from services.human_input_v2.im_webhook_runtime import IMWebhookIngressService
from services.human_input_v2.workspace_channels import WorkspaceChannels
from services.init_validation_service import InitValidationService
from services.inner_api_admission import InnerApiAdmission
from services.inner_mail_service import InnerMailService
from services.knowledge.api_key_service import DatasetApiKeyService
from services.knowledge_fs.builtin_tool.knowledge_fs.knowledge_fs import KnowledgeFSProvider
from services.knowledge_fs.feature_service import get_knowledge_fs_features
from services.knowledge_fs.workflow_runtime import build_knowledge_fs_node_dependencies
from services.message_feedback_service import MessageFeedbackService
from services.message_file_preview_service import MessageFilePreviewService
from services.message_more_like_this_generator import MessageMoreLikeThisGenerator
from services.message_more_like_this_service import MessageMoreLikeThisService
from services.message_query_adapters import ExecutionExtraContentReader, MessageFileResolver
from services.message_query_service import MessageQueryService
from services.message_suggested_questions_generator import SuggestedQuestionsGenerator
from services.message_suggested_questions_queries import SuggestedQuestionsQuery
from services.message_suggested_questions_service import MessageSuggestedQuestions, MessageSuggestedQuestionsService
from services.model_provider.catalog import ModelCatalogService
from services.model_provider.settings import ModelSettingsService
from services.moderation_service import ModerationService
from services.network_access_group_gateway import (
    BillingNetworkAccessGroupEntitlementGateway,
    NetworkAccessGroupGateway,
)
from services.network_access_group_service import NetworkAccessGroupService
from services.notification_gateway import BillingNotificationGateway
from services.notification_service import NotificationService
from services.oauth_device_adapters import (
    DifyConfigOAuthDeviceSettings,
    EnterpriseOAuthDeviceSSOGateway,
    EnvironmentOAuthDeviceTokenTTLPolicy,
    OAuthDeviceTokenIssuanceGateway,
    RedisExternalApprovalLimiter,
)
from services.oauth_device_application_service import (
    DeviceWorkspaceQuery,
    OAuthDeviceAccountQuery,
    OAuthDeviceApplicationService,
)
from services.oauth_device_flow import DeviceFlowRedis
from services.oauth_server_service import OAUTH_ACCESS_TOKEN_EXPIRES_IN, OAuthServerService
from services.openapi.admission import OpenApiAdmission
from services.openapi.authentication import OpenApiAuthentication
from services.openapi_execution_service import OpenApiExecutionService
from services.personal_access_token_service import PersonalAccessTokenService
from services.plugin.app_invocation import PluginAppInvocationService
from services.plugin.catalog_service import PluginCatalogService
from services.plugin.node_invocation import PluginNodeInvocationService
from services.plugin.tool_invocation import PluginToolInvocationService
from services.plugin_file_upload_service import PluginFileUploadService
from services.recommended_app_catalog_gateway import (
    BuiltinRecommendedAppCatalogGateway,
    RecommendedAppCatalogRouter,
    RemoteRecommendedAppCatalogGateway,
)
from services.recommended_app_package_service import RecommendedAppPackageService
from services.recommended_app_query_service import RecommendedAppQueryService
from services.remote_file_service import RemoteFileService
from services.resource_access_token_service import ResourceAccessTokenService
from services.retention.log_export_access import LogExportAccess
from services.retention.log_export_command import LogExportCommandService
from services.retention.log_export_email import LogExportEmailNotifications
from services.retention.log_export_preferences import LogExportPreferences
from services.retention.log_export_results import LogExportResultService
from services.retention.log_export_task import LogExportTaskService
from services.retention.workflow_run.archive_log_service import WorkflowRunArchiveService
from services.run_job import RunJobService
from services.run_job.generation import OpenApiRunService
from services.saved_message_service import SavedMessageService
from services.schema_definition_service import SchemaDefinitionService
from services.setup_service import SetupService
from services.skills.assistant import SkillAssistant
from services.skills.reads import SkillReads
from services.skills.writes import SkillWrites
from services.snippet.application import SnippetApplication
from services.step_by_step_tour_service import StepByStepTourService
from services.system_feature_service import SystemFeatureService
from services.tag_application_service import TagApplicationService
from services.tool_file_download_service import ToolFileDownloadService
from services.tools.api_tools_manage_service import ApiToolManageService
from services.tools.mcp_providers import MCPProviderService
from services.tools.tools_manage_service import ToolCommonService
from services.tools.workflow_tools_manage_service import WorkflowToolManageService
from services.tracing.adapters import StoredPolicyTraceScopes
from services.trigger.provider_loader import PluginTriggerProviderLoader
from services.trigger.webhook_service import WebhookRequestService
from services.trigger.workflow_dispatch_gateway import AppScopedTriggerEndUsers
from services.upload_file_delivery_service import UploadFileDeliveryService
from services.version_service import VersionService
from services.web_app_runtime_query_service import WebAppRuntimeQueryService
from services.web_authentication_adapters import (
    AccountWebAuthenticationSecurityGateway,
    LoggingWebAuthenticationAuditGateway,
    PassportWebAppSessionGateway,
    TokenManagerWebAuthenticationGateway,
)
from services.web_authentication_service import WebAuthenticationService
from services.web_identity_service import WebIdentityService
from services.web_login_handoff import WebLoginHandoffService
from services.web_migration_service import WebMigrationService
from services.web_passport_service import WebPassportService
from services.webapp_access_query_service import WebAppAccessQueryService
from services.workflow.debug import WorkflowDebug
from services.workflow.draft import WorkflowDraftService
from services.workflow.events import WorkflowEventService
from services.workflow.node_output_inspector_service import NodeOutputInspectorService
from services.workflow.publication import WorkflowPublicationService
from services.workflow.run_queries import RunReader
from services.workflow.versions import WorkflowVersions
from services.workflow_app_log_contracts import WorkflowLogExportFilters
from services.workflow_app_log_query_service import WorkflowAppLogQueryService
from services.workflow_collaboration_service import WorkflowCollaborationService
from services.workflow_run_agg import WorkflowRunAgg
from services.workflow_run_service import WorkflowRunService
from services.workflow_service import WorkflowService
from services.workflow_test_credentials import WorkflowTestCredentialService
from services.workspace.gateways import WorkspaceInvitationGateway
from tasks.annotation.add_annotation_to_index_task import add_annotation_to_index_task
from tasks.annotation.batch_import_annotations_task import batch_import_annotations_task
from tasks.annotation.delete_annotation_index_task import delete_annotation_index_task
from tasks.annotation.disable_annotation_reply_task import disable_annotation_reply_task
from tasks.annotation.enable_annotation_reply_task import enable_annotation_reply_task
from tasks.annotation.update_annotation_to_index_task import update_annotation_to_index_task
from tasks.collect_agent_resources_task import enqueue_agent_resource_collection
from tasks.mail_inner_task import enqueue_inner_mail

_EXTENSION_KEY = "application_services"


@dataclass(frozen=True, slots=True)
class ApplicationServices:
    skill_reads: SkillReads
    skill_writes: SkillWrites
    skill_assistant: SkillAssistant
    consumer: ConsumerService
    moderation: ModerationService
    annotation_commands: AnnotationCommandService
    annotation_imports: AnnotationImportService
    annotation_queries: AnnotationQuery
    annotation_reply: AnnotationReplyService
    rbac: RBACServices
    agent_apps: AgentAppServices
    agent_resource_collection: AgentResourceCollectionService
    workflow_agent_retirement: WorkflowAgentRetirementService
    agent_file_requests: AgentFileRequestService
    agent_llm: AgentLLMInnerService
    agent_tools: AgentToolInnerService
    agent_sandbox_usage: SandboxUsageService
    plugin_bridge: PluginBridge
    plugin_catalog: PluginCatalogService
    plugins: PluginManagement
    plugin_apps: PluginAppInvocationService
    plugin_nodes: PluginNodeInvocationService
    plugin_tools: PluginToolInvocationService
    snippet_console: SnippetApplication
    snippets: SnippetRepository
    draft_variables: DraftVariableServices
    snippet_generation: SnippetGenerateService
    public_generation: PublicGenerationService
    app_generation: AppGenerateService
    console_generation: ConsoleGeneration
    instructions: ConsoleInstructions
    workflow_composer: WorkflowComposer
    agent_versions: AgentVersionService
    agent_difyctl_pat: AgentDifyctlPatService
    agent_observability: AgentObservability
    agent_log_commands: AgentLogCommandService
    agent_log_exports: LogExportTaskService[AgentLogExportFilters]
    advanced_prompt_templates: AdvancedPromptTemplateService
    code_based_extensions: CodeBasedExtensionService
    api_based_extensions: APIBasedExtensionApplicationService
    credential_queries: CredentialQuery
    tool_providers: ToolCommonService
    workflow_tools: WorkflowToolManageService
    api_tools: Callable[[str | None], ApiToolManageService]
    mcp_providers: MCPProviderService[MCPProviderEntity, ToolProviderApiEntity]
    builtin_tools: BuiltinTools
    runtime_credentials: RuntimeCredentialService
    model_catalog: ModelCatalogService
    model_settings: ModelSettingsService
    workflow_test_credentials: WorkflowTestCredentialService
    accounts: AccountServices
    app_api_keys: AppApiKeyService
    dataset_api_keys: DatasetApiKeyService
    resource_access_tokens: ResourceAccessTokenService
    personal_access_tokens: PersonalAccessTokenService
    openapi_admission: OpenApiAdmission
    openapi_authentication: OpenApiAuthentication
    openapi_executions: OpenApiExecutionService
    evaluations: EvaluationServices
    apps: AppServices
    service_api: ServiceApiServices
    app_definitions: AppDefinitionQueryService
    app_mcp_servers: AppMCPServerService
    app_mcp_runtime: AppMCPRuntime
    app_preview_details: AppPreviewDetails
    app_previews: AppPreviewQueryService
    app_settings: AppSettingsService
    app_sites: AppSiteService
    conversation_variables: ConversationVariableQuery
    conversation_variable_commands: ConversationVariableCommandService
    app_statistics: StatisticQueryService
    app_tracing_configs: AppTracingConfigService
    agent_tracing_configs: AgentTracingConfigService
    billing_portal: BillingPortalService
    compliance_downloads: ComplianceDownloadService
    conversation_names: ConversationNameService
    conversation_commands: ConversationCommandService
    conversation_queries: ConversationQueryService
    conversation_log_exports: LogExportTaskService[ConsoleConversationLogFilters]
    log_export_command: LogExportCommandService
    log_export_email_notifications: LogExportEmailNotifications
    log_export_email_repository: LogExportEmailRepository
    log_export_access: LogExportAccess
    log_export_preferences: LogExportPreferences
    log_export_results: LogExportResultService
    data_sources: DataSourceServices
    knowledge: KnowledgeServices
    knowledge_fs: KnowledgeFSServices
    knowledge_agent: KnowledgeAgentServices
    authorization_server: AuthorizationServerServices
    app_scoped_end_users: AppScopedEndUserServices
    webapp_access: WebAppAccessQueryService
    web_authentication: WebAuthenticationService
    web_app_runtime: WebAppRuntimeQueryService
    explore_banner_queries: ExploreBannerQueryService
    schema_definitions: SchemaDefinitionService
    setup: SetupService
    versions: VersionService
    feature_queries: FeatureQueryService
    file_scans: FileScanServices
    file_grants: FileGrantService
    files: FileService
    human_input_webhooks: IMWebhookIngressService
    human_input_inbox: IMInboxProcessor
    human_input_channels: WorkspaceChannels
    human_input_forms: HumanInputForms
    human_input_commands: HumanInputCommands
    human_input_contacts: HumanInputContacts
    human_input_file_uploads: HumanInputFileUploadService
    human_input_v2_file_uploads: HumanInputV2FileUploadService
    message_feedbacks: MessageFeedbackService
    message_queries: MessageQueryService
    message_file_previews: MessageFilePreviewService
    message_suggested_questions: MessageSuggestedQuestions
    message_more_like_this: MessageMoreLikeThisService
    plugin_file_uploads: PluginFileUploadService
    tool_file_downloads: ToolFileDownloadService
    upload_file_delivery: UploadFileDeliveryService
    oauth_server: OAuthServerService
    oauth_device: OAuthDeviceApplicationService
    init_validation: InitValidationService
    installed_apps: InstalledAppServices
    notifications: NotificationService
    network_access_groups: NetworkAccessGroupService
    step_by_step_tour: StepByStepTourService
    recommended_app_queries: RecommendedAppQueryService
    recommended_app_packages: RecommendedAppPackageService
    input_file_limits: Callable[[int], dict[str, int]]
    upload_limits: Callable[[str], dict[str, int]]
    remote_files: RemoteFileService
    saved_messages: SavedMessageService
    app_tasks: AppTaskControlService
    openapi_runs: OpenApiRunService
    explore_tasks: ExploreTasks
    run_jobs: RunJobService
    file_transfers: FileTransferService
    trial_apps: TrialAppServices
    workflow_run_archives: WorkflowRunArchiveService
    workflow_collaboration: WorkflowCollaborationService
    workflow_versions: WorkflowVersions
    workflow_runs: WorkflowRunService
    workflow_events: WorkflowEventService
    workflow_run_reader: RunReader
    workflow_output_inspector: NodeOutputInspectorService
    workspaces: WorkspaceServices
    triggers: TriggerServices
    webhook_requests: WebhookRequestService
    workflow_app_logs: WorkflowAppLogQueryService
    workflow_log_exports: LogExportTaskService[WorkflowLogExportFilters]
    workflow_debug: WorkflowDebug
    workflow_drafts: WorkflowDraftService
    workflow_publication: WorkflowPublicationService
    workflow_comments: WorkflowCommentService
    file_requests: FileRequestService
    inner_admission: InnerApiAdmission
    inner_mail: InnerMailService
    web_passport: WebPassportService
    web_identity: WebIdentityService
    web_login_handoff: WebLoginHandoffService
    console_login: ConsoleLoginHandoff
    connection_selections: ConnectionSelectionService
    end_user_connection_execution: ConnectionExecutionService
    end_user_connection_runtime: ConnectionRuntimeService
    web_migration: WebMigrationService
    end_user_connections: ConnectionService
    end_user_connection_oauth: OAuthConnectionService
    end_user_connection_preflight: ConnectionPreflightService
    tags: TagApplicationService
    tracing: TracingServices
    external_agents: ExternalAgentServices


def _build_oauth_server_service(
    *,
    database_client: sessionmaker[Session],
    redis: RedisClientWrapper,
) -> OAuthServerService:
    return OAuthServerService(
        repository=SQLAlchemyOAuthServerRepository(session_factory=database_client),
        tokens=RedisOAuthServerTokenRepository(redis=redis),
        access_token_expires_in=OAUTH_ACCESS_TOKEN_EXPIRES_IN,
    )


def _build_oauth_device_service(
    *,
    database_client: sessionmaker[Session],
    redis: RedisClientWrapper,
    accounts: OAuthDeviceAccountQuery,
    workspaces: DeviceWorkspaceQuery,
) -> OAuthDeviceApplicationService:
    token_repository = SQLAlchemyOAuthDeviceTokenRepository(session_factory=database_client, redis=redis)
    return OAuthDeviceApplicationService(
        store=DeviceFlowRedis(redis),
        accounts=accounts,
        workspaces=workspaces,
        tokens=OAuthDeviceTokenIssuanceGateway(
            tokens=token_repository,
            ttl_policy=EnvironmentOAuthDeviceTokenTTLPolicy(),
        ),
        sso=EnterpriseOAuthDeviceSSOGateway(
            redis=redis,
            enterprise_service=EnterpriseService(),
        ),
        external_approval_limiter=RedisExternalApprovalLimiter(redis=redis),
        settings=DifyConfigOAuthDeviceSettings(),
    )


def _collect_agent_workspaces(*, tenant_id: str, agent_workspace_ids: tuple[str, ...]) -> None:
    """Enqueue physical collection of committed RETIRED Agent workspaces of a tenant."""
    enqueue_agent_resource_collection(tenant_id=tenant_id, workspace_ids=agent_workspace_ids)


def _get_annotation_import_quota(*, tenant_id: str) -> AnnotationImportQuota | None:
    if dify_config.DEPLOYMENT_EDITION != DeploymentEdition.CLOUD:
        return None
    quota = FeatureService.get_features(tenant_id, exclude_vector_space=True).annotation_quota_limit
    return AnnotationImportQuota(limit=quota.limit, size=quota.size)


def build_application_services(
    *,
    database_client: sessionmaker[Session],
    deployment_edition: DeploymentEdition,
    initialization_password: str,
    redis: RedisClientWrapper,
) -> ApplicationServices:
    app_tasks = AppTaskControlService(redis_client=redis)
    app_definition_repository = AppDefinitionQueryRepository(session_factory=database_client)
    resource_access_tokens = build_resource_access_token_service(database_client=database_client)
    plugin_catalog = build_plugin_catalog(redis)
    app_definitions = build_app_definitions(
        database_client=database_client, definitions=app_definition_repository, content=plugin_catalog.content
    )
    webapp_auth_enabled = SystemFeatureService.is_webapp_auth_enabled(deployment_edition=deployment_edition)
    webapp_access_repository = WebAppAccessQueryRepository(session_factory=database_client)
    webapp_access = build_webapp_access(
        webapp_access_repository=webapp_access_repository, webapp_auth_enabled=webapp_auth_enabled
    )
    app_preview_repository = AppPreviewQueryRepository(session_factory=database_client)
    feature_gateway = FeatureServiceGateway()
    accounts = SQLAlchemyAccountRepository(session_factory=database_client)
    integrations = SQLAlchemyAccountIntegrationRepository(session_factory=database_client)
    trial_app_enabled = SystemFeatureService.is_trial_app_enabled()
    trial_apps = TrialAppRepository(session_factory=database_client)
    database_catalog = DatabaseRecommendedAppCatalogRepository(session_factory=database_client, redis=redis)
    builtin_catalog = BuiltinRecommendedAppCatalogGateway()
    remote_catalog = RemoteRecommendedAppCatalogGateway()
    recommended_app_catalog = RecommendedAppCatalogRouter(
        remote=remote_catalog,
        database=database_catalog,
        builtin=builtin_catalog,
    )
    workspace_repository = WorkspaceRepository(session_factory=database_client)
    inner_api = build_inner_api_services(database_client=database_client, workspaces=workspace_repository)
    invitation_tokens = RedisInvitationTokenStore(redis=redis)
    workspace_members, workspace_provisioning = build_workspace_membership_services(
        workspaces=workspace_repository,
        accounts=accounts,
        invitation_tokens=invitation_tokens,
        redis=redis,
    )
    recommended_app_queries = RecommendedAppQueryService(
        catalog=recommended_app_catalog,
        trial_apps=trial_apps,
        trial_enabled=trial_app_enabled,
    )
    agent_roster_repository = SQLAlchemyAgentRosterRepository(session_factory=database_client)
    skill_reads = build_skill_reads(database_client=database_client)
    skill_writes = build_skill_writes(database_client=database_client, reads=skill_reads)
    workspace_skills = build_workspace_skill_reader(database_client=database_client)
    agent_package_exporter = RosterAgentPackageExporter(
        storage_backend=storage, store=agent_roster_repository, workspace_skills=workspace_skills
    )
    recommended_app_packages = RecommendedAppPackageService(sources=database_catalog, exporter=agent_package_exporter)
    dataset_dependencies = build_dataset_dependencies(
        database_client=database_client,
        workspace_roles=workspace_repository,
    )
    credential_queries = CredentialQueryRepository(session_factory=database_client)
    datasource_credentials = build_data_source_credentials(database_client=database_client)
    data_sources = build_data_source_services(
        can_authorize_credentials=DatasourceCredentialManagementAccess(workspace_repository.active_member_role),
        database_client=database_client,
        dataset_access=dataset_dependencies.access,
        datasets=dataset_dependencies.datasets,
        documents=dataset_dependencies.documents,
        credentials=datasource_credentials,
        queries=credential_queries,
    )
    oauth_server = _build_oauth_server_service(database_client=database_client, redis=redis)
    console_apps = ConsoleAppRepository(session_factory=database_client)
    agent_app_repository = build_agent_app_repository(database_client=database_client)
    file_grant_repository = FileGrantRepository(session_factory=database_client)
    rbac = build_rbac_services(
        workspaces=workspace_repository,
        workspace_members=workspace_members,
        apps=console_apps,
        datasets=dataset_dependencies.datasets,
    )
    tracing = build_tracing_services(database_client=database_client)
    tracing_configs = AppTracingConfigService(
        configs=SQLAlchemyAppTracingConfigRepository(session_factory=database_client),
        provider=tracing.provider_configs,
    )
    messages = MessageRepository(session_factory=database_client)
    app_sites = build_app_sites(database_client=database_client)
    apps = build_app_services(
        messages=messages,
        webapp_access=webapp_access,
        definitions=app_definition_repository,
        database_client=database_client,
        oauth=oauth_server,
        recommended_packages=recommended_app_packages,
        agent_packages=agent_package_exporter,
        workspace_skills=workspace_skills,
        agent_repository=agent_app_repository,
        repository=console_apps,
        rbac_members=rbac.members,
        tracing_configs=tracing_configs,
    )
    tag_repository = TagRepository(session_factory=database_client)
    tags = TagApplicationService(tags=tag_repository)
    file_service = build_file_service(session_factory=database_client)
    knowledge_fs = build_knowledge_fs_services(database_client=database_client, files=file_service)
    knowledge_agent_policy = build_knowledge_agent_policy(database_client=database_client)
    authorization_server = build_authorization_server_services(
        database_client=database_client,
        redis=redis,
        knowledge_policy=knowledge_agent_policy,
        workspaces=workspace_repository,
    )
    agent_resource_store = AgentResourceCollectionRepository(session_factory=database_client)
    workflow_agent_retirement = build_workflow_agent_retirement_service(store=agent_resource_store)
    knowledge = build_knowledge_services(
        database_client=database_client,
        files=file_service,
        dataset_access=dataset_dependencies.access,
        datasets=dataset_dependencies.datasets,
        documents=dataset_dependencies.documents,
        actor_credentials=datasource_credentials.actor,
        stored_credentials=datasource_credentials.stored,
        credential_queries=credential_queries,
        website_sources=data_sources.website_sources,
        redis=redis,
        tags=tags,
        rbac_members=rbac.members,
        workspaces=workspace_repository,
        subscription_limits=FeatureService.has_knowledge_subscription_limits(deployment_edition=deployment_edition),
        retire_workflow_agents=workflow_agent_retirement.retire_unowned,
    )
    app_generation = AppGenerateService(knowledge_retrieval=knowledge.retrieval)
    app_mcp_servers, app_mcp_runtime = build_app_mcp(database_client, app_generation)
    app_scoped_end_users = build_app_scoped_end_users(database_client=database_client)
    remote_file_service = build_remote_file_service(files=file_service)
    passwords = DefaultAccountPasswordHasher()
    admission = build_web_admission(
        database_client=database_client,
        accounts=accounts,
        access=webapp_access,
        redis=redis,
    )
    web_app_sessions = PassportWebAppSessionGateway(
        sessions=webapp_access_repository,
        app_access=webapp_access,
        identities=admission.identities,
    )
    web_authentication_tokens = TokenManagerWebAuthenticationGateway(
        reset_password_rate_limiter=RateLimiter(
            prefix=FORGOT_PASSWORD_SEND_RATE_LIMIT_PREFIX,
            max_attempts=FORGOT_PASSWORD_SEND_RATE_LIMIT_MAX_ATTEMPTS,
            time_window=FORGOT_PASSWORD_SEND_RATE_LIMIT_WINDOW_SECONDS,
            redis_client=redis,
        ),
        access_token_expire_minutes=dify_config.ACCESS_TOKEN_EXPIRE_MINUTES,
        identities=admission.identities,
    )
    invitation_gateway = WorkspaceInvitationGateway(tokens=invitation_tokens, redis=redis)
    activation_accounts = SQLAlchemyAccountActivationRepository(session_factory=database_client)
    workflow_node_execution_repository = WorkflowRepositoryFactory.create_api_workflow_node_execution_repository(
        session_maker=database_client
    )
    run_services = build_workflow_runs(
        sessions=database_client, nodes=workflow_node_execution_repository, resources=rbac.queries
    )
    workflow_run_query_repository = WorkflowRepositoryFactory.create_api_workflow_run_repository(
        session_maker=database_client
    )
    workflow_service = WorkflowService(session_maker=database_client)
    workflow_drafts = build_workflow_drafts(
        database_client=database_client, redis=redis, retirement=workflow_agent_retirement
    )
    account_services = build_account_services(
        database_client=database_client,
        deployment_edition=deployment_edition,
        redis=redis,
        accounts=accounts,
        integrations=integrations,
        workspace_repository=workspace_repository,
        workspace_provisioning=workspace_provisioning,
        passwords=passwords,
        invitation_tokens=invitation_tokens,
        activation_accounts=activation_accounts,
        invitation_quotas=invitation_gateway,
    )
    trigger_subscriptions = TriggerSubscriptionRepository(session_factory=database_client)
    trigger_providers = PluginTriggerProviderLoader(client=PluginTriggerClient())
    triggers = build_trigger_services(
        accounts=accounts,
        knowledge_retrieval=knowledge.retrieval,
        database_client=database_client,
        redis=redis,
        credentials=credential_queries,
        subscriptions=trigger_subscriptions,
        provider_loader=trigger_providers,
        workflow_queries=app_definition_repository,
        mark_rate_limited=apps.trigger_status.mark_tenant_triggers_rate_limited,
        trigger_end_users=AppScopedTriggerEndUsers(end_users=app_scoped_end_users.commands),
    )
    workspace_services = build_workspace_services(
        database_client=database_client,
        workspaces=workspace_repository,
        accounts=accounts,
        files=file_service,
        redis=redis,
        members=workspace_members,
        provisioning=workspace_provisioning,
        registration=account_services.lifecycle,
        invitation_gateway=invitation_gateway,
        credentials=credential_queries,
        trigger_subscriptions=trigger_subscriptions,
        trigger_builders=triggers.builders,
        trigger_providers=trigger_providers,
    )
    setup, init_validation = build_installation_services(
        database_client=database_client,
        accounts=account_services.lifecycle,
        workspaces=workspace_services.provisioning,
        redis=redis,
        setup_required=SystemFeatureService.requires_setup(deployment_edition=deployment_edition),
        initialization_password=initialization_password,
    )
    conversations = ConversationRepository(session_factory=database_client)
    conversation_names = ConversationNameService(
        conversations=conversations,
        generate_name=DefaultModelConversationNameGenerator(trace_scopes=tracing.scopes),
    )
    conversation_commands = ConversationCommandService(
        conversations=conversations,
        enqueue_delete_cleanup=ConversationService.enqueue_delete_cleanup,
        collect_agent_workspaces=_collect_agent_workspaces,
    )
    message_files = MessageFileResolver()
    conversation_queries = ConversationQueryService(
        conversations=conversations, restore_inputs=restore_input_files, files=message_files
    )
    conversation_variables = ConversationVariableRepository(session_factory=database_client)
    annotations = AnnotationRepository(session_factory=database_client)
    workflow_comment_repository = WorkflowCommentRepository(session_factory=database_client)
    suggested_questions = SuggestedQuestionsQuery(session_factory=database_client, repository=messages)
    end_user_connections = build_end_user_connections(database_client=database_client)
    end_user_connection_oauth = build_end_user_connection_oauth(database_client=database_client)
    end_user_connection_preflight = build_end_user_connection_preflight(
        database_client=database_client, connections=end_user_connections
    )
    explore_generation = AppGenerateServiceRuntime(session_factory=database_client, app_generation=app_generation)
    installed_apps = build_installed_app_services(
        runtime=explore_generation,
        conversation_queries=conversation_queries,
        conversation_names=conversation_names,
        conversation_commands=conversation_commands,
        app_definitions=app_definitions,
        database_client=database_client,
        webapp_access=webapp_access,
        get_workspace_role=workspace_repository.get_account_role,
        webapp_auth_enabled=webapp_auth_enabled,
    )
    workflow_app_logs = WorkflowAppLogQueryService(
        logs=WorkflowAppLogQueryRepository(
            session_factory=database_client,
            include_evaluation=dify_config.ENABLE_EVALUATION,
        ),
    )
    agent_observability, agent_log_commands = build_agent_observability(database_client=database_client)
    personal_access_tokens = build_personal_access_token_service(
        database_client=database_client, apps=apps.console, datasets=knowledge.datasets
    )
    retention = build_retention_services(
        database_client=database_client,
        redis=redis,
        resources=rbac.queries,
        apps=console_apps,
        conversations=conversations,
        queries=conversation_queries,
        workflow_logs=workflow_app_logs,
        agent_logs=agent_observability,
    )

    external_agents = build_external_agent_services(
        sessions=database_client, workspaces=workspace_repository, rbac=rbac, tracing=tracing, files=file_service
    )
    workflow_composer = build_workflow_composer(database_client=database_client, retirement=workflow_agent_retirement)

    web_app_runtime = build_web_app_runtime(
        definitions=app_definition_repository,
        files=file_service,
        features=feature_gateway,
        deployment_edition=deployment_edition,
    )
    human_input_forms, human_input_commands = build_human_input_forms(
        database_client, app_definition_repository, web_app_runtime, redis
    )
    agent_apps = build_agent_app_services(
        database_client=database_client,
        rbac_members=rbac.members,
        apps=agent_app_repository,
        roster=agent_roster_repository,
        config_files=file_grant_repository,
        workspace_skills=workspace_skills,
    )
    uploads_v1, uploads_v2 = build_form_uploads(
        sessions=database_client,
        forms=human_input_commands.frozen.transactions,
        runs=run_services.reader,
        files=file_service,
        remote_files=remote_file_service,
    )
    webhooks, inbox = build_human_input_webhooks(database_client, human_input_commands.frozen)
    snippet_console, snippets, snippet_generation = build_snippets(
        sessions=database_client,
        nodes=workflow_node_execution_repository,
        tags=tags,
        accounts=account_services.identity,
        redis=redis,
        workflows=workflow_service,
        retrieval=knowledge.retrieval,
        tasks=app_tasks,
    )
    return ApplicationServices(
        human_input_webhooks=webhooks,
        skill_reads=skill_reads,
        skill_writes=skill_writes,
        skill_assistant=build_skill_assistant(writes=skill_writes),
        evaluations=build_evaluations(database_client=database_client, apps=console_apps),
        human_input_inbox=inbox,
        consumer=build_consumer_service(
            database_client=database_client,
            access=installed_apps.access,
            shared_apps_enabled=webapp_auth_enabled,
            management=end_user_connections,
            identities=admission.identities,
            tokens=admission.tokens,
        ),
        moderation=build_moderation_service(database_client=database_client),
        annotation_commands=AnnotationCommandService(
            annotations=annotations,
            add_index=add_annotation_to_index_task.delay,
            update_index=update_annotation_to_index_task.delay,
            delete_index=delete_annotation_index_task.delay,
        ),
        annotation_queries=annotations,
        annotation_imports=AnnotationImportService(
            apps=annotations,
            jobs=RedisAnnotationImportJobRepository(redis=redis),
            publish=batch_import_annotations_task.delay,
            quota=_get_annotation_import_quota,
            limits=AnnotationImportLimits(
                min_records=dify_config.ANNOTATION_IMPORT_MIN_RECORDS,
                max_records=dify_config.ANNOTATION_IMPORT_MAX_RECORDS,
                requests_per_minute=dify_config.ANNOTATION_IMPORT_RATE_LIMIT_PER_MINUTE,
                requests_per_hour=dify_config.ANNOTATION_IMPORT_RATE_LIMIT_PER_HOUR,
                max_concurrent=dify_config.ANNOTATION_IMPORT_MAX_CONCURRENT,
            ),
        ),
        annotation_reply=AnnotationReplyService(
            apps=annotations,
            jobs=RedisAnnotationReplyJobRepository(redis=redis),
            enable_task=enable_annotation_reply_task.delay,
            disable_task=disable_annotation_reply_task.delay,
        ),
        rbac=rbac,
        conversation_names=conversation_names,
        conversation_commands=conversation_commands,
        conversation_queries=conversation_queries,
        conversation_log_exports=retention.conversations,
        log_export_command=retention.command,
        log_export_access=retention.access,
        log_export_preferences=retention.preferences,
        log_export_email_notifications=retention.email,
        log_export_email_repository=retention.recipients,
        log_export_results=retention.results,
        accounts=account_services,
        apps=apps,
        credential_queries=credential_queries,
        tool_providers=build_tool_providers(database_client),
        workflow_tools=build_workflow_tools(database_client),
        api_tools=partial(build_api_tools, database_client),
        mcp_providers=MCPProviderService(
            providers=MCPProviders(database_client),
            remote=MCPRemote(),
            forwarding_enabled=FeatureService.is_mcp_identity_forwarding_enabled,
            callback_url=f"{dify_config.CONSOLE_WEB_URL}/oauth-callback",
        ),
        builtin_tools=build_builtin_tools(database_client=database_client, queries=credential_queries, redis=redis),
        agent_file_requests=inner_api.agent_files,
        agent_llm=build_agent_llm_inner_service(apps=app_definition_repository),
        agent_tools=build_agent_tool_inner_service(
            apps=app_definition_repository,
            database_client=database_client,
            knowledge_retrieval=knowledge.retrieval,
        ),
        agent_sandbox_usage=build_agent_sandbox_usage_service(database_client=database_client),
        plugin_bridge=build_plugin_bridge(
            database_client=database_client,
            admission=inner_api.admission,
            files=inner_api.files,
            providers=data_sources.providers,
        ),
        plugin_catalog=plugin_catalog,
        plugins=build_plugin_management(database_client, plugin_catalog),
        plugin_apps=PluginAppInvocationService(
            parameter_limits=app_parameter_limits,
            session_factory=database_client,
            execution_driver=WorkflowRunAgg.run,
            end_users=app_scoped_end_users.commands,
            knowledge_retrieval=knowledge.retrieval,
        ),
        plugin_nodes=PluginNodeInvocationService(
            workflow=workflow_service,
            knowledge_retrieval=knowledge.retrieval,
        ),
        plugin_tools=PluginToolInvocationService(
            session_factory=database_client,
            execution_driver=WorkflowRunAgg.run,
            knowledge_retrieval=knowledge.retrieval,
        ),
        snippet_console=snippet_console,
        snippets=snippets,
        snippet_generation=snippet_generation,
        draft_variables=build_draft_variable_services(
            database_client=database_client,
            app_owners=console_apps,
            definition_apps=console_apps,
            node_executions=workflow_node_execution_repository,
            storage=storage,
        ),
        app_generation=app_generation,
        workflow_composer=workflow_composer,
        runtime_credentials=build_runtime_credentials(credential_queries),
        model_catalog=build_model_catalog(database_client, credential_queries, redis),
        model_settings=build_model_settings(database_client, credential_queries),
        workflow_test_credentials=build_workflow_test_credentials(
            definitions=app_definition_repository, queries=credential_queries
        ),
        agent_apps=agent_apps,
        console_generation=build_console_generation(
            database_client=database_client,
            engine=app_generation,
            tasks=app_tasks,
            admission=apps.admission,
            agents=agent_apps.access,
        ),
        instructions=build_instructions(database_client),
        agent_resource_collection=build_agent_resource_collection_service(store=agent_resource_store),
        workflow_agent_retirement=workflow_agent_retirement,
        agent_versions=build_agent_version_service(database_client=database_client),
        agent_difyctl_pat=build_agent_difyctl_pat_service(
            database_client=database_client,
            personal_access_tokens=personal_access_tokens,
        ),
        agent_observability=agent_observability,
        agent_log_commands=agent_log_commands,
        agent_log_exports=retention.agents,
        advanced_prompt_templates=AdvancedPromptTemplateService(),
        app_definitions=app_definitions,
        app_mcp_servers=app_mcp_servers,
        app_mcp_runtime=app_mcp_runtime,
        app_preview_details=AppPreviewDetailsRuntime(details=app_preview_repository),
        app_previews=AppPreviewQueryService(
            apps=app_preview_repository,
            is_previewable=recommended_app_queries.is_previewable,
            redact_agent_composer=redact_published_agent_composer,
        ),
        app_settings=build_app_settings(console=apps.console, repository=console_apps, sites=app_sites),
        app_sites=app_sites,
        conversation_variables=conversation_variables,
        conversation_variable_commands=build_conversation_variable_commands(variables=conversation_variables),
        app_api_keys=build_app_api_key_service(database_client=database_client),
        dataset_api_keys=build_dataset_api_key_service(
            database_client=database_client,
            dataset_access=dataset_dependencies.access,
        ),
        resource_access_tokens=resource_access_tokens,
        service_api=build_service_api_services(definitions=app_definition_repository, grants=resource_access_tokens),
        personal_access_tokens=personal_access_tokens,
        openapi_admission=OpenApiAdmission(apps=app_definition_repository, workspaces=workspace_repository.get),
        openapi_authentication=OpenApiAuthentication(
            personal=personal_access_tokens.authenticate,
            resource=resource_access_tokens.authenticate,
            oauth=authorization_server.verifier,
        ),
        openapi_executions=OpenApiExecutionService(
            runs=lambda: WorkflowRepositoryFactory.create_api_workflow_run_repository(database_client),
        ),
        app_statistics=build_app_statistics(
            database_client=database_client,
            admission=apps.admission,
            accounts=accounts,
            workflows=workflow_run_query_repository,
        ),
        app_tracing_configs=tracing_configs,
        agent_tracing_configs=AgentTracingConfigService(
            owners=agent_app_repository,
            settings=apps.console,
            configs=tracing_configs,
        ),
        billing_portal=BillingPortalService(
            accounts=accounts,
            get_subscription=BillingService.get_subscription,
            get_invoices=BillingService.get_invoices,
        ),
        compliance_downloads=ComplianceDownloadService(
            fetch_link=BillingService.get_compliance_download_link,
            rate_limiter=RateLimiter(
                prefix="compliance_download_rate_limiter",
                max_attempts=4,
                time_window=60,
                redis_client=redis,
            ),
        ),
        data_sources=data_sources,
        knowledge=knowledge,
        knowledge_fs=knowledge_fs,
        knowledge_agent=build_knowledge_agent_services(
            database_client=database_client,
            policy=knowledge_agent_policy,
            accounts=accounts,
            roles=workspace_repository,
            authorization_server=authorization_server,
            document_detail=knowledge_fs.document_detail,
            documents=knowledge_fs.documents,
            tidy=knowledge_fs.tidy,
        ),
        authorization_server=authorization_server,
        app_scoped_end_users=app_scoped_end_users,
        webapp_access=webapp_access,
        web_authentication=WebAuthenticationService(
            accounts=accounts,
            passwords=passwords,
            tokens=web_authentication_tokens,
            security=AccountWebAuthenticationSecurityGateway(
                password_security=RedisForgotPasswordSecurityGateway(
                    redis=redis,
                    email_send_ip_limit_per_minute=dify_config.EMAIL_SEND_IP_LIMIT_PER_MINUTE,
                    verification_lockout_duration=dify_config.FORGOT_PASSWORD_LOCKOUT_DURATION,
                ),
                login_security=RedisConsoleAuthSecurityGateway(redis=redis),
            ),
            app_access=webapp_access,
            app_sessions=web_app_sessions,
            audit=LoggingWebAuthenticationAuditGateway(logger=logging.getLogger("controllers.web.login")),
            private_app_access_enabled=webapp_auth_enabled,
        ),
        installed_apps=installed_apps,
        web_app_runtime=web_app_runtime,
        human_input_forms=human_input_forms,
        human_input_commands=human_input_commands,
        explore_banner_queries=ExploreBannerQueryService(
            banners=ExploreBannerQueryRepository(session_factory=database_client),
            enabled=SystemFeatureService.is_explore_banner_enabled(),
        ),
        schema_definitions=SchemaDefinitionService(source_factory=SchemaManager),
        setup=setup,
        versions=build_version_service(),
        feature_queries=build_feature_queries(feature_gateway),
        file_scans=build_file_scans(database_client),
        file_grants=build_file_grant_service(
            database_client=database_client, repository=file_grant_repository, files=file_service
        ),
        files=file_service,
        human_input_channels=build_human_input_channels(database_client),
        human_input_contacts=build_human_input_contacts(database_client),
        input_file_limits=input_file_limits,
        upload_limits=upload_limits,
        human_input_file_uploads=uploads_v1,
        human_input_v2_file_uploads=uploads_v2,
        message_feedbacks=build_message_feedback(repository=messages),
        message_queries=MessageQueryService(
            messages=messages,
            files=message_files,
            extra_contents=ExecutionExtraContentReader(
                repository=SQLAlchemyExecutionExtraContentRepository(session_maker=database_client),
                session_factory=database_client,
            ),
        ),
        message_file_previews=MessageFilePreviewService(
            files=MessageFilePreviewQueryRepository(session_factory=database_client),
            storage=storage,
        ),
        message_more_like_this=MessageMoreLikeThisService(
            repository=messages,
            generator=MessageMoreLikeThisGenerator(
                session_factory=database_client,
                knowledge_retrieval=knowledge.retrieval,
            ),
        ),
        message_suggested_questions=MessageSuggestedQuestionsService(
            queries=suggested_questions,
            generator=SuggestedQuestionsGenerator(trace_scopes=tracing.scopes),
        ),
        plugin_file_uploads=build_plugin_file_uploads(database_client),
        tool_file_downloads=build_tool_file_downloads(file_grant_repository),
        upload_file_delivery=build_upload_file_delivery(database_client, access=external_agents.test_file_access),
        oauth_server=oauth_server,
        oauth_device=_build_oauth_device_service(
            database_client=database_client,
            redis=redis,
            accounts=accounts,
            workspaces=workspace_repository,
        ),
        init_validation=init_validation,
        notifications=NotificationService(
            notifications=BillingNotificationGateway(),
        ),
        network_access_groups=NetworkAccessGroupService(
            control_plane=NetworkAccessGroupGateway(),
            apps=SQLAlchemyNetworkAccessGroupAppRepository(session_factory=database_client),
            memberships=workspace_repository,
            entitlement=BillingNetworkAccessGroupEntitlementGateway(),
            rbac_enabled=lambda: dify_config.RBAC_ENABLED,
        ),
        step_by_step_tour=StepByStepTourService(
            accounts=accounts,
            states=SQLAlchemyStepByStepTourStateRepository(session_factory=database_client),
            enabled=dify_config.ENABLE_STEP_BY_STEP_TOUR,
            rollout_started_at=dify_config.STEP_BY_STEP_TOUR_ROLLOUT_STARTED_AT,
            require_workspace_creation=SystemFeatureService.requires_first_workspace_activation(
                deployment_edition=deployment_edition
            ),
        ),
        recommended_app_queries=recommended_app_queries,
        recommended_app_packages=recommended_app_packages,
        remote_files=remote_file_service,
        saved_messages=SavedMessageService(
            saved_messages=SQLAlchemySavedMessageRepository(session_factory=database_client),
        ),
        app_tasks=app_tasks,
        openapi_runs=OpenApiRunService(
            runtime=OpenApiGenerationRuntime(
                sessions=database_client, accounts=account_services.identity, generation=app_generation
            ),
            audit=emit_app_run,
        ),
        explore_tasks=ExploreTasks(tasks=app_tasks),
        run_jobs=RunJobService(
            store=RedisRunJobStore(redis_client=redis, job_ttl_seconds=dify_config.RUN_JOB_TTL_SECONDS),
            results=SQLAlchemyRunResultReader(session_factory=database_client),
            tasks=app_tasks,
            run_time_limit=timedelta(seconds=dify_config.WORKFLOW_MAX_EXECUTION_TIME),
            paused_job_life=timedelta(seconds=dify_config.HUMAN_INPUT_GLOBAL_TIMEOUT_SECONDS),
        ),
        file_transfers=build_file_transfer_service(database_client=database_client),
        trial_apps=build_trial_app_services(
            audio=apps.audio,
            trial_apps=trial_apps,
            runtime=explore_generation,
        ),
        workflow_run_archives=retention.archives,
        workflow_collaboration=build_workflow_collaboration(
            identity=account_services.identity, apps=console_apps, redis=redis, avatars=account_services.avatar
        ),
        workflow_versions=build_workflow_versions(
            database_client, workflow_run_query_repository, workflow_agent_retirement
        ),
        public_generation=build_public_generation(
            sessions=database_client, generation=app_generation, tasks=app_tasks, runs=run_services.reader
        ),
        workflow_runs=run_services.history,
        workflow_events=run_services.events,
        workflow_run_reader=run_services.reader,
        workflow_output_inspector=run_services.inspector,
        workspaces=workspace_services,
        triggers=triggers,
        webhook_requests=build_webhook_requests(triggers),
        workflow_app_logs=workflow_app_logs,
        workflow_log_exports=retention.workflows,
        workflow_drafts=workflow_drafts,
        workflow_publication=build_workflow_publication(
            database_client=database_client, workflows=workflow_service, drafts=workflow_drafts, members=rbac.members
        ),
        workflow_debug=build_workflow_debug(
            sessions=database_client,
            generation=app_generation,
            retrieval=knowledge.retrieval,
            admission=apps.admission,
            tasks=app_tasks,
            triggers=triggers.debug,
        ),
        workflow_comments=WorkflowCommentService(
            threads=workflow_comment_repository,
            queries=workflow_comment_repository,
            notifier=CeleryWorkflowCommentMentionNotifier(),
            console_web_url=dify_config.CONSOLE_WEB_URL,
            now=naive_utc_now,
        ),
        file_requests=inner_api.files,
        inner_admission=inner_api.admission,
        inner_mail=InnerMailService(dispatch=enqueue_inner_mail),
        web_identity=admission.identities,
        web_login_handoff=admission.handoff,
        console_login=build_console_login_handoff(accounts=account_services, web=admission.handoff),
        connection_selections=build_end_user_connection_selections(database_client=database_client),
        end_user_connection_execution=ConnectionExecutionService(preflight=end_user_connection_preflight),
        end_user_connection_runtime=build_end_user_connection_runtime(
            database_client=database_client, connections=end_user_connections
        ),
        web_migration=build_web_migration(database_client=database_client, admission=admission, tasks=app_tasks),
        end_user_connections=end_user_connections,
        end_user_connection_preflight=end_user_connection_preflight,
        end_user_connection_oauth=end_user_connection_oauth,
        code_based_extensions=build_code_based_extension_service(),
        web_passport=admission.passports,
        api_based_extensions=APIBasedExtensionApplicationService(
            extensions=APIBasedExtensionRepository(session_factory=database_client),
            secrets=WorkspaceTokenCipher(),
            probe=APIBasedExtensionPingProbe(),
        ),
        tags=tags,
        tracing=tracing,
        external_agents=external_agents,
    )


def init_app(app: Flask) -> None:
    from core.moderation.base import AppModeration as AppModerationPort
    from extensions.application_services.app_moderation import AppModeration
    from extensions.application_services.tools import resolve_tool_credentials
    from extensions.ext_login import bind_account_loader, bind_account_only_loader

    app.extensions["knowledge_fs_node_dependencies"] = build_knowledge_fs_node_dependencies
    # The Agent Knowledge Base tool cannot run without KnowledgeFS, so keep it out of tool lists when disabled.
    if get_knowledge_fs_features().enabled:
        ToolManager.register_hardcoded_provider_class(KnowledgeFSProvider)
    ToolManager.configure_credential_resolver(resolve_tool_credentials)
    services = build_application_services(
        database_client=get_session_maker(),
        deployment_edition=dify_config.DEPLOYMENT_EDITION,
        initialization_password=dify_config.INIT_PASSWORD,
        redis=redis_client,
    )
    app.extensions[_EXTENSION_KEY] = services
    app_moderation: AppModerationPort = AppModeration()
    app.extensions["app_moderation"] = app_moderation
    bind_tracing(app, scopes=StoredPolicyTraceScopes(services.tracing.scopes), hooks=services.tracing.hooks)
    bind_account_loader(app, services.accounts.identity.load_user)
    bind_account_only_loader(app, services.accounts.identity.load_account)


def application_services() -> ApplicationServices:
    """Return the application services bound to the current Flask app."""
    return application_services_for(current_app)


def application_services_for(app: Flask) -> ApplicationServices:
    """Resolve the graph for an explicit app, including Socket.IO callbacks outside Flask requests."""
    return cast(ApplicationServices, app.extensions[_EXTENSION_KEY])

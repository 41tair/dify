"""Wire retention to the same scoped query services as the Console log pages."""

from dataclasses import dataclass
from functools import partial

from sqlalchemy.orm import Session, sessionmaker

from adapters.plugin_icons import plugin_icon_url
from configs import dify_config
from extensions.application_services.rbac import rbac_admission
from extensions.ext_mail import is_enabled as is_mail_enabled
from extensions.ext_redis import RedisClientWrapper
from repositories.app.console_repository import ConsoleAppRepository
from repositories.log_export_email_repository import LogExportEmailRepository
from repositories.workflow_app_log_query_repository import WorkflowAppLogQueryRepository
from repositories.workflow_run_archive_repository import WorkflowRunArchiveBundleQueryRepository
from services.agent.observability_contracts import AgentLogExportFilters, AgentObservability
from services.conversation_query_service import ConversationQueryService
from services.entities.conversation_entities import ConsoleConversationLogFilters
from services.feature_service import FeatureService
from services.rbac.resource_queries import ResourceQueryService
from services.retention.agent.log_export_csv import AgentLogCsvWriter
from services.retention.conversation.log_export_csv import ConversationLogCsvSource, ConversationLogCsvWriter
from services.retention.log_export_access import LogExportAccess
from services.retention.log_export_command import LogExportApps, LogExportCommandService
from services.retention.log_export_email import LogExportEmailNotifications
from services.retention.log_export_preferences import LogExportPreferences
from services.retention.log_export_results import ExportTarget, LogExportResultService
from services.retention.log_export_storage import open_log_export_csv, store_console_log_export_csv
from services.retention.log_export_task import (
    AgentLogExportTask,
    ConversationLogExportTask,
    LogExportKind,
    LogExportTask,
    LogExportTaskService,
    WorkflowLogExportTask,
    WriteLogExportCsv,
)
from services.retention.log_export_task_cache import RedisLogExportResults, RedisLogExportTasks
from services.retention.workflow_run.archive_download_adapters import (
    dispatch_workflow_run_archive_deletion_task,
    dispatch_workflow_run_archive_download_task,
    sign_workflow_run_archive_download_url,
)
from services.retention.workflow_run.archive_download_task_cache import WorkflowRunArchiveDownloadTaskCache
from services.retention.workflow_run.archive_log_service import WorkflowRunArchiveService
from services.retention.workflow_run.log_export_csv import WorkflowLogCsvWriter
from services.workflow_app_log_contracts import WorkflowLogExportFilters
from services.workflow_app_log_query_service import WorkflowAppLogQueryService
from tasks.log_export_tasks import dispatch_log_export_head
from tasks.mail_log_export_task import dispatch_log_export_email


def build_workflow_app_logs(
    database_client: sessionmaker[Session], apps: ConsoleAppRepository
) -> WorkflowAppLogQueryService:
    """Use the Console visibility reader for list, identity, export and saved result targets."""
    return WorkflowAppLogQueryService(
        logs=WorkflowAppLogQueryRepository(
            session_factory=database_client, include_evaluation=dify_config.ENABLE_EVALUATION
        ),
        get_app=apps.get_reference,
        icon_url=plugin_icon_url,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class RetentionServices:
    access: LogExportAccess
    conversations: LogExportTaskService[ConsoleConversationLogFilters]
    workflows: LogExportTaskService[WorkflowLogExportFilters]
    agents: LogExportTaskService[AgentLogExportFilters]
    command: LogExportCommandService
    results: LogExportResultService
    email: LogExportEmailNotifications
    recipients: LogExportEmailRepository
    preferences: LogExportPreferences
    archives: WorkflowRunArchiveService


def _tasks[T: ConsoleConversationLogFilters | WorkflowLogExportFilters | AgentLogExportFilters](
    redis: RedisClientWrapper, kind: LogExportKind, task_type: type[LogExportTask[T]], writer: WriteLogExportCsv[T]
) -> LogExportTaskService[T]:
    """Bind a kind's queue, CSV writer and existing storage prefix to the shared task lifecycle."""
    return LogExportTaskService(
        task_type=task_type,
        tasks=RedisLogExportTasks(redis=redis, task_type=task_type, export_kind=kind),
        dispatch=partial(dispatch_log_export_head, redis=redis),
        storage_prefix=f"{kind.value}-log-exports",
        store_csv=store_console_log_export_csv,
        write_csv=writer,
        open_csv=open_log_export_csv,
    )


def export_mail_available() -> bool:
    """Return whether the current deployment can send a Console download link."""
    return is_mail_enabled() and bool(dify_config.CONSOLE_WEB_URL)


def build_retention_services(
    *,
    database_client: sessionmaker[Session],
    redis: RedisClientWrapper,
    resources: ResourceQueryService,
    apps: LogExportApps,
    conversations: ConversationLogCsvSource,
    queries: ConversationQueryService,
    workflow_logs: WorkflowAppLogQueryService,
    agent_logs: AgentObservability,
) -> RetentionServices:
    """Build task owners and inject the same target readers into result recovery without opening sessions."""
    access = LogExportAccess(FeatureService.can_export_logs)
    conversation_csv = ConversationLogCsvWriter(logs=conversations)
    workflow_csv = WorkflowLogCsvWriter(logs=workflow_logs)
    agent_csv = AgentLogCsvWriter(logs=agent_logs)
    conversation_tasks = _tasks(
        redis, LogExportKind.CONVERSATION, ConversationLogExportTask, conversation_csv.write_csv
    )
    workflow_tasks = _tasks(redis, LogExportKind.WORKFLOW, WorkflowLogExportTask, workflow_csv.write_csv)
    agent_tasks = _tasks(redis, LogExportKind.AGENT, AgentLogExportTask, agent_csv.write_csv)
    email = LogExportEmailNotifications(redis=redis, dispatch=dispatch_log_export_email)
    return RetentionServices(
        access=access,
        conversations=conversation_tasks,
        workflows=workflow_tasks,
        agents=agent_tasks,
        command=LogExportCommandService(
            apps=apps,
            conversations=conversation_csv,
            write_workflow_csv=workflow_csv.write_scoped_csv,
            agents=agent_csv,
        ),
        results=LogExportResultService(
            index=RedisLogExportResults(redis=redis),
            access=access,
            admission=rbac_admission,
            resources=resources,
            targets={
                LogExportKind.CONVERSATION: ExportTarget(queries.get_log_export_scope, conversation_tasks),
                LogExportKind.WORKFLOW: ExportTarget(workflow_logs.get_log_scope, workflow_tasks),
                LogExportKind.AGENT: ExportTarget(agent_logs.get_log_export_target_name, agent_tasks),
            },
        ),
        email=email,
        preferences=LogExportPreferences(store=email, available=export_mail_available),
        recipients=LogExportEmailRepository(session_factory=database_client),
        archives=WorkflowRunArchiveService(
            bundles=WorkflowRunArchiveBundleQueryRepository(session_factory=database_client),
            tasks=WorkflowRunArchiveDownloadTaskCache(redis=redis),
            dispatcher=dispatch_workflow_run_archive_download_task,
            sign_download_url=sign_workflow_run_archive_download_url,
            deletion_dispatcher=dispatch_workflow_run_archive_deletion_task,
        ),
    )

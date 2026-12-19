"""Compose snippet persistence, transfers and workflow execution once per application."""

from sqlalchemy.orm import Session, sessionmaker

from adapters.snippet.cleanup import SnippetCleanup
from adapters.snippet.console import ConsoleExecution, ConsoleTransfers
from adapters.snippet.generation import SnippetGenerateService
from extensions.ext_redis import RedisClientWrapper
from extensions.ext_storage import storage
from repositories.api_workflow_node_execution_repository import DifyAPIWorkflowNodeExecutionRepository
from repositories.snippet.console import SnippetConsoleRepository
from repositories.snippet.store import SnippetRepository
from services.account.adapters import AccountIdentityGateway
from services.knowledge.retrieval.retrieval import KnowledgeRetriever
from services.snippet.application import SnippetApplication, TaskControl
from services.system_feature_service import SystemFeatureService
from services.tag_application_service import TagTargetQuery
from services.workflow_service import WorkflowService


def build_snippets(
    *,
    sessions: sessionmaker[Session],
    nodes: DifyAPIWorkflowNodeExecutionRepository,
    tags: TagTargetQuery,
    accounts: AccountIdentityGateway,
    redis: RedisClientWrapper,
    workflows: WorkflowService,
    retrieval: KnowledgeRetriever,
    tasks: TaskControl,
) -> tuple[SnippetApplication, SnippetRepository, SnippetGenerateService]:
    """Share the workflow and snippet adapters between Console and published evaluation without starting I/O."""
    snippets = SnippetRepository(session_maker=sessions, node_executions=nodes)
    generation = SnippetGenerateService(
        snippets=snippets, workflows=workflows, session_factory=sessions, knowledge_retrieval=retrieval
    )
    catalog = SnippetConsoleRepository(sessions, snippets, tags)
    application = SnippetApplication(
        catalog=catalog,
        versions=catalog,
        transfers=ConsoleTransfers(sessions, snippets, redis),
        execution=ConsoleExecution(sessions, snippets, accounts, generation),
        tasks=tasks,
        cleanup=SnippetCleanup(storage, SystemFeatureService.uses_snippet_archive_storage()),
    )
    return application, snippets, generation

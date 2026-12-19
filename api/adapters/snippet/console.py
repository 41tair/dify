"""Bridge admitted snippet IDs to generation and per-import DSL sessions."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from adapters.snippet.dsl import SnippetDslService
from adapters.snippet.generation import SnippetGenerateService
from adapters.workflow.node_registry import LATEST_VERSION, get_node_type_classes_mapping
from extensions.ext_redis import RedisClientWrapper
from machinery.context import RequestContext
from models.account import Account
from models.workflow import WorkflowNodeExecutionModel
from repositories.snippet.console import require_row
from repositories.snippet.store import SnippetRepository
from repositories.workflow.run_queries import detach_trace_owners
from runtime_contracts.generation import InvokeFrom
from services.account.adapters import AccountIdentityGateway
from services.errors.snippet import SnippetNotFoundError
from services.snippet.application import MissingDraftError, SnippetScope, Stream
from services.workflow.run_queries import WorkflowNodeExecutionTrace
from services.workflow_node_execution_trace_service import terminal_trace


@dataclass(frozen=True, slots=True)
class _Actor:
    id: str
    current_tenant_id: str


@dataclass(frozen=True, slots=True)
class ConsoleTransfers:
    sessions: sessionmaker[Session]
    snippets: SnippetRepository
    redis: RedisClientWrapper

    def export(self, scope: SnippetScope, *, include_secret: bool, workflow_id: str | None) -> tuple[str, str]:
        """Resolve the admitted snippet before export. Return its filename stem and rendered YAML."""
        row = require_row(self.snippets, scope)
        with self.sessions(expire_on_commit=False) as session:
            dsl = SnippetDslService(session, snippets=self.snippets, redis=self.redis)
            return row.name, dsl.export_snippet_dsl(row, include_secret=include_secret, workflow_id=workflow_id)

    def dependencies(self, scope: SnippetScope) -> dict[str, Any]:
        """Read the graph in its own short session before consulting plugin installations."""
        row = require_row(self.snippets, scope)
        with self.sessions() as session:
            service = SnippetDslService(session, snippets=self.snippets, redis=self.redis)
            return service.check_dependencies(row).model_dump(mode="json")

    def load(
        self,
        context: RequestContext,
        *,
        import_mode: str,
        yaml_content: str | None,
        yaml_url: str | None,
        snippet_id: str | None,
        name: str | None,
        description: str | None,
    ) -> dict[str, Any]:
        """Keep draft, graph, agent bindings and imported assets together in the import's transaction."""
        with self.sessions(expire_on_commit=False) as session:
            service = SnippetDslService(session, snippets=self.snippets.with_session(session), redis=self.redis)
            return service.import_snippet(
                account=_Actor(context.account_id, context.active_workspace_id),
                import_mode=import_mode,
                yaml_content=yaml_content,
                yaml_url=yaml_url,
                snippet_id=snippet_id,
                name=name,
                description=description,
            ).model_dump(mode="json")

    def confirm(self, context: RequestContext, import_id: str) -> dict[str, Any]:
        """Confirm pending content only for the original workspace and account."""
        with self.sessions(expire_on_commit=False) as session:
            service = SnippetDslService(session, snippets=self.snippets.with_session(session), redis=self.redis)
            return service.confirm_import(
                import_id=import_id, account=_Actor(context.account_id, context.active_workspace_id)
            ).model_dump(mode="json")


@dataclass(frozen=True, slots=True)
class ConsoleExecution:
    sessions: sessionmaker[Session]
    snippets: SnippetRepository
    accounts: AccountIdentityGateway
    generation: SnippetGenerateService

    def _account(self, scope: SnippetScope) -> Account:
        """Require a workspace-bound actor before invoking the ORM generation runtime."""
        account = self.accounts.get_account_by_id(scope.context.account_id, workspace_id=scope.tenant_id)
        if account is None or account.current_tenant_id != scope.tenant_id:
            raise SnippetNotFoundError
        return account

    def run(self, scope: SnippetScope, args: Mapping[str, Any]) -> Stream:
        """Start the admitted draft with debugger attribution after both lookups have closed."""
        return self.generation.generate(
            snippet=require_row(self.snippets, scope),
            user=self._account(scope),
            args=args,
            invoke_from=InvokeFrom.DEBUGGER,
            streaming=True,
        )

    def container(self, scope: SnippetScope, node_id: str, *, inputs: dict[str, Any] | None, iteration: bool) -> Stream:
        """Only expose validated container inputs to the chosen execution path."""
        generate = self.generation.generate_single_iteration if iteration else self.generation.generate_single_loop
        return generate(
            snippet=require_row(self.snippets, scope),
            user=self._account(scope),
            node_id=node_id,
            args={"inputs": inputs},
            streaming=True,
        )

    def _trace(self, execution: WorkflowNodeExecutionModel) -> WorkflowNodeExecutionTrace:
        """Detach actor fields from a single-node execution before returning its trace."""
        with self.sessions() as session:
            trace = terminal_trace(execution, session=session, keep_retry_history=True)
            return detach_trace_owners(trace)

    def debug(
        self,
        scope: SnippetScope,
        node_id: str,
        *,
        inputs: dict[str, Any],
        query: str,
        files: list[dict[str, Any]] | None,
    ) -> WorkflowNodeExecutionTrace:
        """Require a draft before resolving file references and executing a single node."""
        row = require_row(self.snippets, scope)
        workflow = self.snippets.get_draft_workflow(row)
        if workflow is None:
            raise MissingDraftError
        parsed = self.generation.parse_files(workflow, files)
        execution = self.generation.run_draft_node(
            snippet=row,
            draft_workflow=workflow,
            account=self._account(scope),
            node_id=node_id,
            query=query,
            user_inputs=inputs,
            files=parsed,
        )
        return self._trace(execution)

    def last(self, scope: SnippetScope, node_id: str) -> WorkflowNodeExecutionTrace | None:
        """Distinguish a missing draft from an existing draft with no previous execution."""
        row = require_row(self.snippets, scope)
        workflow = self.snippets.get_draft_workflow(row)
        if workflow is None:
            raise MissingDraftError
        execution = self.snippets.get_snippet_node_last_run(snippet=row, workflow=workflow, node_id=node_id)
        return self._trace(execution) if execution is not None else None

    def defaults(self) -> list[dict]:
        """
        Get default block configurations for all node types.

        :return: List of default configurations
        """
        default_block_configs: list[dict[str, Any]] = []
        for node_class_mapping in get_node_type_classes_mapping().values():
            node_class = node_class_mapping[LATEST_VERSION]
            default_config = node_class.get_default_config()
            if default_config:
                default_block_configs.append(dict(default_config))

        return default_block_configs

"""Validate, save, and assemble candidates for Workflow and Snippet Composer."""

from collections.abc import Callable
from dataclasses import asdict

from machinery.context import RequestContext
from models.agent_config_entities import AgentSoulConfig, DeclaredOutputConfig, effective_declared_outputs
from models.agent_soul_state import backfill_cli_tool_ids
from services.agent.app_composer import (
    ComposerKnowledgeAuthorization,
    ComposerWorkspaceTools,
    composer_validation_findings,
)
from services.agent.app_composer_store import AgentComposerConfigRejectedError
from services.agent.composer_candidates import previous_node_output_candidates, soul_candidates
from services.agent.composer_validator import ComposerConfigValidator
from services.agent.workflow_composer_store import (
    WorkflowAgentImpact,
    WorkflowComposerCreatedApp,
    WorkflowComposerState,
    WorkflowComposerStore,
    WorkflowComposerTarget,
)
from services.entities.agent_entities import (
    ComposerCandidatesResponse,
    ComposerSavePayload,
    ComposerSaveStrategy,
    ComposerVariant,
    WorkflowComposerCopyFromRosterPayload,
)
from services.entities.app_entities import AppCreationSettings, CreateAppParams

_PUBLISH_SAVE_STRATEGIES = frozenset(
    {
        ComposerSaveStrategy.SAVE_AS_NEW_VERSION,
        ComposerSaveStrategy.SAVE_AS_NEW_AGENT,
        ComposerSaveStrategy.SAVE_TO_ROSTER,
    }
)


class WorkflowComposer:
    """Operate on detached Composer state with tenant-scoped saves and reads."""

    def __init__(
        self,
        *,
        store: WorkflowComposerStore,
        workspace_tools: ComposerWorkspaceTools,
        authorize_knowledge: ComposerKnowledgeAuthorization,
        authorize_publication_bindings: Callable[[RequestContext, list[str]], None],
        prepare_app_creation: Callable[[str, CreateAppParams], AppCreationSettings],
        resolve_default_model: Callable[[str], tuple[str, str] | None],
        notify_app_created: Callable[[RequestContext, WorkflowComposerCreatedApp], None],
        retire_displaced_agent: Callable[[RequestContext, str], None],
    ) -> None:
        """Use the store for transactions and invoke discovery and authorization outside them."""
        self._store = store
        self._workspace_tools = workspace_tools
        self._authorize_knowledge = authorize_knowledge
        self._authorize_publication_bindings = authorize_publication_bindings
        self._prepare_app_creation = prepare_app_creation
        self._resolve_default_model = resolve_default_model
        self._notify_app_created = notify_app_created
        self._retire_displaced_agent = retire_displaced_agent

    def get(
        self, context: RequestContext, target: WorkflowComposerTarget, *, node_id: str, snapshot_id: str | None
    ) -> dict[str, object]:
        """Read the admitted editor's node and render its effective binding after any conversation commit."""
        state = self._store.get(
            tenant_id=context.active_workspace_id,
            account_id=context.account_id,
            target=target,
            node_id=node_id,
            snapshot_id=snapshot_id,
        )
        return render_workflow_composer_state(state)

    def copy_from_roster(
        self,
        context: RequestContext,
        target: WorkflowComposerTarget,
        *,
        node_id: str,
        payload: WorkflowComposerCopyFromRosterPayload,
    ) -> dict[str, object]:
        """Copy the admitted source snapshot atomically, preserving retry keys and the existing node job."""
        state = self._store.copy_from_roster(
            tenant_id=context.active_workspace_id,
            account_id=context.account_id,
            target=target,
            node_id=node_id,
            source_agent_id=payload.source_agent_id,
            source_snapshot_id=payload.source_snapshot_id,
            idempotency_key=payload.idempotency_key,
        )
        return render_workflow_composer_state(state)

    def impact(
        self, context: RequestContext, target: WorkflowComposerTarget, *, payload: ComposerSavePayload
    ) -> WorkflowAgentImpact:
        """Read workspace references for the proposed binding without creating a draft."""
        return self._store.impact(
            tenant_id=context.active_workspace_id,
            target=target,
            snapshot_id=payload.binding.current_snapshot_id if payload.binding else None,
        )

    def save(
        self, context: RequestContext, target: WorkflowComposerTarget, *, node_id: str, payload: ComposerSavePayload
    ) -> dict[str, object]:
        """Authorize the tenant's edit before writing, and run roster creation effects after commit."""
        tenant_id = context.active_workspace_id
        self._store.require_target(tenant_id=tenant_id, target=target)
        if payload.variant != ComposerVariant.WORKFLOW:
            raise ValueError("Workflow composer endpoint only accepts workflow variant")

        soul = payload.agent_soul
        backfill_cli_tool_ids(soul)
        publishes = payload.save_strategy in _PUBLISH_SAVE_STRATEGIES
        if publishes:
            ComposerConfigValidator.validate_publish_payload(payload)
        else:
            ComposerConfigValidator.validate_draft_save_payload(payload)
        if soul is not None:
            self._authorize_knowledge(tenant_id=tenant_id, account_id=context.account_id, soul=soul)
            if publishes:
                self._require_datasets(tenant_id, soul)

        validation = composer_validation_findings(payload)
        match payload.save_strategy:
            case ComposerSaveStrategy.NODE_JOB_ONLY:
                state = self._store.save_node_job(
                    tenant_id=tenant_id,
                    target=target,
                    node_id=node_id,
                    account_id=context.account_id,
                    payload=payload,
                )
            case ComposerSaveStrategy.SAVE_TO_CURRENT_VERSION | ComposerSaveStrategy.SAVE_AS_NEW_VERSION:
                app_id = self._store.version_publication_app_id(
                    tenant_id=tenant_id, target=target, node_id=node_id, payload=payload
                )
                if app_id is not None and soul is not None:
                    self._authorize_bindings(context, soul)
                state = self._store.save_version(
                    tenant_id=tenant_id,
                    target=target,
                    node_id=node_id,
                    account_id=context.account_id,
                    payload=payload,
                    expected_publication_app_id=app_id,
                )
            case ComposerSaveStrategy.SAVE_AS_NEW_AGENT | ComposerSaveStrategy.SAVE_TO_ROSTER:
                state = self._save_roster(context, target, node_id=node_id, payload=payload)
        return {**render_workflow_composer_state(state), "validation": validation}

    def validate(
        self, context: RequestContext, target: WorkflowComposerTarget, *, payload: ComposerSavePayload
    ) -> dict[str, object]:
        """Authorize the target before checking publish rules and dataset ownership, without writing."""
        tenant_id = context.active_workspace_id
        self._store.require_target(tenant_id=tenant_id, target=target)
        ComposerConfigValidator.validate_publish_payload(payload)
        if payload.agent_soul is not None:
            self._require_datasets(tenant_id, payload.agent_soul)
        return {"result": "success", "errors": [], **composer_validation_findings(payload)}

    def _require_datasets(self, tenant_id: str, soul: AgentSoulConfig) -> None:
        """Require any explicitly referenced Classic Knowledge datasets to belong to the tenant."""
        if ids := soul.knowledge.dataset_ids():
            missing = self._store.missing_composer_datasets(tenant_id=tenant_id, dataset_ids=ids)
            if missing:
                raise AgentComposerConfigRejectedError(
                    "knowledge_dataset_not_found: knowledge sets reference missing or out-of-scope datasets: "
                    + ", ".join(missing)
                )

    def candidates(
        self, context: RequestContext, target: WorkflowComposerTarget, *, node_id: str
    ) -> ComposerCandidatesResponse:
        """Combine the editor's scoped draft metadata with tools after the store returns."""
        tenant_id = context.active_workspace_id
        account_id = context.account_id
        source = self._store.candidate_source(
            tenant_id=tenant_id, target=target, node_id=node_id, account_id=account_id
        )

        def declared_outputs(upstream_id: str) -> list[DeclaredOutputConfig] | None:
            """Resolve outputs from the upstream Agent job, or fall back to recorded variables."""
            job = source.upstream_jobs.get(upstream_id)
            return (
                list(effective_declared_outputs(job.declared_outputs, job.output_routes)) if job is not None else None
            )

        outputs, outputs_truncated = previous_node_output_candidates(
            graph=source.graph,
            node_id=node_id,
            declared_outputs_loader=declared_outputs,
            draft_variables_loader=lambda upstream_id: source.draft_variables.get(upstream_id, []),
            system_variables_loader=lambda: source.system_variables,
        )
        soul_lists, soul_truncated = soul_candidates(
            agent_soul=source.agent_soul,
            dataset_lookup=lambda _ids: source.datasets,
            workspace_tools_loader=lambda: self._workspace_tools(tenant_id=tenant_id, user_id=account_id),
        )
        contacts = source.node_job.human_contacts if source.node_job is not None else []
        return ComposerCandidatesResponse(
            variant=ComposerVariant.WORKFLOW,
            allowed_node_job_candidates={
                "previous_node_outputs": outputs,
                "declare_output_types": ["string", "number", "object", "array", "boolean", "file"],
                "human_contacts": [contact.model_dump(exclude_none=True) for contact in contacts],
            },
            allowed_soul_candidates=soul_lists,
            truncated=outputs_truncated or soul_truncated,
        )

    def _save_roster(
        self, context: RequestContext, target: WorkflowComposerTarget, *, node_id: str, payload: ComposerSavePayload
    ) -> WorkflowComposerState:
        """Prepare the authorized roster copy, commit it with the draft, then notify and retire."""
        tenant_id = context.active_workspace_id
        source = self._store.roster_save_source(tenant_id=tenant_id, target=target, node_id=node_id, payload=payload)
        self._authorize_bindings(context, source.soul)
        settings = self._prepare_app_creation(tenant_id, source.params)
        default_model = self._resolve_default_model(tenant_id)
        saved = self._store.save_roster(
            tenant_id=tenant_id,
            target=target,
            node_id=node_id,
            account_id=context.account_id,
            payload=payload,
            source=source,
            settings=settings,
            default_model=default_model,
        )
        try:
            self._notify_app_created(context, saved.created_app)
        finally:
            # Attempt retirement after the binding commits, including when notification fails.
            if saved.displaced_inline_agent_id is not None:
                self._retire_displaced_agent(context, saved.displaced_inline_agent_id)
        return saved.state

    def _authorize_bindings(self, context: RequestContext, soul: AgentSoulConfig) -> None:
        """Authorize every space that the roster App will bind, including inherited selections."""
        if ids := [binding.control_space_id for binding in soul.knowledge.spaces]:
            self._authorize_publication_bindings(context, ids)


def render_workflow_composer_state(state: WorkflowComposerState) -> dict[str, object]:
    """Render the shared GET, save and copy fields from detached state."""
    save_options = [ComposerSaveStrategy.NODE_JOB_ONLY.value]
    if state.locked:
        save_options.extend(
            [
                ComposerSaveStrategy.SAVE_TO_CURRENT_VERSION.value,
                ComposerSaveStrategy.SAVE_AS_NEW_VERSION.value,
                ComposerSaveStrategy.SAVE_AS_NEW_AGENT.value,
            ]
        )
    else:
        save_options.append(ComposerSaveStrategy.SAVE_TO_ROSTER.value)
    if state.binding is None:
        lock_reason = "workflow_only_empty"
    else:
        lock_reason = "roster_agent_shared_version" if state.locked else "workflow_only_agent"

    snapshot = state.active_config_snapshot
    response: dict[str, object] = {
        "variant": ComposerVariant.WORKFLOW.value,
        "agent": asdict(state.agent) if state.agent is not None else None,
        "active_config_snapshot": asdict(snapshot) if snapshot is not None else None,
        "binding": asdict(state.binding) if state.binding is not None else None,
        "soul_lock": {"locked": state.locked, "can_unlock": state.locked, "reason": lock_reason},
        "agent_soul": state.agent_soul,
        "node_job": state.node_job,
        "effective_declared_outputs": state.effective_declared_outputs,
        "save_options": save_options,
        "impact_summary": state.impact_summary,
        "app_id": state.app_id,
        "workflow_id": state.workflow_id,
        "node_id": state.node_id,
    }
    if state.binding is not None:
        agent = state.agent
        response.update(
            backing_app_id=state.backing_app_id,
            hidden_app_backed=agent.hidden_app_backed if agent is not None else False,
            chat_endpoint=f"/console/api/agent/{agent.id}/chat-messages" if agent is not None else None,
            debug_conversation_id=state.debug_conversation_id,
            debug_conversation_has_messages=state.debug_conversation_message_count > 0,
            debug_conversation_message_count=state.debug_conversation_message_count,
        )
    return response

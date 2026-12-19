"""Materialize Console instruction inputs without retaining sessions during generation."""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from extensions.ext_storage import storage
from graphon.enums import WorkflowNodeExecutionMetadataKey
from models.model import App, Message
from repositories.workflow.factory import WorkflowRepositoryFactory
from repositories.workflow.version_repository import find_draft_workflow
from runtime_contracts.instructions import InstructionHistory
from services.app.instructions import InstructionTargetMissingError


@dataclass(frozen=True, slots=True)
class InstructionRepository:
    sessions: sessionmaker[Session]

    def recent_knowledge_names(self, tenant_id: str, limit: int) -> list[str]:
        """Read only the newest names in this workspace and release the connection before tool discovery."""
        from models.dataset import Dataset

        with self.sessions() as session:
            names = session.scalars(
                select(Dataset.name)
                .where(Dataset.tenant_id == tenant_id)
                .order_by(Dataset.created_at.desc())
                .limit(limit)
            )
            return [name for name in names if name]

    def draft_node_type(self, tenant_id: str, app_id: str, node_id: str) -> str:
        """For new instructions distinguish missing App, draft and node, in that order."""
        with self.sessions() as session:
            if session.scalar(select(App.id).where(App.id == app_id, App.tenant_id == tenant_id)) is None:
                raise InstructionTargetMissingError(f"app {app_id} not found")
            workflow = find_draft_workflow(session, tenant_id=tenant_id, app_id=app_id)
            if workflow is None:
                raise InstructionTargetMissingError(f"workflow {app_id} not found")
            nodes = [node for node in workflow.graph_dict["nodes"] if node["id"] == node_id]
            if not nodes:
                raise InstructionTargetMissingError(f"node {node_id} not found")
            return nodes[0]["data"]["type"]

    def history(self, tenant_id: str, app_id: str, node_id: str) -> InstructionHistory:
        """Read only the scoped App's latest message or the current draft node's last execution.

        Empty node IDs select message history. Missing drafts remain errors for node edits,
        while unknown or unexecuted nodes keep the original prompt fallback.
        """
        with self.sessions() as session:
            if not node_id:
                row = session.execute(
                    select(Message.query, Message.answer, Message.error)
                    .join(App, App.id == Message.app_id)
                    .where(Message.app_id == app_id, App.tenant_id == tenant_id)
                    .order_by(Message.created_at.desc())
                    .limit(1)
                ).one_or_none()
                if row is None:
                    return InstructionHistory("llm", None, "")
                return InstructionHistory(
                    "llm", {"query": row.query, "answer": row.answer, "error": row.error}, str(row.error)
                )
            if session.scalar(select(App.id).where(App.id == app_id, App.tenant_id == tenant_id)) is None:
                raise ValueError("App not found.")
            draft = find_draft_workflow(session, tenant_id=tenant_id, app_id=app_id)
            if draft is None:
                raise ValueError("Workflow not found for the given app model.")
            workflow_id = draft.id
            graph = draft.graph_dict
        runs = WorkflowRepositoryFactory.create_api_workflow_node_execution_repository(self.sessions)
        run = runs.get_node_last_execution(tenant_id=tenant_id, app_id=app_id, workflow_id=workflow_id, node_id=node_id)
        if run is None:
            try:
                node_type = next(node["data"]["type"] for node in graph["graph"]["nodes"] if node["id"] == node_id)
            except (StopIteration, KeyError, TypeError):
                node_type = "llm"
            return InstructionHistory(node_type, None, "")
        with self.sessions() as session:
            inputs = run.load_full_inputs(session, storage)
        logs = run.execution_metadata_dict.get(WorkflowNodeExecutionMetadataKey.AGENT_LOG) or []
        return InstructionHistory(
            run.node_type,
            {
                "inputs": inputs,
                "status": run.status,
                "error": run.error,
                "agent_log": [
                    {"status": event["status"], "error": event["error"], "data": event["data"]} for event in logs
                ],
            },
            run.error,
        )

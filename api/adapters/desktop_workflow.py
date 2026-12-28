"""Bridge published Dify workflows to a desktop using JSON inputs and text prompts."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from core.model_manager import ModelManager
from core.workflow.node_factory import resolve_workflow_node_class
from core.workflow.workflow_entry import WorkflowEntry
from graphon.dsl.node_factory import SUPPORTED_DEFAULT_FACTORY_NODE_TYPES
from graphon.engine_events import NodeRunFailedEvent, NodeRunSucceededEvent
from graphon.model_runtime.entities.message_entities import (
    AssistantPromptMessage,
    PromptMessage,
    SystemPromptMessage,
    UserPromptMessage,
)
from graphon.model_runtime.entities.model_entities import ModelType
from graphon.model_runtime.utils.encoders import jsonable_encoder
from graphon.nodes.llm.reasoning import split_reasoning
from graphon.runtime.variable_pool import VariablePool
from models.account import Account, AccountStatus, TenantAccountJoin
from models.enums import AppStatus
from models.model import App, AppMode
from models.workflow import Workflow
from repositories.app_definition_query_repository import load_published_workflow
from services.desktop import Invocation, Publication
from services.knowledge.retrieval.retrieval import KnowledgeRetriever
from services.workflow_run_agg import WorkflowRunAgg

_REMOTE = {"tool", "code", "parameter-extractor", "question-classifier", "knowledge-retrieval"}
_ROLES = {"system": SystemPromptMessage, "user": UserPromptMessage, "assistant": AssistantPromptMessage}


def desktop_graph(workflow: Workflow) -> dict[str, Any]:
    """Project a published graph. Keep tool settings, code, model settings and environment secrets on Dify."""
    graph = workflow.graph_dict
    nodes = []
    for node in (item for item in graph["nodes"] if item.get("type") != "custom-note"):
        data = node["data"]
        kind = data["type"]
        if kind in _REMOTE or kind == "llm":
            projected = {
                key: data[key]
                for key in ("title", "type", "version", "isInIteration", "iteration_id", "isInLoop", "loop_id")
                if key in data
            }
            if kind == "llm":
                prompts = data["prompt_template"]
                if (
                    not isinstance(prompts, list)
                    or any(p.get("edition_type") == "jinja2" or p.get("role") not in _ROLES for p in prompts)
                    or (data.get("context") or {}).get("enabled")
                    or (data.get("vision") or {}).get("enabled")
                    or data.get("structured_output_switch_on")
                ):
                    raise ValueError("Desktop requires a text chat prompt")
                projected["prompt_template"] = [{"text": p["text"]} for p in prompts]
            else:
                config = workflow.get_node_config_by_id(node["id"])
                cls = resolve_workflow_node_class(
                    node_type=kind, node_version=str(config["data"].version), node_data=config["data"]
                )
                projected["selectors"] = cls.extract_variable_selector_to_variable_mapping(
                    graph_config=graph, config=config
                )
            nodes.append({"id": node["id"], "data": projected})
        elif kind != "local-file" and kind not in SUPPORTED_DEFAULT_FACTORY_NODE_TYPES:
            raise ValueError(f"Desktop does not support {kind}")
        elif kind == "http-request" and (data.get("authorization") or {}).get("type", "no-auth") != "no-auth":
            raise ValueError("Desktop HTTP nodes require no-auth")
        else:
            nodes.append(node)
    if not any(node["data"]["type"] == "start" for node in nodes):
        raise ValueError("Desktop requires a manual start node")
    return {"nodes": nodes, "edges": graph["edges"]}


def run_model(scope: Publication, data: Mapping[str, Any], messages: list[str]) -> dict[str, Any]:
    """Invoke the published model with one rendered message per role and honor its reasoning format."""
    templates = data["prompt_template"]
    prompts: list[PromptMessage] = [
        _ROLES[item["role"]](content=text) for item, text in zip(templates, messages, strict=True)
    ]
    config = data["model"]
    model = ModelManager.for_tenant(scope.workspace, scope.account).get_model_instance(
        tenant_id=scope.workspace, provider=config["provider"], model_type=ModelType.LLM, model=config["name"]
    )
    parameters = dict(config.get("completion_params") or {})
    stop = parameters.pop("stop", None)
    result = model.invoke_llm(prompt_messages=prompts, model_parameters=parameters, stop=stop, stream=False)
    text = result.message.get_text_content()
    reasoning = ""
    if data.get("reasoning_format") == "separated":
        text, tagged = split_reasoning(text, "separated")
        reasoning = result.reasoning_content or tagged
    return {
        "text": text,
        "usage": jsonable_encoder(result.usage),
        "reasoning_content": reasoning,
    }


@dataclass(frozen=True)
class DesktopWorkflow:
    sessions: sessionmaker[Session]
    retrieval: KnowledgeRetriever

    def snapshot(self, workspace: str, app_id: str) -> dict[str, Any]:
        """Load only the selected publication for this workspace. No session survives delivery."""
        with self.sessions() as session:
            app = session.scalar(
                select(App).where(
                    App.tenant_id == workspace,
                    App.id == app_id,
                    App.mode == AppMode.WORKFLOW,
                    App.status == AppStatus.NORMAL,
                )
            )
            workflow = load_published_workflow(app, session=session) if app else None
            if not app or not workflow:
                raise ValueError("Published workflow not found")
            return {"app_id": app.id, "name": app.name, "workflow_id": workflow.id, "graph": desktop_graph(workflow)}

    def execute(self, scope: Publication, invocation: Invocation) -> dict[str, Any]:
        """Check membership and version before running an allowed node outside the session."""
        with self.sessions() as session:
            workflow = session.scalar(
                select(Workflow)
                .join(App, App.id == Workflow.app_id)
                .join(TenantAccountJoin, TenantAccountJoin.tenant_id == App.tenant_id)
                .join(Account, Account.id == TenantAccountJoin.account_id)
                .where(
                    Workflow.tenant_id == scope.workspace,
                    Workflow.app_id == scope.app,
                    Workflow.id == scope.workflow,
                    Workflow.version != Workflow.VERSION_DRAFT,
                    App.status == AppStatus.NORMAL,
                    App.tenant_id == scope.workspace,
                    Account.id == scope.account,
                    Account.status == AccountStatus.ACTIVE,
                )
            )
            if workflow is None:
                raise PermissionError
        data = workflow.get_node_config_by_id(invocation.node_id)["data"]
        if data.type == "llm":
            return run_model(scope, data.model_dump(), invocation.messages)
        if data.type not in _REMOTE:
            raise PermissionError
        _, events = WorkflowEntry.single_step_run(
            workflow=workflow,
            node_id=invocation.node_id,
            user_id=scope.account,
            user_inputs=invocation.inputs,
            variable_pool=VariablePool.empty(),
            knowledge_retrieval=self.retrieval,
            execution_driver=WorkflowRunAgg.run,
            reject_unread_inputs=True,
        )
        for event in events:
            if isinstance(event, NodeRunFailedEvent):
                raise ValueError("Remote node failed")
            if isinstance(event, NodeRunSucceededEvent):
                return jsonable_encoder(event.node_run_result.outputs or {})
        raise ValueError("Missing node result")

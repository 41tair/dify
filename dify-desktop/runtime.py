"""Graphon host for Dify's published graph. Every run has an isolated pool and grant."""

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

import httpx
from files import FileGrant
from graphon.dsl.entities import DslCredentials
from graphon.dsl.node_factory import SlimDslNodeFactory
from graphon.engine import Engine
from graphon.engine_events import (
    GraphRunFailedEvent,
    GraphRunSucceededEvent,
    NodeRunStartedEvent,
)
from graphon.entities.base_node_data import BaseNodeData
from graphon.enums import NodeExecutionType, WorkflowNodeExecutionStatus
from graphon.graph.graph import Graph
from graphon.node_events import NodeRunResult
from graphon.nodes.base.node import Node
from graphon.nodes.template_transform import TemplateTransformNode
from graphon.runtime import InitParams, RuntimeState
from graphon.runtime.variable_pool import VariablePool
from graphon.variables.template_resolution import VARIABLE_PATTERN, convert_template
from jinja2 import StrictUndefined
from jinja2.sandbox import SandboxedEnvironment
from pydantic import Field


def render(pool, template):
    for key in VARIABLE_PATTERN.findall(template):
        if pool.get(key.split(".")) is None:
            raise ValueError(f"变量不存在: {key}")
    return convert_template(pool, template).text


class FileData(BaseNodeData):
    operation: Literal["read", "write"]
    path: str = Field(min_length=1)
    variables: list[dict] = Field(default_factory=list)


class LocalFile(Node[FileData]):
    node_type = "local-file"

    @classmethod
    def version(cls):
        return "1"

    def _run(self):
        pool, data = self.runtime_state.variable_pool, self.node_data
        name = render(pool, data.path)
        content = ""
        if data.operation == "write":
            if (
                not data.variables
                or (value := pool.get(data.variables[0]["value_selector"])) is None
            ):
                raise ValueError("请选择要写入的变量")
            content = value.text
        result = self.grant.access(data.operation, name, content)
        return NodeRunResult(
            status=WorkflowNodeExecutionStatus.SUCCEEDED, outputs={"output": result}
        )


class RemoteData(BaseNodeData):
    selectors: dict[str, list[str]] = Field(default_factory=dict)
    prompt_template: list[dict] = Field(default_factory=list)


class RemoteNode(Node[RemoteData]):
    node_type = "desktop-remote"

    @classmethod
    def version(cls):
        return "1"

    def _run(self):
        pool = self.runtime_state.variable_pool
        inputs = {}
        for key, selector in self.node_data.selectors.items():
            value = pool.get(selector)
            if value is None:
                raise ValueError(f"变量不存在: {'.'.join(selector)}")
            inputs[key] = value.to_object()
        # The published workflow on Dify owns the roles, model and credentials.
        messages = [
            render(pool, item["text"]) for item in self.node_data.prompt_template
        ]
        outputs = self.invoke(self.id, inputs, messages)
        return NodeRunResult(
            status=WorkflowNodeExecutionStatus.SUCCEEDED, outputs=outputs
        )


class TemplateRenderer:
    def render_template(self, template, variables):
        env = SandboxedEnvironment(undefined=StrictUndefined)
        return env.from_string(template).render(**variables)


REMOTE = {
    "code",
    "tool",
    "llm",
    "knowledge-retrieval",
    "parameter-extractor",
    "question-classifier",
}


@dataclass
class DesktopFactory(SlimDslNodeFactory):
    grant: FileGrant
    invoke: Callable

    def validate_node(self, node_config):
        data = node_config["data"]
        if data.type in REMOTE or data.type == "local-file":
            (RemoteNode if data.type in REMOTE else LocalFile).validate_node_data(data)
            return NodeExecutionType.EXECUTABLE
        return super().validate_node(node_config)

    def create_node(self, node_config):
        data = node_config["data"]
        args = {
            "node_id": node_config["id"],
            "data": data,
            "init_params": self.init_params,
            "runtime_state": self.runtime_state,
        }
        if data.type == "local-file":
            node = LocalFile(**args)
            node.grant = self.grant
            return node
        if data.type in REMOTE:
            node = RemoteNode(**args)
            node.invoke = self.invoke
            return node
        if data.type == "template-transform":
            return TemplateTransformNode(
                **args, jinja2_template_renderer=TemplateRenderer()
            )
        return super().create_node(node_config)


def start_node(graph):
    return next(n for n in graph["nodes"] if n["data"]["type"] == "start")


def run_graph(app, inputs, grant, invoke, progress):
    graph = app["graph"]
    start_id = start_node(graph)["id"]
    pool = VariablePool.empty()
    for key, value in inputs.items():
        pool.add([start_id, key], value)
    workflow_id = app["workflow_id"]
    state = RuntimeState(
        variable_pool=pool, start_at=time.time(), workflow_id=workflow_id
    )
    params = InitParams(
        workflow_id=workflow_id, graph_config=graph, run_context={}, call_depth=0
    )
    factory = DesktopFactory(graph, params, state, DslCredentials(), [], grant, invoke)
    plan = Graph.init(graph_config=graph, node_factory=factory, root_node_id=start_id)
    result = None
    for event in Engine(graph=plan, runtime_state=state).run():
        if isinstance(event, NodeRunStartedEvent):
            progress(event.node_title or event.node_type)
        elif isinstance(event, GraphRunFailedEvent):
            raise RuntimeError(event.error)  # noqa: TRY004 - failed workflow event
        elif isinstance(event, GraphRunSucceededEvent):
            result = event.outputs
    if result is None:
        raise RuntimeError("工作流未完成")
    return result


def run_app(server, app, inputs, grant, progress):
    def invoke(node_id, values, messages):
        response = httpx.post(
            server + "/console/api/desktop/run",
            headers={"Authorization": "Bearer " + app["token"]},
            json={"node_id": node_id, "inputs": values, "messages": messages},
            timeout=180,
        )
        if response.is_error:
            raise RuntimeError(
                f"Dify HTTP {response.status_code}: {response.text[:300]}"
            )
        return response.json()["outputs"]

    return run_graph(app, inputs, grant, invoke, progress)

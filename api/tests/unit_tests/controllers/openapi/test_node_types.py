from collections.abc import Callable, Mapping
from typing import Protocol, cast

import pytest
from flask import Flask

from controllers.openapi import node_types
from controllers.openapi._errors import NodeTypeNotFound
from controllers.openapi._models import NodeTypeDetailResponse, NodeTypeListResponse
from extensions.ext_application_services import ApplicationServices
from graphon.enums import BuiltinNodeTypes
from graphon.nodes.code import CodeNode
from graphon.nodes.http_request import HttpRequestNode
from services.workflow_service import WorkflowService


class _EndpointView(Protocol):
    __handler__: Callable[..., object]


@pytest.fixture
def describe(
    app: Flask,
    monkeypatch: pytest.MonkeyPatch,
    application_service_graph: ApplicationServices,
) -> Callable[[str], NodeTypeDetailResponse]:
    monkeypatch.setattr(node_types, "application_services", lambda: application_service_graph)

    def run(node_type: str) -> NodeTypeDetailResponse:
        api = node_types.NodeTypeDetailApi()
        with app.test_request_context(f"/openapi/v1/node-types/{node_type}"):
            return cast(NodeTypeDetailResponse, cast(_EndpointView, api.get).__handler__(api, node_type))

    return run


def test_http_request_default_body_carries_an_empty_data_list(
    describe: Callable[[str], NodeTypeDetailResponse],
) -> None:
    graphon_default = HttpRequestNode.get_default_config()
    graphon_config = cast(Mapping[str, object], graphon_default["config"])
    assert "data" not in cast(Mapping[str, object], graphon_config["body"])

    response = describe(BuiltinNodeTypes.HTTP_REQUEST)

    assert response.default_config["config"]["body"] == {"type": "none", "data": []}
    assert response.default_config["config"]["method"] == graphon_config["method"]
    assert response.default_config["retry_config"] == graphon_default["retry_config"]


def test_keys_the_default_already_has_are_kept(describe: Callable[[str], NodeTypeDetailResponse]) -> None:
    graphon_default = WorkflowService.get_default_block_config(BuiltinNodeTypes.HTTP_REQUEST)
    graphon_timeout = cast(Mapping[str, object], cast(Mapping[str, object], graphon_default["config"])["timeout"])

    response = describe(BuiltinNodeTypes.HTTP_REQUEST)

    timeout = response.default_config["config"]["timeout"]
    assert {key: timeout[key] for key in graphon_timeout} == graphon_timeout


def test_sub_objects_that_fail_their_model_pass_through(describe: Callable[[str], NodeTypeDetailResponse]) -> None:
    graphon_default = CodeNode.get_default_config()

    response = describe(BuiltinNodeTypes.CODE)

    assert response.default_config == dict(graphon_default)


def test_human_input_description_matches_version_two(describe: Callable[[str], NodeTypeDetailResponse]) -> None:
    response = describe(BuiltinNodeTypes.HUMAN_INPUT)

    assert response.version == "2"
    properties = response.schema_["properties"]
    assert {"recipients_spec", "message_template", "debug_mode"} <= properties.keys()
    assert "delivery_methods" not in properties
    config = response.default_config["config"]
    assert config["version"] == "2"
    assert config["recipients_spec"] == []
    assert config["message_template"] == {
        "subject": "Action required",
        "body": (
            "A request is waiting for your review. Please review the details and submit your decision to continue. "
            "Review and respond: {{#url#}}"
        ),
    }
    assert config["debug_mode"] == {"enabled": False, "channels": []}
    assert "delivery_methods" not in config


def test_unknown_node_type_is_not_found(describe: Callable[[str], NodeTypeDetailResponse]) -> None:
    with pytest.raises(NodeTypeNotFound):
        describe("not-installed")


def test_list_reports_latest_versions_in_type_order(
    describe: Callable[[str], NodeTypeDetailResponse],
) -> None:
    api = node_types.NodeTypeListApi()
    rows = cast(NodeTypeListResponse, cast(_EndpointView, api.get).__handler__(api)).data
    assert [row.type for row in rows] == sorted({row.type for row in rows})
    assert {row.type: row.version for row in rows}[BuiltinNodeTypes.HUMAN_INPUT] == describe("human-input").version

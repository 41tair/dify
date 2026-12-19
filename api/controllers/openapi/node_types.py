"""Node types the server can run: server knowledge, not workspace data."""

from __future__ import annotations

from http import HTTPStatus

from flask_restx import Resource

from constants.personal_access_token import PersonalAccessTokenPolicy
from controllers.openapi import openapi_ns
from controllers.openapi._contract import Example, Kind, endpoint
from controllers.openapi._errors import NodeTypeNotFound
from controllers.openapi._models import NodeTypeDetailResponse, NodeTypeListResponse, NodeTypeRow
from extensions.ext_application_services import application_services


@openapi_ns.route("/node-types")
class NodeTypeListApi(Resource):
    @endpoint(
        context=None,
        op="get.node_type",
        pat_policy=PersonalAccessTokenPolicy.IDENTITY_DISCOVERY,
        kind=Kind.OBJECT,
        summary="Every node type this server can run; import decides which a mode allows",
        examples=(Example(title="List node types", input={}),),
        requirements=(),
        returns=(HTTPStatus.OK, NodeTypeListResponse, "Node types"),
    )
    def get(self):
        rows = application_services().workflow_authoring.node_types()
        return NodeTypeListResponse(data=[NodeTypeRow(type=name, version=version) for name, version in rows])


@openapi_ns.route("/node-types/<string:node_type>")
class NodeTypeDetailApi(Resource):
    @endpoint(
        context=None,
        op="describe.node_type",
        pat_policy=PersonalAccessTokenPolicy.IDENTITY_DISCOVERY,
        kind=Kind.OBJECT,
        summary="The JSON schema of a node type's data and its default config",
        examples=(Example(title="Describe the LLM node", input={"node_type": "llm"}),),
        requirements=(),
        returns=(HTTPStatus.OK, NodeTypeDetailResponse, "Node type"),
    )
    def get(self, node_type: str):
        definition = application_services().workflow_authoring.describe(node_type)
        if definition is None:
            raise NodeTypeNotFound()
        return NodeTypeDetailResponse.model_validate(definition, from_attributes=True)

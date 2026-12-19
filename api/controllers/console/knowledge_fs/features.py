"""Console availability of the KnowledgeFS product surfaces."""

from http import HTTPStatus

from flask_restx import Resource

from controllers.common.schema import register_response_schema_models
from controllers.console import console_ns
from controllers.console.flask_admission import console_account_admission
from fields.base import ResponseModel
from libs.helper import dump_response
from machinery.context import RequestContext
from services.knowledge_fs.feature_service import get_knowledge_fs_features


class KnowledgeFSFeaturesResponse(ResponseModel):
    upload_enabled: bool
    agent_enabled: bool


register_response_schema_models(console_ns, KnowledgeFSFeaturesResponse)


@console_ns.route("/knowledge-fs/features")
class KnowledgeFSFeaturesApi(Resource):
    @console_ns.doc(description="Get which Agent Knowledge Base capabilities this deployment offers")
    @console_ns.response(
        HTTPStatus.OK,
        "Agent Knowledge Base availability",
        console_ns.models[KnowledgeFSFeaturesResponse.__name__],
    )
    @console_account_admission()
    def get(self, _context: RequestContext):
        return dump_response(KnowledgeFSFeaturesResponse, get_knowledge_fs_features())

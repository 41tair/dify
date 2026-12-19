"""The public keys KnowledgeFS fetches to verify the capability tokens Dify signs."""

from http import HTTPStatus
from typing import Literal

from flask import Response, jsonify
from flask_restx import Resource

from controllers.common.schema import register_response_schema_models
from controllers.console import console_ns
from controllers.console.knowledge_fs.error import (
    KnowledgeFSCapabilityKeysUnavailableHTTPError,
    KnowledgeFSDisabledHTTPError,
)
from extensions.ext_application_services import application_services
from fields.base import ResponseModel
from libs.helper import dump_response
from services.knowledge_fs.capability_keys.errors import CapabilityKeysUnavailableError
from services.knowledge_fs.feature_service import capability_key_cache_age, get_knowledge_fs_features


class KnowledgeFSJWKResponse(ResponseModel):
    alg: Literal["RS256"]
    e: str
    kid: str
    kty: Literal["RSA"]
    n: str
    use: Literal["sig"]


class KnowledgeFSJWKSResponse(ResponseModel):
    keys: list[KnowledgeFSJWKResponse]


register_response_schema_models(console_ns, KnowledgeFSJWKSResponse)


@console_ns.route("/knowledge-fs/.well-known/jwks.json")
class KnowledgeFSJWKSApi(Resource):
    @console_ns.response(
        HTTPStatus.OK,
        "Agent Knowledge Base Capability v2 public keys",
        console_ns.models[KnowledgeFSJWKSResponse.__name__],
    )
    def get(self) -> Response:
        # Public: KnowledgeFS reads it without a console session, and caches it as told.
        max_age = capability_key_cache_age(get_knowledge_fs_features())
        if max_age is None:
            raise KnowledgeFSDisabledHTTPError()
        try:
            keys = application_services().knowledge_fs.capability_keys.public_keys()
        except CapabilityKeysUnavailableError as error:
            raise KnowledgeFSCapabilityKeysUnavailableHTTPError() from error
        if keys is None:
            raise KnowledgeFSDisabledHTTPError()
        response = jsonify(dump_response(KnowledgeFSJWKSResponse, {"keys": keys}))
        response.headers["Cache-Control"] = f"public, max-age={max_age}, must-revalidate"
        return response

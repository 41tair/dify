"""Authenticated full-text bridge; provider configuration never comes from callers."""

import re
from uuid import uuid4

from flask import Response, after_this_request, request
from flask_restx import Resource
from pydantic import Field, FiniteFloat, ValidationError
from pydantic.json_schema import SkipJsonSchema
from werkzeug.exceptions import BadRequest, ServiceUnavailable

from controllers.common.schema import register_response_schema_models, register_schema_models
from controllers.inner_api import inner_api_ns
from controllers.inner_api.wraps import knowledge_fs_inner_api_only
from extensions.ext_application_services import application_services
from fields.base import ResponseModel
from libs.helper import dump_response
from services.knowledge_fs.index_contracts import IndexPendingError, IndexUnavailableError, TextPayload, TextPoint


class TextMatchResponse(ResponseModel):
    id: str
    score: FiniteFloat | SkipJsonSchema[None] = Field(
        default_factory=lambda: None, exclude_if=lambda value: value is None
    )


class TextResponse(ResponseModel):
    points: list[TextPoint]
    matches: list[TextMatchResponse]
    match_batches: list[list[TextMatchResponse]] = Field(default_factory=list, exclude_if=lambda value: not value)


register_schema_models(inner_api_ns, TextPayload)
register_response_schema_models(inner_api_ns, TextResponse)


@inner_api_ns.route("/knowledge-fs/texts")
class KnowledgeFSTextApi(Resource):
    @inner_api_ns.expect(inner_api_ns.models[TextPayload.__name__])
    @inner_api_ns.response(200, "Full-text operation completed", inner_api_ns.models[TextResponse.__name__])
    @knowledge_fs_inner_api_only
    def post(self) -> dict[str, object]:
        request.max_content_length = 32 * 1024 * 1024
        try:
            payload = TextPayload.model_validate(inner_api_ns.payload or {})
        except ValidationError as error:
            raise BadRequest("Invalid KnowledgeFS full-text operation") from error
        deadline_ms = None
        if payload.operation == "search":
            header = request.headers.get("X-Knowledge-FS-Deadline-Ms")
            if header is not None:
                if not re.fullmatch(r"[0-9]{1,16}", header) or not 0 < int(header) <= 2**53 - 1:
                    raise BadRequest("Invalid KnowledgeFS full-text deadline")
                deadline_ms = int(header)
        request_id = request.headers.get("X-Knowledge-FS-Request-Id", "")
        if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", request_id):
            request_id = str(uuid4())

        @after_this_request
        def attach_request_id(response: Response) -> Response:
            response.headers["X-Knowledge-FS-Request-Id"] = request_id
            return response

        try:
            result = application_services().knowledge_fs.inner.text(payload, request_id, deadline_ms)
        except IndexPendingError:
            raise ServiceUnavailable("KnowledgeFS full-text index is being initialized", retry_after=5) from None
        except IndexUnavailableError:
            raise ServiceUnavailable("KnowledgeFS full-text backend is unavailable") from None
        return dump_response(TextResponse, result)

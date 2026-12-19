from typing import Self
from uuid import UUID

from flask_restx import Resource
from pydantic import BaseModel, Field, RootModel, field_validator, model_validator
from werkzeug.exceptions import NotFound

from controllers.common.fields import SimpleResultResponse
from controllers.common.schema import query_params_from_model, register_response_schema_models, register_schema_models
from controllers.console import console_ns
from controllers.console.flask_admission import console_account_admission
from controllers.console.tag.admission import require_saved_tag_access, require_tag_access
from controllers.console.wraps import model_validate
from enums.tag import TagType
from extensions.ext_application_services import application_services
from fields.base import ResponseModel
from libs.helper import dump_response
from machinery.context import RequestContext
from services.tag_application_service import (
    CreateTagInput,
    TagBindingInput,
    TagBindingTargetNotFoundError,
    TagKind,
    TagNameConflictError,
    TagNotFoundError,
    UpdateTagInput,
)


class TagBasePayload(BaseModel):
    name: str = Field(description="Tag name", min_length=1, max_length=50)
    type: TagType = Field(description="Tag type")


class TagUpdateRequestPayload(BaseModel):
    name: str = Field(description="Tag name", min_length=1, max_length=50)


class TagBindingPayload(BaseModel):
    tag_ids: list[str] = Field(description="Tag IDs to bind")
    target_id: str = Field(description="Target ID to bind tags to")
    type: TagType = Field(description="Tag type")

    @model_validator(mode="after")
    def validate_agent_ids(self) -> Self:
        """Normalize validated Agent UUIDs before authorization or SQL; keep other pools' wire behavior."""
        if self.type == TagType.AGENT:
            self.target_id = str(UUID(self.target_id))
            self.tag_ids = [str(UUID(tag_id)) for tag_id in self.tag_ids]
        return self


class TagBindingRemovePayload(BaseModel):
    tag_ids: list[str] = Field(description="Tag IDs to remove", min_length=1)
    target_id: str = Field(description="Target ID to unbind tag from")
    type: TagType = Field(description="Tag type")

    @model_validator(mode="after")
    def validate_agent_ids(self) -> Self:
        """Reject malformed Agent UUIDs before unbinding; other tag pools retain their existing contract."""
        if self.type == TagType.AGENT:
            self.target_id = str(UUID(self.target_id))
            self.tag_ids = [str(UUID(tag_id)) for tag_id in self.tag_ids]
        return self


class TagListQueryParam(BaseModel):
    type: TagType = Field(description="Tag type filter")
    keyword: str | None = Field(None, description="Search keyword")


class TagResponse(ResponseModel):
    id: str
    name: str
    type: str | None = None
    binding_count: str | None = None

    @field_validator("type", mode="before")
    @classmethod
    def normalize_type(cls, value: TagType | str | None) -> str | None:
        if value is None:
            return None
        if isinstance(value, TagType):
            return value.value
        return value

    @field_validator("binding_count", mode="before")
    @classmethod
    def normalize_binding_count(cls, value: int | str | None) -> str | None:
        if value is None:
            return None
        return str(value)


class TagListResponse(RootModel[list[TagResponse]]):
    pass


register_schema_models(
    console_ns,
    TagBasePayload,
    TagUpdateRequestPayload,
    TagBindingPayload,
    TagBindingRemovePayload,
    TagListQueryParam,
)
register_response_schema_models(console_ns, SimpleResultResponse, TagResponse, TagListResponse)


@console_ns.route("/tags")
class TagListApi(Resource):
    @console_ns.doc(params=query_params_from_model(TagListQueryParam))
    @console_ns.response(200, "Success", console_ns.models[TagListResponse.__name__])
    @console_account_admission()
    @model_validate(TagListQueryParam)
    def get(self, req_data: TagListQueryParam, request_context: RequestContext):
        tags = application_services().tags.list_tags(request_context, req_data.type, req_data.keyword)

        return dump_response(TagListResponse, tags), 200

    @console_ns.expect(console_ns.models[TagBasePayload.__name__])
    @console_ns.response(200, "Success", console_ns.models[TagResponse.__name__])
    @console_account_admission()
    @model_validate(TagBasePayload)
    def post(self, req_data: TagBasePayload, request_context: RequestContext):
        """Create a validated tag only after authorization for its pool; conflicts preserve existing tags."""
        kind = TagKind(req_data.type.value)
        require_tag_access(request_context, kind)
        try:
            tag = application_services().tags.create_tag(
                request_context,
                CreateTagInput(name=req_data.name, type=kind),
            )
        except TagNameConflictError as error:
            raise ValueError(str(error)) from None

        return dump_response(TagResponse, tag), 200


@console_ns.route("/tags/<uuid:tag_id>")
class TagUpdateDeleteApi(Resource):
    @console_ns.expect(console_ns.models[TagUpdateRequestPayload.__name__])
    @console_ns.response(200, "Success", console_ns.models[TagResponse.__name__])
    @console_account_admission()
    @model_validate(TagUpdateRequestPayload)
    def patch(self, req_data: TagUpdateRequestPayload, request_context: RequestContext, tag_id: UUID):
        """Rename a tenant-owned tag after pool authorization; a missing tag is a 404 without writes."""
        tag_id_str = str(tag_id)
        try:
            kind = require_saved_tag_access(request_context, tag_id_str, allow_dataset_editor=True)
            tag = application_services().tags.update_tag(
                request_context,
                tag_id_str,
                UpdateTagInput(name=req_data.name),
                expected_type=kind,
            )
        except TagNameConflictError as error:
            raise ValueError(str(error)) from None
        except TagNotFoundError as error:
            raise NotFound(str(error)) from None

        return dump_response(TagResponse, tag), 200

    @console_ns.response(204, "Tag deleted successfully")
    @console_account_admission()
    def delete(self, request_context: RequestContext, tag_id: UUID):
        """Delete an authorized tenant-owned tag and its bindings; other tag pools remain independent."""
        tag_id_str = str(tag_id)
        try:
            kind = require_saved_tag_access(request_context, tag_id_str, allow_dataset_editor=False)
            application_services().tags.delete_tag(request_context, tag_id_str, expected_type=kind)
        except TagNotFoundError as error:
            raise NotFound(str(error)) from None

        return "", 204


def _admit_binding(context: RequestContext, payload: TagBindingPayload | TagBindingRemovePayload) -> TagBindingInput:
    """Authorize a validated binding target before passing its identifiers to the application."""
    kind = TagKind(payload.type.value)
    require_tag_access(context, kind, target_id=payload.target_id)
    return TagBindingInput(tag_ids=tuple(payload.tag_ids), target_id=payload.target_id, type=kind)


@console_ns.route("/tag-bindings")
class TagBindingCollectionApi(Resource):
    """Canonical collection resource for tag binding creation."""

    @console_ns.doc("create_tag_binding")
    @console_ns.expect(console_ns.models[TagBindingPayload.__name__])
    @console_ns.response(200, "Success", console_ns.models[SimpleResultResponse.__name__])
    @console_account_admission()
    @model_validate(TagBindingPayload)
    def post(self, req_data: TagBindingPayload, request_context: RequestContext):
        binding = _admit_binding(request_context, req_data)
        try:
            application_services().tags.create_bindings(request_context, binding)
        except TagBindingTargetNotFoundError as error:
            raise NotFound(str(error)) from None
        return {"result": "success"}, 200


@console_ns.route("/tag-bindings/remove")
class TagBindingRemoveApi(Resource):
    """Batch resource for tag binding deletion."""

    @console_ns.doc("remove_tag_bindings")
    @console_ns.doc(description="Remove one or more tag bindings from a target.")
    @console_ns.expect(console_ns.models[TagBindingRemovePayload.__name__])
    @console_ns.response(200, "Success", console_ns.models[SimpleResultResponse.__name__])
    @console_account_admission()
    @model_validate(TagBindingRemovePayload)
    def post(self, req_data: TagBindingRemovePayload, request_context: RequestContext):
        binding = _admit_binding(request_context, req_data)
        try:
            application_services().tags.delete_bindings(request_context, binding)
        except TagBindingTargetNotFoundError as error:
            raise NotFound(str(error)) from None
        return {"result": "success"}, 200

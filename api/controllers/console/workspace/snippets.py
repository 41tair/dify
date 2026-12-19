import logging
from collections.abc import Generator
from contextlib import contextmanager
from http import HTTPStatus
from urllib.parse import quote
from uuid import UUID

from flask import Response, request
from flask_restx import Resource
from werkzeug.exceptions import BadRequest, NotFound

from controllers.common.errors import InvalidArgumentError
from controllers.common.fields import TextFileResponse
from controllers.common.rbac import RBACCheck, Workspace
from controllers.common.schema import (
    query_params_from_model,
    register_response_schema_models,
    register_schema_models,
)
from controllers.console import console_ns
from controllers.console.flask_admission import console_account_admission
from controllers.console.snippets.payloads import (
    CreateSnippetPayload,
    SnippetExportQuery,
    SnippetImportPayload,
    SnippetListQuery,
    UpdateSnippetPayload,
)
from controllers.console.wraps import (
    RBACPermission,
    edit_permission_required,
    model_validate,
    rbac_permission_required,
)
from extensions.ext_application_services import application_services
from fields.base import ResponseModel
from fields.snippet_fields import (
    SnippetDependencyCheckResponse,
    SnippetListItemResponse,
    SnippetPaginationResponse,
    SnippetResponse,
)
from libs.helper import dump_response
from machinery.context import RequestContext
from services.entities.dsl_entities import DslImportWarning
from services.entities.dsl_import_status import ImportStatus
from services.errors.snippet import SnippetNotFoundError
from services.snippet.application import EmptyUpdateError, InvalidUpdateError, NewSnippet, SnippetQuery, SnippetScope

logger = logging.getLogger(__name__)


class SnippetImportResponse(ResponseModel):
    id: str
    status: ImportStatus
    snippet_id: str | None
    current_dsl_version: str
    imported_dsl_version: str
    error: str
    warnings: list[DslImportWarning]


class SnippetUseCountResponse(ResponseModel):
    result: str
    use_count: int


@contextmanager
def _snippet_errors() -> Generator[None]:
    """Translate workspace lookup failures and rejected writes without masking serialization errors."""
    try:
        yield
    except SnippetNotFoundError as error:
        raise NotFound(str(error)) from error
    except EmptyUpdateError as error:
        raise InvalidArgumentError(str(error)) from error
    except InvalidUpdateError as error:
        raise BadRequest(str(error)) from error


def _snippet_list_query_from_request() -> SnippetListQuery:
    query_data: dict[str, str | list[str]] = dict(request.args.to_dict())
    query_data["tag_ids"] = request.args.getlist("tag_ids")

    creator_ids = request.args.getlist("creators") or request.args.getlist("creator_ids")
    if creator_ids:
        query_data["creators"] = creator_ids

    return SnippetListQuery.model_validate(query_data)


# Register Pydantic models with Swagger
register_schema_models(
    console_ns,
    SnippetListQuery,
    CreateSnippetPayload,
    UpdateSnippetPayload,
    SnippetImportPayload,
    SnippetExportQuery,
)
register_response_schema_models(
    console_ns,
    TextFileResponse,
    SnippetImportResponse,
    SnippetDependencyCheckResponse,
    SnippetUseCountResponse,
    SnippetListItemResponse,
    SnippetResponse,
    SnippetPaginationResponse,
)


@console_ns.route("/workspaces/current/customized-snippets")
class CustomizedSnippetsApi(Resource):
    @console_ns.doc("list_customized_snippets")
    @console_ns.doc(params=query_params_from_model(SnippetListQuery))
    @console_ns.response(
        HTTPStatus.OK, "Snippets retrieved successfully", console_ns.models[SnippetPaginationResponse.__name__]
    )
    @console_account_admission()
    def get(self, request_context: RequestContext):
        """Return the requested page for the admitted workspace using repeated query filters."""
        query = _snippet_list_query_from_request()
        rows, total, more = application_services().snippet_console.catalog.page(
            request_context,
            SnippetQuery(
                page=query.page,
                limit=query.limit,
                keyword=query.keyword,
                is_published=query.is_published,
                creators=query.creators,
                tag_ids=query.tag_ids,
            ),
        )
        return dump_response(
            SnippetPaginationResponse,
            {"data": rows, "page": query.page, "limit": query.limit, "total": total, "has_more": more},
        ), HTTPStatus.OK

    @console_ns.doc("create_customized_snippet")
    @console_ns.expect(console_ns.models.get(CreateSnippetPayload.__name__))
    @console_ns.response(201, "Snippet created successfully", console_ns.models[SnippetResponse.__name__])
    @console_ns.response(400, "Invalid request")
    @console_account_admission()
    @edit_permission_required
    @rbac_permission_required(RBACCheck(RBACPermission.SNIPPETS_CREATE_AND_MODIFY, Workspace()))
    @model_validate(CreateSnippetPayload)
    def post(self, req_data: CreateSnippetPayload, request_context: RequestContext):
        """Create an admitted snippet after graph validation and return its metadata."""
        command = NewSnippet(
            name=req_data.name,
            description=req_data.description,
            type=req_data.type,
            icon_info=req_data.icon_info.model_dump() if req_data.icon_info else None,
            input_fields=[field.model_dump() for field in req_data.input_fields] if req_data.input_fields else None,
            graph=req_data.graph,
        )
        try:
            result = application_services().snippet_console.create(request_context, command)
        except ValueError as error:
            raise InvalidArgumentError(str(error)) from error
        return dump_response(SnippetResponse, result), 201


@console_ns.route("/workspaces/current/customized-snippets/<uuid:snippet_id>")
class CustomizedSnippetDetailApi(Resource):
    @console_ns.doc("get_customized_snippet")
    @console_ns.response(200, "Snippet retrieved successfully", console_ns.models[SnippetResponse.__name__])
    @console_ns.response(404, "Snippet not found")
    @console_account_admission()
    def get(self, request_context: RequestContext, snippet_id: UUID):
        """Return only the addressed workspace snippet or a 404."""
        with _snippet_errors():
            result = application_services().snippet_console.catalog.detail(
                SnippetScope(request_context, str(snippet_id))
            )
        return dump_response(SnippetResponse, result), 200

    @console_ns.doc("update_customized_snippet")
    @console_ns.expect(console_ns.models.get(UpdateSnippetPayload.__name__))
    @console_ns.response(200, "Snippet updated successfully", console_ns.models[SnippetResponse.__name__])
    @console_ns.response(400, "Invalid request")
    @console_ns.response(404, "Snippet not found")
    @console_account_admission()
    @edit_permission_required
    @rbac_permission_required(RBACCheck(RBACPermission.SNIPPETS_CREATE_AND_MODIFY, Workspace()))
    @model_validate(UpdateSnippetPayload)
    def patch(self, req_data: UpdateSnippetPayload, request_context: RequestContext, snippet_id: str):
        """Apply explicit metadata fields and serialize only after the write commits."""
        data = req_data.model_dump(exclude_unset=True)
        if req_data.icon_info is not None:
            data["icon_info"] = req_data.icon_info.model_dump()
        with _snippet_errors():
            result = application_services().snippet_console.update(SnippetScope(request_context, str(snippet_id)), data)
        return dump_response(SnippetResponse, result), 200

    @console_ns.doc("delete_customized_snippet")
    @console_ns.response(204, "Snippet deleted successfully")
    @console_ns.response(404, "Snippet not found")
    @console_account_admission()
    @edit_permission_required
    @rbac_permission_required(RBACCheck(RBACPermission.SNIPPETS_MANAGE, Workspace()))
    def delete(self, request_context: RequestContext, snippet_id: str):
        """Delete the workspace snippet after management admission or return a 404."""
        with _snippet_errors():
            application_services().snippet_console.delete(SnippetScope(request_context, str(snippet_id)))
        return "", 204


@console_ns.route("/workspaces/current/customized-snippets/<uuid:snippet_id>/export")
class CustomizedSnippetExportApi(Resource):
    @console_ns.doc("export_customized_snippet")
    @console_ns.doc(description="Export snippet configuration as DSL")
    @console_ns.doc(params={"snippet_id": "Snippet ID to export"})
    @console_ns.doc(params=query_params_from_model(SnippetExportQuery))
    @console_ns.response(200, "Snippet exported successfully", console_ns.models[TextFileResponse.__name__])
    @console_ns.response(404, "Snippet not found")
    @console_account_admission()
    @edit_permission_required
    @rbac_permission_required(RBACCheck(RBACPermission.SNIPPETS_CREATE_AND_MODIFY, Workspace()))
    def get(self, request_context: RequestContext, snippet_id: str):
        """Require the workspace snippet before parsing export options, then return the YAML attachment."""
        service = application_services().snippet_console
        with _snippet_errors():
            scope = service.admit(request_context, str(snippet_id))
            query = SnippetExportQuery.model_validate(request.args.to_dict())
            try:
                name, result = service.transfers.export(
                    scope, include_secret=query.include_secret == "true", workflow_id=query.workflow_id
                )
            except ValueError as error:
                raise NotFound(str(error)) from error
        response = Response(result, mimetype="application/x-yaml")
        filename = quote(f"{name}.snippet")
        response.headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{filename}"
        response.headers["Content-Type"] = "application/x-yaml"
        return response


@console_ns.route("/workspaces/current/customized-snippets/imports")
class CustomizedSnippetImportApi(Resource):
    @console_ns.doc("import_customized_snippet")
    @console_ns.doc(description="Import snippet from DSL")
    @console_ns.expect(console_ns.models.get(SnippetImportPayload.__name__))
    @console_ns.response(200, "Snippet imported successfully", console_ns.models[SnippetImportResponse.__name__])
    @console_ns.response(202, "Import pending confirmation", console_ns.models[SnippetImportResponse.__name__])
    @console_ns.response(400, "Import failed", console_ns.models[SnippetImportResponse.__name__])
    @console_account_admission()
    @edit_permission_required
    @rbac_permission_required(RBACCheck(RBACPermission.SNIPPETS_CREATE_AND_MODIFY, Workspace()))
    @model_validate(SnippetImportPayload)
    def post(self, req_data: SnippetImportPayload, request_context: RequestContext):
        """Import validated content, distinguishing failed, pending and completed outcomes."""
        result = application_services().snippet_console.transfers.load(
            request_context,
            import_mode=req_data.mode,
            yaml_content=req_data.yaml_content,
            yaml_url=req_data.yaml_url,
            snippet_id=req_data.snippet_id,
            name=req_data.name,
            description=req_data.description,
        )
        return result, {ImportStatus.FAILED: 400, ImportStatus.PENDING: 202}.get(result["status"], 200)


@console_ns.route("/workspaces/current/customized-snippets/imports/<string:import_id>/confirm")
class CustomizedSnippetImportConfirmApi(Resource):
    @console_ns.doc("confirm_snippet_import")
    @console_ns.doc(description="Confirm a pending snippet import")
    @console_ns.doc(params={"import_id": "Import ID to confirm"})
    @console_ns.response(200, "Import confirmed successfully", console_ns.models[SnippetImportResponse.__name__])
    @console_ns.response(400, "Import failed", console_ns.models[SnippetImportResponse.__name__])
    @console_account_admission()
    @edit_permission_required
    @rbac_permission_required(RBACCheck(RBACPermission.SNIPPETS_CREATE_AND_MODIFY, Workspace()))
    def post(self, request_context: RequestContext, import_id: str):
        """Confirm for the admitted actor and preserve the import failure envelope."""
        result = application_services().snippet_console.transfers.confirm(request_context, import_id)
        return result, 400 if result["status"] == ImportStatus.FAILED else 200


@console_ns.route("/workspaces/current/customized-snippets/<uuid:snippet_id>/check-dependencies")
class CustomizedSnippetCheckDependenciesApi(Resource):
    @console_ns.doc("check_snippet_dependencies")
    @console_ns.doc(description="Check dependencies for a snippet")
    @console_ns.doc(params={"snippet_id": "Snippet ID"})
    @console_ns.response(
        200,
        "Dependencies checked successfully",
        console_ns.models[SnippetDependencyCheckResponse.__name__],
    )
    @console_ns.response(404, "Snippet not found")
    @console_account_admission()
    @edit_permission_required
    @rbac_permission_required(RBACCheck(RBACPermission.SNIPPETS_CREATE_AND_MODIFY, Workspace()))
    def get(self, request_context: RequestContext, snippet_id: str):
        """Return unresolved dependencies only for a visible snippet."""
        with _snippet_errors():
            return application_services().snippet_console.transfers.dependencies(
                SnippetScope(request_context, str(snippet_id))
            ), 200


@console_ns.route("/workspaces/current/customized-snippets/<uuid:snippet_id>/use-count/increment")
class CustomizedSnippetUseCountIncrementApi(Resource):
    @console_ns.doc("increment_snippet_use_count")
    @console_ns.doc(description="Increment snippet use count by 1")
    @console_ns.doc(params={"snippet_id": "Snippet ID"})
    @console_ns.response(200, "Use count incremented successfully", console_ns.models[SnippetUseCountResponse.__name__])
    @console_ns.response(404, "Snippet not found")
    @console_account_admission()
    @edit_permission_required
    def post(self, request_context: RequestContext, snippet_id: str):
        """Return the new use count of the addressed workspace snippet."""
        with _snippet_errors():
            count = application_services().snippet_console.catalog.increment(
                SnippetScope(request_context, str(snippet_id))
            )
        return {"result": "success", "use_count": count}, 200

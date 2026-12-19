from __future__ import annotations

from http import HTTPStatus
from typing import Final

from flask_restx import Resource
from werkzeug.exceptions import BadRequest, NotFound

from constants.oauth_bearer import Scope
from constants.personal_access_token import PersonalAccessTokenPolicy
from controllers.common.rbac import RBACPermission
from controllers.openapi import openapi_ns
from controllers.openapi._contract import Effect, Example, Kind, endpoint, op_of
from controllers.openapi._errors import DraftNotFound, VersionNotFound, VersionNotRestorable, require_uuid
from controllers.openapi._hints import next_page_hint, page_after
from controllers.openapi._models import (
    DslIssueRow,
    Hint,
    ReleaseCheckName,
    ReleaseCheckResponse,
    ReleaseCheckRow,
    ReleaseState,
    RestoreResponse,
    VersionListQuery,
    VersionListResponse,
    VersionRow,
)
from controllers.openapi.app_dsl import AppDslExportApi
from controllers.openapi.app_run import draft_test_hint
from controllers.openapi.auth.admission import AppCallerContext
from controllers.openapi.auth.requirements import EDITOR_ROLES, account_app_guards
from extensions.ext_application_services import application_services
from machinery.context import AppRequestContext
from services.errors.app import ConsoleAppNotFoundError, IsDraftWorkflowError, WorkflowNotFoundError
from services.workflow.graph_contracts import GRAPH_MODES
from services.workflow.version_contracts import DraftMissingError, RevisionKind, VersionQuery

VERSION_READ_GUARDS: Final = account_app_guards(
    RBACPermission.APP_VIEW_LAYOUT, scope=Scope.APPS_READ, roles=EDITOR_ROLES, modes=GRAPH_MODES
)
RELEASE_GUARDS: Final = account_app_guards(
    RBACPermission.APP_RELEASE_AND_VERSION, scope=Scope.WORKSPACE_WRITE, roles=EDITOR_ROLES, modes=GRAPH_MODES
)


@openapi_ns.route("/apps/<string:app_id>/versions")
class AppVersionListApi(Resource):
    @endpoint(
        op="get.console_app.version",
        context="app",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="List published versions, newest first",
        examples=(
            Example(title="Latest versions", input={"app_id": "<app_id>"}),
            Example(title="Only named versions", input={"app_id": "<app_id>", "named_only": True}),
        ),
        requirements=VERSION_READ_GUARDS,
        query=VersionListQuery,
        returns=(HTTPStatus.OK, VersionListResponse, "Version list"),
    )
    def get(self, ctx: AppRequestContext, app_id: str, *, query: VersionListQuery):
        """Return published summaries and a next-page hint only when another page exists."""
        try:
            workflows, has_more = application_services().workflow_versions.queries.published_history(
                ctx, VersionQuery(query.page, query.limit, query.named_only)
            )
        except ConsoleAppNotFoundError as exc:
            raise NotFound(str(exc)) from exc
        page = VersionListResponse(
            page=query.page,
            limit=query.limit,
            has_more=has_more,
            data=[VersionRow.model_validate(row) for row in workflows],
        )
        page.hints = next_page_hint(
            op=op_of(AppVersionListApi.get),
            path_args={"app_id": ctx.app_id},
            query=query,
            page=page_after(page=query.page, limit=query.limit, has_more=has_more),
        )
        return page


@openapi_ns.route("/apps/<string:app_id>/versions/<string:version_id>:restore")
class AppVersionRestoreApi(Resource):
    @endpoint(
        op="restore.console_app.version",
        context="app_caller",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        effect=Effect.DESTRUCTIVE,
        summary="Copy a published version into the draft; publish again to make it live",
        examples=(
            Example(title="Restore an older version", input={"app_id": "<app_id>", "version_id": "<version_id>"}),
        ),
        requirements=RELEASE_GUARDS,
        returns=(HTTPStatus.OK, RestoreResponse, "Restored into the draft"),
    )
    def post(self, ctx: AppCallerContext, app_id: str, version_id: str):
        """Validate the ID before restoring and return the token used by DSL imports."""
        version_id = require_uuid(version_id, not_found=VersionNotFound)
        try:
            draft = application_services().workflow_versions.restore(ctx, version_id, ctx.caller_id, RevisionKind.DSL)
        except ConsoleAppNotFoundError as exc:
            raise NotFound(str(exc)) from exc
        except IsDraftWorkflowError as exc:
            raise VersionNotRestorable() from exc
        except WorkflowNotFoundError as exc:
            raise VersionNotFound() from exc
        except ValueError as exc:
            raise BadRequest(str(exc)) from exc
        return RestoreResponse(result="success", draft_hash=draft.revision)


@openapi_ns.route("/apps/<string:app_id>/release:check")
class ReleaseCheckApi(Resource):
    @endpoint(
        op="check.console_app.release",
        context="app",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Is the draft ready to publish: draft valid, last test passed on this draft, and what changed",
        examples=(Example(title="Before publishing", input={"app_id": "<app_id>"}),),
        requirements=VERSION_READ_GUARDS,
        returns=(HTTPStatus.OK, ReleaseCheckResponse, "Release check"),
    )
    def get(self, ctx: AppRequestContext, app_id: str):
        """Render readiness, diagnostics and mode-specific next actions for the admitted app."""
        try:
            result = application_services().workflow_versions.check_release(ctx)
        except DraftMissingError as exc:
            raise DraftNotFound() from exc
        except ConsoleAppNotFoundError as exc:
            raise NotFound(str(exc)) from exc
        issues = result.issues
        tested = result.tested
        checks = [
            ReleaseCheckRow(
                name=ReleaseCheckName.DRAFT_VALID,
                passed=not issues,
                detail=f"{len(issues)} issue(s)" if issues else "No issues",
            ),
            ReleaseCheckRow(
                name=ReleaseCheckName.TESTED,
                passed=tested,
                detail="The last draft test passed on this draft"
                if tested
                else "No passing draft test on the current draft",
            ),
        ]
        hints = []
        if issues:
            hints.append(
                Hint(
                    summary="Export the draft, fix each issue by its loc, then check and import",
                    op=op_of(AppDslExportApi.get),
                    input={"app_id": ctx.app_id},
                )
            )
        if not tested:
            hints.append(
                draft_test_hint(result.mode, app_id=ctx.app_id, summary="Run the draft on the acceptance cases")
            )
        return ReleaseCheckResponse(
            ready=result.ready,
            checks=checks,
            issues=[DslIssueRow.of(i) for i in issues],
            state=ReleaseState(service_api_enabled=result.enable_api, webapp_enabled=result.enable_site),
            changes=result.changes,
            hints=hints,
        )

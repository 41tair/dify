from __future__ import annotations

from collections.abc import Callable
from functools import partial, wraps
from typing import Any

from flask import request
from werkzeug.exceptions import HTTPException, NotFound

from constants.oauth_bearer import TokenType
from controllers.openapi import api
from controllers.openapi._audit import emit_personal_request, personal_audit_targets
from controllers.openapi.auth.bearer import admit_bearer
from controllers.openapi.auth.context import Context
from controllers.openapi.auth.pipelines import pipeline_for_subject
from controllers.openapi.auth.spec import EndpointSpec, Kind
from controllers.openapi.auth.subjects import subject_from_auth
from core.db.session_factory import session_factory
from machinery.logging_context import get_trace_id


class AuthRouter:
    def guard(self, spec: EndpointSpec) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def decorator(view: Callable[..., Any]) -> Callable[..., Any]:
            @wraps(view)
            def decorated(*args: Any, **kwargs: Any) -> Any:
                return self._execute(spec, partial(view, *args, **kwargs))

            return decorated

        return decorator

    def _execute(self, spec: EndpointSpec, call: Callable[..., Any]) -> Any:
        """Dispatch a guarded Flask request and return its handler response.

        Hidden routes fail with 404 before license or bearer admission. Only authenticated
        callers enter the session. Roll back on failure and audit PAT outcomes in either case.
        """
        if not spec.is_visible():
            raise NotFound()
        auth = admit_bearer()
        subject = subject_from_auth(auth)
        pipeline = pipeline_for_subject(subject)

        # The pipeline closes the admission session before handlers that use only
        # identity values or no context; ORM handlers keep sharing it.
        with session_factory.create_session() as session:
            ctx = Context(
                subject,
                session,
                dict(request.view_args or {}),
                trace_id=get_trace_id() or request.headers.get("X-Trace-Id"),
                pat_policy=spec.pat_policy,
                grant_scopes=spec.grant_scopes_for(request.method),
            )
            status = 500
            try:
                result = pipeline.run(
                    subject=subject,
                    auth=auth,
                    spec=spec,
                    ctx=ctx,
                    session=session,
                    call=call,
                )
                session.commit()
                status = result.status_code if hasattr(result, "status_code") else 200
                if isinstance(result, tuple) and len(result) > 1 and isinstance(result[1], int):
                    status = result[1]
                return result
            except Exception as error:
                if isinstance(error, HTTPException):
                    status = error.code or 500
                else:
                    try:
                        status, _ = api.resolve_error(type(error))
                    except ValueError:
                        status = 500
                session.rollback()  # guard-ignore: no-new-controller-sqlalchemy -- the router owns the rollback
                raise
            finally:
                if auth.token_type is TokenType.PERSONAL_ACCESS:
                    # Only reviewed target fields with UUID values enter audit records.
                    targets = {"workspace_id": request.args.get("workspace_id"), **(request.view_args or {})}
                    emit_personal_request(
                        token_id=str(auth.token_id),
                        account_id=str(auth.account_id),
                        operation=spec.catalog.op,
                        target_route=request.url_rule.rule if request.url_rule else "",
                        target_ids=personal_audit_targets(targets),
                        http_status=status,
                        streaming=spec.catalog.kind is Kind.SSE,
                        trace_id=get_trace_id(),
                    )


subject_router = AuthRouter()

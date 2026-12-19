"""Translate an admitted OpenAPI caller to the legacy generation runtime at launch only."""

import logging
from collections.abc import Iterable, Mapping

from sqlalchemy.orm import Session, sessionmaker

from enums.app import AppMode
from enums.creator import CreatorUserRole
from libs.stream import close_stream
from models.account import Account
from models.enums import AppStatus, EndUserType
from models.model import EndUser
from repositories.conversation_access import original_run_creator
from runtime_contracts.generation import InvokeFrom
from services.account.adapters import AccountIdentityGateway
from services.app_generate_service import AppGenerateService
from services.app_service import AppService
from services.run_job.contracts import JobOwner, RunPlan
from services.run_job.generation import RunAppUnavailableError, RunCallerMissingError

# Preserve the audit logger consumed by existing exporters.
logger = logging.getLogger("controllers.openapi._audit")
EVENT_APP_RUN_OPENAPI = "app.run.openapi"


class OpenApiGenerationRuntime:
    def __init__(
        self, *, sessions: sessionmaker[Session], accounts: AccountIdentityGateway, generation: AppGenerateService
    ) -> None:
        self._sessions = sessions
        self._accounts = accounts
        self._generation = generation

    def generate(
        self,
        *,
        owner: JobOwner,
        mode: AppMode,
        resource_access: bool,
        args: Mapping[str, object],
        invoke_from: InvokeFrom,
        plan: RunPlan | None,
    ) -> Iterable[str]:
        """Recheck app and user scope, releasing the session before any stream read."""
        account = (
            self._accounts.get_account_by_id(owner.caller_id, workspace_id=owner.tenant_id)
            if owner.caller_role == CreatorUserRole.ACCOUNT
            else None
        )
        if account is not None and account.current_tenant_id != owner.tenant_id:
            raise RunCallerMissingError
        frames: Iterable[str] = ()
        try:
            with self._sessions(expire_on_commit=False) as session:
                app = AppService.get_app_in_workspace(tenant_id=owner.tenant_id, app_id=owner.app_id, session=session)
                if (
                    app is None
                    or app.status != AppStatus.NORMAL
                    or app.mode != mode
                    or (resource_access and not app.enable_api)
                ):
                    raise RunAppUnavailableError
                user: Account | EndUser | None = account
                if owner.caller_role == CreatorUserRole.END_USER:
                    user = original_run_creator(
                        session,
                        tenant_id=owner.tenant_id,
                        app_id=owner.app_id,
                        end_user_id=owner.caller_id,
                    )
                    if user is not None and user.type != EndUserType.OPENAPI:
                        raise RunCallerMissingError
                if user is None:
                    raise RunCallerMissingError
                session.commit()
                if plan is None:
                    frames = self._generation.generate(
                        session=session,
                        app_model=app,
                        user=user,
                        args=args,
                        invoke_from=invoke_from,
                        streaming=True,
                    )
                else:
                    frames = self._generation.generate(
                        session=session,
                        app_model=app,
                        user=user,
                        args=args,
                        invoke_from=invoke_from,
                        streaming=True,
                        streamed_run_id=plan.run_id,
                        stream_idle_timeout=plan.idle_timeout_seconds,
                    )
                session.commit()
                return frames
        except BaseException:
            close_stream(frames)
            raise


def emit_app_run(
    *,
    app_id: str,
    tenant_id: str,
    caller_kind: str,
    mode: str,
    surface: str,
) -> None:
    logger.info(
        "audit: %s app_id=%s tenant_id=%s caller_kind=%s mode=%s surface=%s",
        EVENT_APP_RUN_OPENAPI,
        app_id,
        tenant_id,
        caller_kind,
        mode,
        surface,
        extra={
            "audit": True,
            "event": EVENT_APP_RUN_OPENAPI,
            "app_id": app_id,
            "tenant_id": tenant_id,
            "caller_kind": caller_kind,
            "mode": mode,
            "surface": surface,
        },
    )

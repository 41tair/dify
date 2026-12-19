"""Read Studio-visible App state in one short session.

Reuse Agent, key and MCP query predicates inside that session. Workflow runs
and message statistics are read separately after this projection returns.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from libs.helper import escape_like_pattern
from libs.pagination import PaginatedResult, clamp_pagination
from libs.url_utils import normalize_api_base_url
from models import Account, Tenant
from models.agent import (
    Agent,
    AgentConfigRevision,
    AgentConfigSnapshot,
)
from models.enums import AppStatus, AppTriggerType
from models.model import ApiToken, App, AppMCPServer, AppMode, Site
from models.trigger import AppTrigger, WorkflowWebhookTrigger
from models.workflow import Workflow
from repositories.agent.agent_app_queries import active_app_backed_agent_filter
from repositories.agent.agent_version_queries import visible_version_ids
from repositories.agent.publish_visibility import (
    agent_has_workflow_callable_active_snapshot,
    workflow_callable_active_snapshot_filter,
)
from repositories.app.api_key_repository import app_key_query
from repositories.app.mcp_server_repository import app_mcp_server_query
from services.entities.app_entities import RECENT_APP_MODES
from services.entities.enterprise_app import (
    WORKFLOW_APP_MODES,
    EnterpriseAppApi,
    EnterpriseAppCreator,
    EnterpriseAppListEntry,
    EnterpriseAppListParams,
    EnterpriseAppMCPServer,
    EnterpriseAppPublishedVersion,
    EnterpriseAppRecord,
    EnterpriseAppSite,
    EnterpriseAppSummary,
    EnterpriseAppTrigger,
)

# App modes a Studio user can open from the app list.
ENTERPRISE_APP_LIST_MODES: tuple[AppMode, ...] = (*RECENT_APP_MODES, AppMode.AGENT)

# Outer joins: the workspace and creator columns are None at runtime when the row is missing.
_SummaryRow = tuple[App, str, str, str, str]


def _creator(account_id: str | None, name: str | None, email: str | None) -> EnterpriseAppCreator | None:
    """Build a creator from outer-joined Account columns, which are all None when the row is missing."""
    if account_id is None or name is None or email is None:
        return None
    return EnterpriseAppCreator(id=account_id, name=name, email=email)


def _studio_visible_condition() -> sa.ColumnElement[bool]:
    """Match Studio's app list across all workspaces.

    Agent Apps are listed only while bound to an active roster Agent, which also
    excludes the hidden runtime backing Apps of workflow-only Agents.
    """
    roster_agent = (
        sa.exists().where(active_app_backed_agent_filter(App.tenant_id), Agent.app_id == App.id).correlate(App)
    )
    return sa.and_(
        App.is_universal.is_(False),
        App.status == AppStatus.NORMAL,
        App.mode.in_(ENTERPRISE_APP_LIST_MODES),
        sa.or_(App.mode != AppMode.AGENT, roster_agent),
    )


def _summary_query() -> sa.Select[_SummaryRow]:
    # TODO: read workspace names and creators through the workspace and account
    # domain repositories once they can serve batch lookups.
    return (
        sa.select(App, Tenant.name, Account.id, Account.name, Account.email)
        .outerjoin(Tenant, Tenant.id == App.tenant_id)
        .outerjoin(Account, Account.id == App.created_by)
    )


def _summary(row: sa.Row[_SummaryRow]) -> EnterpriseAppSummary:
    app, workspace_name, creator_id, creator_name, creator_email = row
    return EnterpriseAppSummary(
        id=app.id,
        name=app.name,
        description=app.description,
        mode=app.mode.value,
        icon_type=app.icon_type,
        icon=app.icon,
        icon_background=app.icon_background,
        workspace_id=app.tenant_id,
        workspace_name=workspace_name,
        created_by=_creator(creator_id, creator_name, creator_email),
        created_at=app.created_at,
        updated_at=app.updated_at,
    )


class EnterpriseAppRepository:
    def __init__(self, *, session_factory: sessionmaker[Session], app_web_url: str, service_api_url: str) -> None:
        self._session_factory = session_factory
        self._app_base_url = app_web_url.rstrip("/") or None
        self._api_base_url = normalize_api_base_url(service_api_url) if service_api_url else None

    def list_apps(self, params: EnterpriseAppListParams) -> PaginatedResult[EnterpriseAppListEntry]:
        """Return detached Studio-visible records and publication flags for a validated enterprise query."""
        filters = [_studio_visible_condition()]
        if params.workspace_ids:
            filters.append(App.tenant_id.in_(params.workspace_ids))
        if params.modes:
            filters.append(App.mode.in_([AppMode(mode) for mode in params.modes]))
        if params.name:
            filters.append(App.name.ilike(f"%{escape_like_pattern(params.name)}%", escape="\\"))

        sort_column = sa.func.lower(App.name) if params.sort_by == "name" else App.created_at
        order_by = sort_column.asc() if params.sort_order == "asc" else sort_column.desc()
        page, limit = clamp_pagination(params.page, params.limit)

        with self._session_factory() as session:
            total = session.scalar(sa.select(sa.func.count()).select_from(App).where(*filters)) or 0
            rows = session.execute(
                _summary_query()
                .where(*filters)
                # App id breaks ties so page boundaries stay stable.
                .order_by(order_by, App.id.asc())
                .offset((page - 1) * limit)
                .limit(limit)
            ).all()
            published = self._published_app_ids(session, [row[0] for row in rows])
            items = [EnterpriseAppListEntry(app=_summary(row), published=row[0].id in published) for row in rows]
        return PaginatedResult(items=items, total=total, page=page, per_page=limit)

    def get_app(self, app_id: str) -> EnterpriseAppRecord | None:
        """Project the visible App and its owned access points, or return None for hidden or missing Apps."""
        with self._session_factory() as session:
            row = session.execute(_summary_query().where(App.id == app_id, _studio_visible_condition())).one_or_none()
            if row is None:
                return None
            app = row[0]
            published_version, published_version_count = self._published_versions(session, app)
            manual_entry = not self._published_trigger_entry(session, app)
            return EnterpriseAppRecord(
                app=_summary(row),
                published_version=published_version,
                published_version_count=published_version_count,
                site=EnterpriseAppSite(
                    enabled=app.enable_site,
                    code=self._site_code(session, app),
                    app_base_url=self._app_base_url,
                )
                if manual_entry
                else None,
                api=EnterpriseAppApi(
                    enabled=app.enable_api,
                    base_url=self._api_base_url,
                    api_key_count=self._api_key_count(session, app),
                )
                if manual_entry
                else None,
                mcp_server=self._mcp_server(session, app) if manual_entry else None,
                triggers=self._triggers(session, app),
            )

    @staticmethod
    def _published_trigger_entry(session: Session, app: App) -> bool:
        """Whether the published workflow starts from a trigger, matching AppGenerateService's run check."""
        # TODO: move to the workflow domain repository once it exists.
        if app.mode != AppMode.WORKFLOW or not app.workflow_id:
            return False
        workflow = session.scalar(
            sa.select(Workflow).where(
                Workflow.id == app.workflow_id, Workflow.app_id == app.id, Workflow.tenant_id == app.tenant_id
            )
        )
        return workflow is not None and workflow.has_trigger_node()

    @staticmethod
    def _site_code(session: Session, app: App) -> str | None:
        # TODO: move to the site domain repository once it has a read side.
        return session.scalar(sa.select(Site.code).where(Site.app_id == app.id).limit(1))

    @staticmethod
    def _api_key_count(session: Session, app: App) -> int:
        """Count only keys owned by this verified App, including unscoped historical keys."""
        statement = app_key_query(app.tenant_id, app.id).with_only_columns(sa.func.count(ApiToken.id))
        return session.scalar(statement) or 0

    @staticmethod
    def _published_app_ids(session: Session, apps: Sequence[App]) -> set[str]:
        """Batch form of the published_version check: ids whose detail reports a published version."""
        workflow_app_ids = [app.id for app in apps if app.mode in WORKFLOW_APP_MODES]
        agent_app_ids = [app.id for app in apps if app.mode == AppMode.AGENT]
        published: set[str] = set()
        if workflow_app_ids:
            published.update(
                session.scalars(
                    sa.select(App.id)
                    .join(
                        Workflow,
                        sa.and_(
                            Workflow.id == App.workflow_id,
                            Workflow.app_id == App.id,
                            Workflow.tenant_id == App.tenant_id,
                        ),
                    )
                    .where(App.id.in_(workflow_app_ids))
                )
            )
        if agent_app_ids:
            published.update(
                session.scalars(
                    sa.select(App.id)
                    .join(Agent, sa.and_(active_app_backed_agent_filter(App.tenant_id), Agent.app_id == App.id))
                    .join(
                        AgentConfigSnapshot,
                        sa.and_(
                            AgentConfigSnapshot.id == Agent.active_config_snapshot_id,
                            AgentConfigSnapshot.agent_id == Agent.id,
                            AgentConfigSnapshot.tenant_id == Agent.tenant_id,
                        ),
                    )
                    .where(App.id.in_(agent_app_ids), workflow_callable_active_snapshot_filter())
                )
            )
        return published

    @classmethod
    def _published_versions(cls, session: Session, app: App) -> tuple[EnterpriseAppPublishedVersion | None, int]:
        """Return the served version and the size of the version history Studio shows."""
        if app.mode in WORKFLOW_APP_MODES:
            return cls._published_workflow(session, app)
        if app.mode == AppMode.AGENT:
            return cls._published_agent_snapshot(session, app)
        return None, 0

    @staticmethod
    def _published_workflow(session: Session, app: App) -> tuple[EnterpriseAppPublishedVersion | None, int]:
        # TODO: move to the workflow domain repository once it exists.
        count = (
            session.scalar(
                sa.select(sa.func.count())
                .select_from(Workflow)
                .where(
                    Workflow.tenant_id == app.tenant_id,
                    Workflow.app_id == app.id,
                    Workflow.version != Workflow.VERSION_DRAFT,
                )
            )
            or 0
        )
        if not app.workflow_id:
            return None, count
        row = session.execute(
            sa.select(
                Workflow.id,
                Workflow.version,
                Workflow.version_number,
                Workflow.marked_name,
                Workflow.marked_comment,
                Workflow.created_at,
                Account.id,
                Account.name,
                Account.email,
            )
            .outerjoin(Account, Account.id == Workflow.created_by)
            .where(Workflow.id == app.workflow_id, Workflow.app_id == app.id, Workflow.tenant_id == app.tenant_id)
        ).one_or_none()
        if row is None:
            return None, count
        workflow_id, version, version_number, marked_name, marked_comment, created_at, *creator = row
        return (
            EnterpriseAppPublishedVersion(
                id=workflow_id,
                version=version,
                version_number=version_number,
                marked_name=marked_name,
                marked_comment=marked_comment,
                created_by=_creator(*creator),
                published_at=created_at,
            ),
            count,
        )

    @staticmethod
    def _published_agent_snapshot(session: Session, app: App) -> tuple[EnterpriseAppPublishedVersion | None, int]:
        agent = session.scalar(
            sa.select(Agent).where(active_app_backed_agent_filter(app.tenant_id), Agent.app_id == app.id).limit(1)
        )
        if agent is None:
            return None, 0
        agent_id, snapshot_id = agent.id, agent.active_config_snapshot_id
        visible = visible_version_ids(tenant_id=app.tenant_id, agent_id=agent_id, agent=agent)
        history = session.scalars(
            sa.select(AgentConfigSnapshot.id)
            .where(
                AgentConfigSnapshot.tenant_id == app.tenant_id,
                AgentConfigSnapshot.agent_id == agent_id,
                AgentConfigSnapshot.id.in_(sa.select(visible.c.current_snapshot_id)),
            )
            .order_by(AgentConfigSnapshot.version.asc())
        ).all()
        # Draft edits do not revoke the live snapshot, while a never-published
        # seed snapshot is not served; match the runtime check.
        if not snapshot_id or not agent_has_workflow_callable_active_snapshot(session=session, agent=agent):
            return None, len(history)
        snapshot = session.execute(
            sa.select(
                AgentConfigSnapshot.version_note,
                AgentConfigSnapshot.created_at,
                Account.id,
                Account.name,
                Account.email,
            )
            .outerjoin(Account, Account.id == AgentConfigSnapshot.created_by)
            .where(
                AgentConfigSnapshot.tenant_id == app.tenant_id,
                AgentConfigSnapshot.agent_id == agent_id,
                AgentConfigSnapshot.id == snapshot_id,
            )
        ).one_or_none()
        if snapshot is None:
            return None, len(history)
        version_note, created_at, *creator = snapshot
        # Restoring an older version re-serves an existing snapshot, so the
        # latest revision pointing at it is when it went live.
        published_at = session.scalar(
            sa.select(sa.func.max(AgentConfigRevision.created_at)).where(
                AgentConfigRevision.tenant_id == app.tenant_id,
                AgentConfigRevision.agent_id == agent_id,
                AgentConfigRevision.current_snapshot_id == snapshot_id,
            )
        )
        # Studio numbers history entries from 1 in snapshot version order.
        version_numbers = {history_id: number for number, history_id in enumerate(history, start=1)}
        return (
            EnterpriseAppPublishedVersion(
                id=snapshot_id,
                version=None,
                version_number=version_numbers.get(snapshot_id),
                marked_name=None,
                marked_comment=version_note,
                created_by=_creator(*creator),
                published_at=published_at or created_at,
            ),
            len(history),
        )

    @staticmethod
    def _mcp_server(session: Session, app: App) -> EnterpriseAppMCPServer | None:
        """Return the App's public MCP access point or None if its workspace has no matching server."""
        server = session.execute(
            app_mcp_server_query(app.tenant_id, app.id).with_only_columns(AppMCPServer.status, AppMCPServer.server_code)
        ).one_or_none()
        return EnterpriseAppMCPServer(*server) if server else None

    @staticmethod
    def _triggers(session: Session, app: App) -> Sequence[EnterpriseAppTrigger]:
        # TODO: move to the trigger domain repository once it exists.
        if app.mode != AppMode.WORKFLOW:
            return []
        # Keyed loosely to match the nullable AppTrigger.node_id lookups below.
        webhooks: dict[str | None, str] = {
            webhook.node_id: webhook.webhook_url
            for webhook in session.scalars(
                sa.select(WorkflowWebhookTrigger).where(
                    WorkflowWebhookTrigger.tenant_id == app.tenant_id, WorkflowWebhookTrigger.app_id == app.id
                )
            )
        }
        triggers = session.scalars(
            sa.select(AppTrigger)
            .where(AppTrigger.tenant_id == app.tenant_id, AppTrigger.app_id == app.id)
            .order_by(AppTrigger.created_at.desc(), AppTrigger.id.desc())
        )
        return [
            EnterpriseAppTrigger(
                id=trigger.id,
                node_id=trigger.node_id,
                title=trigger.title,
                trigger_type=trigger.trigger_type,
                provider_name=trigger.provider_name,
                status=trigger.status,
                webhook_url=(
                    webhooks.get(trigger.node_id) if trigger.trigger_type == AppTriggerType.TRIGGER_WEBHOOK else None
                ),
            )
            for trigger in triggers
        ]

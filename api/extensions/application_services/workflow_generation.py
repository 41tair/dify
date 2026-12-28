"""Compose request-local fragment discovery while the admitted Flask context is available."""

import logging

from core.db.session_factory import get_session_maker
from core.human_input_v2.shared import AccountId, TenantId
from core.workflow.generator.tool_catalogue import build_tool_catalogue
from repositories.human_input_v2.im_channel_repository import IMChannelStatus
from repositories.human_input_v2.sqlalchemy_contact_repository import (
    SQLAlchemyContactIMBindingRepository,
    SQLAlchemyContactRepository,
)
from repositories.human_input_v2.sqlalchemy_im_channel_repository import (
    DeploymentIMChannelReader,
    WorkspaceIMChannelReader,
)
from services.feature_service import FeatureService
from services.trigger.provider_query import TriggerProviderQuery
from services.workflow_generation.fragment_capabilities import Workspace

logger = logging.getLogger(__name__)


def _recipient(tenant_id: TenantId, account_id: AccountId) -> tuple[str, str]:
    """Read only the admitted author's connected IM binding. Missing setup leaves the draft unbound."""
    central = FeatureService.is_im_centrally_managed()
    with get_session_maker()() as session:
        channel = (
            DeploymentIMChannelReader(session) if central else WorkspaceIMChannelReader(session, tenant_id)
        ).get()
        if channel and channel.status == IMChannelStatus.CONNECTED:
            contact = SQLAlchemyContactRepository(session).get_contact_by_account_id(tenant_id, account_id)
            if contact and SQLAlchemyContactIMBindingRepository(session, channel).get_im_bindings(
                tenant_id, [contact.id]
            ):
                return channel.provider.value, contact.id
    return "", ""


def fragment_workspace(providers: TriggerProviderQuery, tenant_id: str, account_id: str) -> Workspace:
    """Collect independent metadata sources before dispatch. Failed sources leave snapshot discovery usable."""
    tools = []
    triggers = []
    provider = contact = ""
    try:
        tools = build_tool_catalogue(tenant_id)
    except Exception:
        logger.exception("Unable to discover workflow tools")
    try:
        triggers = providers.list(tenant_id=tenant_id)
    except Exception:
        logger.exception("Unable to discover workflow triggers")
    try:
        provider, contact = _recipient(TenantId(tenant_id), AccountId(account_id))
    except Exception:
        logger.exception("Unable to resolve the workflow author's IM binding")
    return Workspace(tools=tools, triggers=triggers, im_provider=provider, contact_id=contact)

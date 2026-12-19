"""Admit and dispatch native webhooks without retaining a request or database session."""

import json
import logging
from collections.abc import Callable, Sequence
from typing import Protocol

from domain.workflow.webhook import WebhookData
from domain.workflow.webhook_inputs import RawWebhookDataDict, validate_webhook_inputs
from enums import QuotaType
from graphon.file import File
from services.async_workflow_service import TriggerWorkflowDispatcher
from services.errors.app import QuotaExceededError
from services.trigger.debug_events import WebhookDebugEvent
from services.trigger.webhook_contracts import (
    NoWebhookListenerError,
    ReadWebhook,
    UnavailableWebhook,
    WebhookContext,
    WebhookNotFoundError,
    WebhookReceipt,
    build_webhook_workflow_inputs,
)
from services.trigger.workflow_dispatch_service import TriggerEndUserProvisioner
from services.workflow.entities import TriggerActor, WebhookTriggerData

logger = logging.getLogger(__name__)


class WebhookCharge(Protocol):
    """The trigger reservation is committed after dispatch or released on failure."""

    def commit(self) -> None: ...
    def refund(self) -> None: ...


class WebhookDebugDispatch(Protocol):
    def __call__(self, *, tenant_id: str, app_id: str, event: WebhookDebugEvent) -> int:
        """Deliver once to matching listeners and return their count, including zero."""
        ...


class WebhookQuery(Protocol):
    """Resolve the public binding, then scope all reads to its tenant, app and node.

    Return detached data after closing the session. Missing bindings, workflows
    and nodes raise WebhookNotFoundError. Inactive production bindings short
    circuit before graph lookup. Drafts need no production trigger.
    """

    def get_webhook_context(self, *, webhook_id: str, debug: bool) -> WebhookContext | UnavailableWebhook: ...


class WebhookFiles(Protocol):
    def create(self, *, tenant_id: str, user_id: str, content: bytes, mimetype: str) -> File: ...


class WebhookBindingWriter(Protocol):
    def __call__(self, *, tenant_id: str, app_id: str, created_by: str | None, node_ids: Sequence[str]) -> None: ...


class WebhookBindingService:
    MAX_WEBHOOK_NODES_PER_WORKFLOW = 5

    def __init__(self, *, sync_bindings: WebhookBindingWriter) -> None:
        self._sync_bindings = sync_bindings

    def sync(self, *, tenant_id: str, app_id: str, created_by: str | None, node_ids: Sequence[str]) -> None:
        if len(node_ids) > self.MAX_WEBHOOK_NODES_PER_WORKFLOW:
            raise ValueError(
                "Workflow exceeds maximum webhook node limit. "
                f"Found {len(node_ids)} webhook nodes, maximum allowed is {self.MAX_WEBHOOK_NODES_PER_WORKFLOW}"
            )
        self._sync_bindings(tenant_id=tenant_id, app_id=app_id, created_by=created_by, node_ids=node_ids)


class WebhookService:
    def __init__(
        self,
        *,
        webhooks: WebhookQuery,
        end_users: TriggerEndUserProvisioner,
        dispatch: TriggerWorkflowDispatcher,
        reserve_quota: Callable[[QuotaType, str], WebhookCharge],
        mark_rate_limited: Callable[[str], None],
    ) -> None:
        """Bind the admission, actor and dispatch ports without reserving quota."""
        self._webhooks = webhooks
        self._end_users = end_users
        self._dispatch = dispatch
        self._reserve_quota = reserve_quota
        self._mark_rate_limited = mark_rate_limited

    def prepare(self, *, webhook_id: str, debug: bool) -> WebhookContext:
        """Resolve a draft or published node before reading input, rejecting inactive triggers."""
        context = self._webhooks.get_webhook_context(webhook_id=webhook_id, debug=debug)
        if isinstance(context, UnavailableWebhook):
            if context.rate_limited:
                raise QuotaExceededError(feature=QuotaType.TRIGGER.value, tenant_id=context.tenant_id, required=1)
            raise WebhookNotFoundError(f"Webhook trigger is disabled for webhook {webhook_id}")
        return context

    def resolve_actor(self, *, context: WebhookContext) -> TriggerActor:
        """Obtain the admitted app's trigger actor for uploads or production dispatch."""
        return self._end_users.get_or_create_trigger_end_user(tenant_id=context.tenant_id, app_id=context.app_id)

    def execute(
        self,
        *,
        context: WebhookContext,
        data: RawWebhookDataDict,
        actor: TriggerActor,
    ) -> None:
        """Dispatch validated production inputs for the admitted actor.

        Only trigger reservation denial marks the tenant. Any subsequent
        dispatch failure releases the trigger reservation and propagates.
        """
        try:
            charge = self._reserve_quota(QuotaType.TRIGGER, context.tenant_id)
        except QuotaExceededError:
            self._mark_rate_limited(context.tenant_id)
            raise
        try:
            self._dispatch.trigger_workflow_async(
                actor=actor,
                trigger_data=WebhookTriggerData(
                    tenant_id=context.tenant_id,
                    app_id=context.app_id,
                    workflow_id=context.workflow_id,
                    root_node_id=context.node_id,
                    inputs=build_webhook_workflow_inputs(data),
                ),
            )
            charge.commit()
        except Exception:
            charge.refund()
            raise


class WebhookRequestService:
    """Read one admitted request, delivering to exactly one of the draft and production paths."""

    def __init__(
        self,
        *,
        webhooks: WebhookService,
        files: WebhookFiles,
        dispatch_debug: WebhookDebugDispatch,
        execution_url: Callable[[str], str],
        body_limit: Callable[[], int],
        now: Callable[[], float],
    ) -> None:
        """Bind shared trigger capabilities without retaining any request-scoped state."""
        self._webhooks = webhooks
        self._files = files
        self._dispatch_debug = dispatch_debug
        self._execution_url = execution_url
        self._body_limit = body_limit
        self._now = now

    def handle(self, *, webhook_id: str, debug: bool, read: ReadWebhook) -> WebhookReceipt:
        """Admit the identifier before reading. Only successful delivery earns a receipt.

        Uploads need an actor during extraction, even on draft requests. Otherwise
        only a validated production request provisions an actor or reserves quota.
        """
        context = self._webhooks.prepare(webhook_id=webhook_id, debug=debug)
        actor: TriggerActor | None = None

        def resolve_actor() -> TriggerActor:
            """Provision once on first use and share the actor across uploads and dispatch."""
            nonlocal actor
            if actor is None:
                actor = self._webhooks.resolve_actor(context=context)
            return actor

        def store_file(content: bytes, mimetype: str) -> File:
            """Persist an extracted part under the admitted tenant and trigger actor."""
            return self._files.create(
                tenant_id=context.tenant_id, user_id=resolve_actor().id, content=content, mimetype=mimetype
            )

        raw = read(store_file, self._body_limit())
        node = WebhookData.model_validate(context.node_config["data"], from_attributes=True)
        data = validate_webhook_inputs(raw, node)
        if debug:
            self._deliver_debug(context, data)
        else:
            self._webhooks.execute(context=context, data=data, actor=resolve_actor())
        return _receipt(node)

    def _deliver_debug(self, context: WebhookContext, data: RawWebhookDataDict) -> None:
        """Deliver validated draft inputs only to matching listeners or report the published target."""
        event = WebhookDebugEvent(
            request_id=f"webhook_debug_{context.webhook_id}_{int(self._now() * 1000)}",
            timestamp=int(self._now()),
            node_id=context.node_id,
            payload={"inputs": build_webhook_workflow_inputs(data), "webhook_data": data, "method": data["method"]},
        )
        if self._dispatch_debug(tenant_id=context.tenant_id, app_id=context.app_id, event=event) == 0:
            logger.warning(
                "Webhook debug request dropped without an active listener for webhook %s (tenant=%s, app=%s, node=%s)",
                context.webhook_id,
                context.tenant_id,
                context.app_id,
                context.node_id,
            )
            raise NoWebhookListenerError(self._execution_url(context.webhook_id))


def _receipt(node: WebhookData) -> WebhookReceipt:
    """Preserve configured objects and arrays, wrapping scalar or malformed text as a message."""
    body = node.response_body
    if not body:
        return WebhookReceipt(node.status_code, {"status": "success", "message": "Webhook processed successfully"})
    if body.strip().startswith(("{", "[")):
        try:
            return WebhookReceipt(node.status_code, json.loads(body))
        except (ValueError, RecursionError):
            pass
    return WebhookReceipt(node.status_code, {"message": body})

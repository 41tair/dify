"""Detached webhook admission, delivery and receipt contracts."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypedDict

from domain.workflow.webhook_inputs import RawWebhookDataDict
from graphon.entities.graph_config import NodeConfigDict

type ReadWebhook = Callable[[int], RawWebhookDataDict]


@dataclass(frozen=True, slots=True)
class WebhookUpload:
    """An unpersisted file part from a size-limited request."""

    content: bytes = field(repr=False)
    mimetype: str


class WebhookNotFoundError(Exception):
    """The webhook or its admitted workflow is unavailable."""


class NoWebhookListenerError(Exception):
    """A validated draft request has no waiting inspector."""

    def __init__(self, execution_url: str) -> None:
        """Keep the published target for callers when delivery reaches no listener."""
        super().__init__("No active debug listener")
        self.execution_url = execution_url


@dataclass(frozen=True, slots=True)
class WebhookReceipt:
    status_code: int
    body: object


class WorkflowInputsDict(TypedDict):
    webhook_data: RawWebhookDataDict
    webhook_headers: dict[str, str]
    webhook_query_params: dict[str, Any]
    webhook_body: dict[str, Any]


@dataclass(frozen=True, slots=True)
class WebhookContext:
    tenant_id: str
    app_id: str
    webhook_id: str
    node_id: str
    workflow_id: str
    node_config: NodeConfigDict


@dataclass(frozen=True, slots=True)
class UnavailableWebhook:
    """Inactive published triggers are admitted before loading workflow configuration."""

    tenant_id: str
    rate_limited: bool


def build_webhook_workflow_inputs(webhook_data: RawWebhookDataDict) -> WorkflowInputsDict:
    """Expose validated inputs for execution and preserve sparse legacy debug event defaults."""
    return {
        "webhook_data": webhook_data,
        "webhook_headers": webhook_data.get("headers", {}),
        "webhook_query_params": webhook_data.get("query_params", {}),
        "webhook_body": webhook_data.get("body", {}),
    }

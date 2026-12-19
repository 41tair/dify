"""Detached commands, entitlements and results for Console workflow version operations."""

from dataclasses import dataclass
from datetime import datetime

from enums import CloudPlan, WorkflowKind


@dataclass(frozen=True)
class WorkflowPublishEntitlement:
    """Cloud subscription limits needed to publish one workflow without duplicate Billing reads."""

    plan: CloudPlan
    workflow_max_tree_depth: int


@dataclass(frozen=True, slots=True, kw_only=True)
class PublishVersion:
    marked_name: str
    marked_comment: str
    evaluation: bool


@dataclass(frozen=True, slots=True)
class PublishedVersion:
    created_at: datetime
    graph: str
    version_id: str


@dataclass(frozen=True, slots=True)
class PublishReceipt:
    created_at: datetime
    warning: str | None
    version_id: str


@dataclass(frozen=True, slots=True)
class ConvertedVersion:
    workflow_id: str
    type: str
    kind: WorkflowKind
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class ConvertedApp:
    new_app_id: str
    permission_keys: list[str]

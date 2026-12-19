"""Detached status totals and latest invocation times for the enterprise dashboard."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from enums.invocation import MessageStatus
from graphon.enums import WorkflowExecutionStatus


@dataclass(frozen=True)
class AppWorkflowRunStats:
    """Runs of one app, limited to the requested trigger sources."""

    # Runs created at or after the requested time, by current status.
    status_counts: Mapping[WorkflowExecutionStatus, int]
    # Naive UTC creation time of the newest run, with no time limit.
    last_created_at: datetime


@dataclass(frozen=True, slots=True)
class EnterpriseAppMessageStats:
    # Messages created at or after the requested time, by status.
    status_counts: Mapping[MessageStatus, int]
    # Creation time of the newest message, with no time limit.
    last_created_at: datetime

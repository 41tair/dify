"""Credential validation for DSL inspection and release checks in a caller-owned session."""

from collections.abc import Mapping
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from graphon.variables import VariableBase
from services.workflow.graph_check import ResourceCheck
from services.workflow_service import WorkflowService


def credential_check(workspace_id: str, environment: Mapping[str, VariableBase], session: Session) -> ResourceCheck:
    """A `ResourceCheck` reporting what publish's credential check would refuse for one node."""

    service = WorkflowService(sessionmaker(bind=session.get_bind(), expire_on_commit=False))

    def check(node: Mapping[str, Any]) -> str | None:
        try:
            service.validate_node_credentials(workspace_id, node, environment, session=session)
        except ValueError as error:
            return str(error)
        return None

    return check

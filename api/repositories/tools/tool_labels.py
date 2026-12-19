"""Label writes shared by API and workflow tool providers."""

from collections.abc import Iterable

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from enums.tool import ToolProviderType
from models.tools import ToolLabelBinding


def replace_tool_labels(session: Session, provider_id: str, provider_type: ToolProviderType, labels: list[str]) -> None:
    """Replace validated labels inside the caller's provider transaction without committing it."""
    # delete old labels
    _ = session.execute(
        delete(ToolLabelBinding).where(
            ToolLabelBinding.tool_id == provider_id, ToolLabelBinding.tool_type == provider_type
        )
    )

    # insert new labels
    for label in labels:
        session.add(ToolLabelBinding(tool_id=provider_id, tool_type=provider_type, label_name=label))


def read_tool_labels(session: Session, provider_type: ToolProviderType, ids: Iterable[str]) -> dict[str, list[str]]:
    """Read labels for the caller's already scoped provider IDs in a single query."""
    labels: dict[str, list[str]] = {key: [] for key in ids}
    if labels:
        for tool_id, label in session.execute(
            select(ToolLabelBinding.tool_id, ToolLabelBinding.label_name).where(
                ToolLabelBinding.tool_type == provider_type, ToolLabelBinding.tool_id.in_(list(labels))
            )
        ):
            labels[tool_id].append(label)
    return labels

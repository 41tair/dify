"""Label writes shared by API and workflow tool providers."""

from sqlalchemy import delete
from sqlalchemy.orm import Session

from core.tools.entities.tool_entities import ToolProviderType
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

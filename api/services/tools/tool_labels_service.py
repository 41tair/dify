from core.tools.entities.tool_entities import ToolLabel
from core.tools.entities.values import default_tool_label_name_list, default_tool_labels


class ToolLabelsService:
    @classmethod
    def list_tool_labels(cls) -> list[ToolLabel]:
        return default_tool_labels


def valid_tool_labels(labels: list[str]) -> list[str]:
    """Keep supported labels once, in submitted order, for both API and workflow tools."""
    return list(dict.fromkeys(label for label in labels if label in default_tool_label_name_list))

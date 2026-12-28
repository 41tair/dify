"""Studio preview never opens a file on the server."""

from enum import StrEnum

from graphon.entities.base_node_data import BaseNodeData
from graphon.enums import WorkflowNodeExecutionStatus
from graphon.node_events import NodeRunResult
from graphon.nodes.base.node import Node


class FileOperation(StrEnum):
    READ = "read"
    WRITE = "write"


class PreviewData(BaseNodeData):
    operation: FileOperation
    path: str
    mock_content: str = "Desktop preview"


class LocalFilePreview(Node[PreviewData]):
    node_type = "local-file"

    @classmethod
    def version(cls) -> str:
        """Return the version used by Studio and Desktop for this schema."""
        return "1"

    def _run(self) -> NodeRunResult:
        """Given a validated config, return simulated text or the target name without file I/O."""
        data = self.node_data
        output = (data.mock_content or "Desktop preview") if data.operation == FileOperation.READ else data.path
        return NodeRunResult(status=WorkflowNodeExecutionStatus.SUCCEEDED, outputs={"output": output})

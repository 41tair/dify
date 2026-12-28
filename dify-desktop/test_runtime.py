import itertools
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from files import FileGrant
from runtime import run_graph


def example():
    nodes = [
        {"type": "start", "variables": []},
        {"type": "local-file", "operation": "read", "path": "{{#start.name#}}"},
        {
            "type": "llm",
            "prompt_template": [{"role": "user", "text": "总结 {{#read.output#}}"}],
        },
        {"type": "code", "selectors": {"format.text": ["model", "text"]}},
        {
            "type": "local-file",
            "operation": "write",
            "path": "out.txt",
            "variables": [
                {"variable": "content", "value_selector": ["format", "result"]}
            ],
        },
        {
            "type": "end",
            "outputs": [{"variable": "file", "value_selector": ["save", "output"]}],
        },
    ]
    ids = ["start", "read", "model", "format", "save", "end"]
    return {
        "workflow_id": "demo",
        "graph": {
            "nodes": [
                {"id": key, "data": {"title": key, **node}}
                for key, node in zip(ids, nodes, strict=True)
            ],
            "edges": [
                {
                    "id": a + b,
                    "source": a,
                    "target": b,
                    "sourceHandle": "source",
                    "targetHandle": "target",
                }
                for a, b in itertools.pairwise(ids)
            ],
        },
    }


class RuntimeTest(unittest.TestCase):
    def test_run(self):
        def invoke(node_id, inputs, messages):
            if node_id == "model":
                self.assertEqual(messages, ["总结 文件"])
                return {"text": "摘要"}
            self.assertEqual(inputs, {"format.text": "摘要"})
            return {"result": "# 摘要"}

        with TemporaryDirectory() as root:
            Path(root, "in.txt").write_text("文件")
            progress = []
            output = run_graph(
                example(),
                {"name": "in.txt"},
                FileGrant(root, True, True),
                invoke,
                progress.append,
            )
            self.assertEqual(output, {"file": "out.txt"})
            self.assertEqual(Path(root, "out.txt").read_text(), "# 摘要")
            self.assertEqual(
                progress, ["start", "read", "model", "format", "save", "end"]
            )

    def test_permissions(self):
        with TemporaryDirectory() as root, TemporaryDirectory() as other:
            Path(root, "link").symlink_to(other)
            grant = FileGrant(root, True, False)
            with self.assertRaises(PermissionError):
                grant.access("write", "test.txt", "x")
            for path in ["../file", "/etc/passwd", "link/file"]:
                with self.assertRaises(OSError):
                    grant.access("read", path)
            with self.assertRaises(PermissionError):
                FileGrant(root, False, True).access("read", "test.txt")

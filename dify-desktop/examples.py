"""Runnable offline workflows for the temporary launchpad."""

from pathlib import Path
from uuid import uuid4

import yaml
from storage import Library


def demo_app():
    document = yaml.safe_load(Path(__file__).with_name("demo.yml").read_text())
    return {
        "app_id": str(uuid4()),
        "workflow_id": str(uuid4()),
        "name": "文本归档",
        "token": "",
        "graph": document["workflow"]["graph"],
    }


# Each utility is a Graphon start → template → end workflow.
EXAMPLES = [
    (
        "会议纪要",
        "效率办公",
        "会议要点",
        "确认发布时间\n安排试用",
        "# 会议纪要\n{% for line in text.splitlines() %}- {{ line }}\n{% endfor %}",
    ),
    (
        "字数统计",
        "文本处理",
        "文本",
        "你好，Dify！",
        "字符数 {{ text|length }} · 行数 {{ text.splitlines()|length }}",
    ),
    ("JSON 转义", "开发工具", "原始字符串", 'Hello "World"', "{{ text|tojson }}"),
    (
        "待办清单",
        "效率办公",
        "每行一项",
        "整理材料\n提交报告",
        "{% for line in text.splitlines() %}- [ ] {{ line }}\n{% endfor %}",
    ),
    (
        "文本去重",
        "文本处理",
        "每行一项",
        "苹果\n葡萄\n苹果",
        "{{ text.splitlines()|unique|join('\\n') }}",
    ),
    (
        "工作周报",
        "效率办公",
        "本周进展",
        "完成桌面端联调",
        "## 本周进展\n{{ text }}\n\n## 下周计划\n- [ ] ",
    ),
    ("链接编码", "开发工具", "参数值", "Hello 世界", "{{ text|urlencode }}"),
    ("邮件签名", "效率办公", "署名", "小林", "祝好！\n\n{{ text }}"),
    (
        "大小写转换",
        "文本处理",
        "英文文本",
        "Hello Dify",
        "{{ text|upper }}\n{{ text|lower }}",
    ),
    ("代码片段", "开发工具", "代码", "print('hello')", "```\n{{ text }}\n```"),
    (
        "每日计划",
        "效率办公",
        "今日目标",
        "阅读一小时",
        "# 今日计划\n\n重点目标 · {{ text }}\n\n- [ ] 上午\n- [ ] 下午",
    ),
    (
        "行号标注",
        "文本处理",
        "多行文本",
        "第一项\n第二项",
        "{% for line in text.splitlines() %}{{ loop.index }}. {{ line }}\n{% endfor %}",
    ),
    ("HTML 转义", "开发工具", "HTML", "<p>Hello</p>", "{{ text|escape }}"),
    (
        "段落整理",
        "文本处理",
        "多行文本",
        "  清晨\n\n  傍晚",
        "{{ text.splitlines()|map('trim')|select|join('\\n\\n') }}",
    ),
    (
        "文件名整理",
        "文件管理",
        "文件名",
        "My Travel Photo.jpg",
        "{{ text|trim|lower|replace(' ', '-') }}",
    ),
    ("提交说明", "开发工具", "改动内容", "update launcher", "feat: {{ text|trim }}"),
    (
        "灵感笔记",
        "效率办公",
        "写下灵感",
        "做一张旅行地图",
        "> {{ text|trim }}\n\n#灵感",
    ),
]


def utility(name, field, value, template):
    nodes = [
        {
            "id": "start",
            "data": {
                "type": "start",
                "title": "输入",
                "variables": [
                    {
                        "type": "paragraph",
                        "variable": "text",
                        "label": field,
                        "default": value,
                        "required": True,
                    }
                ],
            },
        },
        {
            "id": "convert",
            "data": {
                "type": "template-transform",
                "title": name,
                "template": template,
                "variables": [
                    {"variable": "text", "value_selector": ["start", "text"]}
                ],
            },
        },
        {
            "id": "end",
            "data": {
                "type": "end",
                "title": "输出",
                "outputs": [
                    {
                        "variable": "result",
                        "value_selector": ["convert", "output"],
                        "value_type": "string",
                    }
                ],
            },
        },
    ]
    edges = [
        {
            "id": a + b,
            "source": a,
            "target": b,
            "sourceHandle": "source",
            "targetHandle": "target",
        }
        for a, b in [("start", "convert"), ("convert", "end")]
    ]
    return {
        "app_id": str(uuid4()),
        "workflow_id": str(uuid4()),
        "name": name,
        "token": "",
        "graph": {"nodes": nodes, "edges": edges},
    }


def demo_library(root):
    directory = root / "example"
    directory.mkdir()
    (directory / "input.txt").write_text("这是 Dify Desktop 读取的本地文本。")
    library = Library(root / "data")
    library.select("demo")
    app = demo_app()
    library.receive("demo", app)
    library.permit(
        "demo", app, {"directory": str(directory), "read": True, "write": True}
    )
    for name, group, field, value, template in EXAMPLES:
        app = utility(name, field, value, template)
        library.receive("demo", app)
        library.move("demo", [app["app_id"]], group)
    return library

"""Readable workflow results and execution details, shared by runs and history."""

import json
import re
from collections.abc import Mapping
from html import escape

from art import icon, render
from launcher import CENTER, button, label
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QFont,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
    QTextDocumentFragment,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QStackedWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

KEYS = {
    "result": "结果",
    "output": "输出",
    "text": "文本",
    "content": "正文",
    "summary": "摘要",
    "title": "标题",
    "answer": "回答",
    "file": "文件",
    "files": "文件",
    "path": "路径",
    "url": "链接",
    "message": "消息",
    "details": "详情",
    "tags": "标签",
    "score": "评分",
    "reviews": "评论",
    "data": "数据",
    "error": "错误",
    "name": "名称",
    "count": "数量",
}
MARKDOWN = re.compile(
    r"^(?:#{1,6} |[-*+] |\d+\. |\x60\x60\x60|> |\|.+\|)|\*\*.+?\*\*", re.MULTILINE
)
READY = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 104 104">
<defs><linearGradient id="sheet" x2=".6" y2="1"><stop stop-color="#909bff"/><stop offset="1" stop-color="#5265d9"/></linearGradient></defs>
<circle cx="52" cy="52" r="48" fill="#6378e5" opacity=".09"/>
<g transform="rotate(-13 48 54)"><rect x="22" y="23" width="46" height="57" rx="9" fill="#495481"/></g>
<rect x="33" y="22" width="46" height="61" rx="9" fill="url(#sheet)" stroke="#a3acff"/>
<path d="M44 39h18M44 49h24M44 59h13" stroke="#f0f2ff" stroke-width="4" stroke-linecap="round"/>
<path fill="#e2ddff" d="M80 10q1 11 12 13-11 1-12 13-2-12-13-13 11-2 13-13ZM23 68q1 7 8 8-7 1-8 8-1-7-8-8 7-1 8-8Z"/>
</svg>"""


def unpack(value):
    """Some Dify nodes return an encoded object or array inside a text output."""
    if isinstance(value, str) and value.strip().startswith(("{", "[")):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            pass
    return value


def readable(value, depth=0):
    """Format nested data without exposing serialized syntax or losing false and zero."""
    if value is None or value == "":
        return "（空）"
    if isinstance(value, bool):
        return "是" if value else "否"
    if not isinstance(value, (Mapping, list, tuple)):
        return str(value)
    if not value:
        return "（空）"
    if depth >= 24:
        return "…"
    items = value.items() if isinstance(value, Mapping) else enumerate(value)
    lines = []
    for key, item in items:
        prefix = KEYS.get(key, key) + "  " if isinstance(key, str) else "•  "
        body = readable(item, depth + 1)
        if isinstance(item, (Mapping, list, tuple)) and item:
            gap = "\n    " if isinstance(key, str) else ""
            body = gap + body.replace("\n", "\n    ")
        lines.append(prefix + body)
    return "\n".join(lines)


def sections(result):
    result = unpack(result)
    if isinstance(result, Mapping):
        for key, value in result.items():
            title = KEYS.get(key, key)
            if len(result) == 1 and key in (
                "result",
                "text",
                "content",
                "answer",
                "output",
            ):
                title = ""
            yield str(title), readable(unpack(value))
    elif result is not None:
        yield "", readable(result)


def as_text(parts):
    return "\n\n".join(f"{title}\n{text}" if title else text for title, text in parts)


def file_keys(app):
    """Only identify paths selected from actual local write nodes."""
    nodes = app["graph"]["nodes"]
    writers = {
        node["id"]
        for node in nodes
        if node["data"]["type"] == "local-file"
        and node["data"].get("operation") == "write"
    }
    return [
        output["variable"]
        for node in nodes
        if node["data"]["type"] == "end"
        for output in (node["data"].get("outputs") or [])
        if output.get("value_selector") and output["value_selector"][0] in writers
    ]


def history_entry(steps, output, files, elapsed):
    """Keep the same bounded preview as the original desktop history."""
    data = {"steps": steps, "output": output, "files": files, "elapsed": elapsed}
    encoded = json.dumps(data, ensure_ascii=False, default=str)
    if len(encoded) > 30000:
        return {
            "steps": [s[:96] for s in steps[:20]],
            "output": as_text(sections(output))[:28000] + "\n…",
            "elapsed": elapsed,
        }
    return json.loads(encoded)


def history_result(entry):
    if "output" in entry:
        return entry
    # The first desktop stored the node list and the JSON response in a single log.
    steps, sep, body = entry.get("log", "").partition("\n\n" + entry["status"] + "\n")
    return {
        "steps": steps.splitlines() if sep else [],
        "output": body if sep else steps,
    }


class ResultText(QTextEdit):
    def __init__(self):
        super().__init__()
        self.setReadOnly(True)
        self.setObjectName("resultText")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        self.document().setDocumentMargin(1)

    def loadResource(self, kind, url):
        # Never resolve file paths or remote URLs from workflow text.
        return None

    def show_parts(self, parts):
        self.clear()
        cursor = self.textCursor()
        cursor.beginEditBlock()
        for i, (title, text) in enumerate(parts):
            block = QTextBlockFormat()
            block.setTopMargin(20 if i else 0)
            if i:
                cursor.insertBlock(block, QTextCharFormat())
            if title:
                fmt = QTextCharFormat()
                fmt.setForeground(QColor("#a7b6ff"))
                fmt.setFontWeight(QFont.Weight.DemiBold)
                cursor.insertText(title, fmt)
                block.setTopMargin(5)
                cursor.insertBlock(block, QTextCharFormat())
            if MARKDOWN.search(text) and "![" not in text and len(text) < 100000:
                doc = QTextDocument()
                doc.setDefaultFont(self.font())
                doc.setMarkdown(
                    text,
                    QTextDocument.MarkdownFeature.MarkdownDialectGitHub
                    | QTextDocument.MarkdownFeature.MarkdownNoHTML,
                )
                paragraph = doc.begin()
                while paragraph.isValid():
                    block_cursor = QTextCursor(paragraph)
                    spacing = paragraph.blockFormat()
                    level = spacing.headingLevel()
                    spacing.setTopMargin(12 if level else 4)
                    spacing.setBottomMargin(8 if level else 3)
                    spacing.setLineHeight(
                        120, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value
                    )
                    block_cursor.setBlockFormat(spacing)
                    if level:
                        block_cursor.select(QTextCursor.SelectionType.BlockUnderCursor)
                        heading = QTextCharFormat()
                        heading.setFontPointSize(17 if level == 1 else 14)
                        block_cursor.mergeCharFormat(heading)
                    paragraph = paragraph.next()
                cursor.insertFragment(QTextDocumentFragment(doc))
            else:
                cursor.insertText(text)
        cursor.endEditBlock()
        self.moveCursor(QTextCursor.MoveOperation.Start)


class Results(QFrame):
    def __init__(self):
        super().__init__()
        self.setObjectName("results")
        self.steps = []
        self.copy_text = ""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 18, 24, 22)
        layout.setSpacing(16)
        toolbar = QHBoxLayout()
        toolbar.setSpacing(18)
        self.output_tab = button("运行结果", lambda: self.select(False), "resultTab")
        self.trace_tab = button("执行过程", lambda: self.select(True), "resultTab")
        for tab in (self.output_tab, self.trace_tab):
            tab.setCheckable(True)
            toolbar.addWidget(tab)
        toolbar.addStretch()
        self.copy = button("复制", self.copy_result, "quiet", "copy")
        self.copy.setEnabled(False)
        toolbar.addWidget(self.copy)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(lambda: self.copy.setText("复制"))
        layout.addLayout(toolbar)
        divider = QFrame()
        divider.setObjectName("rule")
        divider.setFixedHeight(1)
        layout.addWidget(divider)
        self.stack = QStackedWidget()
        layout.addWidget(self.stack, 1)
        ready = QWidget()
        empty = QVBoxLayout(ready)
        empty.setSpacing(9)
        empty.addStretch()
        artwork = label("")
        artwork.setPixmap(render(READY, 92))
        empty.addWidget(artwork, 0, CENTER)
        empty.addWidget(label("等待运行", "notice"), 0, CENTER)
        empty.addWidget(label("运行工作流后，结果会显示在这里", "muted"), 0, CENTER)
        empty.addStretch()
        self.stack.addWidget(ready)
        self.body = ResultText()
        self.trace = ResultText()
        self.stack.addWidget(self.body)
        self.stack.addWidget(self.trace)
        self.attachment = QFrame()
        self.attachment.setObjectName("savedFile")
        path_row = QHBoxLayout(self.attachment)
        path_row.setContentsMargins(14, 10, 10, 10)
        path_row.setSpacing(12)
        mark = label("")
        mark.setPixmap(icon("folder").pixmap(21, 21))
        path_row.addWidget(mark)
        self.path = label("", "section")
        self.path.setWordWrap(False)
        self.path.setMinimumWidth(50)
        path_row.addWidget(self.path, 1)
        path_row.addWidget(
            button(
                "复制路径",
                lambda: QApplication.clipboard().setText(self.filename),
                "quiet",
            )
        )
        layout.addWidget(self.attachment)
        self.filename = ""
        self.trace_tab.setEnabled(False)
        self.select(False)

    def select(self, trace):
        self.output_tab.setChecked(not trace)
        self.trace_tab.setChecked(trace)
        self.stack.setCurrentIndex(2 if trace else 1 if self.copy_text else 0)
        self.attachment.setVisible(bool(self.filename) and not trace)
        self.copy.setEnabled(bool(self.copy_text) or trace)
        self.copy.setText("复制")
        self.copy.setToolTip("复制执行过程" if trace else "复制正文")

    def start(self):
        self.steps = []
        self.filename = ""
        self.copy_text = ""
        self.body.clear()
        self.trace.setPlainText("正在启动…")
        self.output_tab.setEnabled(False)
        self.trace_tab.setEnabled(True)
        self.select(True)

    def step(self, title):
        if not self.steps:
            self.trace.clear()
        self.steps.append(title)
        self.trace.append(
            f'<p style="color:#bdcaff;margin:9px 0">{len(self.steps):02}　<span style="color:#e6eaff">{escape(title)}</span></p>'
        )
        self.trace.moveCursor(QTextCursor.MoveOperation.End)

    def finish(self, success, result, files=()):
        self.output_tab.setEnabled(True)
        self.trace_tab.setEnabled(bool(self.steps))
        self.filename = ""
        if success and isinstance(result, Mapping):
            paths = [
                key for key in files if isinstance(result.get(key), str) and result[key]
            ]
            if len(paths) == 1:
                self.filename = result[paths[0]]
                self.path.setText(
                    self.path.fontMetrics().elidedText(
                        self.filename, Qt.TextElideMode.ElideMiddle, 210
                    )
                )
                self.path.setToolTip(self.filename)
                result = {
                    key: value for key, value in result.items() if key != paths[0]
                }
        if success:
            parts = list(sections(result)) or [
                ("", "文件已写入" if self.filename else "工作流未返回内容")
            ]
        else:
            parts = [("运行失败", readable(unpack(result)))]
        self.body.show_parts(parts)
        self.trace.moveCursor(QTextCursor.MoveOperation.Start)
        self.copy_text = as_text(parts)
        self.select(False)

    def copy_result(self):
        text = (
            self.trace.toPlainText() if self.trace_tab.isChecked() else self.copy_text
        )
        QApplication.clipboard().setText(text)
        self.copy.setText("已复制")
        self.timer.start(1400)

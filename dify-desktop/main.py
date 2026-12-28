"""Linux workflow launcher. Start with uv run --project dify-desktop dify-desktop/main.py."""

import argparse
import json
import os
import socket
import sys
import time
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlsplit

from art import artwork, icon, motif
from connection import Receiver
from examples import demo_library
from files import FileGrant
from launcher import CENTER, Launchpad, Wallpaper, button, label, tool
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QSizePolicy,
    QStackedWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)
from results import Results, file_keys, history_entry, history_result
from runtime import REMOTE, run_app, start_node
from storage import Library


def panel(parent, title, width):
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    dialog.setMinimumWidth(width)
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(26, 24, 26, 24)
    layout.setSpacing(16)
    layout.addWidget(label(title, "heading"))
    return dialog, layout


def grant_text(grant):
    if not grant.directory or not (grant.read or grant.write):
        return "设置文件权限"
    mode = "读写" if grant.read and grant.write else "只读" if grant.read else "只写"
    return f"{mode}   ·   {grant.directory}"


def edit_grant(parent, library, server, record):
    grant = FileGrant(**record["grant"])
    dialog, layout = panel(parent, "文件权限", 460)
    layout.addWidget(label(record["app"]["name"] + " 更新后将沿用这些权限。", "muted"))
    directory = label(grant.directory or "未选择目录", "path")
    directory.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    layout.addWidget(directory)
    path = grant.directory

    def choose():
        nonlocal path
        folder = QFileDialog.getExistingDirectory(dialog, "选择授权目录", path)
        if folder:
            path = str(Path(folder).resolve())
            directory.setText(path)

    layout.addWidget(button("选择目录", choose, "", "folder"))
    read = QCheckBox("允许读取")
    write = QCheckBox("允许写入及覆盖")
    read.setChecked(grant.read)
    write.setChecked(grant.write)
    layout.addWidget(read)
    layout.addWidget(write)
    actions = QHBoxLayout()

    def revoke():
        nonlocal path
        path = ""
        read.setChecked(False)
        write.setChecked(False)
        dialog.accept()

    def save():
        if (read.isChecked() or write.isChecked()) and not path:
            QMessageBox.warning(dialog, "文件权限", "请先选择目录")
        else:
            dialog.accept()

    if path:
        actions.addWidget(button("撤销授权", revoke, "danger"))
    actions.addStretch()
    actions.addWidget(button("取消", dialog.reject))
    actions.addWidget(button("保存", save, "primary"))
    layout.addLayout(actions)
    if dialog.exec():
        updated = (
            {"directory": path, "read": read.isChecked(), "write": write.isChecked()}
            if path
            else {}
        )
        library.permit(server, record["app"], updated)
        record["grant"] = updated
    dialog.deleteLater()


def input_field(field):
    kind = field["type"]
    default = field.get("default")
    text = "" if default is None else str(default)
    if kind == "checkbox":
        widget = QCheckBox()
        widget.setChecked(default in (True, "true", "1"))
        return widget, widget.isChecked
    if kind == "select":
        widget = QComboBox()
        widget.addItems(field["options"])
        widget.setCurrentText(text)
        return widget, widget.currentText
    if kind in ("paragraph", "json_object"):
        widget = QTextEdit()
        widget.setAcceptRichText(False)
        widget.setTabChangesFocus(True)
        widget.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        widget.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        widget.setMinimumHeight(92)
        widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        widget.setPlainText(
            json.dumps(default, ensure_ascii=False)
            if isinstance(default, dict)
            else text
        )
        return widget, widget.toPlainText
    if kind not in ("text-input", "number"):
        raise ValueError(f"此 Demo 尚不支持 {kind} 类型的开始节点输入")
    widget = QLineEdit(text)
    if field.get("max_length"):
        widget.setMaxLength(field["max_length"])
    return widget, widget.text


class InputPages(QWidget):
    """Keep every field accessible without a scrolling form or nested scrollbars."""

    def __init__(self, variables):
        super().__init__()
        self.fields = []
        self.pages = QStackedWidget()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        row = QHBoxLayout()
        row.addWidget(label("运行参数", "section"))
        row.addStretch()
        self.back = button("", lambda: self.go(-1), "pageArrow", "back")
        self.forward = button("", lambda: self.go(1), "pageArrow", "next")
        self.page_label = label("", "muted")
        for control in (self.back, self.page_label, self.forward):
            row.addWidget(control)
        self.back.setAccessibleName("上一页参数")
        self.forward.setAccessibleName("下一页参数")
        layout.addLayout(row)
        layout.addWidget(self.pages, 1)
        # A paragraph needs the space of two single-line fields.
        remaining = 0
        for field in variables:
            widget, read = input_field(field)
            if field.get("hide"):
                self.fields.append((field, widget, read, None))
                continue
            multiline = isinstance(widget, QTextEdit)
            cost = 2 if multiline else 1
            if remaining < cost:
                page = QWidget()
                form = QVBoxLayout(page)
                form.setSpacing(0)
                form.setContentsMargins(0, 0, 0, 0)
                form.setAlignment(Qt.AlignmentFlag.AlignTop)
                self.pages.addWidget(page)
                remaining = 3
            if remaining != 3:
                form.addSpacing(14)
            remaining -= cost
            self.fields.append((field, widget, read, self.pages.count() - 1))
            title = field["label"] + (" *" if field.get("required") else "")
            widget.setAccessibleName(title)
            if isinstance(widget, QCheckBox):
                widget.setText(title.replace("&", "&&"))
            else:
                caption = label(title, "fieldTitle")
                caption.setBuddy(widget)
                caption.setToolTip(title)
                form.addWidget(caption)
                form.addSpacing(6)
                if isinstance(widget, QLineEdit):
                    widget.setPlaceholderText("请输入" + field["label"])
            form.addWidget(widget, 1 if multiline else 0)
            if multiline:
                form.setAlignment(Qt.AlignmentFlag(0))
        if not self.pages.count():
            self.hide()
        for control in (self.back, self.page_label, self.forward):
            control.setVisible(self.pages.count() > 1)
        self.pages.currentChanged.connect(self.show_index)
        self.show_index(self.pages.currentIndex())

    def show_index(self, index):
        self.page_label.setText(f"{index + 1} / {self.pages.count()}")
        self.forward.setEnabled(index + 1 < self.pages.count())
        self.back.setEnabled(index > 0)

    def go(self, delta):
        self.pages.setCurrentIndex(self.pages.currentIndex() + delta)

    def values(self):
        values = {}
        for field, widget, read, page in self.fields:
            value = read()
            try:
                if value == "" and field.get("required"):
                    raise ValueError(f"请填写{field['label']}")
                if field["type"] == "number" and value:
                    value = float(value)
                if field["type"] == "json_object" and value:
                    value = json.loads(value)
                if field["type"] in ("number", "json_object") and value == "":
                    value = None
            except ValueError as exc:
                if page is not None:
                    self.pages.setCurrentIndex(page)
                    widget.setFocus()
                if value == "":
                    raise
                expected = "数字" if field["type"] == "number" else "JSON"
                raise ValueError(
                    f"请为「{field['label']}」填写有效的{expected}"
                ) from exc
            values[field["variable"]] = value
        return values


class RunWindow(QDialog):
    step = Signal(str)
    finished_run = Signal(bool, object)

    def __init__(self, parent, server, record):
        super().__init__(parent)
        self.server = server
        self.record = record
        self.app = record["app"]
        self.grant = FileGrant(**record["grant"])
        self.busy = False
        self.setObjectName("runWindow")
        self.setWindowTitle(self.app["name"])
        self.resize(930, 590)
        self.setMinimumWidth(740)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        header = QHBoxLayout()
        header.setContentsMargins(26, 21, 26, 21)
        header.setSpacing(14)
        image = label("")
        image.setPixmap(
            artwork(motif(record)).scaledToWidth(
                104, Qt.TransformationMode.SmoothTransformation
            )
        )
        header.addWidget(image)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        titles.addWidget(label(self.app["name"], "heading"))
        nodes = [node["data"] for node in self.app["graph"]["nodes"]]
        titles.addWidget(
            label(
                record.get("group", "未分类") + f"   /   {len(nodes)} 个节点", "muted"
            )
        )
        header.addLayout(titles, 1)
        self.elapsed = label("", "muted")
        self.state = label("准备就绪", "runState")
        self.state.setWordWrap(False)
        self.state.setAlignment(CENTER)
        header.addWidget(self.elapsed)
        header.addWidget(self.state, 0, CENTER)
        layout.addLayout(header)
        divider = QFrame()
        divider.setObjectName("rule")
        divider.setFixedHeight(1)
        layout.addWidget(divider)
        body = QHBoxLayout()
        body.setSpacing(0)
        layout.addLayout(body, 1)
        left = QWidget()
        left.setMinimumWidth(286)
        left.setMaximumWidth(460)
        controls = QVBoxLayout(left)
        controls.setContentsMargins(25, 22, 25, 24)
        controls.setSpacing(16)
        self.inputs = InputPages(
            start_node(self.app["graph"])["data"].get("variables", [])
        )
        controls.addWidget(self.inputs, 1)
        if self.inputs.isHidden():
            controls.addWidget(label("此工作流无需填写参数。", "muted"))
            controls.addStretch()
        self.error = label("", "inputError")
        self.error.hide()
        controls.addWidget(self.error)
        self.permit = button("", self.permissions, "permission", "folder")
        self.permit.setVisible(any(n["type"] == "local-file" for n in nodes))
        controls.addWidget(self.permit)
        self.show_grant()
        notes = []
        if any(n["type"] in REMOTE for n in nodes):
            notes.append("远程节点会把所需输入发送给 Dify。")
        if any(n.get("operation") == "write" for n in nodes):
            notes.append("写文件会覆盖同名文件。")
        if notes:
            controls.addWidget(label("".join(notes), "muted"))
        self.submit = button("运行工作流", self.execute, "primary", "play")
        self.submit.setDefault(True)
        controls.addWidget(self.submit)
        body.addWidget(left, 37)
        self.results = Results()
        self.results.setMinimumHeight(365)
        body.addWidget(self.results, 63)
        self.step.connect(self.results.step)
        self.finished_run.connect(self.complete)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.show_grant()

    def show_grant(self):
        description = grant_text(self.grant)
        self.permit.setText(
            self.permit.fontMetrics()
            .elidedText(
                description,
                Qt.TextElideMode.ElideMiddle,
                max(176, self.permit.width() - 64),
            )
            .replace("&", "&&")
        )
        self.permit.setToolTip(description + " · 点击修改")

    def permissions(self):
        edit_grant(self, self.parent().library, self.server, self.record)
        self.grant = FileGrant(**self.record["grant"])
        self.show_grant()

    def reject(self):
        if not self.busy:
            super().reject()

    def set_state(self, text, tone):
        self.state.setText(text)
        self.state.setProperty("tone", tone)
        self.state.style().unpolish(self.state)
        self.state.style().polish(self.state)

    def execute(self):
        if self.busy:
            return
        try:
            inputs = self.inputs.values()
        except ValueError as exc:
            self.error.setText(str(exc))
            self.error.show()
            return
        self.error.hide()
        self.busy = True
        self.started_at = time.monotonic()
        self.elapsed.clear()
        self.set_state("运行中", "busy")
        self.submit.setText("运行中…")
        self.inputs.setEnabled(False)
        self.permit.setEnabled(False)
        self.submit.setDisabled(True)
        self.results.start()
        Thread(target=self.work, args=(inputs,), daemon=True).start()

    def work(self, inputs):
        try:
            result = run_app(self.server, self.app, inputs, self.grant, self.step.emit)
            self.finished_run.emit(True, result)
        except Exception as exc:  # noqa: BLE001 - surface workflow failures in the UI thread
            self.finished_run.emit(False, str(exc))

    def complete(self, success, result):
        state = "已完成" if success else "失败"
        duration = f"{time.monotonic() - self.started_at:.2f} 秒"
        self.elapsed.setText(duration)
        files = file_keys(self.app)
        self.results.finish(success, result, files)
        self.set_state(state, "success" if success else "error")
        self.busy = False
        self.inputs.setEnabled(True)
        self.submit.setEnabled(True)
        self.submit.setText("再次运行" if success else "重试")
        self.permit.setEnabled(True)
        self.parent().library.record(
            self.server,
            {
                "name": self.app["name"],
                "time": datetime.now().strftime("%m-%d %H:%M:%S"),
                "status": state,
                **history_entry(self.results.steps, result, files, duration),
            },
        )
        self.parent().refresh()


class Desktop(Wallpaper):
    changed = Signal(str, str)

    def __init__(self, library):
        super().__init__()
        self.library = library
        self.receiver = None
        self.server = library.data.get("server", "")
        self.setWindowTitle("Dify Desktop")
        self.setWindowIcon(icon("brand", 64))
        self.setMinimumSize(680, 510)
        self.resize(1120, 750)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 21, 28, 16)
        layout.setSpacing(15)
        header = QHBoxLayout()
        header.setSpacing(10)
        mark = label("")
        mark.setPixmap(icon("brand", 32).pixmap(32, 32))
        header.addWidget(mark)
        header.addWidget(label("Dify Desktop", "brand"))
        header.addStretch()
        self.status = label("", "status")
        self.status.setWordWrap(False)
        self.indicator = label("")
        self.indicator.setFixedSize(8, 8)
        header.addWidget(self.indicator)
        header.addWidget(self.status)
        header.addSpacing(8)
        header.addWidget(tool("history", "运行记录", self.history))
        if self.server != "demo":
            header.addWidget(tool("settings", "设备设置", self.settings))
        layout.addLayout(header)
        self.pad = Launchpad(library)
        self.pad.launch.connect(self.launch)
        self.pad.permissions.connect(self.permissions)
        self.pad.setup.connect(self.settings)
        layout.addWidget(self.pad, 1)
        self.pad.search.setFocus()
        self.changed.connect(self.update_status)
        if self.server and self.server != "demo":
            self.connect_server(self.server)
        else:
            self.update_status(self.server, "离线示例" if self.server else "未连接")

    def history(self):
        dialog, layout = panel(self, "运行记录", 720)
        dialog.resize(890, 540)
        if not self.entries:
            notice = label("还没有运行记录", "muted")
            notice.setAlignment(CENTER)
            layout.addWidget(notice, 1)
        else:
            row = QHBoxLayout()
            history = QListWidget()
            history.setFixedWidth(255)
            logs = Results()
            entries = self.entries
            history.addItems(
                [
                    f"{e['name']}\n{e['time']}   ·   {e['status']}  {e.get('elapsed', '')}"
                    for e in entries
                ]
            )

            def show_record(index):
                entry = entries[index]
                data = history_result(entry)
                logs.start()
                for title in data.get("steps", []):
                    logs.step(title)
                logs.finish(
                    entry["status"] == "已完成", data["output"], data.get("files", [])
                )

            history.currentRowChanged.connect(show_record)
            history.setCurrentRow(0)
            row.addWidget(history)
            row.addWidget(logs, 1)
            layout.addLayout(row)
        dialog.exec()
        dialog.deleteLater()

    def settings(self):
        dialog, layout = panel(self, "设备设置", 480)
        layout.addWidget(label(f"当前设备   ·   {socket.gethostname()}", "muted"))
        layout.addWidget(label("Dify 服务地址", "section"))
        address = QLineEdit(self.server)
        address.setPlaceholderText("http://127.0.0.1:5001")
        layout.addWidget(address)
        layout.addWidget(
            label(
                "连接后，在 Studio 的发布菜单中选择这台设备。接收的应用需要手动运行。",
                "muted",
            )
        )

        def connect():
            if self.connect_server(address.text()):
                dialog.accept()

        address.returnPressed.connect(connect)
        layout.addWidget(button("连接并注册", connect, "primary"))
        dialog.exec()
        dialog.deleteLater()

    def connect_server(self, address):
        url = address.strip().rstrip("/")
        try:
            parsed = urlsplit(url)
            _ = parsed.port
            if (
                parsed.scheme not in ("http", "https")
                or not parsed.hostname
                or parsed.username is not None
                or parsed.query
                or parsed.fragment
                or parsed.path
            ):
                raise ValueError
        except ValueError:
            QMessageBox.warning(
                self, "Dify Desktop", "请填写完整的服务地址，例如 http://127.0.0.1:5001"
            )
            return False
        if self.receiver:
            self.receiver.stop.set()
        self.server = url
        self.library.select(url)
        self.update_status(url, "正在连接…")
        self.receiver = Receiver(url, self.library, self.changed.emit)
        self.receiver.start()
        return True

    def closeEvent(self, event):
        if self.receiver:
            self.receiver.stop.set()
        super().closeEvent(event)

    def update_status(self, server, state):
        if server == self.server:
            connected = state.startswith("已连接")
            self.status.setText(state if len(state) < 16 else "正在重连…")
            self.status.setToolTip(state + "  " + server)
            color = (
                "#5af1b1" if connected else "#9fc9ff" if server == "demo" else "#ffd28c"
            )
            self.indicator.setStyleSheet(f"background:{color};border-radius:4px")
            self.refresh()

    def refresh(self):
        self.records, self.entries = self.library.current()
        self.pad.sync(self.server, self.records)

    def launch(self, record):
        try:
            dialog = RunWindow(self, self.server, record)
            dialog.exec()
            dialog.deleteLater()
        except (ValueError, KeyError, StopIteration) as exc:
            QMessageBox.warning(self, "工作流配置错误", str(exc))

    def permissions(self, record):
        edit_grant(self, self.library, self.server, record)
        self.refresh()


def style(qt):
    qt.setStyle("Fusion")
    qt.setStyleSheet(
        Path(__file__)
        .with_name("desktop.qss")
        .read_text()
        .replace("@check", Path(__file__).with_name("check.svg").as_posix())
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--demo", action="store_true", help="运行独立的临时文件示例")
    options = parser.parse_args()
    qt = QApplication([sys.argv[0]])
    style(qt)
    root = (
        Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
        / "dify-desktop"
    )
    temporary = TemporaryDirectory(prefix="dify-desktop-") if options.demo else None
    library = demo_library(Path(temporary.name)) if temporary else Library(root)
    window = Desktop(library)
    window.show()
    code = qt.exec()
    if temporary:
        temporary.cleanup()
    sys.exit(code)

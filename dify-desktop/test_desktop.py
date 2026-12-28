import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from art import motif
from examples import demo_app, demo_library
from files import FileGrant
from launcher import ALL, FOLDERS
from main import Desktop, RunWindow, style
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QInputDialog,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QTextEdit,
)
from results import Results, history_entry, history_result
from runtime import run_app
from storage import UNSORTED, Library


class DesktopTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.qt = QApplication.instance() or QApplication([])
        style(cls.qt)

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.library = demo_library(self.root)
        self.window = Desktop(self.library)
        self.addCleanup(self.window.close)
        self.window.show()
        self.qt.processEvents()
        self.pad = self.window.pad

    def test_received_app_waits_for_user_and_records_result(self):
        window = self.window
        self.assertIsNone(window.receiver)
        self.assertEqual(len(self.pad.tiles), 18)
        self.assertFalse(window.entries)
        example = self.root / "example"
        self.assertFalse((example / "output.md").exists())
        (example / "input.txt").write_text("hello")
        dialog = RunWindow(window, window.server, window.records[0])
        dialog.findChild(QLineEdit).setText("测试")
        dialog.submit.click()
        deadline = time.monotonic() + 5
        while dialog.busy and time.monotonic() < deadline:
            self.qt.processEvents()
            time.sleep(0.01)
        self.assertFalse(dialog.busy)
        self.assertEqual(
            window.entries[0]["status"], "已完成", dialog.results.body.toPlainText()
        )
        self.assertIn("hello", dialog.results.body.toPlainText())
        self.assertNotIn('"file"', dialog.results.body.toPlainText())
        self.assertNotIn("output.md", dialog.results.body.toPlainText())
        self.assertEqual(dialog.results.filename, "output.md")
        self.assertEqual(dialog.results.copy_text, "# 测试\n\nhello")
        self.assertIn("读取原文", dialog.results.trace.toPlainText())
        self.assertEqual(window.entries[0]["output"]["file"], "output.md")
        self.assertEqual((example / "output.md").read_text(), "# 测试\n\nhello")
        self.assertEqual(Library(self.root / "data").current()[1], window.entries)
        dialog.close()

    def test_form_pages_preserve_input_and_focus_invalid_field(self):
        record = self.window.records[0]
        fields = record["app"]["graph"]["nodes"][0]["data"]["variables"]
        fields[:] = [
            {
                "type": "text-input",
                "variable": str(i),
                "label": "参数" + str(i),
                "required": True,
            }
            for i in range(10)
        ]
        dialog = RunWindow(self.window, "demo", record)
        dialog.show()
        self.qt.processEvents()
        self.assertFalse(dialog.inputs.findChildren(QScrollArea))
        self.assertGreater(dialog.inputs.pages.count(), 1)
        for _, widget, _, page in dialog.inputs.fields:
            if page == 0:
                self.assertGreaterEqual(
                    widget.height(), widget.minimumSizeHint().height()
                )
        dialog.inputs.forward.click()
        dialog.submit.click()
        self.assertEqual(dialog.inputs.pages.currentIndex(), 0)
        self.assertTrue(dialog.error.isVisible())
        self.assertFalse(dialog.busy)
        for i, (_, widget, _, _) in enumerate(dialog.inputs.fields):
            widget.setText(str(i))
        self.assertEqual(dialog.inputs.values(), {str(i): str(i) for i in range(10)})
        dialog.close()

    def test_long_multiline_input_has_no_scrollbars(self):
        dialog = RunWindow(self.window, "demo", self.window.records[1])
        dialog.show()
        text = "内容很长\n" * 150
        editor = dialog.inputs.findChild(QTextEdit)
        editor.setPlainText(text)
        self.qt.processEvents()
        self.assertFalse(editor.verticalScrollBar().isVisible())
        self.assertFalse(editor.horizontalScrollBar().isVisible())
        self.assertEqual(dialog.inputs.values()["text"], text)
        dialog.close()

    def test_output_format_and_rerun(self):
        pane = Results()
        self.addCleanup(pane.close)
        pane.show()
        pane.start()
        pane.step("读取原文")
        pane.finish(
            True, {"content": "# 标题\n\n- **正文**", "file": "output.md"}, ["file"]
        )
        self.assertTrue(pane.attachment.isVisible())
        self.assertIn("标题", pane.body.toPlainText())
        self.assertNotIn("**", pane.body.toPlainText())
        pane.trace_tab.click()
        self.assertTrue(pane.trace.isVisible())
        self.assertFalse(pane.attachment.isVisible())
        pane.start()
        self.assertFalse(pane.body.toPlainText())
        pane.finish(False, "没有权限")
        self.assertIn("没有权限", pane.body.toPlainText())
        self.assertFalse(pane.attachment.isVisible())
        self.assertFalse(pane.trace_tab.isEnabled())
        pane.start()
        pane.finish(
            True,
            {
                "summary": "这是一段摘要",
                "items": [{"name": "甲", "count": 0}],
                "flag": False,
                "notes": None,
            },
        )
        text = pane.body.toPlainText()
        for fragment in ("摘要", "甲", "0", "否", "（空）"):
            self.assertIn(fragment, text)
        self.assertNotIn("{", text)

    def test_readable_history_including_legacy_logs(self):
        pane = Results()
        self.addCleanup(pane.close)
        legacy = history_result(
            {
                "status": "已完成",
                "log": '开始\n输出\n\n已完成\n{"content":"旧版文本","file":"a.md"}',
            }
        )
        self.assertEqual(legacy["steps"], ["开始", "输出"])
        pane.finish(True, legacy["output"])
        self.assertIn("旧版文本", pane.body.toPlainText())
        self.assertNotIn('"content"', pane.body.toPlainText())
        pane.finish(True, {"result": '{"name":"小明","tags":["写作","办公"]}'})
        self.assertIn("小明", pane.body.toPlainText())
        self.assertNotIn("{", pane.body.toPlainText())
        stored = history_entry(["开始"], {"result": "a" * 40000}, [], "1 秒")
        self.assertLess(len(stored["output"]), 30000)

    def test_demo_workflows_are_runnable(self):
        for record in self.window.records:
            app = record["app"]
            fields = app["graph"]["nodes"][0]["data"]["variables"]
            inputs = {field["variable"]: field["default"] for field in fields}
            with self.subTest(name=app["name"]):
                result = run_app(
                    "demo", app, inputs, FileGrant(**record["grant"]), lambda _: None
                )
                self.assertTrue(result)

    def test_search_page_and_folder_navigation(self):
        pad = self.pad
        pad.choose(FOLDERS)
        pad.tiles[0].click()
        self.assertEqual(pad.active, "效率办公")
        self.assertTrue(all(tile.app_id for tile in pad.tiles))
        pad.choose(ALL)
        pad.search.setText("jSoN")
        self.assertEqual([t.text() for t in pad.tiles], ["JSON 转义"])
        pad.escape()
        self.window.resize(720, 550)
        self.qt.processEvents()
        self.assertGreater(pad.pages, 1)
        self.assertTrue(pad.turn(1))
        self.assertTrue(pad.tiles)
        self.assertNotEqual(pad.tiles[0].text(), "文本归档")
        self.assertTrue(
            all(pad.stage.rect().contains(tile.geometry()) for tile in pad.tiles)
        )

    def drag(self, source, target):
        # Route the drag through the real top-level Qt window and its mouse grab.
        handle = self.window.windowHandle()
        start = source.mapTo(self.window, source.rect().center())
        end = target.mapTo(self.window, target.rect().center())
        QTest.mousePress(
            handle, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start
        )
        QTest.mouseMove(handle, end, 10)
        QTest.mouseRelease(
            handle, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, end
        )
        self.qt.processEvents()

    def test_drag_classification_and_merge(self):
        pad = self.pad
        group = next(
            item
            for i in range(pad.bar.count())
            if (item := pad.bar.itemAt(i).widget()) and item.text() == "开发工具"
        )
        self.drag(pad.tiles[0], group)
        self.assertEqual(self.library.current()[0][0]["group"], "开发工具")

        def name_folder():
            dialog = self.qt.activeModalWidget()
            if isinstance(dialog, QInputDialog):
                dialog.setTextValue("写作")
                dialog.accept()

        QTimer.singleShot(25, name_folder)
        self.drag(pad.tiles[0], pad.tiles[1])
        self.assertEqual(pad.active, "写作")
        self.assertEqual(len(pad.tiles), 2)
        self.assertFalse(self.window.entries)
        self.library.edit_group("demo", "写作", "草稿")
        self.assertEqual(Library(self.root / "data").current()[0][0]["group"], "草稿")
        self.library.edit_group("demo", "草稿", None)
        self.assertEqual(self.library.current()[0][0]["group"], UNSORTED)
        self.assertEqual(len(self.library.current()[0]), 18)

    def test_revoke_in_run_window(self):
        dialog = RunWindow(self.window, "demo", self.window.records[0])

        def revoke():
            widget = self.qt.activeModalWidget()
            if widget:
                widget.findChild(QPushButton, "danger").click()

        QTimer.singleShot(20, revoke)
        dialog.permit.click()
        self.assertEqual(dialog.grant, FileGrant())
        self.assertEqual(Library(self.root / "data").current()[0][0]["grant"], {})
        dialog.close()


class LibraryTest(unittest.TestCase):
    def test_updates_preserve_only_existing_local_preferences(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            library = Library(root)
            server = "https://one"
            library.select(server)
            app = demo_app()
            library.receive(server, app)
            grant = {"directory": directory, "read": True, "write": False}
            library.permit(server, app, grant)
            library.edit_group(server, None, "写作")
            library.move(server, [app["app_id"]], "写作")
            library.set_icon(server, app["app_id"], "邮件")
            updated = {
                **app,
                "workflow_id": str(uuid4()),
                "name": "新版",
                "token": "new",
                "grant": {"directory": "/", "write": True},
                "group": "办公",
                "icon": "代码",
            }
            library.receive(server, updated)
            library = Library(root)
            records, _ = library.current()
            self.assertEqual(len(records), 1)
            record = records[0]
            self.assertEqual(record["grant"], grant)
            self.assertEqual(record["group"], "写作")
            self.assertEqual(motif(record), "邮件")
            self.assertEqual(record["app"]["workflow_id"], updated["workflow_id"])
            self.assertEqual(record["app"]["token"], "new")
            with self.assertRaises(PermissionError):
                FileGrant(**record["grant"]).access("write", "output.md", "no")
            library.receive(server, {**updated, "app_id": str(uuid4())})
            self.assertEqual(library.current()[0][1]["grant"], {})
            library.select("https://two")
            library.receive("https://two", updated)
            self.assertEqual(library.current()[0][0]["grant"], {})
            self.assertNotIn("写作", library.groups("https://two"))
            library.select(server)
            library.permit(server, app, {})
            library.receive(server, updated)
            self.assertEqual(library.current()[0][0]["grant"], {})

    def test_existing_library_migration(self):
        with TemporaryDirectory() as directory:
            library = Library(Path(directory))
            app = demo_app()
            library.select("demo")
            library.receive("demo", app)
            library.permit("demo", app, {"directory": directory, "read": True})
            state = library.data["servers"]["demo"]
            del state["groups"], state["apps"][app["app_id"]]["group"]
            library.save()
            record = Library(Path(directory)).current()[0][0]
            self.assertEqual(record["group"], "文件管理")
            self.assertTrue(record["grant"]["read"])

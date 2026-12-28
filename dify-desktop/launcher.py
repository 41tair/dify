"""Paged, keyboard-accessible launchpad. Drag payloads never contain app data."""

from math import ceil
from pathlib import Path
from random import Random

from art import ART, artwork, folder_image, icon, motif
from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QPoint,
    QRect,
    QRectF,
    QSize,
    Qt,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import QColor, QIcon, QKeySequence, QPainter, QPixmap, QShortcut
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)
from storage import UNSORTED

ALL = "全部应用"
FOLDERS = "分类"
CENTER = Qt.AlignmentFlag.AlignCenter


def button(text, action, style="", symbol=None):
    widget = QPushButton(text)
    widget.setObjectName(style)
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    widget.setAutoDefault(False)
    if symbol:
        widget.setIcon(icon(symbol))
        widget.setIconSize(QSize(18, 18))
    widget.clicked.connect(action)
    return widget


def tool(symbol, tip, action):
    widget = button("", action, "tool", symbol)
    widget.setAccessibleName(tip)
    widget.setToolTip(tip)
    widget.setFixedSize(36, 36)
    widget.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
    return widget


def label(text, style=""):
    widget = QLabel()
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setText(text)
    widget.setObjectName(style)
    widget.setWordWrap(True)
    return widget


def empty(layout):
    while layout.count():
        widget = layout.takeAt(0).widget()
        if widget is not None:
            widget.hide()
            widget.deleteLater()


class Wallpaper(QWidget):
    def __init__(self):
        super().__init__()
        self.sky = QSvgRenderer(str(Path(__file__).with_name("dusk.svg")))
        self.sky.setAspectRatioMode(Qt.AspectRatioMode.IgnoreAspectRatio)
        self.background = None

    def paintEvent(self, event):
        if self.background is None or self.background.size() != self.size():
            self.background = QPixmap(self.size())
            self.background.fill(QColor("#202644"))
            painter = QPainter(self.background)
            self.sky.render(painter, QRectF(self.rect()))
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rand = Random(31)
            painter.setPen(Qt.PenStyle.NoPen)
            for _ in range(170):
                painter.setBrush(QColor(225, 240, 255, rand.randrange(40, 150)))
                diameter = rand.uniform(0.65, 2.1)
                painter.drawEllipse(
                    QRectF(
                        rand.random() * self.width(),
                        rand.random() * self.height() * 0.58,
                        diameter,
                        diameter,
                    )
                )
            painter.end()
        QPainter(self).drawPixmap(0, 0, self.background)


class DropButton(QPushButton):
    dropped = Signal(str)

    def __init__(self, title, pad):
        super().__init__(title, pad)
        self.pad = pad
        self.drop_enabled = True
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(title)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)


class Tile(DropButton):
    """A focusable button with a scalable app icon and a two-line caption."""

    def __init__(self, title, pad, picture, app_id=None):
        super().__init__(title, pad)
        self.app_id = app_id
        self.picture = picture
        self.press_at = None
        self.ghost = None
        self.target = None
        self.zoom = QVariantAnimation(self)
        self.zoom.setDuration(135)
        self.zoom.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.zoom.setStartValue(0)
        self.zoom.setEndValue(6)
        self.zoom.valueChanged.connect(self.update)

    def enterEvent(self, event):
        self.zoom.setDirection(QVariantAnimation.Direction.Forward)
        self.zoom.start()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.zoom.setDirection(QVariantAnimation.Direction.Backward)
        self.zoom.start()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.press_at = event.position().toPoint()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        self.press_at = None
        if self.ghost is None:
            super().mouseReleaseEvent(event)
            return
        target = self.target
        self.end_drag()
        if target is not None:
            target.dropped.emit(self.app_id)

    def end_drag(self):
        self.press_at = None
        self.setDown(False)
        if self.target is not None:
            self.target.setDown(False)
            self.target = None
        if self.ghost is not None:
            self.ghost.hide()
            self.ghost.deleteLater()
            self.ghost = None

    def mouseMoveEvent(self, event):
        position = event.position().toPoint()
        if (
            not self.app_id
            or self.press_at is None
            or not event.buttons() & Qt.MouseButton.LeftButton
        ):
            super().mouseMoveEvent(event)
            return
        if self.ghost is None:
            if (
                position - self.press_at
            ).manhattanLength() < QApplication.startDragDistance():
                return
            self.setDown(False)
            self.ghost = QLabel(self.pad)
            self.ghost.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            self.ghost.setPixmap(
                self.picture.scaledToWidth(
                    136, Qt.TransformationMode.SmoothTransformation
                )
            )
            self.ghost.setFixedSize(68, 68)
            self.ghost.show()
        point = self.mapTo(self.pad, position)
        self.ghost.move(point - QPoint(34, 34))
        target = self.pad.childAt(point)
        if self.target is not None:
            self.target.setDown(False)
        self.target = None
        if (
            isinstance(target, DropButton)
            and target is not self
            and target.drop_enabled
        ):
            self.target = target
            target.setDown(True)

    def hideEvent(self, event):
        self.end_drag()
        super().hideEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.click()
        elif event.key() in (
            Qt.Key.Key_Left,
            Qt.Key.Key_Right,
            Qt.Key.Key_Up,
            Qt.Key.Key_Down,
        ):
            self.pad.navigate(self, event.key())
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHints(
            QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform
        )
        p.setPen(Qt.PenStyle.NoPen)
        highlight = self.underMouse() or self.hasFocus() or self.isDown()
        if highlight:
            p.setBrush(QColor(255, 255, 255, 60 if self.isDown() else 27))
            p.drawRoundedRect(self.rect().adjusted(2, 2, -2, -2), 20, 20)
        size = max(8, min(92, self.height() - 55, self.width() - 24))
        y = 10
        icon_size = size + (5 if self.isDown() else self.zoom.currentValue())
        x = (self.width() - icon_size) // 2
        target = QRect(x, y - (icon_size - size) // 2, icon_size, icon_size)
        for i in range(10):
            p.setBrush(QColor(7, 10, 46, 12 - i))
            p.drawRoundedRect(
                target.adjusted(3 - i, 7 - i, i - 3, 5 + i), 20 + i, 20 + i
            )
        p.drawPixmap(target, self.picture)
        font = p.font()
        font.setPixelSize(15)
        font.setWeight(font.Weight.Medium)
        p.setFont(font)
        fm = p.fontMetrics()
        caption = QRect(3, y + size + 7, self.width() - 6, 23)
        title = " ".join(self.text().split())
        first = fm.elidedText(title, Qt.TextElideMode.ElideRight, caption.width())
        lines = [title]
        if first != title:
            n = max(1, len(first) - 1)
            lines = [
                title[:n],
                fm.elidedText(title[n:], Qt.TextElideMode.ElideRight, caption.width()),
            ]
        for line in lines:
            for dx, dy in ((0, 2), (1, 1), (-1, 1), (0, 0)):
                p.setPen(QColor(9, 12, 45, 95))
                p.drawText(caption.translated(dx, dy), CENTER, line)
            p.setPen(Qt.GlobalColor.white)
            p.drawText(caption, CENTER, line)
            caption.translate(0, 20)
        p.end()


class Launchpad(QWidget):
    launch = Signal(dict)
    permissions = Signal(dict)
    setup = Signal()

    def __init__(self, library):
        super().__init__()
        self.library = library
        self.server = ""
        self.records = []
        self.groups = []
        self.wheel_sum = 0
        self.tiles = []
        self.active = ALL
        self.page = 0
        self.pages = 1
        self.rows = self.columns = 1
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 6)
        outer.setSpacing(0)
        search_box = QFrame()
        search_box.setObjectName("search")
        search_box.setFixedSize(366, 44)
        row = QHBoxLayout(search_box)
        row.setContentsMargins(15, 0, 12, 0)
        glass = QLabel()
        glass.setPixmap(icon("search").pixmap(19, 19))
        row.addWidget(glass)
        self.search = QLineEdit()
        self.search.setObjectName("query")
        self.search.setPlaceholderText("搜索应用")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.filter)
        self.search.returnPressed.connect(self.open_first)
        row.addWidget(self.search)
        self.hint = label("Ctrl  K", "key")
        self.hint.setWordWrap(False)
        self.hint.setFixedHeight(23)
        self.hint.setAlignment(CENTER)
        row.addWidget(self.hint)
        outer.addWidget(search_box, 0, CENTER)
        outer.addSpacing(16)
        self.bar = QHBoxLayout()
        self.bar.setSpacing(6)
        outer.addLayout(self.bar)
        outer.addSpacing(18)
        self.stage = QWidget()
        outer.addWidget(self.stage, 1)
        self.placeholder = QWidget(self.stage)
        notice = QVBoxLayout(self.placeholder)
        notice.setSpacing(14)
        self.message = label("", "notice")
        self.message.setAlignment(CENTER)
        notice.addWidget(self.message)
        self.action = button("", self.empty_action, "glass")
        notice.addWidget(self.action, 0, CENTER)
        footer = QWidget()
        footer.setFixedHeight(36)
        self.pager = QHBoxLayout(footer)
        self.pager.setContentsMargins(0, 0, 0, 0)
        self.pager.setSpacing(5)
        outer.addWidget(footer)
        self.stage.installEventFilter(self)
        self.shortcuts = []
        for key, action in (
            ("Ctrl+K", self.focus_search),
            ("Escape", self.escape),
            ("PgDown", lambda: self.turn(1)),
            ("PgUp", lambda: self.turn(-1)),
        ):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.activated.connect(action)
            self.shortcuts.append(shortcut)

    def focus_search(self):
        self.search.setFocus()
        self.search.selectAll()

    def escape(self):
        for tile in self.tiles:
            if tile.ghost is not None:
                tile.end_drag()
                return
        if self.search.text():
            self.search.clear()
        elif self.active != ALL:
            self.choose(ALL)
        else:
            self.search.clearFocus()

    def open_first(self):
        if self.tiles:
            self.tiles[0].click()

    def empty_action(self):
        if not self.server:
            self.setup.emit()
        elif self.search.text():
            self.search.clear()
        else:
            self.choose(ALL)

    def sync(self, server, records):
        if self.server != server:
            self.page = 0
            self.active = ALL
            self.search.clear()
        self.server = server
        self.records = records
        self.groups = self.library.groups(server) if server else []
        if self.active not in [ALL, FOLDERS, *self.groups]:
            self.active = ALL
        self.rebuild_bar()
        self.populate()

    def choose(self, name):
        self.active = name
        self.page = 0
        self.search.clear()
        self.rebuild_bar()
        self.populate()

    def filter(self, text):
        self.hint.setVisible(not text)
        self.page = 0
        self.populate()

    def rebuild_bar(self):
        empty(self.bar)
        self.bar.addStretch()
        folder = tool(
            "grid" if self.active == FOLDERS else "folder",
            "平铺应用" if self.active == FOLDERS else "按分类显示文件夹",
            lambda: self.choose(ALL if self.active == FOLDERS else FOLDERS),
        )
        folder.setEnabled(bool(self.server))
        folder.setCheckable(True)
        folder.setChecked(self.active == FOLDERS)
        self.bar.addWidget(folder)
        available = self.width() - 185
        overflow = []
        names = [ALL, *self.groups]
        if (
            self.active in self.groups
            and sum(
                min(156, self.fontMetrics().horizontalAdvance(n) + 36) + 6
                for n in names[: names.index(self.active) + 1]
            )
            > available
        ):
            names.remove(self.active)
            names.insert(1, self.active)
        for name in names:
            chip = DropButton(name, self)
            chip.setObjectName("chip")
            chip.setCheckable(True)
            chip.setChecked(self.active == name)
            chip.setFixedHeight(34)
            chip.setFixedWidth(
                min(156, chip.fontMetrics().horizontalAdvance(name) + 36)
            )
            chip.setToolTip(
                name if name == ALL else f"{name} · 拖入应用以归类，右键管理"
            )
            chip.setText(
                chip.fontMetrics()
                .elidedText(name, Qt.TextElideMode.ElideRight, chip.width() - 28)
                .replace("&", "&&")
            )
            if name != ALL and chip.width() > available:
                overflow.append(name)
                chip.hide()
                chip.deleteLater()
            else:
                available -= chip.width() + 6
                chip.clicked.connect(lambda _, n=name: self.choose(n))
                chip.drop_enabled = name != ALL
                chip.dropped.connect(lambda app_id, n=name: self.move([app_id], n))
                chip.customContextMenuRequested.connect(
                    lambda pos, n=name, w=chip: self.group_menu(n, w.mapToGlobal(pos))
                )
                self.bar.addWidget(chip)
        if overflow:
            more = tool("more", "更多分类", lambda: self.more_groups(more, overflow))
            self.bar.addWidget(more)
        add = DropButton("", self)
        add.setObjectName("tool")
        add.setFixedSize(36, 36)
        add.setIcon(icon("add"))
        add.setIconSize(QSize(20, 20))
        add.setToolTip("新建分类")
        add.setAccessibleName("新建分类")
        add.setEnabled(bool(self.server))
        add.clicked.connect(lambda: self.edit())
        add.dropped.connect(lambda app_id: self.edit(ids=[app_id]))
        self.bar.addWidget(add)
        self.bar.addStretch()

    def more_groups(self, widget, names):
        menu = QMenu(self)
        for name in names:
            action = menu.addAction(name.replace("&", "&&"))
            action.setCheckable(True)
            action.setChecked(name == self.active)
            action.triggered.connect(lambda _, n=name: self.choose(n))
        menu.exec(widget.mapToGlobal(QPoint(0, 36)))
        menu.deleteLater()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.oldSize().width() != event.size().width():
            self.rebuild_bar()

    def eventFilter(self, obj, event):
        if obj is self.stage and event.type() == QEvent.Type.Resize:
            self.populate()
        return super().eventFilter(obj, event)

    def populate(self):
        for tile in self.tiles:
            tile.hide()
            tile.deleteLater()
        self.tiles = []
        query = self.search.text().strip().casefold()
        items = []
        if self.active == FOLDERS and not query:
            for group in self.groups:
                members = [r for r in self.records if r["group"] == group]
                items.append((group, members))
        else:
            for r in self.records:
                if self.active not in (FOLDERS, ALL, r["group"]):
                    continue
                if (
                    query
                    and query not in (r["app"]["name"] + " " + r["group"]).casefold()
                ):
                    continue
                items.append((r["app"]["name"], r))
        width, height = self.stage.width(), self.stage.height()
        self.columns = max(1, min(8, (width - 70) // 151))
        self.rows = max(1, (height - 2) // 143)
        capacity = self.columns * self.rows
        self.pages = max(1, ceil(len(items) / capacity))
        self.page = min(self.pages - 1, self.page)
        cell_w = min(182, (width - 64) // self.columns)
        cell_h = min(165, height // self.rows)
        x0 = (width - min(len(items), self.columns) * cell_w) // 2
        y0 = max(
            0, (height - min(self.rows, ceil(len(items) / self.columns)) * cell_h) // 5
        )
        for i, (title, item) in enumerate(
            items[self.page * capacity : (self.page + 1) * capacity]
        ):
            if isinstance(item, list):
                tile = Tile(title, self, folder_image(item))
                tile.clicked.connect(lambda _, g=title: self.choose(g))
                tile.setToolTip(f"{title} · {len(item)} 个应用")
                tile.customContextMenuRequested.connect(
                    lambda pos, g=title, t=tile: self.group_menu(g, t.mapToGlobal(pos))
                )
            else:
                app = item["app"]
                tile = Tile(title, self, artwork(motif(item)), app["app_id"])
                tile.clicked.connect(lambda _, r=item: self.launch.emit(r))
                tile.setToolTip(f"{title} · {item['group']}\n右键管理应用和权限")
                tile.customContextMenuRequested.connect(
                    lambda pos, r=item, t=tile: self.app_menu(r, t.mapToGlobal(pos))
                )
                tile.dropped.connect(
                    lambda source, target=app["app_id"]: self.edit(ids=[source, target])
                )
            tile.setParent(self.stage)
            tile.setGeometry(
                x0 + (i % self.columns) * cell_w,
                y0 + (i // self.columns) * cell_h,
                cell_w,
                cell_h,
            )
            tile.show()
            self.tiles.append(tile)
        self.placeholder.setVisible(not items)
        if not items:
            if not self.server:
                text, action = "连接 Dify，接收你的第一个应用", "连接设备"
            elif query:
                text, action = "没有找到匹配的应用", "清空搜索"
            elif not self.records:
                text, action = (
                    "等待接收应用\n在 Studio 的发布菜单中选择「发送到 Desktop」",
                    "",
                )
            else:
                text, action = (
                    "分类中还没有应用\n可从全部应用拖动图标到这个分类",
                    "全部应用",
                )
            self.message.setText(text)
            self.action.setVisible(bool(action))
            self.action.setText(action)
            self.placeholder.setGeometry(0, max(0, height // 2 - 100), width, 145)
        self.draw_pager()

    def draw_pager(self):
        empty(self.pager)
        self.pager.addStretch()
        if self.pages > 1:
            back = tool("back", "上一页", lambda: self.turn(-1))
            back.setEnabled(self.page > 0)
            self.pager.addWidget(back)
            for i in range(max(0, self.page - 5), min(self.pages, self.page + 6)):
                dot = button("", lambda _, index=i: self.turn(index - self.page), "dot")
                dot.setFixedSize(11, 11)
                dot.setCheckable(i == self.page)
                dot.setChecked(i == self.page)
                dot.setEnabled(i != self.page)
                dot.setToolTip(f"第 {i + 1} 页")
                self.pager.addWidget(dot)
            forward = tool("next", "下一页", lambda: self.turn(1))
            forward.setEnabled(self.page < self.pages - 1)
            self.pager.addWidget(forward)
        self.pager.addStretch()

    def navigate(self, tile, key):
        offset = {
            Qt.Key.Key_Left: -1,
            Qt.Key.Key_Right: 1,
            Qt.Key.Key_Up: -self.columns,
            Qt.Key.Key_Down: self.columns,
        }[key]
        index = self.tiles.index(tile) + offset
        if 0 <= index < len(self.tiles):
            self.tiles[index].setFocus()
        elif self.turn(1 if offset > 0 else -1):
            self.tiles[0 if offset > 0 else -1].setFocus()

    def turn(self, delta):
        if 0 <= self.page + delta < self.pages and delta:
            self.page += delta
            self.populate()
            return True
        return False

    def wheelEvent(self, event):
        delta = event.angleDelta()
        amount = delta.x() if abs(delta.x()) > abs(delta.y()) else delta.y()
        if self.wheel_sum * amount < 0 or event.phase() == Qt.ScrollPhase.ScrollBegin:
            self.wheel_sum = 0
        self.wheel_sum += amount
        if abs(self.wheel_sum) >= 120:
            self.turn(1 if self.wheel_sum < 0 else -1)
            self.wheel_sum = 0

    def app_menu(self, record, point):
        menu = QMenu(self)
        menu.addAction(icon("play"), "打开应用", lambda: self.launch.emit(record))
        menu.addAction(
            icon("settings"), "文件权限", lambda: self.permissions.emit(record)
        )
        menu.addAction(icon("grid"), "更换图标", lambda: self.pick_icon(record))
        submenu = menu.addMenu(icon("folder"), "移到分类")
        ids = [record["app"]["app_id"]]
        for group in self.groups:
            action = submenu.addAction(group.replace("&", "&&"))
            action.setCheckable(True)
            action.setChecked(group == record["group"])
            action.triggered.connect(lambda _, g=group: self.move(ids, g))
        submenu.addSeparator()
        submenu.addAction(icon("add"), "新建分类", lambda: self.edit(ids=ids))
        menu.exec(point)
        menu.deleteLater()

    def pick_icon(self, record):
        dialog = QDialog(self)
        dialog.setWindowTitle("更换应用图标")
        layout = QGridLayout(dialog)
        layout.setContentsMargins(16, 16, 16, 16)
        current = motif(record)
        for i, key in enumerate(ART):
            option = QPushButton()
            option.setObjectName("option")
            option.setCheckable(True)
            option.setChecked(key == current)
            option.setAccessibleName(key)
            option.setIcon(QIcon(artwork(key)))
            option.setIconSize(QSize(52, 52))
            option.setFixedSize(66, 66)
            option.setCursor(Qt.CursorShape.PointingHandCursor)
            option.clicked.connect(lambda _, index=i: dialog.done(index + 1))
            layout.addWidget(option, i // 6, i % 6)
        selection = dialog.exec()
        if selection:
            self.library.set_icon(
                self.server, record["app"]["app_id"], tuple(ART)[selection - 1]
            )
            self.populate()
        dialog.deleteLater()

    def group_menu(self, group, point):
        if group in (ALL, UNSORTED):
            return
        menu = QMenu(self)
        rename = menu.addAction("重命名分类")
        remove = menu.addAction("删除分类")
        chosen = menu.exec(point)
        menu.deleteLater()
        if chosen == rename:
            self.edit(old=group)
        elif (
            chosen == remove
            and QMessageBox.question(
                self, "删除分类", f"删除「{group}」？其中的应用会移到未分类。"
            )
            == QMessageBox.StandardButton.Yes
        ):
            self.library.edit_group(self.server, group, None)
            self.choose(ALL)
            self.sync(self.server, self.library.current()[0])

    def edit(self, old=None, ids=()):
        dialog = QInputDialog(self)
        title = "重命名分类" if old else "新建分类"
        dialog.setWindowTitle(title)
        dialog.setLabelText("分类名称")
        dialog.setTextValue(old or "")
        dialog.setOkButtonText("保存" if old else "创建")
        dialog.setCancelButtonText("取消")
        dialog.findChild(QLineEdit).setMinimumWidth(310)
        dialog.findChild(QLineEdit).setMaxLength(24)
        accepted = dialog.exec()
        name = dialog.textValue()
        dialog.deleteLater()
        if accepted:
            name = name.strip()
            try:
                self.library.edit_group(self.server, old, name)
            except ValueError as exc:
                QMessageBox.warning(self, "分类", str(exc))
                return
            self.active = name if old or ids else ALL
            self.page = 0
            self.search.clear()
            if ids:
                self.library.move(self.server, ids, name)
            self.sync(self.server, self.library.current()[0])

    def move(self, ids, group):
        self.library.move(self.server, ids, group)
        self.sync(self.server, self.library.current()[0])

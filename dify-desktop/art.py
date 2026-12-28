"""Scale-independent artwork for the launcher, drawn with Qt's SVG renderer."""

from functools import lru_cache
from uuid import UUID

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer

SYMBOLS = {
    "search": "M17 17l5 5M19 11a8 8 0 1 1-16 0a8 8 0 1 1 16 0",
    "history": "M3 5v5h5M3 10a9 9 0 1 1 1.5 7M12 7v5l3 2",
    "settings": "M9 4l1-2h4l1 2 2 1 2-.2 2 3.5-1.4 1.8v3.8l1.4 1.8-2 3.5-2-.2-2 1-1 2h-4l-1-2-2-1-2 .2-2-3.5 1.4-1.8v-3.8L3 8.3l2-3.5L7 5zM15.5 12a3.5 3.5 0 1 1-7 0a3.5 3.5 0 1 1 7 0",
    "add": "M5 12h14M12 5v14",
    "folder": "M2 7V6q0-2 2-2h5l3 3h8q2 0 2 2v9q0 2-2 2H4q-2 0-2-2zM2 10h20",
    "grid": "M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h6v6h-6z",
    "back": "M15 5l-7 7 7 7",
    "next": "M9 5l7 7-7 7",
    "more": "M4 12h.5M12 12h.5M20 12h.5",
    "play": "M7 4l12 8-12 8z",
    "edit": "M5 15L17 3l4 4-12 12-5 1zM14 6l4 4",
    "copy": "M9 9h12v12H9zM15 6V3H3v12h3",
}

# Each miniature uses its own palette and illustration on a common rounded base.
ART = {
    "文件": (
        "73cfff",
        "1666ef",
        '<path stroke="none" fill="#bde6ff" d="M15 32q0-6 6-6h20l8 8h29q7 0 7 7v29H15z"/><rect x="24" y="38" width="52" height="25" rx="3" stroke="none" fill="white"/><path stroke="none" fill="#eaf8ff" d="M13 51q-1-6 6-6h62q7 0 6 6l-4 20q-1 6-7 6H24q-6 0-7-6z"/><path stroke="#5bafff" stroke-width="5" d="M42 60h16"/>',
    ),
    "会议": (
        "ff9084",
        "e93154",
        '<rect x="25" y="18" width="50" height="64" rx="7" stroke="none" fill="#fff1ea"/><path stroke="#ef5470" stroke-width="5" d="M36 34h27M36 46h27M36 58h14"/><path stroke="#76254f" stroke-width="12" d="M54 75l25-27"/><path stroke="#ffbd47" stroke-width="9" d="M55 73l24-26"/>',
    ),
    "统计": (
        "55e6bf",
        "009880",
        '<path stroke="#fff" stroke-width="12" d="M26 70V57M49 70V40M72 70V26"/><circle cx="26" cy="33" r="7" stroke="none" fill="#cbff9e"/>',
    ),
    "json": (
        "b889ff",
        "6a30cb",
        '<path d="M41 23q-10 0-10 10v8q0 9-9 9 9 0 9 9v8q0 10 10 10M59 23q10 0 10 10v8q0 9 9 9-9 0-9 9v8q0 10-10 10"/><circle cx="50" cy="50" r="5" fill="#f6caff" stroke="none"/>',
    ),
    "待办": (
        "fff",
        "d4e0fa",
        '<path stroke="#7483a2" stroke-width="5" d="M46 29h28M46 50h28M46 71h28"/><g stroke="none"><circle cx="28" cy="29" r="8" fill="#ff6154"/><circle cx="28" cy="50" r="8" fill="#ffb934"/><circle cx="28" cy="71" r="8" fill="#34caa2"/></g><path stroke-width="3" d="M24 29l3 3 5-6"/>',
    ),
    "去重": (
        "ffbe62",
        "f46124",
        '<path fill="white" stroke="none" d="M15 36l35-19 35 19-35 19z"/><path d="M20 52l30 16 30-16M20 67l30 16 30-16" stroke-width="5" opacity=".8"/>',
    ),
    "周报": (
        "79a9ff",
        "274cd6",
        '<rect fill="white" stroke="none" x="21" y="17" width="58" height="67" rx="7"/><path stroke="#496dea" stroke-width="5" d="M32 32h22M32 44h33"/><path stroke="#24c8c7" d="M34 69v-7M48 69V54M62 69V59"/>',
    ),
    "链接": (
        "42dded",
        "087ba5",
        '<path d="M40 47l-12 12a11 11 0 0 0 16 16l12-12M60 53l12-12a11 11 0 0 0-16-16L44 37M40 60l20-20"/>',
    ),
    "邮件": (
        "67c8ff",
        "1453e3",
        '<rect x="16" y="26" width="68" height="48" rx="7" stroke="none" fill="#effbff"/><path d="M18 32l32 24 32-24" stroke="#398ffc" stroke-width="5"/>',
    ),
    "大小写": (
        "ff91c7",
        "cc307b",
        '<path d="M14 71l19-48 18 48M21 55h24M61 44q20-6 20 10v17M80 55q-24-2-22 11 4 12 22 0" stroke-width="6"/>',
    ),
    "代码": (
        "464e65",
        "111728",
        '<path stroke="#67ebc8" d="M22 33l18 17-18 17"/><path d="M51 67h25" stroke-width="6"/>',
    ),
    "计划": (
        "fff",
        "f1ebed",
        '<path fill="#ff4e54" stroke="none" d="M2 32Q2 2 32 2h36Q98 2 98 32Z"/><path stroke="#293450" d="M26 49l10-5v32M52 46h25L59 77"/>',
    ),
    "行号": (
        "8be4a2",
        "11a16e",
        '<path d="M22 38h57M19 62h57M45 21L32 79M68 21L55 79"/>',
    ),
    "html": (
        "fdac60",
        "ee4c3d",
        '<path d="M31 34L14 50l17 16M69 34l17 16-17 16M57 24L43 76" stroke-width="7"/>',
    ),
    "段落": (
        "9f9bff",
        "5340d6",
        '<path d="M24 28h52M24 43h36M24 58h52M24 73h28" stroke-width="6"/>',
    ),
    "文件名": (
        "ffe080",
        "f79418",
        '<path fill="#fff6dd" stroke="none" d="M18 30q0-9 9-9h21l34 33q5 5 0 10L64 82q-5 5-10 0L18 48z"/><circle cx="35" cy="37" r="7" fill="#f7ad29" stroke="none"/>',
    ),
    "提交": (
        "75c9fc",
        "3862dc",
        '<path d="M32 32v35M32 59Q70 59 69 33" stroke-width="6"/><g fill="#478cef" stroke-width="6"><circle cx="32" cy="26" r="9"/><circle cx="32" cy="74" r="9"/><circle cx="69" cy="26" r="9"/></g>',
    ),
    "灵感": (
        "ff8caf",
        "9253ef",
        '<path fill="white" stroke="none" d="M44 15Q48 48 78 52Q49 56 44 89Q39 56 10 52Q39 48 44 15ZM74 10Q75 24 90 27Q75 30 74 44Q71 30 58 27Q71 24 74 10Z"/>',
    ),
}


def motif(record):
    if record.get("icon") in ART:
        return record["icon"]
    app = record["app"]
    name = app["name"].casefold()
    for key in reversed(ART):
        if key in name:
            return key
    if "归档" in name:
        return "文件"
    types = {node["data"]["type"] for node in app["graph"].get("nodes", [])}
    if "llm" in types:
        return "灵感"
    if "local-file" in types:
        return "文件"
    return tuple(ART)[UUID(app["app_id"]).int % len(ART)]


def render(source, size):
    pixmap = QPixmap(size * 2, size * 2)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    QSvgRenderer(source.encode()).render(painter)
    painter.end()
    pixmap.setDevicePixelRatio(2)
    return pixmap


@lru_cache(maxsize=48)
def icon(name, size=20):
    if name == "brand":
        shape = '<path fill="white" d="M1 7l22-4-7 18-6-6-3 4v-7z"/><path fill="#708dff" d="M7 12l13-7-10 10-3 4z"/>'
    else:
        shape = f'<path d="{SYMBOLS[name]}" fill="none" stroke="white" stroke-linecap="round" stroke-linejoin="round" stroke-width="{3 if name == "more" else 1.8}"/>'
    return QIcon(
        render(
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">{shape}</svg>',
            size,
        )
    )


@lru_cache(maxsize=48)
def artwork(key):
    top, bottom, drawing = ART[key]
    return render(
        f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">
    <defs><linearGradient id="base" x2=".25" y2="1">
    <stop stop-color="#{top}"/><stop offset="1" stop-color="#{bottom}"/>
    </linearGradient></defs>
    <rect x="2" y="2" width="96" height="96" rx="23" fill="url(#base)" stroke="white" stroke-opacity=".35" stroke-width="1.4"/>
    <g fill="none" stroke="white" stroke-width="8" stroke-linecap="round" stroke-linejoin="round">{drawing}</g>
    </svg>""",
        108,
    )


def folder_image(records):
    image = QPixmap(216, 216)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    painter.setBrush(QColor(224, 230, 255, 78))
    painter.setPen(QPen(QColor(235, 240, 255, 122), 3))
    painter.drawRoundedRect(QRectF(5, 5, 206, 206), 50, 50)
    if not records:
        icon("folder", 60).paint(painter, 60, 60, 96, 96)
    for i, record in enumerate(records[:4]):
        painter.drawPixmap(
            25 + i % 2 * 87, 25 + i // 2 * 87, 79, 79, artwork(motif(record))
        )
    painter.end()
    image.setDevicePixelRatio(2)
    return image

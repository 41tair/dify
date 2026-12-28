"""Private launchpad state. App updates never replace a local grant or category."""

import json
import os
import tempfile
from pathlib import Path
from threading import Lock
from uuid import UUID

UNSORTED = "未分类"
GROUPS = ("效率办公", "文本处理", "开发工具", "文件管理")


def suggest_group(app):
    name = app["name"].casefold()
    for group, words in (
        ("文件管理", ("文件", "归档", "目录", "file", "文档")),
        ("开发工具", ("开发", "代码", "json", "html", "sql", "url", "api", "git")),
        ("效率办公", ("周报", "会议", "清单", "工作", "邮件", "日程", "计划")),
        ("文本处理", ("文本", "润色", "摘要", "翻译", "文案", "字数", "大小写")),
    ):
        if any(word in name for word in words):
            return group
    kinds = {n["data"]["type"] for n in app["graph"].get("nodes", [])}
    if "local-file" in kinds:
        return "文件管理"
    if kinds & {"http-request", "code"}:
        return "开发工具"
    if kinds & {"llm", "template-transform"}:
        return "文本处理"
    return UNSORTED


class Library:
    def __init__(self, root: Path):
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.path = root / "library.json"
        self.lock = Lock()
        self.data = json.loads(self.path.read_text()) if self.path.exists() else {}
        for state in self.data.get("servers", {}).values():
            state.setdefault("groups", list(GROUPS))
            for record in state["apps"].values():
                if "group" not in record:
                    record["group"] = suggest_group(record["app"])

    def save(self):
        with tempfile.NamedTemporaryFile(
            mode="w", dir=self.path.parent, delete=False
        ) as stream:
            json.dump(self.data, stream, ensure_ascii=False, indent=2)
        os.replace(stream.name, self.path)

    def select(self, server):
        with self.lock:
            self.data["server"] = server
            self.data.setdefault("servers", {}).setdefault(
                server, {"apps": {}, "history": [], "groups": list(GROUPS)}
            )
            self.save()

    def receive(self, server, app):
        app_id = str(UUID(app["app_id"]))
        snapshot = {key: app[key] for key in ("name", "workflow_id", "graph", "token")}
        snapshot["app_id"] = app_id
        if not isinstance(snapshot["name"], str) or not isinstance(
            snapshot["graph"], dict
        ):
            raise TypeError("Invalid snapshot")
        with self.lock:
            apps = self.data["servers"][server]["apps"]
            if app_id in apps:
                apps[app_id] = {**apps[app_id], "app": snapshot}
            else:
                group = suggest_group(snapshot)
                if group not in self.data["servers"][server]["groups"]:
                    group = UNSORTED
                apps[app_id] = {"app": snapshot, "grant": {}, "group": group}
            self.save()

    def current(self):
        with self.lock:
            server = self.data.get("server")
            if server:
                state = self.data["servers"][server]
                return list(state["apps"].values()), list(state["history"])
            return [], []

    def groups(self, server):
        with self.lock:
            state = self.data["servers"][server]
            return [*state["groups"], UNSORTED]

    def edit_group(self, server, old, new):
        """None creates or deletes a category. Deleting keeps all its apps."""
        if new is not None:
            new = new.strip()
            if not new or len(new) > 24 or new in ("全部应用", "分类", UNSORTED):
                raise ValueError("请使用 1 到 24 个字符的其他分类名称")
            if new != old and new in self.groups(server):
                raise ValueError("分类名称已存在")
        if old is None and new is None:
            raise ValueError("请填写分类名称")
        if old == UNSORTED:
            raise ValueError("未分类不能修改")
        with self.lock:
            state = self.data["servers"][server]
            groups = state["groups"]
            if old is None:
                groups.append(new)
            elif new:
                groups[groups.index(old)] = new
            else:
                groups.remove(old)
            for record in state["apps"].values():
                if record["group"] == old:
                    record["group"] = new or UNSORTED
            self.save()

    def move(self, server, ids, group):
        with self.lock:
            state = self.data["servers"][server]
            if group != UNSORTED and group not in state["groups"]:
                raise ValueError("分类不存在")
            apps = state["apps"]
            for app_id in ids:
                apps[app_id]["group"] = group
            self.save()

    def set_icon(self, server, app_id, key):
        with self.lock:
            self.data["servers"][server]["apps"][app_id]["icon"] = key
            self.save()

    def permit(self, server, app, grant):
        with self.lock:
            record = self.data["servers"][server]["apps"][app["app_id"]]
            record["grant"] = dict(grant)
            self.save()

    def record(self, server, entry):
        with self.lock:
            history = self.data["servers"][server]["history"]
            history.insert(0, entry)
            del history[50:]
            self.save()

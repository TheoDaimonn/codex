"""Local folder selection for the desktop coordinator."""

import json
import os
from pathlib import Path


def directory(value):
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError("Укажи полный путь к папке.")
    try:
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise ValueError("Нужен абсолютный путь к папке.")
        path = path.resolve(strict=True)
        if path.is_dir() and os.access(path, os.R_OK | os.X_OK):
            return path
    except (OSError, RuntimeError):
        pass
    raise ValueError("Папка не найдена или недоступна для чтения.")


def disk_root():
    if os.name == "nt":
        drive = (
            os.environ.get("SystemDrive")
            or Path(os.environ.get("SystemRoot", Path.home())).drive
        )
        return str(Path(drive + "/"))
    return "/"


def initial_workspace(store, explicit):
    if explicit is not None:
        return directory(str(Path(explicit).expanduser().absolute()))
    chat = store.current()["id"]
    saved = store.project(chat)
    if saved:
        try:
            return directory(saved)
        except ValueError:
            with store.db:
                store.bind_project(chat, None)
    return None


def folders(store, current, data):
    path = directory(data.get("path", current))
    offset = data.get("offset", 0)
    if type(offset) is not int or offset < 0:
        raise ValueError("Некорректная страница списка папок.")
    try:
        with os.scandir(path) as entries:
            names = []
            for entry in entries:
                if entry.name.startswith(".") and not data.get("hidden"):
                    continue
                try:
                    if entry.is_dir():
                        names.append(entry.name)
                except OSError:
                    continue
    except OSError as exc:
        raise ValueError("Нет доступа к содержимому папки.") from exc
    names.sort(key=lambda name: (name.casefold(), name))
    recent = json.loads(store.setting("recent_workspaces") or "[]")
    return {
        "path": str(path),
        "parent": str(path.parent) if path.parent != path else None,
        "folders": [
            {"name": n, "path": str(path / n)} for n in names[offset : offset + 100]
        ],
        "more": offset + 100 < len(names),
        "home": str(Path.home()),
        "roots": os.listdrives() if hasattr(os, "listdrives") else [path.anchor],
        "recent": recent,
    }


def select_workspace(host, value, chat):
    host.store._require_active(chat)
    path = str(directory(value)) if value is not None else None
    previous = host.store.project(chat)
    if path == previous:
        return host.cwd
    if not host.store.is_coordinator():
        raise ValueError("Выбери рабочую папку на устройстве координатора.")
    workers = host.store.db.execute(
        "SELECT 1 FROM work_runs WHERE status IN ('starting','active') LIMIT 1"
    ).fetchone()
    if host.current or host.store.pending() or workers:
        raise ValueError(
            "Соня ещё работает. Папку можно сменить после завершения поручения."
        )
    recent = json.loads(host.store.setting("recent_workspaces") or "[]")
    recent = list(dict.fromkeys(p for p in (path, previous, *recent) if p))[:7]
    with host.store.db:
        host.store.bind_project(chat, path)
        host.store.settings({"recent_workspaces": json.dumps(recent)})
    host.changed()
    return host.cwd

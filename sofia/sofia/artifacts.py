"""Resolve file links in a saved assistant answer inside its selected project."""

import re
from pathlib import Path
from urllib.parse import unquote

LINK = re.compile(r"\[([^\]\n]+)\]\(([^)\n]+)\)")
TYPES = {
    ".md": "text",
    ".txt": "text",
    ".json": "text",
    ".csv": "text",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".pdf": "application/pdf",
}


def files(store, chat, mid):
    root = store.project(chat)
    if not root or Path(root).resolve() == Path(root).resolve().parent:
        return []
    row = store.db.execute(
        "SELECT text FROM messages WHERE chat=? AND mid=? AND role='assistant' AND chat NOT IN (SELECT id FROM erased_chats)",
        (chat, mid),
    ).fetchone()
    if not row:
        return []
    root = Path(root).resolve()
    found = []
    for _, dest in LINK.findall(row["text"]):
        path = Path(unquote(dest.strip("<>")))
        if path.suffix.lower() not in TYPES or "://" in dest:
            continue
        try:
            path = (root / path).resolve(strict=True)
            relative = path.relative_to(root)
            if (
                path.suffix.lower() not in TYPES
                or any(part.startswith(".") for part in relative.parts)
                or not path.is_file()
            ):
                continue
        except (ValueError, OSError, RuntimeError):
            continue
        if path not in found:
            found.append(path)
    return found

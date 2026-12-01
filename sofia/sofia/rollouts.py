"""Portable native conversation files referenced by encrypted content-addressed chunks."""

import asyncio
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from uuid import UUID

from .rpc import RpcError

CHUNK = 512 * 1024


def digest(data):
    return hashlib.sha256(data).hexdigest()


class Rollouts:
    def __init__(self, store):
        self.store = store
        self.root = (store.path.parent / "conversation-files").resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.native = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()
        self.db = store.db
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS rollout_sources(thread TEXT PRIMARY KEY,filename TEXT NOT NULL,size INTEGER NOT NULL,mtime INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS cloud_chunks(digest TEXT PRIMARY KEY,remote TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS chunk_uploads(digest TEXT PRIMARY KEY,remote TEXT NOT NULL,cipher BLOB NOT NULL);
        """)

    def chunk_path(self, sha):
        if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{64}", sha):
            raise ValueError("Некорректная контрольная сумма файла беседы.")
        return self.root / sha

    def save_chunk(self, sha, content):
        target = self.chunk_path(sha)
        if len(content) > CHUNK or digest(content) != sha:
            raise ValueError("Контрольная сумма фрагмента беседы не совпадает.")
        with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as out:
            name = Path(out.name)
            try:
                out.write(content)
            except BaseException:
                name.unlink(missing_ok=True)
                raise
        os.replace(name, target)

    def read_chunks(self, path, size):
        checksums = []
        total = hashlib.sha256()
        with path.open("rb") as stream:
            remaining = size
            while remaining:
                part = stream.read(min(CHUNK, remaining))
                if not part:
                    raise ValueError("Нативный файл беседы изменился во время чтения.")
                sha = digest(part)
                if not self.chunk_path(sha).exists():
                    self.save_chunk(sha, part)
                checksums.append(sha)
                total.update(part)
                remaining -= len(part)
        return total.hexdigest(), checksums

    async def capture(self, rpc):
        rows = self.db.execute(
            "SELECT id,thread FROM chats WHERE thread IS NOT NULL UNION SELECT chat,thread FROM native_thread_ids"
        ).fetchall()
        allowed = (self.native / "sessions", self.native / "archived_sessions", self.root)
        for cid, thread in rows:
            try:
                info = (await rpc.call("thread/read", {"threadId": thread, "includeTurns": False}))["thread"]
            except RpcError:
                if self.db.execute("SELECT 1 FROM native_rollouts WHERE thread=?", (thread,)).fetchone():
                    continue
                raise
            if info.get("id") != thread or not info.get("path"):
                continue
            path = Path(info["path"]).resolve()
            if not any(path.is_relative_to(root) for root in allowed):
                raise ValueError("Путь к журналу находится за пределами хранилища бесед.")
            suffix = ".jsonl.zst" if path.name.endswith(".jsonl.zst") else path.suffix
            if suffix not in (".jsonl", ".jsonl.zst"):
                raise ValueError("Неизвестный формат нативного журнала.")
            attachments = []
            cursor = None
            while True:
                page = await rpc.call("thread/attachment/list", {"threadId": thread, "limit": 100, "cursor": cursor})
                attachments.extend(page.get("data", []))
                cursor = page.get("nextCursor")
                if not cursor:
                    break
            attached = json.dumps(attachments, ensure_ascii=False, sort_keys=True)
            stat = path.stat()
            cached = self.db.execute("SELECT filename,size,mtime FROM rollout_sources WHERE thread=?", (thread,)).fetchone()
            if cached and tuple(cached) == (str(path), stat.st_size, stat.st_mtime_ns):
                with self.db:
                    self.db.execute("UPDATE native_rollouts SET attachments=? WHERE thread=? AND attachments<>?", (attached, thread, attached))
                continue
            full, chunks = await asyncio.to_thread(self.read_chunks, path, stat.st_size)
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO native_rollouts VALUES(?,?,?,?,?,?,?,?)", (thread, cid, suffix, full, json.dumps(chunks), stat.st_size, attached, path.name))
                self.db.execute("INSERT OR REPLACE INTO rollout_sources VALUES(?,?,?,?)", (thread, str(path), stat.st_size, stat.st_mtime_ns))

    async def restore(self, thread):
        row = self.db.execute("SELECT * FROM native_rollouts WHERE thread=?", (thread,)).fetchone()
        if not row:
            return None
        return await asyncio.to_thread(self.materialize, thread, dict(row))

    def materialize(self, thread, row):
        if str(UUID(thread)) != thread or row["suffix"] not in (".jsonl", ".jsonl.zst"):
            raise ValueError("Некорректный заголовок нативной беседы.")
        full = row["digest"]
        self.chunk_path(full)
        name = row["native_name"]
        match = re.fullmatch(r"rollout-(\d{4})-(\d{2})-(\d{2})T\d{2}-\d{2}-\d{2}-" + re.escape(thread) + r"(?:_[a-f0-9-]{36})?\.jsonl(?:\.zst)?", name)
        if not match:
            raise ValueError("Недопустимое имя файла нативной беседы.")
        folder = self.native / "sessions" / Path(*match.groups())
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        if not path.exists():
            h = hashlib.sha256()
            size = 0
            with tempfile.NamedTemporaryFile(dir=folder, delete=False) as out:
                temp = Path(out.name)
                try:
                    for part in json.loads(row["chunks"]):
                        block = self.chunk_path(part).read_bytes()
                        if digest(block) != part:
                            raise ValueError("Повреждён фрагмент нативной беседы.")
                        h.update(block)
                        size += len(block)
                        out.write(block)
                except BaseException:
                    temp.unlink(missing_ok=True)
                    raise
            if h.hexdigest() != full or size != row["size"]:
                temp.unlink()
                raise ValueError("Нативная беседа не прошла проверку целостности.")
            try:
                # The native library can create a file simultaneously. Preserve any existing local log.
                os.link(temp, path)
            except FileExistsError:
                pass
            finally:
                temp.unlink(missing_ok=True)
        return path, json.loads(row["attachments"])

    async def resume(self, rpc, thread, cwd):
        try:
            return await rpc.call("thread/resume", {"threadId": thread, "cwd": cwd})
        except RpcError as exc:
            # Policy, sandbox and provider admission errors must propagate unchanged.
            if not any(s in str(exc).lower() for s in ("not found", "no rollout found", "no saved", "unknown thread")):
                raise
            restored = await self.restore(thread)
            if not restored:
                raise
        path, attachments = restored
        info = await rpc.call("thread/resume", {"threadId": thread, "path": str(path), "cwd": cwd})
        for item in attachments:
            await rpc.call("thread/attachment/add", {"threadId": info["thread"]["id"], "attachmentType": item["attachmentType"], "identityKey": item["identityKey"], "payload": item["payload"]})
        return info


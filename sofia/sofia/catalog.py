"""Synchronize locally discovered native skills and MCP tools into owner domains."""

import asyncio
import hashlib
import json
import re
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import keyring

from . import mcp_headers


class Catalog:
    def __init__(self, coordinator):
        self.host = coordinator
        self.graph = coordinator.graph
        self.connect_lock = asyncio.Lock()
        self.graph.rows(
            "CREATE NODE TABLE IF NOT EXISTS NativeBinding(id STRING PRIMARY KEY, oid STRING, digest STRING, updated_version INT64)"
        )

    def upsert(self, kind, key, title, domain, body):
        digest = hashlib.sha256(body.encode()).hexdigest()
        with self.graph.transaction():
            bindings = self.graph.rows(
                "MATCH (b:NativeBinding {id:$id}) RETURN b.oid,b.digest,b.updated_version",
                {"id": key},
            )
            if bindings:
                oid, old, managed = bindings[0]
                if digest == old:
                    return "unchanged"
                try:
                    record = self.graph.record(oid)
                except KeyError:
                    return "removed"
                if managed != record["version"]:
                    return "edited"
                node = self.graph.action(
                    {
                        "operation": "update",
                        "id": oid,
                        "version": managed,
                        "body": body,
                        "reason": "Обновление из каталога Codex · " + key,
                    },
                    "Codex",
                    in_transaction=True,
                )
            else:
                node = self.graph.action(
                    {
                        "operation": "create",
                        "kind": kind,
                        "title": title,
                        "domain": domain,
                        "body": body,
                        "reason": "Импорт из каталога Codex · " + key,
                    },
                    "Codex",
                    in_transaction=True,
                )
            self.graph.rows(
                "MERGE (b:NativeBinding {id:$id}) SET b.oid=$oid,b.digest=$digest,b.updated_version=$version",
                {
                    "id": key,
                    "oid": node["id"],
                    "digest": digest,
                    "version": node["version"],
                },
            )
            return "updated" if bindings else "created"

    async def refresh(self, verify=None):
        counts = {}
        verified = False

        def add(*entry):
            key = self.upsert(*entry)
            counts[key] = counts.get(key, 0) + 1

        skills = await self.host.rpc.call(
            "skills/list", {"cwds": [self.host.cwd], "forceReload": True}
        )
        for group in skills.get("data", []):
            for skill in group.get("skills", []):
                if not skill.get("enabled", True):
                    continue
                path = Path(skill["path"])
                domain = skill.get("pluginId") or "skills"
                body = skill["description"]
                if (
                    path.name == "SKILL.md"
                    and path.is_file()
                    and path.stat().st_size <= 32000
                ):
                    body = path.read_text(encoding="utf-8")
                add(
                    "skill",
                    "skill/" + domain + "/" + skill["name"],
                    skill["name"],
                    domain,
                    body,
                )
        cursor = None
        while True:
            result = await self.host.rpc.call(
                "mcpServerStatus/list",
                {"cursor": cursor, "limit": 100, "detail": "full"},
            )
            for server in result.get("data", []):
                name = server["name"]
                if verify == name:
                    if (
                        server.get("toolsError")
                        or server.get("runtimeStatus")
                        in ("failed", "authenticationRequired", "cancelled", "disabled")
                        or server.get("authStatus") == "reauthenticationRequired"
                    ):
                        raise ValueError(
                            "Настройки сохранены. Codex не смог прочитать инструменты MCP. Проверь URL и токен."
                        )
                    verified = bool(
                        server.get("serverInfo")
                        or server.get("serverCapabilities") is not None
                        or server.get("tools")
                        or server.get("runtimeStatus") == "connected"
                    )
                for key, tool in server.get("tools", {}).items():
                    body = json.dumps(
                        {
                            "server": name,
                            "tool": key,
                            "description": tool.get("description", ""),
                            "inputSchema": tool.get("inputSchema", {}),
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                    add("mcp", "mcp/" + name + "/" + key, name + "-" + key, name, body)
            cursor = result.get("nextCursor")
            if not cursor:
                break
        self.host.changed()
        if verify and not verified:
            raise ValueError(
                "Настройки сохранены. Сервер MCP пока не подтвердил подключение."
            )
        return counts

    def connections(self):
        return [
            r[0].removeprefix("mcp_key:")
            for r in self.host.store.db.execute(
                "SELECT key FROM settings WHERE key GLOB 'mcp_key:*' ORDER BY key"
            )
        ]

    async def remove(self, name):
        async with self.connect_lock:
            if name not in self.connections():
                raise ValueError("Подключение MCP недоступно.")
            key = "mcp_key:" + name
            reference = self.host.store.setting(key)
            await self.host.rpc.call(
                "config/value/write",
                {
                    "keyPath": "mcp_servers." + name,
                    "value": None,
                    "mergeStrategy": "replace",
                },
            )
            await self.host.rpc.call("config/mcpServer/reload", {})
            if reference:
                try:
                    await asyncio.to_thread(
                        self.host.providers.vault.delete_password,
                        mcp_headers.SERVICE,
                        reference,
                    )
                except keyring.errors.PasswordDeleteError:
                    pass
            with self.host.store.db:
                self.host.store.db.execute("DELETE FROM settings WHERE key=?", (key,))
            self.host.changed()

    async def connect(self, data):
        name = data.get("name", "").strip()
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", name):
            raise ValueError("Укажите имя MCP из букв, цифр, дефиса или подчёркивания.")
        url = data.get("url", "").strip()
        parsed = urlsplit(url)
        if (
            parsed.scheme not in ("https", "http")
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.fragment
        ):
            raise ValueError("Укажите HTTP(S) URL MCP-сервера.")
        auth = data.get("auth", "none")
        value = {"url": url}
        reference = ""
        if (
            auth in ("pat", "env")
            and parsed.scheme != "https"
            and parsed.hostname not in ("localhost", "127.0.0.1", "::1")
        ):
            raise ValueError("Для передачи PAT удалённому серверу нужен HTTPS.")
        if auth == "pat":
            token = data.get("pat")
            if not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,8192}", token):
                raise ValueError("Введи личный токен без пробелов и переносов строки.")
            reference = str(uuid4())
            value["http_headers_helper"] = mcp_headers.command(reference)
        elif auth == "env":
            variable = data.get("variable", "")
            if not isinstance(variable, str) or not re.fullmatch(
                r"[A-Za-z_][A-Za-z0-9_]{0,127}", variable
            ):
                raise ValueError("Укажи имя переменной окружения с PAT.")
            value["bearer_token_env_var"] = variable
        elif auth != "none":
            raise ValueError("Неизвестный способ входа в MCP.")
        key = "mcp_key:" + name
        async with self.connect_lock:
            previous = self.host.store.setting(key)
            vault = self.host.providers.vault
            try:
                if reference:
                    await asyncio.to_thread(
                        vault.set_password, mcp_headers.SERVICE, reference, token
                    )
            except keyring.errors.KeyringError:
                raise ValueError("Системное хранилище ключей недоступно.") from None
            try:
                await self.host.rpc.call(
                    "config/value/write",
                    {
                        "keyPath": "mcp_servers." + name,
                        "value": value,
                        "mergeStrategy": "replace",
                    },
                )
            except Exception:
                if reference:
                    await asyncio.to_thread(
                        vault.delete_password, mcp_headers.SERVICE, reference
                    )
                raise
            self.host.store.settings({key: reference})
            if previous:
                try:
                    await asyncio.to_thread(
                        vault.delete_password, mcp_headers.SERVICE, previous
                    )
                except keyring.errors.PasswordDeleteError:
                    pass
            await self.host.rpc.call("config/mcpServer/reload", {})
            return await self.refresh(verify=name)

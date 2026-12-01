"""Use Google's personal subscription through the official Antigravity ACP client."""

import asyncio
import contextlib
import hashlib
import json
import os
import secrets
import shutil
import tempfile
from pathlib import Path
from uuid import uuid4

from aiohttp import web

from .adapters import Translation, chat_request, functions


def executable():
    name = "agy.exe" if os.name == "nt" else "agy"
    candidates = [shutil.which(name), Path.home() / ".local/bin" / name]
    if os.name == "nt":
        candidates.append(
            Path(os.getenv("LOCALAPPDATA", Path.home())) / "agy/bin" / name
        )
    return next((str(p) for p in candidates if p and Path(p).is_file()), None)


class GoogleACP:
    """One sequential ACP exchange. The native Codex process owns all tool execution."""

    def __init__(self, directory):
        self.directory = directory
        self.seq = 0

    async def __aenter__(self):
        binary = executable()
        if not binary:
            raise ValueError("Установи Antigravity CLI, затем повтори вход.")
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(
                ("GOOGLE_CLOUD", "AGY_ADC", "GEMINI_API_KEY", "GOOGLE_API_KEY")
            )
        }
        self.proc = await asyncio.create_subprocess_exec(
            binary,
            "acp",
            "--process-per-session",
            "--include-default-customizations=false",
            "--app-data-dir",
            "sofia-" + hashlib.sha256(os.fsencode(self.directory.resolve())).hexdigest()[:20],
            "--sandbox",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
            limit=8 * 1024 * 1024,
        )
        try:
            self.info = await self.call(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "sofia", "version": "0.1.0"},
                },
            )
        except BaseException:
            await self.__aexit__()
            raise
        return self

    async def __aexit__(self, *_):
        if self.proc.returncode is None:
            self.proc.stdin.close()
            try:
                await asyncio.wait_for(self.proc.wait(), 2)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    self.proc.kill()
                await self.proc.wait()

    async def send(self, data):
        self.proc.stdin.write((json.dumps({"jsonrpc": "2.0", **data}) + "\n").encode())
        await self.proc.stdin.drain()

    async def call(self, method, params, update=None):
        self.seq += 1
        await self.send({"method": method, "id": self.seq, "params": params})
        async with asyncio.timeout(
            240 if method in ("authenticate", "session/prompt") else 35
        ):
            while line := await self.proc.stdout.readline():
                msg = json.loads(line)
                if "method" in msg:
                    if "id" in msg:
                        reply = (
                            {"result": {"outcome": {"outcome": "cancelled"}}}
                            if msg["method"] == "session/request_permission"
                            else {
                                "error": {
                                    "code": -32601,
                                    "message": "Use the Codex tools",
                                }
                            }
                        )
                        await self.send({"id": msg["id"], **reply})
                    elif msg["method"] == "session/update" and update:
                        await update(msg["params"]["update"])
                elif msg.get("id") == self.seq:
                    if "error" in msg:
                        reason = msg["error"].get("message") or "Ошибка Antigravity"
                        raise ValueError(
                            "Войди через Google в разделе «Подключения»."
                            if "authentication required" in reason.lower()
                            else reason
                        )
                    return msg["result"]
        raise ValueError("Antigravity CLI закрыл соединение.")


def select_config(session, kind):
    for option in session.get("configOptions", []):
        if option.get("type") != "select":
            continue
        category = option.get("category") or option["id"]
        if (kind == "model" and category == "model") or (
            kind == "effort"
            and any(
                w
                in (
                    category + " " + option["id"] + " " + option.get("name", "")
                ).lower()
                for w in ("thought", "thinking", "effort", "reasoning")
            )
        ):
            values = [
                child
                for row in option.get("options", [])
                for child in row.get("options", [row])
            ]
            return (
                option["id"],
                {v["value"]: v["name"] for v in values},
                option.get("currentValue"),
            )
    return None, {}, None


class GoogleSubscription:
    def __init__(self, providers):
        self.providers = providers
        self.root = providers.store.path.parent
        self.calls = {}
        self.login_lock = asyncio.Lock()

    async def connect(self):
        async with self.login_lock, GoogleACP(self.root) as client:
            if "oauth-personal" not in {
                r["id"] for r in client.info.get("authMethods", [])
            }:
                raise ValueError("Обнови Antigravity CLI для входа с личной подпиской.")
            await client.call("authenticate", {"methodId": "oauth-personal"})
            with tempfile.TemporaryDirectory() as cwd:
                session = await client.call(
                    "session/new", {"cwd": cwd, "mcpServers": []}
                )
                model_key, models, current = select_config(session, "model")
                if not models:
                    raise ValueError("Google не вернул модели для этого аккаунта.")
                profiles = []
                for model, label in models.items():
                    info = (
                        session
                        if model == current
                        else await client.call(
                            "session/set_config_option",
                            {
                                "sessionId": session["sessionId"],
                                "configId": model_key,
                                "value": model,
                            },
                        )
                    )
                    _, levels, default = select_config(info, "effort")
                    profiles.append((model, label, levels, default))
            with self.providers.db:
                for model, label, levels, default in profiles:
                    row = self.providers.db.execute(
                        "SELECT id FROM providers WHERE kind='antigravity' AND model=?",
                        (model,),
                    ).fetchone()
                    ident = row[0] if row else str(uuid4())
                    self.providers.db.execute(
                        "INSERT INTO providers(id,label,kind,base,model,secret,pool,version) VALUES(?,?,'antigravity','',?,'','google-personal',1) ON CONFLICT(id) DO UPDATE SET label=excluded.label",
                        (ident, label, model),
                    )
                    self.providers.db.execute(
                        "INSERT OR REPLACE INTO google_models VALUES(?,?,?)",
                        (ident, json.dumps(levels), default),
                    )
                    self.providers.db.execute(
                        "INSERT OR REPLACE INTO routes VALUES('sofia',?,'google-personal')",
                        (self.providers.alias(ident, model),),
                    )
            for old in self.providers.profiles():
                if old["kind"] == "antigravity" and old["model"] not in models:
                    await self.providers.remove(old["id"], old["version"])
            return {"count": len(profiles)}

    async def disconnect(self):
        async with self.login_lock, GoogleACP(self.root) as client:
            await client.call("logout", {})
            for row in self.providers.profiles():
                if row["kind"] == "antigravity":
                    await self.providers.remove(row["id"], row["version"])

    def levels(self, ident):
        row = self.providers.db.execute(
            "SELECT levels,default_level FROM google_models WHERE profile=?", (ident,)
        ).fetchone()
        return (json.loads(row[0]), row[1]) if row else ({}, None)

    async def mcp(self, request):
        entry = self.calls.get(request.match_info["token"])
        if (
            not entry
            or request.headers.get("Origin")
            or request.url.host != "127.0.0.1"
        ):
            raise web.HTTPNotFound()
        names, decision = entry
        msg = await request.json()
        if "id" not in msg:
            return web.Response(status=202)
        method = msg.get("method")
        if method == "initialize":
            result = {
                "protocolVersion": msg.get("params", {}).get(
                    "protocolVersion", "2025-06-18"
                ),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "sofia", "version": "1"},
            }
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": k,
                        "description": spec[3]["description"],
                        "inputSchema": spec[3]["parameters"],
                    }
                    for k, spec in names.items()
                ]
            }
        elif method == "tools/call" and msg["params"].get("name") in names:
            if not decision.done():
                decision.set_result(msg["params"])
            result = {"content": [{"type": "text", "text": "Передано в Codex."}]}
        elif method == "ping":
            result = {}
        else:
            return web.json_response(
                {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "error": {"code": -32601, "message": "Unknown method"},
                }
            )
        return web.json_response({"jsonrpc": "2.0", "id": msg["id"], "result": result})

    async def forward(self, request, row, payload):
        names = functions(payload)
        token = secrets.token_urlsafe(24)
        decision = asyncio.get_running_loop().create_future()
        stream = web.StreamResponse(
            headers={"Content-Type": "text/event-stream", "Cache-Control": "no-store"}
        )
        translated = Translation(names)

        async def emit(event):
            await stream.write(
                ("data: " + json.dumps(event, ensure_ascii=False) + "\n\n").encode()
            )

        async def update(data):
            if (
                data.get("sessionUpdate") == "agent_message_chunk"
                and data.get("content", {}).get("type") == "text"
            ):
                for event in translated.chunk(
                    "chat",
                    {"choices": [{"delta": {"content": data["content"]["text"]}}]},
                ):
                    await emit(event)

        self.calls[token] = names, decision
        try:
            async with GoogleACP(self.root) as client:
                with tempfile.TemporaryDirectory() as cwd:
                    servers = (
                        [
                            {
                                "type": "http",
                                "name": "sofia",
                                "url": self.providers.endpoint
                                + "/google-tools/"
                                + token,
                                "headers": [],
                            }
                        ]
                        if names
                        else []
                    )
                    session = await client.call(
                        "session/new", {"cwd": cwd, "mcpServers": servers}
                    )
                    sid = session["sessionId"]
                    config, models, current = select_config(session, "model")
                    if row["model"] not in models:
                        raise ValueError(
                            "Модель недоступна для подписки. Обнови подключение Google."
                        )
                    if current != row["model"]:
                        session = await client.call(
                            "session/set_config_option",
                            {
                                "sessionId": sid,
                                "configId": config,
                                "value": row["model"],
                            },
                        )
                    key, choices, _ = select_config(session, "effort")
                    requested = self.providers.store.setting(
                        "google_effort:" + row["id"]
                    )
                    if requested in choices:
                        await client.call(
                            "session/set_config_option",
                            {"sessionId": sid, "configId": key, "value": requested},
                        )
                    await stream.prepare(request)
                    await emit(
                        {
                            "type": "response.created",
                            "response": {"id": translated.rid, "status": "in_progress"},
                        }
                    )
                    history = chat_request(payload, row["model"], names)["messages"]
                    prompt = (
                        "Continue this Codex conversation as its assistant. Use only the sofia MCP tools for actions in the owner's workspace. Tool results are in the conversation below.\n"
                        + json.dumps(history, ensure_ascii=False)
                    )
                    task = asyncio.create_task(
                        client.call(
                            "session/prompt",
                            {
                                "sessionId": sid,
                                "prompt": [{"type": "text", "text": prompt}],
                            },
                            update,
                        )
                    )
                    try:
                        await asyncio.wait(
                            (task, decision), return_when=asyncio.FIRST_COMPLETED
                        )
                        if decision.done():
                            call = decision.result()
                            translated.calls[0] = {
                                "id": "call_" + uuid4().hex,
                                "name": call["name"],
                                "arguments": json.dumps(call.get("arguments", {})),
                            }
                            translated.reason = "tool_calls"
                        else:
                            reply = await task
                            if reply.get("stopReason") != "end_turn":
                                raise ValueError(
                                    "Antigravity остановила ход · "
                                    + str(reply.get("stopReason"))
                                )
                            translated.reason = "stop"
                    finally:
                        if not task.done():
                            await client.send(
                                {
                                    "method": "session/cancel",
                                    "params": {"sessionId": sid},
                                }
                            )
                            task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                    for event in translated.finish():
                        await emit(event)
        except (ValueError, OSError, TimeoutError) as exc:
            detail = str(exc) or "Antigravity не ответила вовремя."
            if not stream.prepared:
                return web.json_response({"error": {"message": detail}}, status=400)
            await emit(
                {
                    "type": "response.failed",
                    "response": {
                        "id": translated.rid,
                        "error": {"message": detail, "code": "server_error"},
                    },
                }
            )
        finally:
            self.calls.pop(token, None)
        return stream

"""Desktop launcher and local HTTP interface."""

import argparse
import asyncio
import contextlib
import json
import os
import subprocess
import sys
import webbrowser
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from aiohttp import ClientSession, web

from . import PRODUCT_NAME, VERSION, artifacts
from .antigravity import executable as google_cli
from .coordinator import Coordinator
from .desktop import default_codex, desktop_error, desktop_identity, open_desktop
from .drive import DeviceSync
from .goals import goal_action
from .identity import Identity
from .providers import CATALOG_LIMIT
from .rpc import RpcError
from .store import Store
from .telegram import BotError, Telegram
from .workspace import folders, initial_workspace, select_workspace


def default_state_dir():
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", Path.home())) / PRODUCT_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / PRODUCT_NAME
    return (
        Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
        / PRODUCT_NAME
    )


@contextlib.contextmanager
def coordinator_lock(path):
    with path.open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(
                "У этого профиля уже есть запущенный координатор sofia."
            ) from exc
        yield


@web.middleware
async def local_requests(request, handler):
    host = request.headers.get("Host", "")
    if urlsplit("//" + host).hostname not in ("127.0.0.1", "localhost", "::1"):
        raise web.HTTPForbidden()
    origin = request.headers.get("Origin")
    if origin and origin != f"http://{host}":
        raise web.HTTPForbidden()
    if request.method == "POST" and request.content_type != "application/json":
        raise web.HTTPUnsupportedMediaType()
    try:
        return await handler(request)
    except KeyError:
        return web.json_response({"error": "Запись недоступна."}, status=404)
    except (ValueError, RpcError, BotError, TimeoutError) as exc:
        return web.json_response(
            {"error": str(exc) or "Время ожидания истекло."}, status=400
        )


def application(coordinator, bot):
    app = web.Application(middlewares=[local_requests], client_max_size=512 * 1024)
    store = coordinator.store
    folder = Path(__file__).with_name("web")
    identity = Identity(store, bot.session, bot.service, coordinator.changed)
    sync = DeviceSync(coordinator, identity)

    async def desktop(_):
        return web.Response(text=desktop_identity(store.path.parent))

    async def sync_runtime(_):
        sync.open()
        try:
            yield
        finally:
            await sync.close()

    app.cleanup_ctx.append(sync_runtime)

    async def page(request):
        name = request.match_info.get("asset", "index.html")
        if name not in (
            "index.html",
            "app.js",
            "devices.js",
            "providers.js",
            "agents.js",
            "usage.js",
            "artifacts.js",
            "knowledge.js",
            "knowledge-map.js",
            "automations.js",
            "style.css",
            "inter.ttf",
            "night-ridge.webp",
            "ui.js",
            "composer.js",
            "sofia.svg",
        ):
            raise web.HTTPNotFound()
        return web.FileResponse(
            folder / name,
            headers={
                "Cache-Control": "no-cache",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'self'; img-src 'self' blob:; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'",
            },
        )

    async def state(request):
        if coordinator.connected:
            await coordinator.chat_models.load()
        return web.json_response(
            {**coordinator.state(request.query.get("chat")), "version": VERSION}
        )

    async def events(request):
        stream = web.WebSocketResponse(heartbeat=25)
        await stream.prepare(request)
        wake = asyncio.Event()
        coordinator.subscribers.add(wake)

        async def notify():
            revision = coordinator.revision
            while True:
                await wake.wait()
                wake.clear()
                if revision != coordinator.revision or not coordinator.live_turn:
                    revision = coordinator.revision
                    await stream.send_str("changed")
                else:
                    chat, turn = coordinator.live_turn
                    await stream.send_json({"type":"live","chat":chat,"turn":turn,"revision":revision,
                        "stream":[r for r in coordinator.deltas.values() if r["chat"] == chat],
                        "activity":coordinator.activity.for_chat(chat, turn)})
                await asyncio.sleep(.035)

        sender = asyncio.create_task(notify())
        try:
            await stream.send_str("connected")
            async for _ in stream:
                pass
        finally:
            coordinator.subscribers.discard(wake)
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
        return stream

    async def action(request):
        op = request.match_info["operation"]
        if op == "provider":
            request = request.clone(client_max_size=CATALOG_LIMIT + 64 * 1024)
        data = await request.json()
        if not isinstance(data, dict):
            return web.json_response({"error": "Ожидался JSON-объект."}, status=400)
        if op == "workspace":
            if data.get("operation") == "browse":
                return web.json_response(folders(store, coordinator.cwd, data))
            if data.get("operation") in ("select", "detach"):
                path = data["path"] if data["operation"] == "select" else None
                if data["operation"] == "select" and not isinstance(path, str):
                    raise ValueError("Укажи рабочую папку.")
                chat = data.get("chat", store.current()["id"])
                return web.json_response({"path": select_workspace(coordinator, path, chat)})
            raise ValueError("Неизвестное действие с рабочей папкой.")
        if op == "composer":
            await coordinator.chat_models.load()
            coordinator.chat_models.select(data)
            return web.json_response(coordinator.chat_models.snapshot())
        if op == "send":
            if not isinstance(data.get("text"), str) or not isinstance(
                data.get("id"), str
            ):
                raise ValueError("Укажите текст и ID сообщения.")
            if not coordinator.connected:
                raise RpcError("Нет подключения к Codex app-server")
            store.enqueue(data["chat"], data["id"], "Вы", data["text"], local_owner=True)
            coordinator.wake()
        elif op == "chat":
            expected = data.get("active")
            if not isinstance(expected, str) or not expected:
                raise ValueError("Укажи текущую беседу.")
            command = data.get("operation")
            if command == "open":
                target = data.get("chat")
                if not isinstance(target, str) or not target:
                    raise ValueError("Укажи беседу, которую нужно открыть.")
                chat = await coordinator.switch_chat(expected, target=target)
            elif command == "new":
                mode = data.get("mode", "root")
                if mode not in ("root", "project"):
                    raise ValueError("Неизвестный режим беседы.")
                project = store.project(expected) if mode == "project" else None
                if mode == "project" and not project:
                    raise ValueError("У текущей беседы нет проекта.")
                chat = await coordinator.switch_chat(expected, project=project)
            else:
                raise ValueError("Неизвестное действие с беседой.")
            return web.json_response({"chat": chat})
        elif op in ("workers", "goal"):
            cid = data.get("chat") or store.current()["id"]
            action_name = data.get("operation")
            if op == "workers" and action_name == "list":
                return web.json_response(coordinator.team.dashboard() if data.get("scope") == "all" else coordinator.team.list(cid))
            if op == "workers" and action_name in ("role_save", "role_delete") and store.is_coordinator():
                return web.json_response(coordinator.team.role_action(data))
            if cid != store.current()["id"] or not store.is_coordinator():
                raise ValueError("Откройте активный чат на устройстве координатора.")
            if op == "workers":
                return web.json_response(await coordinator.team.action(data,cid))
            return web.json_response(await goal_action(coordinator,cid,data))
        elif op == "context":
            current = store.current()
            if data.get("chat") != current["id"] or not current["thread"] or not store.is_coordinator():
                raise ValueError("Откройте активную беседу на устройстве координатора.")
            if coordinator.current:
                raise ValueError("Пересобрать контекст можно после завершения хода.")
            await coordinator.rpc.call("thread/compact/start", {"threadId": current["thread"]})
        elif op == "delete-chat":
            cid = data["chat"]
            if not store.is_coordinator():
                raise ValueError("Удалить беседу можно на устройстве координатора.")
            if (coordinator.current and coordinator.current["chat"] == cid) or store.db.execute("SELECT 1 FROM work_runs WHERE chat=? AND status IN ('active','starting')", (cid,)).fetchone():
                raise ValueError("Дождись завершения текущего поручения.")
            store.erase_chat(cid)
            coordinator.wake()
        elif op == "clean":
            old = store.current()
            mode = data.get("mode", "root")
            if mode not in ("root", "project"):
                raise ValueError("Неизвестный режим беседы.")
            project = store.project(old["id"]) if mode == "project" else None
            if mode == "project" and not project:
                raise ValueError("У текущей беседы нет проекта.")
            store.clean(data["chat"], project)
            await coordinator.after_clean(old)
        elif op == "claim":
            return web.json_response(coordinator.memory_action(data["chat"], data))
        elif op == "provider":
            profiles = coordinator.providers
            command = data.get("operation")
            if command == "google-login":
                result = await profiles.google.connect()
                coordinator.changed()
                return web.json_response(result)
            if command == "google-logout":
                await profiles.google.disconnect()
                coordinator.changed()
                return web.json_response({"ok": True})
            if command == "chatgpt-login":
                result = await coordinator.rpc.call("account/login/start", {"type":"chatgpt"})
                return web.json_response({"url":result["authUrl"]})
            if command == "chatgpt-logout":
                await coordinator.rpc.call("account/logout", {})
                coordinator.chat_models.expires = 0
                coordinator.changed()
                return web.json_response({"ok": True})
            if command == "save":
                result = await profiles.save(data)
                coordinator.wake()
                return web.json_response(result)
            if command == "discover":
                return web.json_response(
                    {"models": await profiles.discover(data)},
                    headers={"Cache-Control": "no-store"},
                )
            if command == "delete":
                await profiles.remove(data["id"], data["version"], connection=data.get("connection") is True)
                coordinator.wake()
            elif command == "select":
                ident = data.get("id", "")
                profiles.select(ident)
                await coordinator.routes()
                coordinator.changed()
            elif command != "list":
                raise ValueError("Неизвестная операция подключения.")
            return web.json_response(
                {
                    "profiles": profiles.profiles(),
                    "google_cli": bool(google_cli()),
                    "chatgpt_plan": (coordinator.chat_models.account.get("planType") or "ChatGPT") if coordinator.chat_models.chatgpt else None,
                    "active": store.setting("active_provider"),
                    "limits": profiles.windows(),
                    "quotas": profiles.quotas(),
                    "usage": profiles.last_usage,
                }
            )
        elif op == "device":
            command = data.get("operation")
            if command == "login":
                url = await identity.begin(
                    data["client"],
                    data.get("secret", ""),
                    f"http://{request.host}/oauth/google",
                )
                return web.json_response({"url": url})
            if command == "configure":
                if coordinator.current:
                    raise ValueError(
                        "Дождитесь завершения активного хода перед привязкой устройства."
                    )
                result = await sync.configure(
                    data.get("key"), first=data.get("first") is True
                )
                if not store.is_coordinator():
                    await bot.stop()
                return web.json_response(result)
            if command == "sync":
                return web.json_response(await sync.sync())
            if command == "key":
                owner = store.setting("owner_sub")
                if not owner:
                    raise ValueError("Сначала войдите через Google.")
                return web.json_response(
                    {"key": await identity.secret("sync/" + owner)},
                    headers={"Cache-Control": "no-store"},
                )
            if command == "conflicts":
                return web.json_response(sync.replica.conflicts())
            if command != "status":
                raise ValueError("Неизвестная операция устройства.")
            return web.json_response(sync.status())
        elif op == "catalog":
            if data.get("operation") == "connections":
                return web.json_response(coordinator.catalog.connections())
            if data.get("operation") == "remove":
                await coordinator.catalog.remove(data["name"])
                return web.json_response({"ok":True})
            if data.get("operation") == "connect":
                return web.json_response(await coordinator.catalog.connect(data))
            if data.get("operation") != "refresh":
                raise ValueError("Неизвестная операция каталога.")
            return web.json_response(await coordinator.catalog.refresh())
        elif op == "schedules":
            result = store.schedules.action(data, "Владелец", data.get("chat"))
            if data["operation"] not in ("list", "get", "preview", "runs"):
                coordinator.wake()
            return web.json_response(result)
        elif op == "routing":
            if data.get("operation") == "save":
                pool = data["pool"]
                if not store.db.execute(
                    "SELECT 1 FROM routes WHERE pool=?", (pool,)
                ).fetchone():
                    raise ValueError("Неизвестный пул квоты.")
                store.routing.reserve(pool, data["reserve"])
                store.settings({"cron_model": data.get("model", "")})
                coordinator.wake()
            ranked = await coordinator.routes()
            return web.json_response(
                {
                    "ranked": ranked,
                    "profile": coordinator.profile,
                    "model": store.setting("cron_model"),
                }
            )
        elif op == "recall":
            return web.json_response(store.recalled(data["chat"], data["mid"]))
        elif op == "knowledge":
            return web.json_response(coordinator.knowledge_action(data, "Владелец"))
        elif op == "approve":
            coordinator.decide(data["id"], data["decision"])
        elif op == "bot":
            return web.json_response(
                await bot.configure(
                    data["token"], data["password"], data.get("owner", "")
                )
            )
        else:
            raise web.HTTPNotFound()
        return web.json_response({"ok": True})

    async def connections(_):
        try:
            quotas = await coordinator.rpc.call("account/rateLimits/read", {})
            error = None
        except (RpcError, TimeoutError) as exc:
            quotas = {}
            error = str(exc)
        return web.json_response(
            {
                "telegram": bot.status(),
                "limits": quotas,
                "error": error,
                "model": coordinator.model,
            }
        )

    app.router.add_get("/oauth/google", identity.callback)
    app.router.add_get("/", page)
    app.router.add_get("/assets/{asset}", page)
    app.router.add_get("/api/state", state)
    app.router.add_get("/api/desktop", desktop)
    app.router.add_get("/api/events", events)
    async def artifact(request):
        chat, mid = request.query["chat"], request.query["mid"]
        items = artifacts.files(store, chat, mid)
        if "file" not in request.query:
            return web.json_response([{"name": p.name, "file": str(p), "type": artifacts.TYPES[p.suffix.lower()], "size":p.stat().st_size} for p in items])
        path = next((p for p in items if str(p) == request.query["file"]), None)
        if path is None:
            raise web.HTTPNotFound()
        from aiohttp.helpers import content_disposition_header
        return web.FileResponse(path, headers={"Content-Disposition":content_disposition_header("attachment", filename=path.name),
            "Content-Security-Policy":"sandbox; default-src 'none'", "Cache-Control":"no-store", "X-Content-Type-Options":"nosniff"})

    app.router.add_get("/api/artifacts", artifact)
    async def usage(request):
        return web.json_response(coordinator.usage.report(int(request.query.get("days", 7))))

    app.router.add_get("/api/usage", usage)
    app.router.add_get("/api/connections", connections)
    app.router.add_post("/api/{operation}", action)
    return app


async def one_answer(coordinator, text):
    store = coordinator.store
    cid = store.current()["id"]
    mid = str(uuid4())
    changed = asyncio.Event()
    coordinator.subscribers.add(changed)
    try:
        store.enqueue(cid, mid, "Вы", text, local_owner=True)
        coordinator.wake()
        while True:
            changed.clear()
            row = store.db.execute(
                "SELECT status,turn,error FROM messages WHERE chat=? AND mid=?",
                (cid, mid),
            ).fetchone()
            if row["status"] == "done":
                answers = store.db.execute(
                    "SELECT text FROM messages WHERE chat=? AND turn=? AND role='assistant' ORDER BY seq",
                    (cid, row["turn"]),
                ).fetchall()
                if not answers:
                    raise ValueError("Ход завершился без текстового ответа.")
                return {
                    "answer": "\n".join(r["text"] for r in answers),
                    "thread": store.current()["thread"],
                    "turn": row["turn"],
                }
            if (
                row["status"] in ("failed", "cancelled", "uncertain")
                or not coordinator.connected
            ):
                raise ValueError(row["error"] or row["status"])
            if coordinator.approvals:
                raise ValueError(
                    "В пакетном прогоне запрошено интерактивное подтверждение."
                )
            await changed.wait()
    finally:
        coordinator.subscribers.discard(changed)


async def serve(args):
    root = args.state_dir.expanduser().resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with coordinator_lock(root / "coordinator.lock"):
        store = Store(root / "coordinator.sqlite3")
        workspace = initial_workspace(store, args.workspace)
        coordinator = Coordinator(store, args.codex, workspace, args.model)
        envelope = json.load(sys.stdin) if args.prompt_json_stdin else None
        if envelope is not None and (
            not isinstance(envelope, dict)
            or not isinstance(envelope.get("prompt"), str)
        ):
            raise ValueError("Ожидался JSON с текстом поручения.")
        async with ClientSession() as session:
            bot = Telegram(coordinator, session, root)
            runner = web.AppRunner(application(coordinator, bot), access_log=None)
            try:
                await coordinator.open(
                    envelope.pop("nativeLogin", None) if envelope else None
                )
                if envelope is not None or args.prompt_stdin:
                    payload = await one_answer(
                        coordinator,
                        envelope["prompt"]
                        if envelope is not None
                        else sys.stdin.read(),
                    )
                    print(json.dumps(payload, ensure_ascii=False), flush=True)
                    return
                await runner.setup()
                site = web.TCPSite(runner, "127.0.0.1", args.port)
                await site.start()
                url = f"http://127.0.0.1:{runner.addresses[0][1]}/"
                print(f"sofia — {url}", flush=True)
                if not args.no_browser:
                    webbrowser.open(url)
                if store.is_coordinator():
                    await bot.open()
                await asyncio.Event().wait()
            finally:
                await bot.stop()
                await runner.cleanup()
                await coordinator.close()
                store.db.close()


def main():
    if getattr(sys, "frozen", False) and (
        len(sys.argv) == 1
        or (sys.platform == "darwin" and all(arg.startswith("-psn_") for arg in sys.argv[1:]))
    ):
        try:
            open_desktop(default_state_dir().resolve(), 47325)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            desktop_error(str(exc))
            raise SystemExit(1) from exc
        return
    if len(sys.argv) == 3 and sys.argv[1] == "--mcp-headers":
        from .mcp_headers import write_headers
        write_headers(sys.argv[2])
        return
    parser = argparse.ArgumentParser(
        prog=PRODUCT_NAME, description="Персональное приложение с ассистенткой Соней."
    )
    parser.add_argument(
        "--version", action="version", version=f"{PRODUCT_NAME} {VERSION}"
    )
    parser.add_argument(
        "--workspace", type=Path, default=None, help="Рабочая папка Сони"
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=default_state_dir(),
        help="Каталог данных владельца",
    )
    parser.add_argument(
        "--codex", default=default_codex(), help="Исполняемый файл Codex CLI"
    )
    parser.add_argument("--model", help="Модель Codex для нового диалога")
    parser.add_argument("--port", type=int, default=47325)
    parser.add_argument("--no-browser", action="store_true")
    batch = parser.add_mutually_exclusive_group()
    batch.add_argument(
        "--prompt-json-stdin",
        action="store_true",
        help="Принять JSON с поручением и необязательным нативным входом через stdin",
    )
    batch.add_argument(
        "--prompt-stdin",
        action="store_true",
        help="Принять поручение из stdin и вывести ответ координатора в JSON",
    )
    try:
        args = parser.parse_args()
        asyncio.run(serve(args))
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"sofia: {exc}\n")


if __name__ == "__main__":
    main()

"""Drive the personal conversation through native Codex threads and turns."""

import asyncio
import contextlib
import json
import time
from uuid import uuid4

from .activity import Activity
from .catalog import Catalog
from .chat_models import ChatModels
from .goals import goal_command
from .knowledge import Knowledge, knowledge_tool
from .model_settings import ModelSettings
from .providers import Providers
from .recall import DURABLE, MISSING_SEARCH, RETRY_PREFIX, WORKING, memory_packet
from .rollouts import Rollouts
from .rpc import AppServer, RpcError
from .schedules import ANNUAL, schedule_tool
from .team import Team, team_tool
from .usage import Usage
from .workspace import disk_root


def claim_tool():
    fields = {
        k: {"type": "string"}
        for k in ("id", "source", "domain", "text", "query", "scope")
    }
    fields["operation"] = {
        "type": "string",
        "enum": ["list", "search", "create", "update", "delete"],
    }
    fields["version"] = {"type": "integer"}
    return {
        "type": "function",
        "name": "session_claims",
        "description": "Search or maintain verifiable facts in this live conversation. Use search with a short topic keyword. A source is the ID of a message in this chat; omit it to use the current user input. For edits supply the recorded id and version.",
        "inputSchema": {
            "type": "object",
            "properties": fields,
            "required": ["operation"],
            "additionalProperties": False,
        },
    }


class Coordinator:
    def __init__(self, store, binary, cwd, model=None):
        self.store = store
        if cwd is not None:
            with store.db:
                store.bind_project(store.current()["id"], str(cwd))
        self.team = Team(self)
        self.archive = Rollouts(store)
        self.graph = Knowledge(store.path.with_name("experience.lbug"))
        self.catalog = Catalog(self)
        self.providers = Providers(store)
        self.models = ModelSettings(self)
        self.model = model
        self.chat_models = ChatModels(self)
        self.activity = Activity(store)
        self.usage = Usage(store)
        self.rpc = AppServer(binary, self.event, self.request)
        self.ready = asyncio.Event()
        self.connected = False
        self.loaded = {}
        self.turns = {}
        self.expected_thread = None
        self.reviewing = False
        self.active_model = None
        self.profile = store.setting("native_profile") or "default"
        self.default_model = model or store.setting("native_model")
        self.scheduler = None
        self.deltas = {}
        self.approvals = {}
        self.subscribers = set()
        self.revision = 0
        self.live_turn = None
        self.worker = None
        self.current = None
        self.memory_required = 0
        self.memory_searched = {}

    @property
    def cwd(self):
        return self.store.project(self.store.current()["id"]) or disk_root()

    async def remove_threads(self):
        for (thread,) in self.store.db.execute("SELECT thread FROM pending_thread_deletes").fetchall():
            try:
                await self.rpc.call("thread/delete", {"threadId": thread})
            except (TimeoutError, RpcError) as exc:
                if "not found" not in str(exc).lower():
                    continue
            with self.store.db:
                self.store.db.execute("DELETE FROM pending_thread_deletes WHERE thread=?", (thread,))
                self.store.db.execute("DELETE FROM rollout_sources WHERE thread=?", (thread,))
            self.loaded.pop(thread, None)

    async def timers(self):
        next_cleanup = 0
        while self.connected:
            if time.monotonic() >= next_cleanup:
                await self.remove_threads()
                next_cleanup = time.monotonic() + 30
            if self.store.is_coordinator() and (
                self.store.schedules.release_due() or self.store.pending()
            ):
                self.wake()
            await asyncio.sleep(1)

    async def routes(self, preferred=None):
        await self.chat_models.load()
        native = self.chat_models.provider
        model = self.chat_models.default
        if native == "openai" or not model:
            for name in self.chat_models.rows:
                self.store.routing.register(native, name)
        self.store.routing.register(native, model)
        eligible = ["sofia", native]
        if native == "openai":
            try:
                result = await self.rpc.call("account/rateLimits/read", {})
                self.store.routing.observe(native, result.get("rateLimits") or {})
            except (RpcError, TimeoutError):
                if self.providers.profiles():
                    account = await self.rpc.call(
                        "account/read", {"refreshToken": False}
                    )
                    if not account.get("account"):
                        eligible.remove(native)
        self.store.settings({"native_profile": native, "native_model": model or ""})
        chosen = self.providers.choice()
        self.profile = chosen.get("modelProvider", native)
        self.default_model = chosen.get("model", model)
        choices = self.store.routing.ranked(
            eligible, self.default_model, preferred or self.store.setting("cron_model")
        )
        if self.chat_models.chatgpt or (native == "openai" and self.chat_models.rows):
            choices = [r for r in choices if r["profile"] != native or r["model"] in self.chat_models.rows or r["model"] == model]
        labels = {
            self.providers.alias(p["id"], p["model"]): p["label"] + " · " + p["model"]
            for p in self.providers.profiles()
        }
        for entry in choices:
            entry["label"] = labels.get(entry["model"], entry["model"])
        return choices

    def changed(self, *, streaming=False):
        if not streaming:
            self.revision += 1
        for subscriber in tuple(self.subscribers):
            subscriber.set()

    async def open(self, native_login=None):
        await self.providers.open(self.models.mcp)
        self.rpc.provider_base = self.providers.endpoint
        await self.rpc.open()
        if native_login is not None:
            if (
                not isinstance(native_login, dict)
                or native_login.get("type") != "chatgptAuthTokens"
            ):
                raise ValueError("Некорректный тип нативного входа.")
            await self.rpc.call("account/login/start", native_login)
        self.connected = True
        if self.store.is_coordinator():
            await self.recover()
            await self.team.recover()
        self.worker = asyncio.create_task(self.dispatch())
        self.scheduler = asyncio.create_task(self.timers())
        self.wake()

    def wake(self):
        self.ready.set()
        self.changed()

    def state(self, cid=None):
        result = self.store.snapshot(cid)
        chat = result["selected"]
        composer = self.chat_models.snapshot()
        result.update(
            workspace=self.store.project(chat) or disk_root(),
            project=self.store.project(chat),
            active_project=self.store.project(result["active"]),
            disk_root=disk_root(),
            model_label=composer["name"],
            composer=composer,
            activity=self.activity.for_chat(chat),
            revision=self.revision,
            online=self.connected,
            coordinator=self.store.is_coordinator(),
            claims=self.store.claims(chat),
            stream=[row for row in self.deltas.values() if row["chat"] == chat],
            approvals=[
                v["public"] for v in self.approvals.values() if v["chat"] == chat
            ],
        )
        return result

    async def switch_chat(self, expected, *, target=None, project=None):
        if not self.store.is_coordinator():
            raise ValueError("Активную беседу можно сменить на устройстве координатора.")
        self.store._require_active(expected)
        if target == expected:
            return target
        old = self.store.current()
        if old["thread"] in self.loaded and self.connected:
            params = {"threadId": old["thread"]}
            native = await self.rpc.call("thread/read", params)
            if native["thread"].get("status", {}).get("type") == "active":
                raise ValueError("Подожди завершения текущего ответа, чтобы сменить беседу.")
            goal = (await self.rpc.call("thread/goal/get", params)).get("goal")
            if goal and goal["status"] == "active":
                raise ValueError("Приостанови текущую цель, чтобы сменить беседу.")
        if self.current or self.store.db.execute(
            "SELECT 1 FROM work_runs WHERE chat=? AND status IN ('active','starting') LIMIT 1",
            (expected,),
        ).fetchone():
            raise ValueError("Подожди завершения текущего поручения, чтобы сменить беседу.")
        if not self.store.is_coordinator():
            raise ValueError("Активную беседу можно сменить на устройстве координатора.")
        chat = self.store.switch_chat(expected, target=target, project=project)
        self.wake()
        return chat

    def _record_turn(self, chat, turn):
        items = turn.get("items", [])
        mids = [
            item["clientId"].removeprefix(RETRY_PREFIX)
            for item in items
            if item.get("type") == "userMessage" and item.get("clientId")
        ]
        if any(not self.store.recall_verified(chat["id"], mid, turn["id"]) for mid in mids):
            return
        if turn["status"] != "inProgress":
            for mid in mids:
                row = self.store.db.execute(
                    "SELECT seq FROM messages WHERE chat=? AND mid=?", (chat["id"], mid)
                ).fetchone()
                if row:
                    self.store.status(
                        row["seq"], self.terminal_status(turn),
                        turn=turn["id"], error=(turn.get("error") or {}).get("message"),
                    )
        for item in items:
            if item.get("type") == "agentMessage" and item.get("phase") != "commentary":
                self.store.assistant(chat, item["id"], item.get("text", ""), turn["id"])

    @staticmethod
    def terminal_status(turn):
        return {"completed": "done", "interrupted": "cancelled"}.get(
            turn["status"], "failed"
        )

    async def recover(self):
        chat = self.store.current()
        if chat["thread"]:
            try:
                reply = await self.rpc.call(
                    "thread/read", {"threadId": chat["thread"], "includeTurns": True}
                )
                for turn in reply["thread"].get("turns", []):
                    self._record_turn(chat, turn)
            except RpcError:
                # A freshly allocated native thread may not have a persisted first turn.
                pass
        with self.store.db:
            self.store.db.execute(
                "UPDATE messages SET status='uncertain',error=? WHERE status IN ('sending','active')",
                (
                    "Запуск прерван. Удалось подтвердить не все события из истории Codex.",
                ),
            )

    @staticmethod
    def memory_tools():
        return [claim_tool(), knowledge_tool()]

    def search_requirements(self, chat):
        scope = self.store.project(chat) or ""
        working = self.store.db.execute(
            "SELECT 1 FROM claims WHERE chat=? AND (scope='' OR scope=?) LIMIT 1",
            (chat, scope),
        ).fetchone()
        return (WORKING if working else 0) | (DURABLE if self.graph.has_memory(scope) else 0)

    def missing_search(self, turn):
        return self.memory_required & ~self.memory_searched.get(turn, 0)

    def recall_results(self, tool, args, value, chat, params):
        """Track the results delivered to the coordinator and attach citation IDs."""
        if tool not in ("knowledge", "session_claims") or args["operation"] not in ("search", "list", "get"):
            return value
        if (
            self.reviewing or not self.current or self.current["chat"] != chat
            or params["threadId"] != self.expected_thread
        ):
            return value
        memory = "chat" if tool == "session_claims" else "graph"
        mid, turn = self.current["mid"], params["turnId"]
        rows = [value] if isinstance(value, dict) else value
        packets = [memory_packet(mid, memory, row) for row in rows]
        if memory == "graph" and args["operation"] != "get":
            for fact in packets:
                self.graph.review.signal(fact["id"], fact["version"], chat)
        searched = self.memory_searched.get(turn, 0)
        if args["operation"] == "search" and args.get("query", "").strip():
            searched |= WORKING if memory == "chat" else DURABLE
        self.store.remember_search(
            chat, mid, packets, verified_turn=turn if not self.memory_required & ~searched else None
        )
        self.memory_searched[turn] = searched
        tagged = [{**row, "ref": "[" + fact["ref"] + "]"} for row, fact in zip(rows, packets, strict=True)]
        return tagged[0] if isinstance(value, dict) else tagged

    async def ensure_thread(self, chat_id, route):
        row = self.store.current()
        if row["id"] != chat_id:
            raise ValueError("Беседа завершена")
        thread = row["thread"]
        if not thread:
            response = await self.rpc.call(
                "thread/start",
                {
                    "cwd": self.cwd,
                    "dynamicTools": [*self.memory_tools(), schedule_tool(), team_tool()],
                    "config": self.team.native_roles(),
                    "sandbox": "workspace-write",
                    "approvalPolicy": "on-request",
                    **route,
                },
            )
        else:
            if thread not in self.loaded:
                response = await self.archive.resume(self.rpc, thread, self.cwd)
                if response["thread"]["id"] != thread:
                    thread = response["thread"]["id"]
                    self.store.bind(chat_id, thread)
                self.loaded[thread] = response["modelProvider"]
            destination = route.get("modelProvider", self.loaded[thread])
            if self.loaded[thread] == destination:
                return thread
            # A native thread retains its provider. Fork at the verified conversation boundary;
            # the owner's chat ID, working claims and displayed history remain shared.
            response = await self.rpc.call(
                "thread/fork",
                {"threadId": thread, "cwd": self.cwd, "excludeTurns": True, **route},
            )
        provider = response["modelProvider"]
        if route.get("modelProvider", provider) != provider:
            raise RpcError("Движок не подтвердил выбранное подключение.")
        target = response["thread"]["id"]
        self.loaded[target] = provider
        self.store.bind(chat_id, target)
        if thread:
            with contextlib.suppress(RpcError):
                await self.rpc.call("thread/unsubscribe", {"threadId": thread})
            self.loaded.pop(thread, None)
        if provider != "sofia":
            self.store.settings(
                {
                    "native_profile": provider,
                    "native_model": response.get("model") or "",
                }
            )
        self.store.routing.register(
            provider, route.get("model") or response.get("model")
        )
        return target

    def event(self, method, params):
        if method == "connection/closed":
            self.connected = False
            for _, event in self.turns.values():
                event.set()
            self.wake()
            return
        if method in ("account/updated", "account/login/completed"):
            self.chat_models.expires = 0
            self.changed()
            return
        if method == "account/rateLimits/updated":
            self.store.routing.observe("openai", params.get("rateLimits") or {})
            return
        if method in ("thread/goal/updated","thread/goal/cleared"):
            self.changed()
            return
        if method == "thread/tokenUsage/updated":
            thread = params["threadId"]
            worker = self.store.db.execute("SELECT model FROM work_runs WHERE thread=?", (thread,)).fetchone()
            if worker:
                self.usage.observe(params, worker["model"], "Воркеры")
            elif self.store.chat_for(thread):
                row = self.current if thread == self.expected_thread else None
                background = row and self.store.db.execute("SELECT 1 FROM occurrences WHERE chat=? AND mid=?", (row["chat"], row["mid"])).fetchone()
                self.usage.observe(params, self.active_model if row else self.chat_models.native_choice(),
                                   "Расписания" if background else "Диалог" if row else "Цели и продолжения")
            return
        if self.team.event(method,params):
            return
        chat = self.store.chat_for(params.get("threadId"))
        if chat is None:
            return
        guarded = self.current is not None and params["threadId"] == self.expected_thread
        progress = self.activity.record(chat["id"], method, params)
        if method == "item/agentMessage/delta":
            if guarded and self.missing_search(params["turnId"]):
                return
            mid = params["itemId"]
            row = self.deltas.setdefault(
                mid, {"chat": chat["id"], "mid": mid, "text": ""}
            )
            row["text"] += params["delta"]
        elif method == "item/completed":
            item = params["item"]
            if item.get("type") != "agentMessage":
                if progress:
                    self.changed()
                return
            self.deltas.pop(item["id"], None)
            if item.get("phase") != "commentary" and not (
                guarded and self.missing_search(params["turnId"])
            ):
                self.store.assistant(
                    chat, item["id"], item.get("text", ""), params["turnId"]
                )
        elif method == "turn/completed":
            turn = params["turn"]
            if guarded:
                _, signal = self.turns.setdefault(turn["id"], (None, asyncio.Event()))
                self.turns[turn["id"]] = (turn, signal)
                signal.set()
            else:
                self._record_turn(chat, turn)
        elif method == "model/rerouted" and self.expected_thread == params.get(
            "threadId"
        ):
            self.active_model = params.get("toModel") or self.active_model
        elif not progress:
            return
        self.live_turn = (chat["id"], params.get("turnId"))
        self.changed(streaming=method.endswith(("/delta", "Delta")))

    async def request(self, method, params):
        chat = self.store.chat_for(params.get("threadId"))
        if chat is None:
            chat = self.store.db.execute("SELECT c.* FROM chats c JOIN work_runs w ON w.chat=c.id WHERE w.thread=?", (params.get("threadId"),)).fetchone()
        if method == "item/tool/call":
            try:
                if (
                    not chat
                    or chat["closed"] is not None
                    or params["tool"]
                    not in ("session_claims", "knowledge", "schedules", "workers")
                ):
                    raise ValueError("Инструмент недоступен для этой беседы")
                args = params.get("arguments", {})
                if params["tool"] == "workers":
                    value = await self.team.action({**args, "request_id": params.get("callId")}, chat["id"])
                elif params["tool"] == "schedules":
                    if args.get("operation") in ("create", "sleep"):
                        args = {**args, "request_id": params.get("callId")}
                    value = self.store.schedules.action(args, "Соня", chat["id"])
                    self.changed()
                elif params["tool"] == "knowledge":
                    if args.get("operation") in ("search", "list"):
                        args = {**args, "scope": self.store.project(chat["id"]) or ""}
                    value = self.knowledge_action(args, "Соня", chat["id"])
                else:
                    value = self.memory_action(chat["id"], args, scoped=True)
                value = self.recall_results(params["tool"], args, value, chat["id"], params)
                return {
                    "success": True,
                    "contentItems": [
                        {
                            "type": "inputText",
                            "text": json.dumps(value, ensure_ascii=False),
                        }
                    ],
                }
            except (KeyError, ValueError, TypeError) as exc:
                return {
                    "success": False,
                    "contentItems": [{"type": "inputText", "text": str(exc)}],
                }
        if method not in {
            "item/commandExecution/requestApproval",
            "item/fileChange/requestApproval",
        }:
            raise RpcError("Неподдерживаемый запрос Codex: " + method)
        if not chat or chat["closed"] is not None:
            return {"decision": "cancel"}
        ident = str(uuid4())
        future = asyncio.get_running_loop().create_future()
        self.approvals[ident] = {
            "chat": chat["id"],
            "future": future,
            "public": {"id": ident, "method": method, "details": params},
        }
        self.changed()
        try:
            return {"decision": await future}
        finally:
            self.approvals.pop(ident, None)
            self.changed()

    def decide(self, ident, decision):
        row = self.approvals.get(ident)
        if decision not in ("accept", "decline") or not row or row["future"].done():
            raise ValueError("Подтверждение уже закрыто или недоступно.")
        row["future"].set_result(decision)

    def knowledge_action(self, args, actor, cid=None):
        args = dict(args)
        if (
            cid
            and args.get("operation") == "create"
            and self.current
            and self.current["chat"] == cid
        ):
            args.setdefault("source_chat", cid)
            args.setdefault("source_mid", self.current["mid"])
        if (
            args.get("source_chat") or args.get("source_mid")
        ) and not self.store.db.execute(
            "SELECT 1 FROM messages WHERE chat=? AND mid=?",
            (args.get("source_chat"), args.get("source_mid")),
        ).fetchone():
            raise ValueError("Исходное сообщение недоступно.")
        if args["operation"] == "review_preview":
            return self.graph.review.preview(args.get("offset", 0))
        if args["operation"] == "review":
            return self.graph.review.snapshot(args.get("batch"), args.get("offset", 0))
        if args["operation"] == "review_decide":
            result = self.graph.review.decide(
                args["batch"], args["id"], args["verdict"], args["reason"], actor
            )
            self.changed()
            return result
        result = self.graph.action(args, actor)
        if args["operation"] == "get" and not self.reviewing:
            self.graph.review.signal(
                result["id"], result["version"], cid or "owner:knowledge"
            )

        if args["operation"] not in ("get", "search", "list", "history", "graph"):
            self.changed()
        return result

    def memory_action(self, cid, args, *, scoped=False):
        op = args["operation"]
        if op in ("list", "search"):
            text = args.get("query", "").casefold()
            scope = (self.store.project(cid) or "") if scoped else None
            return [
                r
                for r in self.store.claims(cid)
                if (scope is None or r["scope"] in ("", scope))
                and text in (r["text"] + " " + r["domain"]).casefold()
            ]
        if op == "delete":
            self.store.delete_claim(cid, args["id"], args["version"])
            result = {"deleted": args["id"]}
        elif op in ("create", "update"):
            source = args.get("source") or (
                self.current["mid"]
                if self.current and self.current["chat"] == cid
                else ""
            )
            result = self.store.claim(
                cid,
                source,
                args["domain"],
                args["text"],
                scope=args.get("scope"),
                claim_id=args["id"] if op == "update" else None,
                version=args["version"] if op == "update" else None,
            )
        else:
            raise ValueError("Неизвестная операция памяти")
        self.changed()
        return result

    async def wait_for_turn(self, finished, chat):
        # A long tool call can be waiting for approval when the owner sends /goal pause.
        completion = asyncio.create_task(finished.wait())
        try:
            while not finished.is_set():
                self.ready.clear()
                controls = self.store.db.execute(
                    """SELECT m.* FROM messages m JOIN interactive_senders s USING(chat,mid)
                       WHERE m.chat=? AND m.status='queued' AND
                         (lower(trim(m.text))='/goal' OR lower(trim(m.text)) LIKE '/goal %')
                       ORDER BY m.seq""",(chat,)).fetchall()
                for row in controls:
                    words=row["text"].split(maxsplit=1)
                    try:
                        await goal_command(self,row,words[1] if len(words)>1 else "")
                    except (RpcError, TimeoutError, ValueError) as exc:
                        self.store.status(row["seq"], "failed", error=str(exc))
                    self.changed()
                wake=asyncio.create_task(self.ready.wait())
                try:
                    await asyncio.wait((completion,wake),return_when=asyncio.FIRST_COMPLETED)
                finally:
                    wake.cancel()
                    await asyncio.gather(wake,return_exceptions=True)
        finally:
            completion.cancel()
            await asyncio.gather(completion,return_exceptions=True)

    async def conversation_turn(self, row, params):
        thread = params["threadId"]
        result = await self.rpc.call("turn/start", params)
        tid = result["turn"]["id"]
        self.store.status(row["seq"], "active", turn=tid)
        self.changed()
        if self.store.current()["id"] != row["chat"]:
            with contextlib.suppress(RpcError):
                await self.rpc.call("turn/interrupt", {"threadId": thread, "turnId": tid})
        _, finished = self.turns.setdefault(tid, (None, asyncio.Event()))
        await self.wait_for_turn(finished, row["chat"])
        turn = self.turns[tid][0]
        if turn is None:
            raise RpcError("Соединение с Codex закрыто")
        return turn

    async def dispatch(self):
        while self.connected:
            self.ready.clear()
            row = self.store.pending() if self.store.is_coordinator() else None
            if row is None:
                await self.ready.wait()
                continue
            self.current = row
            try:
                self.store._require_active(row["chat"])
                words = row["text"].split(maxsplit=1)
                if words and words[0].lower() == "/goal" and self.store.db.execute("SELECT 1 FROM interactive_senders WHERE chat=? AND mid=?", (row["chat"],row["mid"])).fetchone():
                    await goal_command(self, row, words[1] if len(words) > 1 else "")
                    continue
                occurrence = self.store.db.execute(
                    "SELECT s.model,s.id,o.due FROM occurrences o JOIN schedules s ON s.id=o.job WHERE o.chat=? AND o.mid=?",
                    (row["chat"], row["mid"]),
                ).fetchone()
                self.reviewing = bool(occurrence and occurrence["id"] == ANNUAL)
                await self.chat_models.load()
                route = self.chat_models.route()
                if occurrence:
                    ranked = await self.routes(occurrence["model"])
                    choice = next((r for r in ranked if not r["reason"]), None)
                    if not choice:
                        with self.store.db:
                            self.store.db.execute(
                                "UPDATE messages SET error=?,retry_at=? WHERE seq=?",
                                (
                                    "Ожидаю квоту для фонового запуска.",
                                    time.time() + 30,
                                    row["seq"],
                                ),
                            )
                        continue
                    route = {
                        "modelProvider": choice["profile"],
                        "model": choice["model"],
                    }
                effort = self.chat_models.effort(route, interactive=not occurrence)
                if route["modelProvider"] == "openai" and self.chat_models.chatgpt and route.get("model") not in self.chat_models.rows:
                    raise ValueError("Codex не вернул доступную модель ChatGPT. Проверь вход в «Подключениях».")
                thread = await self.ensure_thread(row["chat"], route)
                self.active_model = route.get("model") or self.store.setting(
                    "native_model"
                )
                active_profile = self.loaded[thread]
                if (
                    not self.store.pending()
                    or self.store.db.execute(
                        "SELECT status FROM messages WHERE seq=?", (row["seq"],)
                    ).fetchone()[0]
                    != "queued"
                ):
                    continue
                self.store.status(row["seq"], "sending")
                self.expected_thread = thread
                self.memory_required = 0 if self.reviewing else self.search_requirements(row["chat"])
                self.store.begin_recall(row["chat"], row["mid"], self.memory_required)
                params = {
                    "threadId": thread,
                    "cwd": self.cwd,
                    "runtimeWorkspaceRoots": [self.cwd],
                    "clientUserMessageId": row["mid"],
                    "additionalContext": {},
                    "input": [
                        {"type": "text", "text": row["text"], "text_elements": []}
                    ],
                }
                if self.reviewing:
                    batch = self.graph.review.freeze(occurrence["due"])
                    params["input"][0]["text"] += (
                        f"\nСрез {batch}. Получи записи через knowledge operation=review. Решения по кандидатам запиши через review_decide с причиной. Сохраняй полезные записи."
                    )
                if effort:
                    params["effort"] = effort
                if self.active_model:
                    params["model"] = self.active_model
                turn = await self.conversation_turn(row, params)
                self.store._require_active(row["chat"])
                if turn["status"] == "completed" and self.missing_search(turn["id"]):
                    self.store.begin_recall(row["chat"], row["mid"], self.memory_required)
                    tools = " и ".join(
                        name for bit, name in ((WORKING, "session_claims"), (DURABLE, "knowledge"))
                        if self.memory_required & bit
                    )
                    correction = (
                        f"Продолжи отвечать на исходный запрос. Сначала обязательно вызови "
                        f"{tools} с operation=search и тематическим непустым query. "
                        "Используй результаты как сведения. Сохрани результат уже выполненных действий "
                        "и не выполняй эти действия повторно. Затем дай ответ.\n\n"
                        f"Исходный запрос:\n{row['text']}"
                    )
                    turn = await self.conversation_turn(
                        row,
                        {**params, "clientUserMessageId": RETRY_PREFIX + row["mid"],
                         "input": [{"type": "text", "text": correction}]},
                    )
                    self.store._require_active(row["chat"])
                tid = turn["id"]
                if turn["status"] == "completed" and self.missing_search(tid):
                    self.store.status(row["seq"], "failed", turn=tid, error=MISSING_SEARCH)
                    continue
                self._record_turn(self.store.current(), turn)
                self.store.status(
                    row["seq"],
                    self.terminal_status(turn),
                    turn=tid,
                    error=(turn.get("error") or {}).get("message"),
                )
                if turn["status"] == "completed":
                    self.store.routing.vote(tid, active_profile, self.active_model)
                    if not self.reviewing:
                        answers = self.store.db.execute(
                            "SELECT mid FROM messages WHERE chat=? AND turn=? AND role='assistant'",
                            (row["chat"], tid),
                        )
                        for answer in answers:
                            for fact in self.store.recalled(row["chat"], answer["mid"])[
                                "facts"
                            ]:
                                if fact["memory"] == "graph" and fact["cited"]:
                                    self.graph.review.signal(
                                        fact["id"],
                                        fact["version"],
                                        row["chat"],
                                        strong=True,
                                    )
            except (RpcError, TimeoutError, ValueError, OSError) as exc:
                self.store.status(
                    row["seq"],
                    "uncertain"
                    if isinstance(exc, TimeoutError) or not self.connected
                    else "failed",
                    error=str(exc),
                )
            finally:
                self.current = None
                self.expected_thread = None
                self.turns.clear()
                self.memory_searched.clear()
                self.memory_required = 0
                self.reviewing = False
                self.changed()

    async def after_clean(self, old):
        for row in list(self.approvals.values()):
            if old["id"] == row["chat"] and not row["future"].done():
                row["future"].set_result("cancel")
        self.wake()
        if self.current and self.current["chat"] == old["id"]:
            row = self.store.db.execute(
                "SELECT turn FROM messages WHERE seq=?", (self.current["seq"],)
            ).fetchone()
            if row and row["turn"] and old["thread"]:
                with contextlib.suppress(RpcError, TimeoutError):
                    await self.rpc.call(
                        "turn/interrupt",
                        {"threadId": old["thread"], "turnId": row["turn"]},
                    )

    async def close(self):
        if self.scheduler:
            self.scheduler.cancel()
            await asyncio.gather(self.scheduler, return_exceptions=True)
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        try:
            await self.rpc.close()
        finally:
            await self.providers.close()
            self.graph.close()

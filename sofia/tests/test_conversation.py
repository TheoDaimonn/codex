import asyncio
import json
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer
from sofia.__main__ import application
from sofia.coordinator import Coordinator
from sofia.store import Store
from sofia.telegram import Telegram


@unittest.skipUnless(
    shutil.which(os.getenv("SOFIA_TEST_CODEX", "codex")), "Codex CLI required for the native protocol test"
)
class NativeFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import json

        self.addCleanup((tmp := tempfile.TemporaryDirectory()).cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "codex"
        self.home.mkdir()
        (self.root / "workspace").mkdir()
        self.requests = []

        async def responses(request):
            payload = await request.json()
            self.assertIn(payload["model"], getattr(self, "allowed_models", {"gpt-6.2-sol"}))
            self.assertEqual(request.headers["Authorization"], "Bearer local-fixture")
            self.requests.append(payload)
            i = str(len(self.requests))
            refs = re.findall(
                r"\[(C[0-9a-f]{10})\]", json.dumps(payload["input"], ensure_ascii=False)
            )
            citation = " [" + refs[0] + "]" if refs else ""
            events = [
                {"type": "response.created", "response": {"id": "resp_" + i}},
                {
                    "type": "response.output_item.done",
                    "item": {
                        "type": "message",
                        "id": "reply_" + i,
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "Я проверила расписание " + i + "." + citation,
                            }
                        ],
                    },
                },
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_" + i,
                        "usage": {
                            "input_tokens": 8,
                            "output_tokens": 5,
                            "total_tokens": 13,
                        },
                    },
                },
            ]
            if getattr(self, "model_tool_reply", None):
                tool_item = self.model_tool_reply(payload)
                if tool_item:
                    events[1]["item"] = tool_item
            if getattr(self, "stream_ui", False) and len(self.requests) == 1:
                import asyncio
                reason = {"type":"reasoning","id":"summary_1","summary":[]}
                output = events[1]["item"]
                response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
                await response.prepare(request)
                async def emit(event):
                    await response.write(("data: " + json.dumps(event) + "\n\n").encode())
                await emit(events[0])
                await emit({"type":"response.output_item.added","item":reason})
                await emit({"type":"response.reasoning_summary_text.delta","delta":"Сверяю расписание","summary_index":0})
                await asyncio.sleep(.8)
                await emit({"type":"response.output_item.done","item":{**reason, "summary":[{"type":"summary_text","text":"Сверяю расписание"}]}})
                await emit({"type":"response.output_item.added","item":{**output,"content":[]}})
                await emit({"type":"response.output_text.delta","delta":"Я проверила"})
                await asyncio.sleep(1)
                await emit(events[1])
                await emit(events[2])
                return response
            return web.Response(
                text="".join("data: " + json.dumps(e) + "\n\n" for e in events),
                content_type="text/event-stream",
            )

        app = web.Application()
        app.router.add_post("/v1/responses", responses)
        self.model_server = TestServer(app)
        await self.model_server.start_server()
        self.addAsyncCleanup(self.model_server.close)
        (self.home / "config.toml").write_text(
            f'model_provider="fixture"\nmodel="gpt-6.2-sol"\n[model_providers.fixture]\nname="fixture"\nwire_api="responses"\nbase_url="{self.model_server.make_url("/v1")}"\nenv_key="SOFIA_TEST_KEY"\n'
        )
        env = patch.dict(
            os.environ,
            {"CODEX_HOME": str(self.home), "SOFIA_TEST_KEY": "local-fixture"},
        )
        env.start()
        self.addCleanup(env.stop)
        self.session = ClientSession()
        self.addAsyncCleanup(self.session.close)
        await self.start_coordinator()
        self.addAsyncCleanup(self.stop_coordinator)

    async def start_coordinator(self):
        self.store = Store(self.root / "state.sqlite")
        self.coordinator = Coordinator(
            self.store,
            os.getenv("SOFIA_TEST_CODEX", "codex"),
            self.root / "workspace",
            "gpt-6.2-sol",
        )
        await self.coordinator.open()
        self.bot = Telegram(self.coordinator, self.session, self.root)
        self.client = TestClient(TestServer(application(self.coordinator, self.bot)))
        await self.client.start_server()

    async def stop_coordinator(self):
        await self.client.close()
        await self.coordinator.close()
        self.store.db.close()

    async def post(self, path, data):
        r = await self.client.post("/api/" + path, json=data)
        self.assertEqual(r.status, 200, await r.text())
        return await r.json()

    def memory_searches(self, *searches):
        requests = iter(searches)

        def reply(_):
            step = next(requests, None)
            if step is None:
                return None
            tool, query = step
            return {
                "type": "function_call",
                "name": tool,
                "call_id": f"memory_lookup_{len(self.requests)}",
                "arguments": json.dumps({"operation": "search", "query": query}),
            }

        self.model_tool_reply = reply

    async def wait_reply(self, n):
        import asyncio

        for _ in range(120):
            state = await (await self.client.get("/api/state")).json()
            for row in state["messages"]:
                self.assertNotIn(
                    row["status"], ("failed", "uncertain"), row.get("error")
                )
            if len(
                [m for m in state["messages"] if m["role"] == "assistant"]
            ) >= n and all(
                m["status"] not in ("queued", "sending", "active")
                for m in state["messages"]
            ):
                return state
            await asyncio.sleep(0.15)
        self.fail(f"No assistant reply: {state}")


class NativeConversation(NativeFixture):
    async def test_switching_history_preserves_chat_memory_and_native_context(self):
        first = self.store.current()["id"]
        await self.post("send", {"chat": first, "id": "first", "text": "Remember the violet envelope"})
        await self.wait_reply(1)
        thread = self.store.current()["thread"]
        project = self.store.project(first)
        fact = self.store.claim(first, "first", "Envelope", "Use the violet envelope")
        second = (await self.post("chat", {"operation": "new", "active": first}))["chat"]
        self.assertNotEqual(second, first)
        self.assertIsNone(self.store.project(second))
        self.assertEqual(self.store.claims(first), [fact])
        await self.post("send", {"chat": second, "id": "second", "text": "THIS_OTHER_CONVERSATION"})
        await self.wait_reply(1)
        self.assertEqual(
            (await self.post("chat", {"operation": "open", "active": second, "chat": first}))["chat"],
            first,
        )
        self.assertEqual(self.store.current()["thread"], thread)
        self.assertEqual(self.store.project(first), project)
        self.memory_searches(("session_claims", "Envelope"))
        await self.post("send", {"chat": first, "id": "continue", "text": "Продолжай про конверт"})
        resumed = await self.wait_reply(2)
        self.assertEqual(len(resumed["messages"]), 4)
        sent = json.dumps(self.requests[-1]["input"], ensure_ascii=False)
        self.assertIn("Remember the violet envelope", sent)
        self.assertIn("Use the violet envelope", sent)
        self.assertNotIn("THIS_OTHER_CONVERSATION", sent)
        await self.post("chat", {"operation": "open", "active": first, "chat": second})
        self.assertEqual(self.store.current()["id"], second)
        self.assertEqual(len(self.store.snapshot()["messages"]), 2)

    async def test_workspace_changes_existing_native_thread(self):
        from sofia.workspace import initial_workspace

        cid = self.store.current()["id"]
        await self.post("send", {"chat": cid, "id": "workspace-before", "text": "Начни"})
        await self.wait_reply(1)
        thread = self.store.current()["thread"]
        target = self.root / "Другой проект"
        target.mkdir()
        await self.post("workspace", {"operation": "select", "path": str(target)})
        expected = str(target.resolve())
        self.assertEqual(self.coordinator.cwd, expected)
        self.assertEqual(initial_workspace(self.store, None), target.resolve())
        await self.post("send", {"chat": cid, "id": "workspace-after", "text": "Продолжай"})
        await self.wait_reply(2)
        self.assertEqual(self.store.current()["thread"], thread)
        self.assertIn(expected, json.dumps(self.requests[-1]["input"], ensure_ascii=False))

    async def test_native_shared_chat_restart_and_clean(self):
        from uuid import uuid4

        cid = self.store.current()["id"]
        post = {"chat": cid, "id": str(uuid4()), "text": "Проверь расписание"}
        await self.post("send", post)
        await self.post("send", post)
        first = await self.wait_reply(1)
        self.assertEqual(
            [m["text"] for m in first["messages"]],
            [post["text"], "Я проверила расписание 1."],
        )
        thread = first["chats"][0]["thread"]
        self.assertTrue(thread)
        await self.post(
            "claim",
            {
                "chat": cid,
                "operation": "create",
                "source": post["id"],
                "domain": "календарь",
                "text": "Встреча в среду",
            },
        )
        await self.stop_coordinator()
        await self.start_coordinator()
        self.assertEqual(self.store.current()["thread"], thread)
        self.assertEqual(len(self.store.claims(cid)), 1)
        self.memory_searches(("session_claims", "Встреча"))
        await self.post("send", {"chat": cid, "id": str(uuid4()), "text": "Ещё раз"})
        final = await self.wait_reply(2)
        self.assertNotIn("Встреча в среду", json.dumps(self.requests[-2]["input"], ensure_ascii=False))
        self.assertIn(
            "Встреча в среду",
            json.dumps(self.requests[-1]["input"], ensure_ascii=False),
        )
        answer = final["messages"][-1]
        recall = await self.post("recall", {"chat": cid, "mid": answer["mid"]})
        self.assertTrue(recall["facts"][0]["cited"])
        self.assertEqual(recall["facts"][0]["source_mid"], post["id"])
        await self.post("clean", {"chat": cid})
        self.assertNotEqual(self.store.current()["id"], cid)
        self.assertEqual(self.store.claims(cid), [])
        archive_recall = await self.post("recall", {"chat": cid, "mid": answer["mid"]})
        self.assertIsNone(archive_recall["facts"][0]["text"])
        archived = await (
            await self.client.get("/api/state", params={"chat": cid})
        ).json()
        self.assertEqual(len(archived["messages"]), 4)
        self.assertEqual(len(self.requests), 3)
        new_chat = self.store.current()["id"]
        await self.post("chat", {"operation": "open", "active": new_chat, "chat": cid})
        self.assertEqual(self.store.current()["thread"], thread)
        self.assertEqual(self.store.claims(cid), [])
        await self.post("send", {"chat": cid, "id": "after-archive", "text": "Продолжай старую беседу"})
        self.assertEqual(len((await self.wait_reply(3))["messages"]), 6)

    async def test_local_api_rejects_foreign_origin_and_form_posts(self):
        before = self.store.current()["id"]
        r = await self.client.post(
            "/api/clean",
            json={"chat": before},
            headers={"Origin": "http://example.org"},
        )
        self.assertEqual(r.status, 403)
        r = await self.client.post("/api/clean", data={"chat": before})
        self.assertEqual(r.status, 415)
        self.assertEqual(self.store.current()["id"], before)

    async def test_graph_changes_and_archive(self):
        def payload(op, **data):
            return dict(operation=op, reason="Проверка факта", **data)

        rule = await self.post(
            "knowledge",
            payload(
                "create",
                kind="claim",
                domain="продукт",
                title="Релиз",
                body="Раздаём подписчикам",
            ),
        )
        skill = await self.post(
            "knowledge",
            payload("create", kind="skill", domain="продукт", title="Разослать релиз"),
        )
        await self.post(
            "knowledge",
            payload(
                "link",
                id=skill["id"],
                version=1,
                target=rule["id"],
                relation="requires",
            ),
        )
        conflict = await self.client.post(
            "/api/knowledge",
            json=payload("update", id=skill["id"], version=1, domain="новый"),
        )
        self.assertEqual(conflict.status, 400)
        self.assertEqual(
            (await self.post("knowledge", payload("get", id=rule["id"])))["neighbors"][
                0
            ]["id"],
            skill["id"],
        )
        await self.post(
            "knowledge",
            payload("update", id=rule["id"], version=1, body="Релиз доступен команде"),
        )
        self.assertFalse(
            await self.post("knowledge", payload("search", query="подписчикам"))
        )
        await self.post("clean", {"chat": self.store.current()["id"]})
        await self.stop_coordinator()
        await self.start_coordinator()
        self.assertEqual(
            (await self.post("knowledge", payload("search", query="команде")))[0]["id"],
            rule["id"],
        )
        await self.post("knowledge", payload("delete", id=rule["id"], version=2))
        neighbors = (await self.post("knowledge", payload("get", id=skill["id"])))[
            "neighbors"
        ]
        self.assertEqual(
            [(n["kind"], n["relation"]) for n in neighbors], [("domain", "in_domain")]
        )
        self.assertEqual(
            [
                x["version"]
                for x in await self.post("knowledge", payload("history", id=rule["id"]))
            ],
            [3, 2, 1],
        )

    async def test_telegram_shared_chat_and_recall_button(self):
        updates = []
        deliveries = []

        def update(num, uid, text):
            return {
                "update_id": num,
                "message": {
                    "from": {"id": uid, "first_name": f"Участник {uid}"},
                    "chat": {"type": "private", "id": uid},
                    "text": text,
                },
            }

        async def service(req):
            method = req.match_info["method"]
            body = await req.json()
            if method == "getMe":
                result = {"id": 333, "username": "fixture"}
            elif method == "sendMessage":
                deliveries.append(body)
                result = {"message_id": len(deliveries)}
            elif method == "getUpdates":
                await asyncio.sleep(0.04)
                result = [x for x in updates if x["update_id"] >= body["offset"]]
            else:
                result = True
            return web.json_response({"ok": True, "result": result})

        api = web.Application()
        api.router.add_post("/bot333:fixture/{method}", service)
        server = TestServer(api)
        await server.start_server()
        bot = Telegram(
            self.coordinator,
            self.session,
            self.root,
            str(server.make_url("")).rstrip("/"),
        )
        self.addAsyncCleanup(server.close)
        self.addAsyncCleanup(bot.stop)
        await bot.configure("333:fixture", "local-password", "10", persist=False)
        updates.extend(
            [
                update(1, 10, "привет"),
                update(2, 20, "привет"),
                update(3, 10, "wrong"),
                update(4, 10, "local-password"),
                update(5, 20, "local-password"),
                update(6, 10, "Проверь расписание"),
            ]
        )
        current = await self.wait_reply(1)
        self.assertEqual(
            [x["role"] for x in current["messages"]], ["user", "assistant"]
        )
        for _ in range(80):
            if len([d for d in deliveries if d.get("reply_markup")]) == 2:
                break
            await asyncio.sleep(0.1)
        keyboards = [d for d in deliveries if d.get("reply_markup")]
        self.assertEqual({d["chat_id"] for d in keyboards}, {10, 20})
        cb = keyboards[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        uid = keyboards[0]["chat_id"]
        updates.append(
            {
                "update_id": 7,
                "callback_query": {
                    "id": "cb",
                    "from": {"id": uid},
                    "message": {"chat": {"type": "private", "id": uid}},
                    "data": cb,
                },
            }
        )
        updates.append(update(8, 20, "/clean"))
        for _ in range(80):
            if any("нет результатов поиска" in d["text"] for d in deliveries):
                break
            await asyncio.sleep(0.1)
        self.assertTrue(any("нет результатов поиска" in d["text"] for d in deliveries))
        self.assertNotEqual(self.store.current()["id"], current["active"])
        self.assertTrue(self.store.allowed("333", 10))
        self.assertFalse(any("local-password" in d["text"] for d in deliveries))

    async def test_claim_window_reset_without_model_summary(self):
        cid = self.store.current()["id"]
        await self.post("send", {"chat": cid, "id": "early", "text": "PRIVATE_RAW_TRANSCRIPT_SENTINEL"})
        await self.wait_reply(1)
        await self.post("send", {"chat": cid, "id": "source", "text": "Расписание сменилось"})
        await self.wait_reply(2)
        await self.post("claim", {"operation": "create", "chat": cid, "source": "source", "domain": "расписание", "text": "Расписание теперь по пятницам"})
        self.memory_searches(("session_claims", "Расписание"))
        await self.post("send", {"chat": cid, "id": "before-reset", "text": "Проверь расписание"})
        await self.wait_reply(3)
        count = len(self.requests)
        await self.post("context", {"chat": cid})
        thread = self.store.current()["thread"]
        for _ in range(100):
            native = await self.coordinator.rpc.call("thread/read", {"threadId": thread, "includeTurns": True})
            if any(t["status"] == "completed" and any(item["type"] == "contextCompaction" for item in t["items"]) for t in native["thread"]["turns"]):
                break
            await asyncio.sleep(0.1)
        else:
            self.fail("Codex did not reset its context window")
        self.assertEqual(len(self.requests), count)
        self.memory_searches(("session_claims", "Расписание"))
        await self.post("send", {"chat": cid, "id": "after-reset", "text": "Напомни расписание"})
        await self.wait_reply(4)
        sent = json.dumps(self.requests[-1]["input"], ensure_ascii=False)
        self.assertIn("Расписание теперь по пятницам", sent)
        self.assertNotIn("PRIVATE_RAW_TRANSCRIPT_SENTINEL", sent)
        self.assertFalse(self.requests[-1].get("previous_response_id"))

    async def test_model_must_search_both_stores_before_answer_and_can_recall_over_eight(self):
        cid = self.store.current()["id"]
        await self.post("send", {"chat": cid, "id": "origin", "text": "Проверь Orion"})
        await self.wait_reply(1)
        for i in range(10):
            self.store.claim(cid, "origin", "Orion", f"Orion working evidence {i}")
        self.store.claim(cid, "origin", "Orion", "Private unrelated scope", scope="/elsewhere")
        for key in ("one", "two"):
            await self.post("knowledge", {
                "operation": "create", "kind": "skill", "domain": "Orion",
                "title": f"Orion durable evidence {key}", "reason": "Fixture",
            })
        self.memory_searches(None, ("session_claims", "Orion"), ("knowledge", "Orion"))
        await self.post("send", {"chat": cid, "id": "required-search", "text": "Напомни Orion"})
        result = await self.wait_reply(2)
        answer = result["messages"][-1]
        self.assertEqual([m["text"] for m in result["messages"] if m["role"] == "user"], ["Проверь Orion", "Напомни Orion"])
        self.assertNotIn("Orion working evidence", json.dumps(self.requests[1]["input"]))
        tool_output = json.dumps(self.requests[-1]["input"])
        self.assertIn("Orion working evidence 9", tool_output)
        self.assertIn("Orion durable evidence two", tool_output)
        self.assertNotIn("Private unrelated scope", tool_output)
        facts = (await self.post("recall", {"chat": cid, "mid": answer["mid"]}))["facts"]
        self.assertEqual(sum(f["memory"] == "chat" for f in facts), 10)
        self.assertGreaterEqual(sum(f["memory"] == "graph" for f in facts), 2)
        self.assertTrue(any(f["cited"] for f in facts))

        await self.post("send", {"chat": cid, "id": "skip-both", "text": "И ещё"})
        for _ in range(100):
            status, error = self.store.db.execute(
                "SELECT status,error FROM messages WHERE chat=? AND mid='skip-both'", (cid,)
            ).fetchone()
            if status == "failed":
                break
            await asyncio.sleep(.05)
        self.assertEqual(status, "failed")
        self.assertIn("обязательный поиск", error)
        await self.stop_coordinator()
        await self.start_coordinator()
        self.assertEqual(sum(m["role"] == "assistant" for m in self.store.snapshot()["messages"]), 2)

    async def test_device_restores_native_history_and_attachments(self):
        from sofia.drive import DeviceSync
        from tests.test_devices import InMemoryDrive

        drive = InMemoryDrive()
        key = bytes(range(32))
        source = DeviceSync(self.coordinator, None, drive)
        primary = source.replica.device
        self.store.settings({"primary_device": primary})
        cid = self.store.current()["id"]
        await self.post("send", {"chat": cid, "id": "origin", "text": "Remember the violet envelope"})
        await self.wait_reply(1)
        tid = self.store.current()["thread"]
        await self.coordinator.rpc.call("thread/attachment/add", {"threadId": tid, "attachmentType": "note", "identityKey": "one", "payload": {"text": "Only this owner's note"}})
        await source.transfer("owner", primary, key)
        self.assertTrue(any(x[0]["application"] == "sofia-blob-v1" for x in drive.data.values()))
        self.assertTrue(all(b"violet envelope" not in x[1] for x in drive.data.values()))

        other = self.root / "other-device"
        other.mkdir()
        (other / "config.toml").write_bytes((self.home / "config.toml").read_bytes())
        dst_store = Store(other / "owner.sqlite")
        self.addCleanup(dst_store.db.close)
        with patch.dict(os.environ, {"CODEX_HOME": str(other)}):
            dst = Coordinator(dst_store, os.getenv("SOFIA_TEST_CODEX", "codex"), self.root / "workspace", "gpt-6.2-sol")
            self.addAsyncCleanup(dst.close)
            sink = DeviceSync(dst, None, drive)
            dst_store.settings({"primary_device": primary})
            await dst.open()
            await sink.transfer("owner", primary, key)
            self.assertEqual(dst_store.current()["id"], cid)
            local = await dst.ensure_thread(cid, {"modelProvider": "fixture"})
            transcript = (await dst.rpc.call("thread/read", {"threadId": local, "includeTurns": True}))["thread"]
            self.assertIn("violet envelope", json.dumps(transcript["turns"]))
            attachments = await dst.rpc.call("thread/attachment/list", {"threadId": local})
            self.assertEqual([a["payload"] for a in attachments["data"]], [{"text": "Only this owner's note"}])

    async def test_model_settings_from_telegram_and_gui(self):
        from tests.test_devices import MemoryVault

        self.coordinator.providers.vault = MemoryVault()
        source = await self.post(
            "provider",
            {
                "operation": "save",
                "label": "Local",
                "base": str(self.model_server.make_url("/v1")),
                "model": "first",
                "kind": "responses",
                "key": "fixture-only-secret",
                "pool": "shared",
            },
        )
        job = await self.post(
            "schedules",
            {
                "operation": "create",
                "kind": "cron",
                "spec": "0 2 * * *",
                "prompt": "Проверь календарь",
                "title": "Ночной крон",
            },
        )
        self.bot.bot = "111"
        self.store.settings({"telegram_owner": "10", "active_bot": "111"})

        async def update(n, uid, text):
            envelope = {
                "update_id": n,
                "message": {
                    "from": {"id": uid, "first_name": "Вы"},
                    "chat": {"type": "private", "id": uid},
                    "text": text,
                },
            }
            if not await self.bot.model_command(envelope):
                self.store.telegram_update("111", envelope, "fixture-password")
            self.coordinator.wake()

        for n, uid in [(1, 10), (3, 20)]:
            await update(n, uid, "привет")
            await update(n + 1, uid, "fixture-password")
        command = "/models new chat https://new.example/v1 second"
        await update(5, 20, command)
        self.assertEqual(len(self.coordinator.providers.profiles()), 1)
        await update(6, 10, command)
        await update(6, 10, command)
        draft = next(
            p
            for p in (await self.post("provider", {"operation": "list"}))["profiles"]
            if p["pending"]
        )
        self.assertFalse(
            any(draft["id"] in r["model"] for r in await self.coordinator.routes())
        )
        await update(7, 10, "/models use " + draft["id"])
        self.assertFalse(self.store.setting("active_provider"))
        await self.post(
            "provider", {**draft, "operation": "save", "key": "other-fixture-key"}
        )
        self.assertTrue(
            any(draft["id"] in r["model"] for r in await self.coordinator.routes())
        )
        self.assertFalse(self.requests)

        calls = [
            "discover",
            {"operation": "add", "source_id": source["id"], "model": "new-model"},
            "cron",
        ]
        items = []

        def native_reply(payload):
            items.extend(
                x for x in payload["input"] if x.get("type") == "function_call_output"
            )
            if not calls:
                return None
            args = calls.pop(0)
            if args == "discover":
                return {
                    "type": "tool_search_call",
                    "execution": "client",
                    "call_id": "find_models",
                    "arguments": {"query": "sofia_settings models"},
                }
            if args == "cron":
                created = next(
                    p
                    for p in self.coordinator.providers.profiles()
                    if p["model"] == "new-model"
                )
                args = {
                    "operation": "cron",
                    "id": created["id"],
                    "schedule_id": job["id"],
                    "version": 1,
                }
            return {
                "type": "function_call",
                "namespace": "mcp__sofia_settings",
                "name": "models",
                "call_id": "call_" + str(len(self.requests)),
                "arguments": json.dumps(args),
            }

        self.model_tool_reply = native_reply
        await update(8, 10, "Добавь new-model из Local и поставь её на ночной крон")
        await self.wait_reply(1)
        discovered = [
            item
            for req in self.requests
            for item in req["input"]
            if item.get("type") == "tool_search_output"
        ]
        self.assertIn("mcp__sofia_settings", json.dumps(discovered))
        profiles = self.coordinator.providers
        created = next(p for p in profiles.profiles() if p["model"] == "new-model")
        self.assertEqual(
            profiles.profile(created["id"])["secret"],
            profiles.profile(source["id"])["secret"],
        )
        alias = profiles.alias(created["id"], "new-model")
        self.assertEqual(self.store.schedules.get(job["id"])["model"], alias)
        self.assertEqual(self.store.setting("cron_model"), "")
        self.assertNotIn("fixture-only-secret", json.dumps(self.requests))
        await update(9, 20, "Выбери new-model для фона")
        calls.append({"operation": "cron", "id": created["id"]})
        await self.wait_reply(2)
        self.assertEqual(self.store.setting("cron_model"), "")
        self.assertIn("владелец", json.dumps(items, ensure_ascii=False))

        calls.append({"operation": "cron", "id": created["id"]})
        await self.post(
            "send",
            {
                "chat": self.store.current()["id"],
                "id": "gui-change",
                "text": "Поставь её для всего фона",
            },
        )
        await self.wait_reply(3)
        self.assertEqual(self.store.setting("cron_model"), alias)
        await update(10, 10, "/models cron auto")
        self.assertEqual(self.store.setting("cron_model"), "")

    async def test_native_scheduled_model_and_loop(self):
        cid = self.store.current()["id"]
        routes = await self.post("routing", {"operation": "list"})
        self.assertIn("gpt-6.2-sol", [r["model"] for r in routes["ranked"]])
        await self.post(
            "send", {"chat": cid, "id": "create-loop", "text": "/loop 1h проверь отчёт"}
        )
        self.assertFalse(self.requests)
        jobs = await self.post("schedules", {"operation": "list"})
        loop = next(j for j in jobs if j["kind"] == "interval")
        await self.post(
            "schedules", {"operation": "pause", "id": loop["id"], "version": 1}
        )
        job = await self.post(
            "schedules",
            {
                "operation": "create",
                "kind": "interval",
                "spec": "1",
                "max_runs": 1,
                "title": "Проба",
                "prompt": "Проверь отчёт",
                "model": "gpt-6.2-sol",
            },
        )
        await self.wait_reply(2)
        self.assertEqual(len(self.requests), 1)
        runs = await self.post("schedules", {"operation": "runs", "id": job["id"]})
        self.assertEqual(runs[0]["status"], "done")
        routes = await self.post("routing", {"operation": "list"})
        self.assertEqual(routes["ranked"][0]["uses"], 1)

    async def test_native_custom_chat_and_gemini(self):
        from tests.test_devices import MemoryVault

        self.coordinator.providers.vault = MemoryVault()
        cid = self.store.current()["id"]
        await self.post(
            "send", {"chat": cid, "id": "native-start", "text": "Начни беседу"}
        )
        await self.wait_reply(1)
        for replies, kind in enumerate(("chat", "gemini"), start=2):
            requests = []

            async def handle(req, kind=kind, requests=requests):
                p = await req.json()
                requests.append(p)
                if kind == "chat":
                    self.assertEqual(req.headers["Authorization"], "Bearer private-key")
                    self.assertEqual(p["model"], "custom-model")
                    names = [f["function"]["name"] for f in p["tools"]]
                    rows = [
                        {
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"content": "Готова"},
                                    "finish_reason": None,
                                }
                            ]
                        },
                        {
                            "choices": [
                                {"index": 0, "delta": {}, "finish_reason": "stop"}
                            ],
                            "usage": {
                                "prompt_tokens": 12,
                                "completion_tokens": 2,
                                "total_tokens": 14,
                            },
                        },
                    ]
                else:
                    self.assertEqual(req.headers["x-goog-api-key"], "private-key")
                    names = [f["name"] for f in p["tools"][0]["functionDeclarations"]]
                    rows = [
                        {
                            "candidates": [
                                {
                                    "content": {
                                        "role": "model",
                                        "parts": [{"text": "Готова"}],
                                    },
                                    "finishReason": "STOP",
                                }
                            ],
                            "usageMetadata": {
                                "promptTokenCount": 12,
                                "candidatesTokenCount": 2,
                                "totalTokenCount": 14,
                            },
                        }
                    ]
                self.assertTrue(any("sofia_settings" in n for n in names), names)
                tool = next(n for n in names if n.endswith("session_claims"))
                if len(requests) == 1:
                    if kind == "chat":
                        rows = [
                            {
                                "choices": [
                                    {
                                        "index": 0,
                                        "delta": {
                                            "tool_calls": [
                                                {
                                                    "index": 0,
                                                    "id": "call_session",
                                                    "function": {
                                                        "name": tool,
                                                        "arguments": '{"operation":',
                                                    },
                                                }
                                            ]
                                        },
                                        "finish_reason": None,
                                    }
                                ]
                            },
                            {
                                "choices": [
                                    {
                                        "index": 0,
                                        "delta": {
                                            "tool_calls": [
                                                {
                                                    "index": 0,
                                                    "function": {
                                                        "arguments": '"list"}'
                                                    },
                                                }
                                            ]
                                        },
                                        "finish_reason": "tool_calls",
                                    }
                                ]
                            },
                        ]
                    else:
                        rows = [
                            {
                                "candidates": [
                                    {
                                        "content": {
                                            "role": "model",
                                            "parts": [
                                                {
                                                    "functionCall": {
                                                        "name": tool,
                                                        "args": {"operation": "list"},
                                                    },
                                                    "thoughtSignature": "fixture-signature",
                                                }
                                            ],
                                        },
                                        "finishReason": "STOP",
                                    }
                                ]
                            }
                        ]
                elif kind == "chat":
                    self.assertTrue(
                        any(
                            m.get("role") == "tool"
                            and m["tool_call_id"] == "call_session"
                            for m in p["messages"]
                        )
                    )
                else:
                    self.assertIn("fixture-signature", json.dumps(p["contents"]))
                    self.assertTrue(
                        any(
                            "functionResponse" in part
                            for m in p["contents"]
                            for part in m["parts"]
                        )
                    )
                self.assertTrue(any("knowledge" in n for n in names), names)
                return web.Response(
                    text="".join("data: " + json.dumps(r) + "\n\n" for r in rows),
                    content_type="text/event-stream",
                    headers={
                        "x-ratelimit-limit-requests": "100",
                        "x-ratelimit-remaining-requests": "83",
                    },
                )

            app = web.Application()
            path = (
                "/v1/chat/completions"
                if kind == "chat"
                else "/v1/models/custom-model:streamGenerateContent"
            )
            app.router.add_post(path, handle)
            server = TestServer(app)
            await server.start_server()
            self.addAsyncCleanup(server.close)
            profile = await self.post(
                "provider",
                {
                    "operation": "save",
                    "label": kind,
                    "kind": kind,
                    "base": str(server.make_url("/v1")),
                    "model": "custom-model",
                    "key": "private-key",
                },
            )
            await self.post("provider", {"operation": "select", "id": profile["id"]})
            cid = self.store.current()["id"]
            await self.post(
                "send", {"chat": cid, "id": kind, "text": "Проверь расписание"}
            )
            final = await self.wait_reply(replies)
            self.assertEqual(final["messages"][-1]["text"], "Готова")
            self.assertEqual(len(requests), 2)
            snapshot = await self.post("provider", {"operation": "list"})
            self.assertEqual(snapshot["limits"][-1]["remaining"], 83)
            self.assertNotIn("private-key", json.dumps(snapshot))
        await self.post("provider", {"operation": "select", "id": ""})
        await self.post(
            "send", {"chat": cid, "id": "native-return", "text": "Продолжай"}
        )
        state = await self.wait_reply(4)
        self.assertEqual(state["active"], cid)
        self.assertEqual(len(self.requests), 2)

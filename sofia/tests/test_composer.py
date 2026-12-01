import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp import ClientSession
from sofia.chat_models import ChatModels
from sofia.workspace import disk_root
from tests.test_conversation import NativeFixture


class ComposerTests(NativeFixture):
    async def test_subscription_catalog_excludes_stale_config_and_chat_model(self):
        picker = ChatModels(self.coordinator)
        obsolete = self.coordinator.model
        self.store.settings({"chat_model:openai": obsolete})
        rpc = AsyncMock(
            side_effect=[
                {"config": {"model_provider": "openai", "model": obsolete}},
                {"account": {"type": "chatgpt"}},
                {"data": [], "nextCursor": "next"},
                {
                    "data": [
                        {
                            "model": "entitled",
                            "isDefault": True,
                            "supportedReasoningEfforts": [
                                {"reasoningEffort": "medium"}
                            ],
                            "defaultReasoningEffort": "medium",
                        }
                    ]
                },
            ]
        )
        with patch.object(self.coordinator.rpc, "call", rpc):
            await picker.load()
        self.assertEqual(
            picker.route(), {"modelProvider": "openai", "model": "entitled"}
        )
        self.assertEqual([x["model"] for x in picker.options()], ["entitled"])
        self.assertEqual(picker.snapshot()["effort"], "medium")
        self.store.routing.register("openai", obsolete)
        with patch.object(self.coordinator, "chat_models", picker):
            models = self.coordinator.models
            listing = models.telegram("/models")
            self.assertIn("entitled", listing)
            self.assertNotIn(obsolete, listing)
            with self.assertRaises(ValueError):
                models.telegram("/models use " + obsolete)
            models.telegram("/models use entitled")
            self.assertEqual(picker.snapshot()["key"], "codex:entitled")
            self.assertIn("entitled · беседа", models.telegram("/models"))

        with self.assertRaises(ValueError):
            picker.select(
                {
                    "chat": self.store.current()["id"],
                    "key": "codex:entitled",
                    "operation": "effort",
                    "effort": "ultra",
                }
            )

    async def test_native_usage_and_chat_goal(self):
        cid = self.store.current()["id"]
        await self.post("send", {"chat": cid, "id": "goal-status", "text": "/goal"})
        state = await self.wait_reply(1)
        self.assertIn("пока нет цели", state["messages"][-1]["text"])
        self.assertFalse(self.requests)
        result = await self.post(
            "goal",
            {
                "operation": "set",
                "objective": "Проверить расписание",
                "status": "paused",
                "chat": cid,
            },
        )
        self.assertEqual(result["goal"]["status"], "paused")
        await self.post(
            "send", {"chat": cid, "id": "normal", "text": "Проверь календарь"}
        )
        await self.wait_reply(2)
        data = await (await self.client.get("/api/usage?days=7")).json()
        self.assertEqual(data["totals"]["total"], 13)
        self.assertEqual(data["sources"][0]["name"], "Диалог")
        await self.post(
            "send", {"chat": cid, "id": "goal-clear", "text": "/goal clear"}
        )
        await self.wait_reply(3)
        self.assertIsNone(
            (await self.post("goal", {"operation": "get", "chat": cid}))["goal"]
        )

    async def test_only_linked_project_files_can_be_downloaded(self):
        workspace = Path(self.coordinator.cwd)
        (workspace / "sample.csv").write_text("a,b")
        (workspace / ".secret.txt").write_text("private")
        (workspace / "outside.txt").symlink_to(self.root / "state.sqlite")
        chat = self.store.current()
        self.store.assistant(
            chat,
            "artifacts",
            "[CSV](sample.csv) [private](.secret.txt) [external](outside.txt)",
            "fixture",
        )
        query = {"chat": chat["id"], "mid": "artifacts"}
        endpoint = "/api/artifacts"
        files = await (await self.client.get(endpoint, params=query)).json()
        self.assertEqual([f["name"] for f in files], ["sample.csv"])
        response = await self.client.get(
            endpoint, params={**query, "file": files[0]["file"]}
        )
        self.assertEqual(await response.text(), "a,b")
        self.assertIn("attachment", response.headers["Content-Disposition"])
        self.assertEqual(
            (
                await self.client.get(
                    endpoint, params={**query, "file": str(self.root / "state.sqlite")}
                )
            ).status,
            404,
        )

    async def test_projectless_native_turn_and_deletion(self):
        old = self.store.current()["id"]
        project = str(Path(self.coordinator.cwd))
        await self.post("clean", {"chat": old})
        new = self.store.current()["id"]
        await self.post(
            "send", {"chat": new, "id": "from-root", "text": "Проверь каталог"}
        )
        state = await self.wait_reply(1)
        self.assertIsNone(state["project"])
        self.assertEqual(state["workspace"], disk_root())
        thread = self.store.current()["thread"]
        read = await self.coordinator.rpc.call(
            "thread/read", {"threadId": thread, "includeTurns": False}
        )
        self.assertEqual(read["thread"]["cwd"], disk_root())
        self.assertEqual(self.coordinator.state(old)["workspace"], project)
        await self.post("delete-chat", {"chat": new})
        await self.coordinator.remove_threads()
        self.assertNotEqual(self.store.current()["id"], new)
        self.assertFalse(
            self.store.db.execute(
                "SELECT 1 FROM messages WHERE chat=?", (new,)
            ).fetchone()
        )
        self.assertFalse(
            self.store.db.execute(
                "SELECT 1 FROM pending_thread_deletes WHERE thread=?", (thread,)
            ).fetchone()
        )
        with self.assertRaises(KeyError):
            self.store.snapshot(new)

    async def test_google_personal_turn_through_codex(self):
        calls = []
        session_options = [
            {
                "category": "model",
                "id": "model",
                "type": "select",
                "currentValue": "gemini-fixture",
                "options": [{"value": "gemini-fixture", "name": "Gemini fixture"}],
            },
            {
                "category": "thought_level",
                "id": "thinking",
                "type": "select",
                "currentValue": "low",
                "options": [
                    {"value": "low", "name": "Low"},
                    {"value": "high", "name": "High"},
                ],
            },
        ]

        class ACP:
            def __init__(self, _):
                self.info = {"authMethods": [{"id": "oauth-personal"}]}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

            async def send(self, msg):
                pass

            async def call(self, method, params, update=None):
                calls.append((method, params))
                if method == "session/new":
                    self.tools = params["mcpServers"]
                    return {"sessionId": "fixture", "configOptions": session_options}
                if method == "session/prompt":
                    if len([m for m, _ in calls if m == method]) == 1:
                        async with ClientSession() as http:
                            url = self.tools[0]["url"]
                            msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
                            res = await (await http.post(url, json=msg)).json()
                            name = next(
                                t["name"]
                                for t in res["result"]["tools"]
                                if t["name"].endswith("session_claims")
                            )
                            await http.post(
                                url,
                                json={
                                    **msg,
                                    "method": "tools/call",
                                    "params": {
                                        "name": name,
                                        "arguments": {"operation": "list"},
                                    },
                                },
                            )
                            await asyncio.Event().wait()
                    await update(
                        {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {
                                "type": "text",
                                "text": "Я получила ответ через подписку.",
                            },
                        }
                    )
                    return {"stopReason": "end_turn"}
                return {}

        with patch("sofia.antigravity.GoogleACP", ACP):
            await self.post("provider", {"operation": "google-login"})
            row = self.coordinator.providers.profiles()[0]
            key = "profile:" + row["id"]
            chat = self.store.current()["id"]
            await self.post(
                "composer", {"operation": "model", "key": key, "chat": chat}
            )
            await self.post(
                "composer",
                {"operation": "effort", "key": key, "effort": "high", "chat": chat},
            )
            await self.post(
                "send", {"chat": chat, "id": "ask-google", "text": "Что в памяти?"}
            )
            state = await self.wait_reply(1)
        self.assertIn(("authenticate", {"methodId": "oauth-personal"}), calls)
        self.assertIn(
            (
                "session/set_config_option",
                {"sessionId": "fixture", "configId": "thinking", "value": "high"},
            ),
            calls,
        )
        self.assertEqual(
            state["messages"][-1]["text"], "Я получила ответ через подписку."
        )
        self.assertTrue(any("session_claims" in a["detail"] for a in state["activity"]))

import json
import tempfile
import unittest
from email.utils import formatdate
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from sofia.chat_models import ChatModels
from sofia.model_settings import ModelSettings
from sofia.providers import Providers
from sofia.schedules import ANNUAL
from sofia.store import Store
from tests.test_devices import MemoryVault


class ProfileAccess(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "state.sqlite")
        self.addCleanup(self.store.db.close)
        self.providers = Providers(self.store, MemoryVault())
        host = SimpleNamespace(
            store=self.store,
            providers=self.providers,
            model=None,
            wake=lambda: None,
            changed=lambda: None,
        )
        host.chat_models = ChatModels(host)
        self.models = ModelSettings(host)

    async def test_responses_falls_back_only_when_operations_are_unsupported(self):
        requests = []
        key = "fixture-secret"

        async def responses(request):
            payload = await request.json()
            requests.append(("responses", payload["model"]))
            if payload["model"] == "chat-only":
                error = {
                    "code": "model_operation_not_supported",
                    "message": "Responses unavailable",
                }
            else:
                error = {
                    "code": "invalid_request",
                    "message": f"Invalid tool schema for Bearer {key}",
                }
            return web.json_response({"error": error}, status=400)

        async def chat(request):
            payload = await request.json()
            requests.append(("chat", payload["model"]))
            self.assertEqual(request.headers["Authorization"], "Bearer " + key)
            self.assertEqual(
                payload["messages"][-1], {"role": "user", "content": "Hello"}
            )
            chunk = {
                "choices": [
                    {"index": 0, "delta": {"content": "OK"}, "finish_reason": "stop"}
                ]
            }
            return web.Response(text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

        app = web.Application()
        app.router.add_post("/v1/responses", responses)
        app.router.add_post("/v1/chat/completions", chat)
        async with TestServer(app) as server:
            data = {
                "kind": "responses",
                "base": str(server.make_url("/v1")),
                "label": "fixture",
                "key": key,
                "models": ["chat-only", "invalid"],
            }
            rows = (await self.providers.save(data))["models"]
            await self.providers.open()
            self.addAsyncCleanup(self.providers.close)
            async with ClientSession() as client:

                async def post(model):
                    return await client.post(
                        self.providers.endpoint + "/responses",
                        json={
                            "model": self.providers.alias(rows[model]["id"], model),
                            "input": [
                                {"type": "message", "role": "user", "content": "Hello"}
                            ],
                        },
                    )

                for _ in range(2):
                    async with await post("chat-only") as response:
                        self.assertEqual(response.status, 200)
                        self.assertIn("response.completed", await response.text())
                async with await post("invalid") as response:
                    self.assertEqual(response.status, 400)
                    text = await response.text()
                    self.assertIn("Invalid tool schema", text)
                    self.assertNotIn(key, text)
        self.assertEqual(
            requests,
            [
                ("responses", "chat-only"),
                ("chat", "chat-only"),
                ("chat", "chat-only"),
                ("responses", "invalid"),
            ],
        )

    async def test_quota_pool_uses_latest_observation_per_unit_and_expires_at_reset(
        self,
    ):
        result = await self.providers.save(
            {
                "kind": "chat",
                "base": "https://gateway.invalid/v1",
                "label": "Shared gateway",
                "models": ["one", "two"],
            }
        )
        first, second = [
            self.providers.profile(result["models"][name]["id"])
            for name in ("one", "two")
        ]
        pool = first["pool"]
        stamp = 1_800_000_000
        with patch("sofia.providers.time.time", return_value=stamp):
            self.providers.observe(
                first,
                {
                    "x-ratelimit-limit-tokens": "500",
                    "x-ratelimit-remaining-tokens": "250",
                    "x-ratelimit-reset-tokens": "1m",
                },
                200,
            )
        with patch("sofia.providers.time.time", return_value=stamp + 2):
            self.providers.observe(
                second,
                {
                    "x-ratelimit-limit-tokens": "500",
                    "x-ratelimit-remaining-tokens": "100",
                    "x-ratelimit-reset-tokens": "2m",
                    "x-ratelimit-limit-requests": "20",
                    "x-ratelimit-remaining-requests": "15",
                    "x-ratelimit-reset-requests": "30s",
                },
                200,
            )
        quotas = self.providers.quotas(stamp + 3)
        self.assertEqual(list(quotas), [pool])
        quota = quotas[pool]
        self.assertIsNone(quota["limited_until"])
        self.assertEqual(
            [
                (w["unit"], w["remaining"], w["reset_at"], w["fresh"])
                for w in quota["windows"]
            ],
            [("requests", 15, stamp + 32, True), ("tokens", 100, stamp + 122, True)],
        )
        expired = self.providers.quotas(stamp + 33)[pool]["windows"]
        self.assertFalse(expired[0]["fresh"])
        self.assertTrue(expired[1]["fresh"])
        with patch("sofia.providers.time.time", return_value=stamp + 3):
            self.providers.observe(
                first, {"Retry-After": formatdate(stamp + 15, usegmt=True)}, 429
            )
        self.assertEqual(
            self.providers.quotas(stamp + 4)[pool]["limited_until"], stamp + 15
        )
        self.assertIsNone(self.providers.quotas(stamp + 16)[pool]["limited_until"])

    async def test_reuse_is_bound_to_source_and_survives_key_rotation(self):
        requests = []

        async def upstream(request):
            requests.append(
                (request.headers["Authorization"], (await request.json())["model"])
            )
            return web.Response(text="data: [DONE]\n\n")

        app = web.Application()
        app.router.add_post("/v1/responses", upstream)
        async with TestServer(app) as server:
            data = {
                "kind": "responses",
                "base": str(server.make_url("/v1")),
                "label": "mine",
                "model": "base",
                "pool": "mine",
            }
            source = await self.providers.save({**data, "key": "old-test-key"})
            add = {"operation": "add", "source_id": source["id"], "model": "other"}
            created = self.models.action(add)
            self.assertEqual(self.models.action(add), created)
            with self.assertRaises(ValueError):
                self.models.action({**add, "base": "https://other.invalid"})
            with self.assertRaises(ValueError):
                self.models.action({**add, "key": "should-never-be-stored"})
            await self.providers.save({**data, **source, "key": "rotated-test-key"})
            alias = self.providers.alias(created["id"], "other")
            await self.providers.open()
            self.addAsyncCleanup(self.providers.close)
            async with (
                ClientSession() as session,
                session.post(
                    self.providers.endpoint + "/responses", json={"model": alias}
                ) as response,
            ):
                self.assertEqual(response.status, 200)
                await response.read()
            self.assertEqual(requests, [("Bearer rotated-test-key", "other")])
            self.assertNotIn(
                "test-key", json.dumps(self.models.action({"operation": "list"}))
            )
            self.assertEqual(self.providers.profile(created["id"])["pool"], "mine")

    async def test_pending_endpoint_is_excluded_until_local_activation(self):
        args = {
            "operation": "add",
            "kind": "chat",
            "base": "https://new.invalid/v1",
            "model": "draft",
        }
        draft = self.models.action(args)
        self.assertEqual(draft, self.models.action(args))
        self.models.action({"operation": "cron", "id": draft["id"]})
        self.assertEqual(self.store.routing.ranked("sofia"), [])
        with self.assertRaises(ValueError):
            self.models.action({"operation": "select", "id": draft["id"]})
        profile = self.providers.profiles()[0]
        with self.assertRaises(ValueError):
            await self.providers.save({**profile, "models": ["ready"]})
        await self.providers.save({**profile, "keyless": True, "models": ["ready"]})
        self.assertEqual(
            self.store.routing.ranked("sofia")[0]["model"],
            self.store.setting("cron_model"),
        )
        self.models.action({"operation": "select", "id": draft["id"]})
        self.assertEqual(
            self.providers.choice()["model"], self.providers.alias(draft["id"], "ready")
        )

    async def test_connection_keeps_access_and_routes_when_its_models_change(self):
        data = {
            "kind": "responses",
            "base": "https://provider.invalid/v1",
            "label": "My gateway",
            "pool": "shared",
        }
        source = await self.providers.save(
            {**data, "model": "old", "key": "fixture-key"}
        )
        old = source["id"]
        route = self.providers.alias(old, "old")
        self.providers.select(old)
        annual = self.store.schedules.get(ANNUAL)
        self.models.action(
            {
                "operation": "cron",
                "id": old,
                "schedule_id": ANNUAL,
                "version": annual["version"],
            }
        )
        self.models.action({"operation": "cron", "id": old})
        saved = await self.providers.save(
            {**data, **source, "models": ["old", "another", "old"]}
        )
        other = saved["models"]["another"]["id"]
        self.assertEqual(saved["models"]["old"]["id"], old)
        self.assertEqual(self.providers.choice()["model"], route)
        self.assertEqual(self.store.setting("cron_model"), route)
        self.assertEqual(self.store.schedules.get(ANNUAL)["model"], route)
        self.assertEqual(
            await self.providers.read_key(self.providers.profile(other)), "fixture-key"
        )
        self.assertEqual(self.providers.profile(other)["pool"], "shared")
        self.assertEqual(len(self.providers.vault.values), 1)

        args = {"operation": "add", "source_id": other, "model": "via-telegram"}
        added = self.models.action(args)["id"]
        self.assertEqual(self.models.action(args)["id"], added)
        with self.assertRaisesRegex(ValueError, "изменилось"):
            await self.providers.save(
                {**data, **saved["models"]["old"], "models": ["old"]}
            )

        version = self.providers.profile(other)["version"]
        remaining = await self.providers.save(
            {
                **data,
                "id": other,
                "version": version,
                "models": ["another", "via-telegram"],
            }
        )
        self.assertEqual(remaining["models"]["via-telegram"]["id"], added)
        self.assertEqual(self.providers.choice(), {})
        self.assertEqual(self.store.setting("cron_model"), "")
        self.assertEqual(self.store.schedules.get(ANNUAL)["model"], "")
        self.assertEqual(len(self.providers.vault.values), 1)
        standalone = await self.providers.save({**data, "model": "independent"})
        await self.providers.remove(
            other, remaining["models"]["another"]["version"], connection=True
        )
        self.assertEqual(
            [p["id"] for p in self.providers.profiles()], [standalone["id"]]
        )
        self.assertFalse(self.providers.vault.values)

    async def test_catalog_uses_the_model_endpoint_and_bounds_saved_credentials(self):
        requests = []

        async def catalog(request):
            requests.append((request.path, request.headers.get("Authorization")))
            if request.path == "/redirect/models":
                raise web.HTTPFound("/gateway/v1/models")
            return web.json_response(
                {
                    "data": [
                        {"id": "vendor/chat"},
                        {"id": "second"},
                        {"id": "second"},
                        {"id": 42},
                    ]
                }
            )

        app = web.Application()
        app.router.add_get("/{path:.+}/models", catalog)
        async with TestServer(app) as server:
            await self.providers.open()
            self.addAsyncCleanup(self.providers.close)
            base = str(server.make_url("/gateway/v1"))
            profile = await self.providers.save(
                {
                    "label": "catalog",
                    "kind": "responses",
                    "base": base,
                    "model": "saved-model",
                    "key": "saved-test-key",
                }
            )
            data = {**profile, "kind": "chat", "base": base + "/"}
            self.assertEqual(
                await self.providers.discover(data), ["vendor/chat", "second"]
            )
            await self.providers.discover({**data, "key": "new-key"})
            await self.providers.discover(
                {**data, "base": str(server.make_url("/other"))}
            )
            with self.assertRaisesRegex(ValueError, "HTTP 302"):
                await self.providers.discover(
                    {
                        **data,
                        "base": str(server.make_url("/redirect")),
                        "key": "new-key",
                    }
                )
            self.assertEqual(
                requests,
                [
                    ("/gateway/v1/models", "Bearer saved-test-key"),
                    ("/gateway/v1/models", "Bearer new-key"),
                    ("/other/models", None),
                    ("/redirect/models", "Bearer new-key"),
                ],
            )
            self.assertEqual(
                self.providers.profile(profile["id"])["model"], "saved-model"
            )

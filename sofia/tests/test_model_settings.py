import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from sofia.chat_models import ChatModels
from sofia.model_settings import ModelSettings
from sofia.providers import Providers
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
            await self.providers.save(profile)
        await self.providers.save({**profile, "keyless": True, "model": "ready"})
        self.assertEqual(
            self.store.routing.ranked("sofia")[0]["model"],
            self.store.setting("cron_model"),
        )
        self.models.action({"operation": "select", "id": draft["id"]})
        self.assertEqual(
            self.providers.choice()["model"], self.providers.alias(draft["id"], "ready")
        )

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

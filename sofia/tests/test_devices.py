import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import jwt
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from cryptography.hazmat.primitives.asymmetric import rsa
from sofia.catalog import Catalog
from sofia.drive import DeviceSync
from sofia.identity import DRIVE_SCOPE, GOOGLE, Identity
from sofia.knowledge import Knowledge
from sofia.store import Store


class MemoryVault:
    def __init__(self):
        self.values = {}

    def get_password(self, service, name):
        return self.values.get((service, name))

    def delete_password(self, service, name):
        self.values.pop((service, name), None)

    def set_password(self, service, name, value):
        self.values[service, name] = value


class InMemoryDrive:
    def __init__(self):
        self.data = {}
        self.fail_after_upload = False

    async def list(self):
        return [
            {"id": k, "appProperties": v[0], "size": len(v[1])}
            for k, v in self.data.items()
            if v[0]["application"] == "sofia-v1"
        ]

    async def put(self, remote_id, props, data):
        if remote_id in self.data:
            assert self.data[remote_id] == (props, data)
        self.data[remote_id] = (props, data)
        if self.fail_after_upload:
            self.fail_after_upload = False
            raise ValueError("Разрыв после приёма")

    async def get(self, obj):
        return self.data[obj["id"]][1]

    async def reserve_id(self):
        return str(uuid4())


class DeviceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.session = ClientSession()
        self.addAsyncCleanup(self.session.close)
        self.cloud = InMemoryDrive()
        self.owner = GOOGLE + "/test-account"

    def new(self, name):
        root = Path(self.temp.name)
        store = Store(root / (name + ".sqlite"))
        graph = Knowledge(root / (name + ".lbug"))
        host = SimpleNamespace(store=store, graph=graph, wake=lambda: None)
        Catalog(host)
        ident = Identity(store, self.session, name, lambda: None, vault=MemoryVault())
        store.settings({"owner_sub": self.owner, "drive_access": "1"})
        sync = DeviceSync(host, ident, self.cloud)
        self.addCleanup(store.db.close)
        self.addCleanup(graph.close)
        return sync

    async def test_oidc_rejects_replay_and_substitution(self):
        device = self.new("a")
        ident = device.identity
        self.store = device.store
        client = "test.apps.googleusercontent.com"
        url = await ident.begin(
            client, "test-client-secret", "http://127.0.0.1:1234/oauth/google"
        )
        fields = parse_qs(urlsplit(url).query)
        self.assertIn("S256", fields["code_challenge_method"])
        self.assertIn(DRIVE_SCOPE, fields["scope"][0])
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
        public["kid"] = "k"
        claims = {
            "iss": GOOGLE,
            "sub": "test-account",
            "aud": client,
            "iat": int(time.time()),
            "exp": int(time.time()) + 600,
            "nonce": fields["nonce"][0],
            "email": "owner@example.test",
            "email_verified": True,
        }

        async def token(request):
            params = await request.post()
            self.assertIn("code_verifier", params)
            return web.json_response(
                {
                    "access_token": "fake-access",
                    "refresh_token": "fake-refresh",
                    "expires_in": 3600,
                    "scope": DRIVE_SCOPE,
                    "id_token": jwt.encode(
                        claims, key, algorithm="RS256", headers={"kid": "k"}
                    ),
                }
            )

        async def certs(_):
            return web.json_response({"keys": [public]})

        app = web.Application()
        app.router.add_post("/token", token)
        app.router.add_get("/certs", certs)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        with (
            patch("sofia.identity.TOKEN", str(server.make_url("/token"))),
            patch("sofia.identity.CERTS", str(server.make_url("/certs"))),
        ):
            with self.assertRaises(ValueError):
                await ident.finish("bogus", "code")
            await ident.finish(fields["state"][0], "code")
            self.assertEqual(await ident.bearer(), "fake-access")
            with self.assertRaises(ValueError):
                await ident.finish(fields["state"][0], "code")
            await ident.begin(client, "", "http://127.0.0.1:1234/oauth/google")
            claims["sub"] = "different"
            claims["nonce"] = ident.flow["nonce"]
            with self.assertRaisesRegex(ValueError, "другому аккаунту"):
                await ident.finish(ident.flow["state"], "code")
            self.assertEqual(ident.status()["owner"], self.owner)

    async def test_sync_offline_edits_clean_and_retried_upload(self):
        a, b = self.new("a"), self.new("b")
        chat = a.store.current()["id"]
        a.store.enqueue(chat, "msg-1", "Вы", "Встреча в среду")
        a.store.claim(chat, "msg-1", "проект", "Встреча в среду")
        claim = a.host.graph.action(
            {
                "operation": "create",
                "kind": "claim",
                "domain": "проект",
                "title": "День встречи",
                "body": "среда",
                "reason": "Уточнение",
            },
            "Вы",
        )
        await a.configure(first=True)
        key = await a.identity.secret("sync/" + self.owner)
        with self.assertRaises(ValueError):
            await b.configure("A" * 43)
        await b.configure(key)
        await a.sync()
        self.assertFalse(b.store.is_coordinator())
        self.assertEqual(b.store.current()["id"], chat)
        self.assertEqual(b.store.claims(chat)[0]["source"], "msg-1")
        self.assertEqual(b.host.graph.record(claim["id"])["body"], "среда")
        for host, body in ((a, "четверг"), (b, "пятница")):
            host.host.graph.action(
                {
                    "operation": "update",
                    "id": claim["id"],
                    "version": 1,
                    "body": body,
                    "reason": "Исправление",
                },
                "Вы",
            )
        self.cloud.fail_after_upload = True
        with self.assertRaisesRegex(ValueError, "Разрыв"):
            await b.sync()
        await b.sync()
        await a.sync()
        await b.sync()
        self.assertEqual(
            a.host.graph.record(claim["id"]), b.host.graph.record(claim["id"])
        )
        self.assertGreaterEqual(
            len(a.replica.conflicts()) + len(b.replica.conflicts()), 2
        )
        parked = a.store.switch_chat(chat)
        self.assertEqual(a.replica.export()["format"], 2)
        await a.sync()
        await b.sync()
        self.assertEqual(b.store.current()["id"], parked)
        self.assertEqual(b.store.claims(chat)[0]["source"], "msg-1")
        a.store.switch_chat(parked, target=chat)
        await a.sync()
        await b.sync()
        self.assertEqual(b.store.current()["id"], chat)
        a.store.clean(chat)
        await a.sync()
        await b.sync()
        self.assertEqual(a.store.current()["id"], b.store.current()["id"])
        self.assertEqual(b.store.claims(chat), [])
        self.assertEqual(len(b.store.snapshot(chat)["messages"]), 1)
        a.store.erase_chat(chat)
        await a.sync()
        await b.sync()
        with self.assertRaises(KeyError):
            b.store.snapshot(chat)
        self.assertFalse(b.store.db.execute("SELECT 1 FROM messages WHERE chat=?", (chat,)).fetchone())
        self.assertEqual(b.host.graph.record(claim["id"])["body"], a.host.graph.record(claim["id"])["body"])
        for _, raw in self.cloud.data.values():
            self.assertNotIn("Встреча".encode(), raw)

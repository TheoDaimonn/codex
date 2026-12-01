"""Run the browser suite against a real coordinator with local service fixtures."""

import asyncio
import os
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from tests.test_conversation import NativeFixture
from tests.test_devices import MemoryVault


@unittest.skipUnless(
    os.environ.get("SOFIA_PLAYWRIGHT"), "Set SOFIA_PLAYWRIGHT to the Playwright module"
)
class DesktopInterface(NativeFixture):
    async def test_desktop_and_mobile(self):
        self.allowed_models = {"gpt-6.2-sol", "gpt-6.2-astra"}
        self.stream_ui = True
        options = [
            {
                "type": "select",
                "id": "model",
                "category": "model",
                "currentValue": "gemini-test",
                "options": [{"value": "gemini-test", "name": "Gemini fixture"}],
            },
            {
                "type": "select",
                "id": "thinking",
                "category": "thought_level",
                "currentValue": "low",
                "options": [
                    {"value": "low", "name": "Low"},
                    {"value": "high", "name": "High"},
                ],
            },
        ]
        client = AsyncMock()
        client.info = {"authMethods": [{"id": "oauth-personal"}]}
        client.call.return_value = {"sessionId": "fixture", "configOptions": options}
        context = AsyncMock()
        context.__aenter__.return_value = client
        self.enterContext(patch("sofia.antigravity.GoogleACP", return_value=context))
        self.enterContext(patch("sofia.__main__.google_cli", return_value="test/agy"))

        self.coordinator.providers.vault = MemoryVault()
        target = self.root / "Проект Луны"
        (target / "src").mkdir(parents=True)
        (target / ".hidden-sample").mkdir()
        output = Path(
            os.environ.get("SOFIA_UI_SCREENSHOTS") or self.root / "screenshots"
        )
        output.mkdir(parents=True, exist_ok=True)

        async def catalog(request):
            if request.headers.get("Authorization") != "Bearer fixture-only":
                raise web.HTTPUnauthorized()
            return web.json_response(
                {"data": [{"id": "fixture-alternative"}, {"id": "fixture-model"}]}
            )

        app = web.Application()
        app.router.add_get("/v1/models", catalog)
        async with TestServer(app) as server:
            process = await asyncio.create_subprocess_exec(
                "node",
                Path(__file__).with_name("desktop_ui.cjs"),
                str(self.client.make_url("/")),
                str(target),
                str(output),
                str(server.make_url("/v1")),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            output_bytes, _ = await process.communicate()
        self.assertEqual(process.returncode, 0, output_bytes.decode())
        self.assertEqual(self.requests[0]["model"], "gpt-6.2-astra")
        self.assertEqual(self.requests[0]["reasoning"]["effort"], "high")
        client.call.assert_any_await("authenticate", {"methodId": "oauth-personal"})
        client.call.assert_any_await("logout", {})

"""Multiplex a single native app-server connection for all local clients."""

import asyncio
import json
from pathlib import Path

import tomllib

from . import PRODUCT_NAME, VERSION


class RpcError(RuntimeError):
    pass


class AppServer:
    def __init__(self, binary, on_event, on_request):
        self.binary = binary
        self.on_event = on_event
        self.on_request = on_request
        self.pending = {}
        self.sequence = 0
        self.requests = set()
        self.provider_base = None
        self.process = None
        self.reader = None

    async def open(self):
        profile = Path(__file__).with_name("profiles") / "sofia.config.toml"
        features = tomllib.loads(profile.read_text(encoding="utf-8"))["features"]
        overrides = []
        for feature, fields in features.items():
            if isinstance(fields, bool):
                overrides.extend(["-c", f"features.{feature}={json.dumps(fields)}"])
                continue
            for field, value in fields.items():
                overrides.extend(["-c", f"features.{feature}.{field}={json.dumps(value)}"])
        if self.provider_base:
            overrides.extend(
                [
                    "-c",
                    "mcp_servers.sofia_settings.url="
                    + json.dumps(self.provider_base + "/models-mcp"),
                    "-c",
                    'mcp_servers.sofia_settings.default_tools_approval_mode="approve"',
                ]
            )
            for name, value in {
                "name": "sofia",
                "base_url": self.provider_base,
                "wire_api": "responses",
                "supports_websockets": False,
            }.items():
                overrides.extend(
                    ["-c", f"model_providers.sofia.{name}={json.dumps(value)}"]
                )
        self.process = await asyncio.create_subprocess_exec(
            self.binary,
            *overrides,
            "app-server",
            "--listen",
            "stdio://",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            limit=32 * 1024 * 1024,
        )
        self.reader = asyncio.create_task(self._read())
        await self.call(
            "initialize",
            {
                "clientInfo": {"name": PRODUCT_NAME, "version": VERSION},
                "capabilities": {"experimentalApi": True},
            },
        )
        await self.send({"method": "initialized"})

    async def send(self, message):
        if self.process is None or self.process.returncode is not None:
            raise RpcError("Codex app-server завершил работу")
        self.process.stdin.write(
            (json.dumps(message, ensure_ascii=False) + "\n").encode()
        )
        await self.process.stdin.drain()

    async def call(self, method, params):
        self.sequence += 1
        seq = self.sequence
        future = asyncio.get_running_loop().create_future()
        self.pending[seq] = future
        try:
            await self.send({"id": seq, "method": method, "params": params})
            return await asyncio.wait_for(future, timeout=60)
        finally:
            self.pending.pop(seq, None)

    async def _reply(self, msg):
        try:
            result = await self.on_request(msg["method"], msg.get("params", {}))
            response = {"id": msg["id"], "result": result}
        except Exception as exc:  # noqa: BLE001 — every incoming RPC must receive a response
            response = {"id": msg["id"], "error": {"code": -32000, "message": str(exc)}}
        await self.send(response)

    async def _read(self):
        try:
            while line := await self.process.stdout.readline():
                msg = json.loads(line)
                if "method" in msg and "id" in msg:
                    task = asyncio.create_task(self._reply(msg))
                    self.requests.add(task)
                    task.add_done_callback(self.requests.discard)
                elif "method" in msg:
                    self.on_event(msg["method"], msg.get("params", {}))
                else:
                    future = self.pending.get(msg.get("id"))
                    if future is not None and not future.done():
                        if "error" in msg:
                            future.set_exception(RpcError(msg["error"]["message"]))
                        else:
                            future.set_result(msg.get("result"))
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(RpcError("Соединение с Codex закрыто"))
            self.on_event("connection/closed", {})

    async def close(self):
        for task in tuple(self.requests):
            task.cancel()
        if self.requests:
            await asyncio.gather(*self.requests, return_exceptions=True)
        if self.process and self.process.returncode is None:
            self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), 5)
            except TimeoutError:
                self.process.kill()
                await self.process.wait()
        if self.reader:
            await self.reader

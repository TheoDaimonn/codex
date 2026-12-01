"""Exercise a packaged desktop executable against a loopback Responses fixture."""

import argparse
import contextlib
import json
import os
import platform
import socket
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if payload.get("model") != "gpt-6.2-sol":
            self.send_error(400, "The selected model did not reach the provider")
            return
        events = [
            {"type": "response.created", "response": {"id": "response_fixture"}},
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "message",
                    "id": "msg_fixture",
                    "role": "assistant",
                    "content": [
                        {"type": "output_text", "text": "Я проверила поставку."}
                    ],
                },
            },
            {
                "type": "response.completed",
                "response": {
                    "id": "response_fixture",
                    "usage": {"input_tokens": 4, "output_tokens": 5, "total_tokens": 9},
                },
            },
        ]
        data = "".join("data: " + json.dumps(e) + "\n\n" for e in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def until(proc, operation, limit=90):
    end = time.monotonic() + limit
    while time.monotonic() < end and proc.poll() is None:
        try:
            if value := operation():
                return value
        except (URLError, ConnectionError):
            pass
        time.sleep(0.15)
    raise RuntimeError(f"Приложение не прошло проверку, код завершения {proc.poll()}")


def smoke(binary):
    with (
        tempfile.TemporaryDirectory() as tmp,
        ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as fixture,
    ):
        threading.Thread(target=fixture.serve_forever, daemon=True).start()
        root = Path(tmp)
        native = root / "codex"
        native.mkdir()
        (native / "config.toml").write_text(
            'model_provider="fixture"\nmodel="gpt-6.2-sol"\n[analytics]\nenabled=false\n[model_providers.fixture]\nname="fixture"\nwire_api="responses"\n'
            f'base_url="http://127.0.0.1:{fixture.server_port}/v1"\nenv_key="SOFIA_FIXTURE_KEY"\n',
            encoding="utf-8",
        )
        env = dict(os.environ, CODEX_HOME=str(native), SOFIA_FIXTURE_KEY="fixture")
        for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_JOIN_PASSWORD"):
            env.pop(key, None)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]

        def api(method, data=None):
            request = Request(
                f"http://127.0.0.1:{port}/api/{method}",
                data=None if data is None else json.dumps(data).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urlopen(request, timeout=5) as response:
                return json.load(response)

        @contextlib.contextmanager
        def launch():
            proc = subprocess.Popen(
                [
                    binary,
                    "--no-browser",
                    "--state-dir",
                    str(root / "sofia"),
                    "--port",
                    str(port),
                ],
                env=env,
            )
            try:
                until(proc, lambda: api("state"))
                yield proc
            finally:
                proc.terminate()
                try:
                    proc.wait(10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()

        try:
            with launch() as proc:
                state = api("state")
                chat = state["active"]
                sol = "codex:gpt-6.2-sol"
                assert sol in {m["key"] for m in state["composer"]["models"]}
                api("composer", {"chat": chat, "operation": "model", "key": sol})
                assert api("state")["composer"]["key"] == sol
                project = root / "Проект Сони"
                project.mkdir()
                api("workspace", {"operation": "select", "path": str(project)})
                skill = api(
                    "knowledge",
                    {
                        "operation": "create",
                        "title": "Проверка упаковки",
                        "body": "Распаковать дистрибутив и проверить поиск",
                        "domain": "поставка",
                        "kind": "skill",
                        "reason": "Тест пакета",
                    },
                )
                api(
                    "send",
                    {"chat": chat, "id": "desktop-smoke", "text": "Проверь поставку"},
                )
                until(
                    proc,
                    lambda: any(
                        m["text"] == "Я проверила поставку."
                        for m in api("state")["messages"]
                    ),
                )
            with launch():
                assert api("state")["active"] == chat
                assert api("state")["composer"]["key"] == sol
                assert Path(api("state")["workspace"]) == project.resolve()
                found = api(
                    "knowledge",
                    {
                        "operation": "search",
                        "query": "упаковки",
                        "domain": "поставка",
                        "kind": "skill",
                    },
                )
                assert [row["id"] for row in found] == [skill["id"]], found
                assert any(
                    m["text"] == "Я проверила поставку."
                    for m in api("state")["messages"]
                )
        finally:
            fixture.shutdown()
    print(
        json.dumps(
            {
                "platform": platform.platform(),
                "arch": platform.machine(),
                "native_turn": True,
                "workspace_after_restart": True,
                "fts_after_restart": True,
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    smoke(parser.parse_args().binary.resolve())

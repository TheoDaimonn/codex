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
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

import tomllib


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/custom/v1/models":
            if self.headers.get("Authorization") != "Bearer fixture":
                self.send_error(401)
                return
            catalog = {
                "data": [{"id": "test-provider/model"}, {"id": "test-provider/second"}]
            }
        elif url.path == "/v1/models":
            if parse_qs(url.query).get("client_version") != [
                self.server.client_version
            ]:
                self.send_error(400, "Incorrect model catalog client_version")
                return
            catalog = {"models": [self.server.sol]}
        else:
            self.send_error(404)
            return
        body = json.dumps(catalog).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if payload.get("model") != "gpt-6.2-sol":
            self.send_error(400, "The selected model did not reach the provider")
            return
        searched = any(
            item.get("type") == "function_call_output"
            and item.get("call_id") == "smoke_knowledge"
            for item in payload["input"]
        )
        if searched and "Проверка упаковки" not in json.dumps(
            payload["input"], ensure_ascii=False
        ):
            self.send_error(400, "The model did not receive the graph hit")
            return
        response_id = "response_answer" if searched else "response_search"
        item = (
            {
                "type": "message",
                "id": "msg_fixture",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Я проверила поставку."}],
            }
            if searched
            else {
                "type": "function_call",
                "call_id": "smoke_knowledge",
                "name": "knowledge",
                "arguments": json.dumps({"operation": "search", "query": "упаковки"}),
            }
        )
        events = [
            {"type": "response.created", "response": {"id": response_id}},
            {
                "type": "response.output_item.done",
                "item": item,
            },
            {
                "type": "response.completed",
                "response": {
                    "id": response_id,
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


def check_interface(url, label, custom_base, channel):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=channel)
        try:
            page = browser.new_page()
            page.goto(url)
            page.get_by_role("button", name="Выбрать модель", exact=True).click()
            page.locator("#composer-options button").filter(has_text=label).click()
            page.locator("#model-name").get_by_text(label, exact=True).wait_for()
            page.locator('[data-page="settings"]').click()
            tabs = page.locator("#settings-tabs")
            for tab, heading, link in (
                (
                    "Устройства",
                    "Как включить синхронизацию через Google Drive",
                    "Создание OAuth-клиента",
                ),
                (
                    "Telegram",
                    "Как подключить бота через @BotFather",
                    "Открыть @BotFather",
                ),
            ):
                tabs.get_by_role("button", name=tab, exact=True).click()
                page.get_by_text(heading, exact=True).click()
                page.get_by_role("link", name=link, exact=True).wait_for()
            tabs.get_by_role("button", name="Модели", exact=True).click()
            page.get_by_role("button", name="Добавить подключение", exact=True).click()
            form = page.locator("#profile-editor form")
            form.get_by_label("Название", exact=True).fill("Тестовый провайдер")
            form.get_by_label("Базовый URL API", exact=True).fill(custom_base)
            key = form.get_by_label("API-ключ", exact=True)
            key.fill("fixture")
            key.press("Tab")
            for name in ("test-provider/model", "test-provider/second"):
                form.get_by_role("checkbox", name=name, exact=True).check()
            form.get_by_text("Выбрано моделей: 2", exact=True).wait_for()
            form.get_by_role("button", name="Отменить", exact=True).click()
            page.locator('[data-page="knowledge"]').click()
            graph = page.locator("#graph-map")
            graph.get_by_role("button", name="Проверка упаковки", exact=True).click()
            page.locator("#graph-results").get_by_role(
                "heading", name="Проверка упаковки", exact=True
            ).wait_for()
            graph.get_by_role("button", name="Развернуть", exact=True).click()
            page.locator("#graph-expanded[open]").wait_for()
            page.get_by_role("button", name="Свернуть граф", exact=True).click()
        finally:
            browser.close()


def smoke(binary, browser_channel=None):
    with (
        tempfile.TemporaryDirectory() as tmp,
        ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as fixture,
    ):
        rust = Path(__file__).resolve().parents[1] / "codex-rs"
        with (rust / "Cargo.toml").open("rb") as source:
            version = tomllib.load(source)["workspace"]["package"]["version"]
        fixture.client_version = version.split("-", 1)[0].split("+", 1)[0]
        assert fixture.client_version != "0.0.0"
        models = json.loads(
            (rust / "models-manager/models.json").read_text(encoding="utf-8")
        )
        fixture.sol = next(m for m in models["models"] if m["slug"] == "gpt-6.2-sol")
        fixture.sol["display_name"] = "Sol из тестового каталога"
        threading.Thread(target=fixture.serve_forever, daemon=True).start()
        root = Path(tmp)
        native = root / "codex"
        native.mkdir()
        (native / "config.toml").write_text(
            'model_provider="fixture"\nmodel="gpt-6.2-sol"\n[analytics]\nenabled=false\n'
            "[features]\nplugins=false\n"
            '[model_providers.fixture]\nname="fixture"\nwire_api="responses"\n'
            f'base_url="http://127.0.0.1:{fixture.server_port}/v1"\nenv_key="SOFIA_FIXTURE_KEY"\n'
            f'model_catalog_url="http://127.0.0.1:{fixture.server_port}/v1/models"\n',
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
                assert {m["key"]: m["name"] for m in state["composer"]["models"]}.get(
                    sol
                ) == fixture.sol["display_name"], state["composer"]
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
                if browser_channel:
                    check_interface(
                        f"http://127.0.0.1:{port}",
                        fixture.sol["display_name"],
                        f"http://127.0.0.1:{fixture.server_port}/custom/v1",
                        browser_channel,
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
                "model_catalog_client_version": fixture.client_version,
                "browser": browser_channel,
                "workspace_after_restart": True,
                "fts_after_restart": True,
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--browser-channel", choices=["msedge", "chrome"])
    args = parser.parse_args()
    smoke(args.binary.resolve(), args.browser_channel)

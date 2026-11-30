"""Use the native Codex app-server subscription login and quota interfaces."""

import base64
import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path


class NativeClient:
    def __init__(self, binary):
        self.process = subprocess.Popen(
            [binary, "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
        )
        self.sequence = 0
        self.answers = {}
        self.turns = {}
        try:
            self.call(
                "initialize",
                {
                    "clientInfo": {"name": "sofia_benchmark", "version": "1"},
                    "capabilities": {"experimentalApi": True},
                },
            )
            self.send({"method": "initialized"})
        except BaseException:
            self.close()
            raise

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            self.process.wait(timeout=5)
        self.process.stdout.close()

    def send(self, value):
        self.process.stdin.write(json.dumps(value) + "\n")
        self.process.stdin.flush()

    def receive(self):
        raw = self.process.stdout.readline()
        if not raw:
            raise RuntimeError("Нативный Codex завершил работу.")
        message = json.loads(raw)
        method = message.get("method")
        p = message.get("params", {})
        if method and "id" in message:
            if method == "account/chatgptAuthTokens/refresh":
                raise ValueError(
                    "Для продолжения прогона требуется обновить нативный вход Codex."
                )
            self.send(
                {
                    "id": message["id"],
                    "error": {
                        "code": -32000,
                        "message": "Interactive request unavailable during benchmark",
                    },
                }
            )
        if (
            method == "item/completed"
            and p["item"]["type"] == "agentMessage"
            and p["item"].get("phase") != "commentary"
        ):
            self.answers.setdefault(p["turnId"], []).append(p["item"]["text"])
        if method == "turn/completed":
            self.turns[p["turn"]["id"]] = p["turn"]
        return message

    def call(self, method, params):
        self.sequence += 1
        seq = self.sequence
        self.send({"id": seq, "method": method, "params": params})
        while True:
            result = self.receive()
            if "method" not in result and result.get("id") == seq:
                if "error" in result:
                    # Native errors from sign-in must never include credential payloads in logs.
                    raise ValueError(
                        f"Native RPC {method} failed ({result['error']['code']})."
                    )
                return result["result"]

    def remaining(self):
        data = self.call("account/rateLimits/read", {}).get("rateLimits") or {}
        windows = [
            v
            for k, v in data.items()
            if k in ("primary", "secondary")
            and isinstance(v, dict)
            and isinstance(v.get("usedPercent"), (int, float))
        ]
        if not windows:
            raise ValueError("Codex не подтвердил остаток подписки. Прогон остановлен.")
        return min(100 - w["usedPercent"] for w in windows)

    def external_login(self):
        account = (
            self.call("account/read", {"refreshToken": False}).get("account") or {}
        )
        if account.get("type") != "chatgpt":
            raise ValueError("Нужен действующий вход через подписку Codex.")
        status = self.call(
            "getAuthStatus", {"includeToken": True, "refreshToken": False}
        )
        token = status.get("authToken") or ""
        try:
            encoded = token.split(".")[1]
            claims = json.loads(
                base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
            )
            account_id = claims["https://api.openai.com/auth"]["chatgpt_account_id"]
        except (IndexError, ValueError, KeyError) as err:
            raise ValueError(
                "Нативный вход не предоставил данные для внешнего клиента Codex."
            ) from err
        return {
            "type": "chatgptAuthTokens",
            "accessToken": token,
            "chatgptAccountId": account_id,
            "chatgptPlanType": account.get("planType"),
        }

    def answer(self, data, model):
        self.call("account/login/start", data.pop("nativeLogin"))
        thread = self.call(
            "thread/start",
            {
                "model": model,
                "ephemeral": True,
                "cwd": os.getcwd(),
                "sandbox": "workspace-write",
                "approvalPolicy": "never",
            },
        )
        turn = self.call(
            "turn/start",
            {
                "threadId": thread["thread"]["id"],
                "input": [{"type": "text", "text": data["prompt"]}],
            },
        )
        ident = turn["turn"]["id"]
        while ident not in self.turns:
            self.receive()
        turn = self.turns[ident]
        if turn["status"] != "completed" or not self.answers.get(ident):
            error = turn.get("error") or {}
            raise ValueError("Codex: " + str(error.get("message") or turn["status"])[:420])
        return {"answer": self.answers[ident][-1]}


if __name__ == "__main__":
    with contextlib.closing(NativeClient(Path(sys.argv[1]))) as client:
        print(
            json.dumps(
                client.answer(json.load(sys.stdin), sys.argv[2]), ensure_ascii=False
            )
        )

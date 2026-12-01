"""Model and reasoning controls shared by the composer and native turn dispatch."""

import asyncio
import time

from .rpc import RpcError


class ChatModels:
    def __init__(self, host):
        self.host = host
        self.store = host.store
        self.provider = self.store.setting("native_profile") or "openai"
        self.default = host.model or self.store.setting("native_model")
        self.config_effort = None
        self.account = {}
        self.rows = {}
        self.error = ""
        self.lock = asyncio.Lock()
        self.workspace = None
        self.expires = 0

    async def load(self):
        async with self.lock:
            cwd = self.host.cwd
            if cwd == self.workspace and time.monotonic() < self.expires:
                return
            try:
                config = (await self.host.rpc.call("config/read", {"cwd": cwd}))[
                    "config"
                ]
                provider = (
                    config.get("model_provider")
                    or config.get("modelProvider")
                    or "openai"
                )
                if provider != self.provider:
                    self.rows.clear()
                self.provider = provider
                if provider == "openai":
                    account = await self.host.rpc.call(
                        "account/read", {"refreshToken": False}
                    )
                    self.account = account.get("account") or {}
                else:
                    self.account = {}
                self.default = self.host.model or config.get("model")
                self.config_effort = config.get("model_reasoning_effort") or config.get(
                    "modelReasoningEffort"
                )
                rows = {}
                cursor = None
                while True:
                    page = await self.host.rpc.call(
                        "model/list",
                        {"modelProvider": provider, "limit": 100, "cursor": cursor},
                    )
                    for row in page["data"]:
                        if not row.get("hidden"):
                            rows[row["model"]] = row
                    cursor = page.get("nextCursor")
                    if not cursor:
                        break
                self.rows = rows
                if self.chatgpt and self.default not in rows:
                    self.default = None
                self.default = self.default or next(
                    (m for m, r in rows.items() if r.get("isDefault")),
                    next(iter(rows), None),
                )
                self.error = ""
            except (RpcError, TimeoutError) as exc:
                self.error = str(exc) or "Каталог моделей Codex временно недоступен."
            self.workspace = cwd
            self.expires = time.monotonic() + (10 if self.error else 60)

    @property
    def chatgpt(self):
        return self.account.get("type") in ("chatgpt", "chatgptAuthTokens")

    def options(self):
        models = [
            {
                "key": "codex:" + name,
                "name": row.get("displayName") or name,
                "source": "Codex",
                "model": name,
            }
            for name, row in self.rows.items()
        ]
        if self.default and not self.chatgpt and self.default not in self.rows:
            models.insert(
                0,
                {
                    "key": "codex:" + self.default,
                    "name": self.default,
                    "model": self.default,
                    "source": "Codex",
                },
            )
        return models + [
            {
                "key": "profile:" + p["id"],
                "name": p["label"] if p["kind"] == "antigravity" else p["model"],
                "model": p["model"],
                "source": "Подписка Google AI"
                if p["kind"] == "antigravity"
                else p["label"],
            }
            for p in self.host.providers.profiles()
            if not p["pending"]
        ]

    def native_choice(self):
        saved = self.store.setting("chat_model:" + self.provider)
        if self.chatgpt:
            return (
                saved
                if saved in self.rows
                else self.default
                if self.default in self.rows
                else None
            )
        return saved if saved and (saved in self.rows or self.error) else self.default

    def route(self):
        return self.host.providers.choice() or {
            "modelProvider": self.provider,
            **({"model": model} if (model := self.native_choice()) else {}),
        }

    def levels(self, model):
        row = self.rows.get(model, {})
        return [r["reasoningEffort"] for r in row.get("supportedReasoningEfforts", [])]

    def effort(self, route, interactive=True):
        if route["modelProvider"] != self.provider:
            return None
        model = route.get("model")
        levels = self.levels(model)
        if not levels:
            return None
        default = (
            self.config_effort
            if self.config_effort in levels
            else self.rows[model]["defaultReasoningEffort"]
        )
        saved = self.store.setting(self.effort_key(model)) if interactive else ""
        return saved if saved in levels else default if default in levels else None

    def effort_key(self, model):
        return f"chat_effort:{self.provider}:{model}"

    def snapshot(self):
        profile = self.store.setting("active_provider")
        model = self.native_choice()
        key = "profile:" + profile if profile else "codex:" + (model or "")
        options = self.options()
        selected = next((r for r in options if r["key"] == key), None)
        levels = [] if profile else self.levels(model)
        effort = self.effort(self.route())
        saved = self.store.setting(self.effort_key(model)) if not profile else ""
        level_names = {}
        if profile:
            level_names, default = self.host.providers.google.levels(profile)
            levels = list(level_names)
            saved = self.store.setting("google_effort:" + profile)
            effort = saved if saved in levels else default
        return {
            "key": key,
            "name": selected["name"] if selected else model or "Codex",
            "models": options,
            "levels": levels,
            "level_names": level_names,
            "effort": effort,
            "automatic": saved not in levels,
            "error": self.error,
        }

    def select(self, data):
        self.store._require_active(data["chat"])
        if not self.store.is_coordinator():
            raise ValueError("Выбери модель на устройстве координатора.")
        key = data.get("key")
        options = {r["key"]: r for r in self.options()}
        if key not in options:
            raise ValueError("Модель недоступна. Открой список ещё раз.")
        if data["operation"] == "model":
            if key.startswith("profile:"):
                self.host.providers.select(key.removeprefix("profile:"))
            else:
                self.store.settings(
                    {
                        "active_provider": "",
                        "chat_model:" + self.provider: options[key]["model"],
                    }
                )
        elif data["operation"] == "effort":
            current = self.snapshot()
            if key != current["key"]:
                raise ValueError("Модель уже изменилась. Выбери уровень заново.")
            effort = data.get("effort")
            if effort != "auto" and effort not in current["levels"]:
                raise ValueError(
                    "Эта модель не поддерживает выбранный уровень рассуждений."
                )
            setting = (
                "google_effort:" + key.removeprefix("profile:")
                if key.startswith("profile:")
                else self.effort_key(options[key]["model"])
            )
            self.store.settings({setting: "" if effort == "auto" else effort})
        else:
            raise ValueError("Неизвестная настройка модели.")
        self.host.changed()

"""One Telegram long poller per local coordinator and a durable delivery queue."""

import asyncio
import hashlib
import json
import os
import re

import aiohttp
import keyring

from . import PRODUCT_NAME
from .model_settings import OWNER_ONLY


class BotError(RuntimeError):
    def __init__(self, code, message, retry_after=0):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


class Telegram:
    def __init__(
        self, coordinator, session, state_dir, endpoint="https://api.telegram.org"
    ):
        self.coordinator = coordinator
        self.store = coordinator.store
        self.session = session
        self.endpoint = endpoint
        self.service = (
            PRODUCT_NAME
            + "/"
            + hashlib.sha256(str(state_dir).encode()).hexdigest()[:16]
        )
        self.jobs = []
        self.token = ""
        self.password = ""
        self.error = ""
        self.sent_approvals = set()
        self.lock = asyncio.Lock()

    def status(self):
        return {
            "bot": self.store.setting("bot_username"),
            "enabled": bool(self.jobs),
            "error": self.error,
            "owner": self.store.setting("telegram_owner"),
        }

    async def api(self, method, params, token=None):
        target = f"{self.endpoint}/bot{token or self.token}/{method}"
        try:
            async with self.session.post(
                target,
                json=params,
                timeout=aiohttp.ClientTimeout(total=40),
                allow_redirects=False,
            ) as response:
                body = await response.json(content_type=None)
                if not body.get("ok"):
                    raise BotError(
                        body.get("error_code", response.status),
                        body.get("description", "Ошибка Telegram"),
                        (body.get("parameters") or {}).get("retry_after", 0),
                    )
                return body["result"]
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise BotError(0, "Нет подтверждённого ответа Telegram") from None

    async def open(self):
        token = os.environ.get("TELEGRAM_BOT_TOKEN")
        password = os.environ.get("TELEGRAM_JOIN_PASSWORD")
        try:
            if not token and self.store.setting("bot_enabled") == "1":
                secret = await asyncio.to_thread(
                    keyring.get_password, self.service, "telegram"
                )
                if secret:
                    token, password = json.loads(secret)
            if token and password:
                await self.configure(
                    token, password, self.store.setting("telegram_owner"), persist=False
                )
        except (BotError, ValueError, keyring.errors.KeyringError) as exc:
            self.error = str(exc)

    async def configure(self, token, password, owner, *, persist=True):
        if (
            not isinstance(token, str)
            or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token)
            or not password
        ):
            raise ValueError("Укажите токен бота и пароль для участников.")
        if owner and not str(owner).isdigit():
            raise ValueError("Владелец Telegram задаётся числовым user ID.")
        async with self.lock:
            me = await self.api("getMe", {}, token)
            if persist:
                try:
                    await asyncio.to_thread(
                        keyring.set_password,
                        self.service,
                        "telegram",
                        json.dumps([token, password]),
                    )
                except keyring.errors.KeyringError:
                    raise ValueError(
                        "Хранилище ключей недоступно. Для этой установки можно задать TELEGRAM_BOT_TOKEN и TELEGRAM_JOIN_PASSWORD."
                    ) from None
            await self.stop()
            self.token, self.password = token, password
            self.bot = str(me["id"])
            self.store.settings(
                {
                    "active_bot": self.bot,
                    "bot_username": me["username"],
                    "telegram_owner": str(owner or ""),
                    "bot_enabled": "1",
                }
            )
            self.error = ""
            self.jobs = [
                asyncio.create_task(self.poll()),
                asyncio.create_task(self.deliver()),
            ]
            self.coordinator.changed()
        return self.status()

    async def stop(self):
        for job in self.jobs:
            job.cancel()
        await asyncio.gather(*self.jobs, return_exceptions=True)
        self.jobs.clear()
        self.sent_approvals.clear()
        self.token = self.password = ""

    async def poll(self):
        while True:
            try:
                updates = await self.api(
                    "getUpdates",
                    {
                        "offset": self.store.offset(self.bot),
                        "timeout": 25,
                        "allowed_updates": ["message", "callback_query"],
                    },
                )
                for update in updates:
                    if await self.model_command(update):
                        continue
                    old = self.store.current()
                    if "callback_query" in update and update[
                        "update_id"
                    ] >= self.store.offset(self.bot):
                        cb = update["callback_query"]
                        uid = cb.get("from", {}).get("id")
                        target = cb.get("message", {}).get("chat", {})
                        if (
                            target.get("type") == "private"
                            and target.get("id") == uid
                            and str(uid) == self.store.setting("telegram_owner")
                            and self.store.allowed(self.bot, uid)
                        ):
                            action, _, ident = cb.get("data", "").partition(":")
                            if action in ("accept", "decline"):
                                try:
                                    self.coordinator.decide(ident, action)
                                except ValueError:
                                    pass
                        try:
                            await self.api(
                                "answerCallbackQuery", {"callback_query_id": cb["id"]}
                            )
                        except BotError:
                            pass
                    self.store.telegram_update(self.bot, update, self.password)
                    if old["id"] != self.store.current()["id"]:
                        await self.coordinator.after_clean(old)
                    self.coordinator.wake()
                self.error = ""
            except BotError as exc:
                self.error = str(exc)
                self.coordinator.changed()
                await asyncio.sleep(max(3, exc.retry_after))

    async def model_command(self, update):
        msg = update.get("message", {})
        text = msg.get("text", "").strip()
        command = text.split(maxsplit=1)[0].lower() if text else ""
        if command not in (
            "/models",
            "/models@" + self.store.setting("bot_username").lower(),
        ):
            return False
        sender = msg.get("from", {})
        uid = sender.get("id")
        target = msg.get("chat", {})
        if (
            not isinstance(uid, int)
            or sender.get("is_bot")
            or target.get("type") != "private"
            or target.get("id") != uid
            or not self.store.allowed(self.bot, uid)
        ):
            return False
        sequence = update["update_id"]
        if sequence < self.store.offset(self.bot):
            return True
        if self.store.is_coordinator() and str(uid) == self.store.setting(
            "telegram_owner"
        ):
            try:
                await self.coordinator.chat_models.load()
                reply = self.coordinator.models.telegram(text)
            except KeyError:
                reply = "Модель или расписание не найдены."
            except ValueError as exc:
                reply = str(exc)
        else:
            reply = OWNER_ONLY
        # Mutations are idempotent. Persist the private reply and polling cursor together.
        with self.store.db:
            self.store._delivery(self.bot, uid, reply)
            self.store.db.execute(
                "INSERT OR REPLACE INTO telegram_cursor VALUES(?,?)",
                (self.bot, sequence + 1),
            )
        return True

    async def approvals(self):
        owner = self.store.setting("telegram_owner")
        if not owner or not self.store.allowed(self.bot, int(owner)):
            return
        self.sent_approvals.intersection_update(self.coordinator.approvals)
        for ident, record in list(self.coordinator.approvals.items()):
            if ident in self.sent_approvals:
                continue
            self.sent_approvals.add(ident)
            details = record["public"]["details"]
            text = (
                details.get("command")
                or details.get("reason")
                or json.dumps(details, ensure_ascii=False)
            )
            try:
                await self.api(
                    "sendMessage",
                    {
                        "chat_id": int(owner),
                        "text": "Мне нужно подтверждение:\n" + str(text)[:1950],
                        "reply_markup": {
                            "inline_keyboard": [
                                [
                                    {
                                        "text": "Разрешить",
                                        "callback_data": "accept:" + ident,
                                    },
                                    {
                                        "text": "Отклонить",
                                        "callback_data": "decline:" + ident,
                                    },
                                ]
                            ]
                        },
                    },
                )
            except BotError as exc:
                self.error = str(exc)

    async def deliver(self):
        while True:
            await self.approvals()
            row = self.store.next_delivery(self.bot)
            if not row:
                await asyncio.sleep(0.5)
                continue
            try:
                payload = {"chat_id": row["uid"], "text": row["body"]}
                if row["answer_seq"] is not None:
                    payload["reply_markup"] = {
                        "inline_keyboard": [
                            [
                                {
                                    "text": "Что я вспомнила?",
                                    "callback_data": f"recall:{row['answer_seq']}",
                                }
                            ]
                        ]
                    }
                await self.api("sendMessage", payload)
            except asyncio.CancelledError:
                self.store.delivery_status(row["id"], "uncertain")
                raise
            except BotError as exc:
                if exc.code == 429:
                    self.store.delivery_status(
                        row["id"], "pending", max(1, exc.retry_after)
                    )
                else:
                    self.store.delivery_status(
                        row["id"],
                        "uncertain" if exc.code == 0 or exc.code >= 500 else "failed",
                    )
                self.error = str(exc)
            else:
                self.store.delivery_status(row["id"], "sent")

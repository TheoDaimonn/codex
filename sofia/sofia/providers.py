"""Owner-managed endpoints and the loopback transport used by native Codex."""

import asyncio
import hashlib
import json
import secrets
import ssl
import time
from urllib.parse import quote, urlsplit
from uuid import uuid4

import aiohttp
import keyring
import truststore
from aiohttp import web

from .adapters import Translation, chat_request, functions, gemini_request, sse
from .antigravity import GoogleSubscription

OPENAI_PROTOCOLS = ("responses", "chat")
MODEL_ID_LIMIT = 163
CATALOG_LIMIT = 2 * 1024 * 1024


def profile_field(data, name, limit):
    value = data.get(name, "")
    if (
        not isinstance(value, str)
        or len(value) > limit
        or any(ord(c) < 32 for c in value)
    ):
        raise ValueError("Проверьте поля профиля модели.")
    return value.strip()


class Providers:
    def __init__(self, store, vault=keyring):
        self.store = store
        self.db = store.db
        self.vault = vault
        self.service = (
            "sofia/models/"
            + hashlib.sha256(str(store.path.resolve()).encode()).hexdigest()[:20]
        )
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS providers(id TEXT PRIMARY KEY,label TEXT NOT NULL,kind TEXT NOT NULL,base TEXT NOT NULL,
            model TEXT NOT NULL,secret TEXT NOT NULL,pool TEXT NOT NULL,version INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS provider_windows(profile TEXT,unit TEXT,capacity INTEGER,remaining INTEGER,reset TEXT,stamp REAL,
            PRIMARY KEY(profile,unit));
        CREATE TABLE IF NOT EXISTS gemini_signatures(call_id TEXT PRIMARY KEY,signature TEXT NOT NULL);
        """)
        if "pending" not in {
            r[1] for r in self.db.execute("PRAGMA table_info(providers)")
        }:
            self.db.execute(
                "ALTER TABLE providers ADD COLUMN pending INTEGER NOT NULL DEFAULT 0"
            )
        self.google = GoogleSubscription(self)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS google_models(profile TEXT PRIMARY KEY,levels TEXT,default_level TEXT)"
        )
        self.runner = None
        self.http = None
        self.endpoint = None
        self.path = "/" + secrets.token_urlsafe(32) + "/v1"
        self.last_usage = {}

    async def open(self, models_mcp=None):
        self.http = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(
                ssl=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ),
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=180),
        )
        app = web.Application(client_max_size=24 * 1024 * 1024)
        app.router.add_post(self.path + "/responses", self.forward)
        app.router.add_post(self.path + "/google-tools/{token}", self.google.mcp)
        if models_mcp:
            app.router.add_post(self.path + "/models-mcp", models_mcp)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.endpoint = f"http://127.0.0.1:{self.runner.addresses[0][1]}" + self.path

    async def close(self):
        if self.runner:
            await self.runner.cleanup()
        if self.http:
            await self.http.close()

    def profiles(self):
        return [
            dict(row)
            for row in self.db.execute(
                "SELECT id,label,kind,base,model,pool,version,pending FROM providers ORDER BY label,id"
            )
        ]

    def windows(self):
        return [
            dict(row)
            for row in self.db.execute(
                "SELECT * FROM provider_windows ORDER BY profile,unit"
            )
        ]

    def profile(self, ident):
        row = self.db.execute("SELECT * FROM providers WHERE id=?", (ident,)).fetchone()
        if not row:
            raise KeyError(ident)
        return dict(row)

    @staticmethod
    def endpoint_fields(data):
        kind = data.get("kind")
        base = profile_field(data, "base", 2048).rstrip("/")
        if kind == "gemini" and not base:
            base = "https://generativelanguage.googleapis.com/v1beta"
        target = urlsplit(base)
        if (
            kind not in (*OPENAI_PROTOCOLS, "gemini")
            or target.scheme not in ("https", "http")
            or not target.hostname
            or target.username
            or target.password
            or target.query
            or target.fragment
        ):
            raise ValueError("Проверьте протокол и базовый URL API.")
        if target.scheme == "http" and target.hostname not in (
            "localhost",
            "127.0.0.1",
            "::1",
        ):
            raise ValueError("Для удалённого API с ключом используйте HTTPS.")
        return kind, base

    @classmethod
    def fields(cls, data):
        kind, base = cls.endpoint_fields(data)
        model = profile_field(data, "model", MODEL_ID_LIMIT)
        label = profile_field(data, "label", 200)
        if not (label and model):
            raise ValueError("Укажите название подключения и модель.")
        return kind, base, model, label

    async def read_key(self, row):
        if not row["secret"]:
            return ""
        try:
            key = await asyncio.to_thread(
                self.vault.get_password, self.service, row["secret"]
            )
        except keyring.errors.KeyringError:
            raise ValueError("Системное хранилище ключей недоступно.") from None
        if not key:
            raise ValueError("Ключ этого профиля недоступен.")
        return key

    async def discover(self, data):
        kind, base = self.endpoint_fields(data)
        if kind not in OPENAI_PROTOCOLS:
            raise ValueError("Каталог доступен для протоколов OpenAI.")
        key = profile_field(data, "key", 8192)
        if not key and data.get("id"):
            saved = self.profile(data["id"])
            if saved["version"] != data.get("version"):
                raise ValueError("Подключение изменилось. Обнови список.")
            if saved["base"] == base and saved["kind"] in OPENAI_PROTOCOLS:
                key = await self.read_key(saved)

        headers = {"Accept": "application/json"}
        if key:
            headers["Authorization"] = "Bearer " + key
        try:
            async with self.http.get(
                base + "/models",
                headers=headers,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status in (401, 403):
                    raise ValueError(
                        "Сервер отклонил доступ к /models. Проверь API-ключ."
                    )
                if response.status != 200:
                    raise ValueError(
                        f"Сервер вернул HTTP {response.status} для /models."
                    )
                body = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    body.extend(chunk)
                    if len(body) > CATALOG_LIMIT:
                        raise ValueError("Ответ /models слишком большой.")
        except aiohttp.ClientConnectorCertificateError:
            raise ValueError(
                "Система не доверяет TLS-сертификату API. Проверьте адрес и сертификаты в настройках ОС."
            ) from None
        except (aiohttp.ClientError, TimeoutError):
            raise ValueError(
                "Не удалось получить список моделей с этого адреса."
            ) from None
        try:
            catalog = json.loads(body)
        except (ValueError, RecursionError):
            raise ValueError("Сервер вернул некорректный JSON для /models.") from None
        match catalog:
            case {"data": list(items)}:
                pass
            case _:
                raise ValueError(
                    "В ответе /models ожидается список моделей в поле data."
                )
        ids = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            model = item.get("id")
            if (
                isinstance(model, str)
                and 0 < len(model) <= MODEL_ID_LIMIT
                and model == model.strip()
                and model.isprintable()
            ):
                ids[model] = None
        return list(ids)

    async def save(self, data):
        kind, base, model, label = self.fields(data)
        ident = data.get("id") or str(uuid4())
        prev = self.profile(ident) if data.get("id") else None
        version = prev["version"] if prev else 0
        if prev and version != data.get("version"):
            raise ValueError("Профиль изменился.")
        key = profile_field(data, "key", 8192)
        if prev and prev["pending"] and not key and data.get("keyless") is not True:
            raise ValueError("Введите API-ключ или подтвердите работу без ключа.")
        reference = prev["secret"] if prev and prev["base"] == base else ""
        if prev and prev["base"] != base and prev["secret"] and not key:
            raise ValueError("Для нового адреса введите ключ заново.")
        if key:
            reference = str(uuid4())
            try:
                await asyncio.to_thread(
                    self.vault.set_password, self.service, reference, key
                )
            except keyring.errors.KeyringError:
                raise ValueError("Системное хранилище ключей недоступно.") from None
        pool = data.get("pool", "").strip() or ident
        with self.db:
            if prev:
                count = self.db.execute(
                    "UPDATE providers SET label=?,kind=?,base=?,model=?,secret=?,pool=?,pending=0,version=version+1 WHERE id=? AND version=?",
                    (label, kind, base, model, reference, pool, ident, version),
                ).rowcount
                if count != 1:
                    raise ValueError("Профиль изменился.")
                if key and prev["secret"] and prev["base"] == base:
                    self.db.execute(
                        "UPDATE providers SET secret=?,version=version+1 WHERE secret=? AND base=?",
                        (reference, prev["secret"], base),
                    )
            else:
                self.db.execute(
                    "INSERT INTO providers(id,label,kind,base,model,secret,pool,version) VALUES(?,?,?,?,?,?,?,1)",
                    (ident, label, kind, base, model, reference, pool),
                )
            self.db.execute(
                "INSERT OR REPLACE INTO routes(profile,model,pool) VALUES('sofia',?,?)",
                (self.alias(ident, model), pool),
            )
            if prev and prev["model"] != model:
                old_alias = self.alias(ident, prev["model"])
                new_alias = self.alias(ident, model)
                self.db.execute(
                    "DELETE FROM routes WHERE profile='sofia' AND model=?",
                    (old_alias,),
                )
                self.db.execute(
                    "UPDATE settings SET value=? WHERE key='cron_model' AND value=?",
                    (new_alias, old_alias),
                )
                self.db.execute(
                    "UPDATE schedules SET model=?,version=version+1,updated=? WHERE model=? AND state!='deleted'",
                    (new_alias, time.time(), old_alias),
                )
        return {"id": ident, "version": version + 1}

    def add_model(self, args):
        source_id = args.get("source_id")
        if source_id:
            source = self.profile(source_id)
            if source["pending"] or "base" in args or "kind" in args:
                raise ValueError(
                    "Для готового подключения укажите его ID и модель. Адрес и протокол наследуются."
                )
            kind, base, model, label = self.fields(
                {
                    **source,
                    "model": args["model"],
                    "label": args.get("label") or args["model"],
                }
            )
            secret, pool, pending = source["secret"], source["pool"], 0
        else:
            kind, base, model, label = self.fields(
                {**args, "label": args.get("label") or args["model"]}
            )
            secret, pool, pending = "", "", 1
        with self.db:
            if source_id:
                found = self.db.execute(
                    "SELECT id FROM providers WHERE kind=? AND base=? AND model=? AND secret=? AND pool=? AND pending=0 ORDER BY id LIMIT 1",
                    (kind, base, model, secret, pool),
                ).fetchone()
            else:
                found = self.db.execute(
                    "SELECT id FROM providers WHERE kind=? AND base=? AND model=? AND label=? ORDER BY pending,id LIMIT 1",
                    (kind, base, model, label),
                ).fetchone()
            if found:
                return found["id"]
            ident = str(uuid4())
            self.db.execute(
                "INSERT INTO providers(id,label,kind,base,model,secret,pool,version,pending) VALUES(?,?,?,?,?,?,?,1,?)",
                (ident, label, kind, base, model, secret, pool or ident, pending),
            )
            if not pending:
                self.db.execute(
                    "INSERT INTO routes VALUES('sofia',?,?)",
                    (self.alias(ident, model), pool),
                )
        return ident

    async def remove(self, ident, version):
        row = self.profile(ident)
        if row["version"] != version:
            raise ValueError("Подключение изменилось. Обнови список.")
        alias = self.alias(ident, row["model"])
        with self.db:
            self.db.execute("DELETE FROM google_models WHERE profile=?", (ident,))
            self.db.execute(
                "DELETE FROM settings WHERE key=?", ("google_effort:" + ident,)
            )
            self.db.execute("DELETE FROM provider_windows WHERE profile=?", (ident,))
            self.db.execute(
                "DELETE FROM routes WHERE profile='sofia' AND model=?", (alias,)
            )
            self.db.execute(
                "UPDATE schedules SET model='',version=version+1 WHERE model=?",
                (alias,),
            )
            self.db.execute(
                "UPDATE settings SET value='' WHERE (key='cron_model' AND value=?) OR (key='active_provider' AND value=?)",
                (alias, ident),
            )
            self.db.execute("DELETE FROM providers WHERE id=?", (ident,))
        self.last_usage.pop(ident, None)
        if (
            row["secret"]
            and not self.db.execute(
                "SELECT 1 FROM providers WHERE secret=?", (row["secret"],)
            ).fetchone()
        ):
            try:
                await asyncio.to_thread(
                    self.vault.delete_password, self.service, row["secret"]
                )
            except keyring.errors.PasswordDeleteError:
                pass

    def select(self, ident):
        if ident and self.profile(ident)["pending"]:
            raise ValueError(
                "Завершите подключение в разделе «Подключения» на компьютере координатора."
            )
        self.store.settings({"active_provider": ident})

    @staticmethod
    def alias(ident, model):
        return ident + "/" + model

    def choice(self):
        ident = self.store.setting("active_provider")
        if not ident:
            return {}
        row = self.profile(ident)
        return {"modelProvider": "sofia", "model": self.alias(ident, row["model"])}

    def observe(self, row, headers, status):
        windows = []
        with self.db:
            for unit in ("tokens", "requests"):
                total = headers.get("x-ratelimit-limit-" + unit)
                remaining = headers.get("x-ratelimit-remaining-" + unit)
                if (
                    (total or "").isdigit()
                    and (remaining or "").isdigit()
                    and int(total) > 0
                ):
                    reset = headers.get("x-ratelimit-reset-" + unit)
                    self.db.execute(
                        "INSERT OR REPLACE INTO provider_windows VALUES(?,?,?,?,?,?)",
                        (
                            row["id"],
                            unit,
                            int(total),
                            int(remaining),
                            reset,
                            time.time(),
                        ),
                    )
                    windows.append(100 * (1 - int(remaining) / int(total)))
        if windows:
            self.store.routing.observe(
                row["pool"], {"primary": {"usedPercent": max(windows)}}
            )
        if status == 429:
            retry = headers.get("Retry-After", "")
            delay = int(retry) if retry.isdigit() else 60
            self.store.routing.observe(
                row["pool"],
                {
                    "primary": {
                        "usedPercent": 100,
                        "resetsAt": time.time() + max(1, delay),
                    }
                },
            )

    async def forward(self, request):
        try:
            payload = await request.json()
            ident, model = payload["model"].split("/", 1)
            row = self.profile(ident)
            if row["pending"] or model != row["model"]:
                raise ValueError("Модель отсутствует в профиле.")
            key = await self.read_key(row)
        except (ValueError, TypeError, KeyError, keyring.errors.KeyringError) as exc:
            return web.json_response({"error": {"message": str(exc)}}, status=400)
        headers = {"Accept": "text/event-stream"}
        if row["kind"] == "antigravity":
            return await self.google.forward(request, row, payload)
        if key and row["kind"] == "gemini":
            headers["x-goog-api-key"] = key
        elif key:
            headers["Authorization"] = "Bearer " + key
        try:
            if row["kind"] == "responses":
                upstream = {**payload, "model": model}
                url = row["base"] + "/responses"
            else:
                tools = functions(payload)
                chat = chat_request(payload, model, tools)
                if row["kind"] == "gemini":

                    def signature(key):
                        r = self.db.execute(
                            "SELECT signature FROM gemini_signatures WHERE call_id=?",
                            (key,),
                        ).fetchone()
                        return r[0] if r else None

                    upstream = gemini_request(chat, tools, signature)
                    url = (
                        row["base"]
                        + "/models/"
                        + quote(model.removeprefix("models/"), safe="")
                        + ":streamGenerateContent?alt=sse"
                    )
                else:
                    upstream = chat
                    url = row["base"] + "/chat/completions"
            async with self.http.post(
                url, headers=headers, json=upstream, allow_redirects=False
            ) as response:
                self.observe(row, response.headers, response.status)
                if response.status != 200:
                    return web.json_response(
                        {
                            "error": {
                                "message": f"{row['label']}: HTTP {response.status}",
                                "type": "provider_error",
                            }
                        },
                        status=response.status if response.status >= 400 else 502,
                    )
                stream = web.StreamResponse(
                    headers={
                        "Content-Type": "text/event-stream",
                        "Cache-Control": "no-store",
                    }
                )
                await stream.prepare(request)
                if row["kind"] == "responses":
                    async for part in response.content.iter_any():
                        await stream.write(part)
                else:
                    translated = Translation(tools)

                    async def emit(event):
                        await stream.write(
                            (
                                "data: "
                                + json.dumps(event, ensure_ascii=False)
                                + "\n\n"
                            ).encode()
                        )

                    await emit(
                        {
                            "type": "response.created",
                            "response": {"id": translated.rid, "status": "in_progress"},
                        }
                    )
                    try:
                        async for raw in sse(response.content):
                            for event in translated.chunk(row["kind"], raw):
                                await emit(event)
                        finished = translated.finish()
                        with self.db:
                            self.db.executemany(
                                "INSERT OR REPLACE INTO gemini_signatures VALUES(?,?)",
                                translated.signatures.items(),
                            )
                        for event in finished:
                            await emit(event)
                        self.last_usage[row["id"]] = translated.usage
                    except (
                        TypeError,
                        ValueError,
                        KeyError,
                        aiohttp.ClientError,
                        TimeoutError,
                    ) as exc:
                        await emit(
                            {
                                "type": "response.failed",
                                "response": {
                                    "id": translated.rid,
                                    "status": "failed",
                                    "error": {
                                        "code": "provider_error",
                                        "message": str(exc)[:350],
                                    },
                                },
                            }
                        )
                await stream.write_eof()
                return stream
        except (
            aiohttp.ClientError,
            TimeoutError,
            KeyError,
            ValueError,
            TypeError,
        ) as exc:
            return web.json_response(
                {
                    "error": {
                        "message": f"Ошибка подключения {row['label']}: {type(exc).__name__}"
                    }
                },
                status=502,
            )

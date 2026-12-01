"""Owner-managed endpoints and the loopback transport used by native Codex."""

import asyncio
import hashlib
import json
import math
import re
import secrets
import time
from contextlib import AsyncExitStack
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlsplit
from uuid import uuid4

import aiohttp
import keyring
from aiohttp import web

from .adapters import Translation, chat_request, functions, gemini_request, sse
from .antigravity import GoogleSubscription
from .routing import QUOTA_FRESH_SECONDS

OPENAI_PROTOCOLS = ("responses", "chat")
MODEL_ID_LIMIT = 163
CATALOG_LIMIT = 2 * 1024 * 1024
ERROR_LIMIT = 16 * 1024


def reset_time(value, stamp):
    """Translate a provider duration, epoch or HTTP date to epoch seconds."""
    if not value:
        return None
    raw = value.strip()
    if re.fullmatch(r"\d+(?:\.\d+)?", raw):
        number = float(raw)
        if math.isfinite(number):
            if number >= 1_000_000_000_000:
                return number / 1000
            return number if number >= 1_000_000_000 else stamp + number
        return None
    units = {"d": 86400, "h": 3600, "m": 60, "s": 1, "ms": 0.001}
    pairs = re.findall(r"(\d+(?:\.\d+)?)(ms|[dhms])", raw.casefold())
    if pairs and "".join(number + unit for number, unit in pairs) == raw.casefold():
        seconds = sum(float(number) * units[unit] for number, unit in pairs)
        return stamp + seconds if math.isfinite(seconds) else None
    try:
        parsed = parsedate_to_datetime(raw)
        return parsed.timestamp() if parsed.tzinfo else None
    except (ValueError, OverflowError):
        return None


async def upstream_error(response, key):
    try:
        async with asyncio.timeout(3):
            try:
                body = await response.content.readexactly(ERROR_LIMIT)
            except asyncio.IncompleteReadError as exc:
                body = exc.partial
        data = json.loads(body)
    except (ValueError, RecursionError, aiohttp.ClientError, TimeoutError):
        return "", ""
    if not isinstance(data, dict):
        return "", ""
    error = data.get("error", data)
    if isinstance(error, str):
        error = {"message": error}
    if not isinstance(error, dict):
        return "", ""
    code = error.get("code") or error.get("type") or error.get("status")
    message = error.get("message") or error.get("detail") or error.get("title")
    if not isinstance(message, str):
        message = ""
    if key:
        message = message.replace(key, "[ключ скрыт]")
    message = re.sub(r"(?i)\bbearer\s+[^\s,;]+", "Bearer [ключ скрыт]", message)
    message = " ".join(message.split())[:400]
    return code if isinstance(code, str) else "", message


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
        columns = {r[1] for r in self.db.execute("PRAGMA table_info(providers)")}
        if "pending" not in columns:
            self.db.execute(
                "ALTER TABLE providers ADD COLUMN pending INTEGER NOT NULL DEFAULT 0"
            )
        if "connection" not in columns:
            self.db.execute(
                "ALTER TABLE providers ADD COLUMN connection TEXT NOT NULL DEFAULT ''"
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
        self.chat_fallback = {}

    async def open(self, models_mcp=None):
        self.http = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(ssl=False),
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
                "SELECT id,label,kind,base,model,pool,version,pending,connection FROM providers ORDER BY label,id"
            )
        ]

    def windows(self):
        return [
            dict(row)
            for row in self.db.execute(
                "SELECT * FROM provider_windows ORDER BY profile,unit"
            )
        ]

    def pool_windows(self, *, now, pool=None):
        query = """
            WITH snapshots AS (
                SELECT p.pool,w.unit,w.capacity,w.remaining,w.reset,w.stamp,
                    ROW_NUMBER() OVER (PARTITION BY p.pool,w.unit ORDER BY w.stamp DESC,w.profile) AS rank
                FROM provider_windows w JOIN providers p ON p.id=w.profile
                WHERE p.pending=0 AND (? IS NULL OR p.pool=?)
                    AND w.capacity>0 AND w.remaining BETWEEN 0 AND w.capacity
            )
            SELECT pool,unit,capacity,remaining,reset,stamp FROM snapshots WHERE rank=1 ORDER BY pool,unit
        """
        for stored in self.db.execute(query, (pool, pool)):
            window = dict(stored)
            reset = reset_time(window.pop("reset"), window["stamp"])
            fresh = now - window["stamp"] <= QUOTA_FRESH_SECONDS and (
                reset is None or reset > now
            )
            yield {**window, "reset_at": reset, "fresh": fresh}

    def quotas(self, now=None):
        now = time.time() if now is None else now
        pools = {}
        for source in self.db.execute(
            """SELECT q.pool,q.reset FROM quota_pools q
            WHERE q.remaining=0 AND q.reset>? AND EXISTS(
                SELECT 1 FROM providers p WHERE p.pool=q.pool AND p.pending=0
            )""",
            (now,),
        ):
            pools[source["pool"]] = {"limited_until": source["reset"], "windows": []}
        for window in self.pool_windows(now=now):
            pool = window.pop("pool")
            pools.setdefault(pool, {"limited_until": None, "windows": []})[
                "windows"
            ].append(window)
        return pools

    def profile(self, ident):
        row = self.db.execute("SELECT * FROM providers WHERE id=?", (ident,)).fetchone()
        if not row:
            raise KeyError(ident)
        return dict(row)

    def connection_profiles(self, row):
        connection = row["connection"] or row["id"]
        return [
            dict(member)
            for member in self.db.execute(
                "SELECT * FROM providers WHERE id=? OR connection=? ORDER BY id",
                (connection, connection),
            )
        ]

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
        if "models" in data:
            return await self.save_connection(data)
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
                self.rename_model_route(ident, prev["model"], model)
        return {"id": ident, "version": version + 1}

    def rename_model_route(self, ident, old_model, model):
        old_alias, new_alias = self.alias(ident, old_model), self.alias(ident, model)
        self.db.execute(
            "DELETE FROM routes WHERE profile='sofia' AND model=?", (old_alias,)
        )
        self.db.execute(
            "UPDATE settings SET value=? WHERE key='cron_model' AND value=?",
            (new_alias, old_alias),
        )
        self.db.execute(
            "UPDATE schedules SET model=?,version=version+1,updated=? WHERE model=? AND state!='deleted'",
            (new_alias, time.time(), old_alias),
        )

    async def save_connection(self, data):
        submitted = data["models"]
        if not isinstance(submitted, list) or not submitted:
            raise ValueError("Выберите хотя бы одну модель.")
        models = dict.fromkeys(
            profile_field({"model": model}, "model", MODEL_ID_LIMIT)
            for model in submitted
        )
        if "" in models:
            raise ValueError("Введите непустой ID модели.")
        kind, base, _, label = self.fields({**data, "model": next(iter(models))})
        prev = self.profile(data["id"]) if data.get("id") else None
        if prev and (
            prev["version"] != data.get("version") or prev["kind"] == "antigravity"
        ):
            raise ValueError("Подключение изменилось. Обнови список.")
        old_rows = self.connection_profiles(prev) if prev else []
        connection = (prev["connection"] or prev["id"]) if prev else str(uuid4())
        default_pool = prev["pool"] if prev else connection
        pool = profile_field({"pool": default_pool, **data}, "pool", 200) or connection
        key = profile_field(data, "key", 8192)
        if prev and prev["pending"] and not key and data.get("keyless") is not True:
            raise ValueError("Введите API-ключ или подтвердите работу без ключа.")
        if prev and prev["base"] != base and prev["secret"] and not key:
            raise ValueError("Для нового адреса введите ключ заново.")
        reference = prev["secret"] if prev and prev["base"] == base else ""
        if key:
            reference = str(uuid4())
            try:
                await asyncio.to_thread(
                    self.vault.set_password, self.service, reference, key
                )
            except keyring.errors.KeyringError:
                raise ValueError("Системное хранилище ключей недоступно.") from None
        saved = {}
        try:
            with self.db:
                if (
                    prev
                    and self.connection_profiles(self.profile(prev["id"])) != old_rows
                ):
                    raise ValueError("Подключение изменилось. Обнови список.")
                by_model = {row["model"]: row for row in old_rows}
                if key and prev and prev["secret"] and prev["base"] == base:
                    self.db.execute(
                        "UPDATE providers SET secret=?,version=version+1 WHERE secret=? AND base=?",
                        (reference, prev["secret"], base),
                    )
                for model in models:
                    old = by_model.pop(model, None)
                    if (
                        not saved
                        and prev
                        and prev["pending"]
                        and prev["model"] not in models
                    ):
                        old = by_model.pop(prev["model"])
                        self.rename_model_route(old["id"], old["model"], model)
                    ident = old["id"] if old else str(uuid4())
                    if not old_rows and not saved:
                        ident = connection
                    version = 1 + (old["version"] if old else 0)
                    self.db.execute(
                        """INSERT INTO providers(id,label,kind,base,model,secret,pool,version,pending,connection)
                           VALUES(?,?,?,?,?,?,?,?,0,?)
                           ON CONFLICT(id) DO UPDATE SET label=excluded.label,kind=excluded.kind,base=excluded.base,model=excluded.model,
                           secret=excluded.secret,pool=excluded.pool,version=excluded.version,pending=0,connection=excluded.connection""",
                        (
                            ident,
                            label,
                            kind,
                            base,
                            model,
                            reference,
                            pool,
                            version,
                            connection,
                        ),
                    )
                    self.db.execute(
                        "INSERT OR REPLACE INTO routes(profile,model,pool) VALUES('sofia',?,?)",
                        (self.alias(ident, model), pool),
                    )
                    saved[model] = {"id": ident, "version": version}
                for removed in by_model.values():
                    self.delete_profile(removed)
        except Exception:
            if key:
                await self.release_key(reference)
            raise
        for removed in by_model.values():
            self.last_usage.pop(removed["id"], None)
            self.chat_fallback.pop(removed["id"], None)
        for secret in {row["secret"] for row in old_rows} - {reference}:
            await self.release_key(secret)
        return {"models": saved}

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
                    "label": (
                        source["label"] if source["connection"] else args.get("label")
                    )
                    or args["model"],
                }
            )
            secret, pool, pending = source["secret"], source["pool"], 0
            connection = source["connection"]
        else:
            kind, base, model, label = self.fields(
                {**args, "label": args.get("label") or args["model"]}
            )
            secret, pool, pending, connection = "", "", 1, ""
        with self.db:
            if source_id:
                found = self.db.execute(
                    "SELECT id FROM providers WHERE kind=? AND base=? AND model=? AND secret=? AND pool=? AND connection=? AND pending=0 ORDER BY id LIMIT 1",
                    (kind, base, model, secret, pool, connection),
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
                "INSERT INTO providers(id,label,kind,base,model,secret,pool,version,pending,connection) VALUES(?,?,?,?,?,?,?,1,?,?)",
                (
                    ident,
                    label,
                    kind,
                    base,
                    model,
                    secret,
                    pool or ident,
                    pending,
                    connection,
                ),
            )
            if connection:
                self.db.execute(
                    "UPDATE providers SET version=version+1 WHERE connection=? AND id!=?",
                    (connection, ident),
                )
            if not pending:
                self.db.execute(
                    "INSERT INTO routes VALUES('sofia',?,?)",
                    (self.alias(ident, model), pool),
                )
        return ident

    async def remove(self, ident, version, *, connection=False):
        row = self.profile(ident)
        if row["version"] != version:
            raise ValueError("Подключение изменилось. Обнови список.")
        members = self.connection_profiles(row) if connection else [row]
        with self.db:
            for member in members:
                self.delete_profile(member)
            if not connection and row["connection"]:
                self.db.execute(
                    "UPDATE providers SET version=version+1 WHERE connection=?",
                    (row["connection"],),
                )
        for member in members:
            self.last_usage.pop(member["id"], None)
            self.chat_fallback.pop(member["id"], None)
        for secret in {member["secret"] for member in members}:
            await self.release_key(secret)

    def delete_profile(self, row):
        ident = row["id"]
        alias = self.alias(ident, row["model"])
        self.db.execute("DELETE FROM google_models WHERE profile=?", (ident,))
        self.db.execute("DELETE FROM settings WHERE key=?", ("google_effort:" + ident,))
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

    async def release_key(self, reference):
        if (
            reference
            and not self.db.execute(
                "SELECT 1 FROM providers WHERE secret=?", (reference,)
            ).fetchone()
        ):
            try:
                await asyncio.to_thread(
                    self.vault.delete_password, self.service, reference
                )
            except keyring.errors.KeyringError:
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
        now = time.time()
        observed = False
        with self.db:
            for unit in ("tokens", "requests"):
                try:
                    total = int(headers.get("x-ratelimit-limit-" + unit, ""))
                    remaining = int(headers.get("x-ratelimit-remaining-" + unit, ""))
                except ValueError:
                    continue
                if 0 <= remaining <= total < 2**63 and total > 0:
                    reset = headers.get("x-ratelimit-reset-" + unit)
                    self.db.execute(
                        "INSERT OR REPLACE INTO provider_windows VALUES(?,?,?,?,?,?)",
                        (
                            row["id"],
                            unit,
                            total,
                            remaining,
                            reset,
                            now,
                        ),
                    )
                    observed = True
        if status == 429:
            retry_at = reset_time(headers.get("Retry-After"), now)
            self.store.routing.observe(
                row["pool"],
                {
                    "primary": {
                        "usedPercent": 100,
                        "resetsAt": max(now + 1, retry_at or now + 60),
                    }
                },
                now=now,
            )
        elif observed:
            windows = [
                {
                    "usedPercent": 100 * (1 - w["remaining"] / w["capacity"]),
                    "resetsAt": w["reset_at"],
                }
                for w in self.pool_windows(now=now, pool=row["pool"])
                if w["fresh"]
            ]
            self.store.routing.observe(
                row["pool"], dict(zip(("primary", "secondary"), windows)), now=now
            )

    def upstream_request(self, kind, base, model, payload):
        if kind == "responses":
            return base + "/responses", {**payload, "model": model}, {}
        tools = functions(payload)
        chat = chat_request(payload, model, tools)
        if kind == "chat":
            return base + "/chat/completions", chat, tools

        def signature(key):
            row = self.db.execute(
                "SELECT signature FROM gemini_signatures WHERE call_id=?", (key,)
            ).fetchone()
            return row[0] if row else None

        name = quote(model.removeprefix("models/"), safe="")
        return (
            base + "/models/" + name + ":streamGenerateContent?alt=sse",
            gemini_request(chat, tools, signature),
            tools,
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
        kind = row["kind"]
        revision = (row["base"], model, row["version"])
        if kind == "responses" and self.chat_fallback.get(ident) == revision:
            kind = "chat"
        try:
            async with AsyncExitStack() as stack:
                tried_responses = kind == "responses"
                while True:
                    url, upstream, tools = self.upstream_request(
                        kind, row["base"], model, payload
                    )
                    response = await stack.enter_async_context(
                        self.http.post(
                            url, headers=headers, json=upstream, allow_redirects=False
                        )
                    )
                    self.observe(row, response.headers, response.status)
                    if response.status == 200:
                        if tried_responses and kind == "chat":
                            self.chat_fallback[ident] = revision
                        break
                    code, reason = await upstream_error(response, key)
                    if (
                        kind == "responses"
                        and response.status == 400
                        and code == "model_operation_not_supported"
                    ):
                        response.release()
                        kind = "chat"
                        continue
                    message = f"{row['label']}: HTTP {response.status} · {kind}"
                    if reason:
                        message += " · " + reason
                    return web.json_response(
                        {"error": {"message": message, "type": "provider_error"}},
                        status=response.status if response.status >= 400 else 502,
                    )
                stream = web.StreamResponse(
                    headers={
                        "Content-Type": "text/event-stream",
                        "Cache-Control": "no-store",
                    }
                )
                await stream.prepare(request)
                if kind == "responses":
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
                            for event in translated.chunk(kind, raw):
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

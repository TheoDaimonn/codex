"""Encrypted, immutable owner snapshots and incremental changes in Drive appDataFolder."""

import asyncio
import base64
import hashlib
import json
import os
import time
import zlib
from uuid import uuid4

import aiohttp
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .identity import b64url
from .replica import Replica, encode

API = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
MAX_PLAIN = 96 * 1024 * 1024


def unpack_key(text):
    try:
        key = base64.b64decode(text.strip() + "=", altchars=b"-_", validate=True)
    except (ValueError, TypeError):
        raise ValueError(
            "Код восстановления должен содержать 32 байта в base64url."
        ) from None
    if len(key) != 32:
        raise ValueError("Неполный код восстановления.")
    return key


def seal(packet, key, owner):
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(
        nonce, zlib.compress(encode(packet).encode()), ("sofia/1/" + owner).encode()
    )


def unseal(data, key, owner):
    try:
        packed = AESGCM(key).decrypt(
            data[:12], data[12:], ("sofia/1/" + owner).encode()
        )
        decoder = zlib.decompressobj()
        raw = decoder.decompress(packed, MAX_PLAIN + 1)
        if len(raw) > MAX_PLAIN or not decoder.eof or decoder.unused_data:
            raise ValueError("Размер или формат пакета синхронизации недопустим.")
        return json.loads(raw)
    except (InvalidTag, zlib.error):
        raise ValueError(
            "Код восстановления не открывает данные этого аккаунта."
        ) from None


class DriveTransport:
    def __init__(self, identity):
        self.identity = identity
        self.session = identity.session

    async def request(
        self,
        method,
        url,
        *,
        query=None,
        body=None,
        content_type=None,
        binary=False,
        ok_conflict=False,
    ):
        for attempt in range(2):
            token = await self.identity.bearer()
            headers = {"Authorization": "Bearer " + token}
            if content_type:
                headers["Content-Type"] = content_type
            try:
                async with self.session.request(
                    method,
                    url,
                    params=query,
                    data=body,
                    headers=headers,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=70),
                ) as response:
                    if response.status == 401 and not attempt:
                        self.identity.access = None
                        continue
                    if ok_conflict and response.status == 409:
                        return None
                    if response.status not in (200, 201):
                        raise ValueError(f"Google Drive вернул HTTP {response.status}.")
                    return await response.read() if binary else await response.json()
            except (aiohttp.ClientError, TimeoutError):
                raise ValueError("Не удалось связаться с Google Drive.") from None

    async def list(self):
        cursor = (await self.request("GET", API + "/changes/startPageToken"))[
            "startPageToken"
        ]
        files = []
        query = {
            "spaces": "appDataFolder",
            "q": "trashed = false and appProperties has { key='application' and value='sofia-v1' }",
            "pageSize": 1000,
            "fields": "nextPageToken,files(id,appProperties,size)",
        }
        while True:
            page = await self.request("GET", API + "/files", query=query)
            files.extend(page.get("files", []))
            if not page.get("nextPageToken"):
                break
            query["pageToken"] = page["nextPageToken"]
        # Catch writes that raced with the initial enumeration.
        while True:
            page = await self.request(
                "GET",
                API + "/changes",
                query={
                    "pageToken": cursor,
                    "spaces": "appDataFolder",
                    "fields": "nextPageToken,newStartPageToken,changes(removed,file(id,appProperties,trashed,size))",
                },
            )
            for change in page.get("changes", []):
                file = change.get("file") or {}
                if (
                    not change.get("removed")
                    and not file.get("trashed")
                    and (file.get("appProperties") or {}).get("application")
                    == "sofia-v1"
                ):
                    files.append(file)
            cursor = page.get("nextPageToken")
            if not cursor:
                break
        return sorted(
            {f["id"]: f for f in files}.values(),
            key=lambda f: (
                f["appProperties"].get("device", ""),
                int(f["appProperties"].get("to", 0)),
                f["id"],
            ),
        )

    async def reserve_id(self):
        return (
            await self.request(
                "GET",
                API + "/files/generateIds",
                query={"count": 1, "space": "appDataFolder"},
            )
        )["ids"][0]

    async def get(self, file):
        if int(file.get("size", 0)) > MAX_PLAIN + 50000:
            raise ValueError("Удалённый пакет слишком велик.")
        data = await self.request(
            "GET", API + "/files/" + file["id"], query={"alt": "media"}, binary=True
        )
        if hashlib.sha256(data).hexdigest() != file["appProperties"]["digest"]:
            raise ValueError("Контрольная сумма пакета не совпала.")
        return data

    async def put(self, remote_id, props, data):
        boundary = "sofia-" + uuid4().hex
        meta = {
            "id": remote_id,
            "name": f"sofia-{props['device']}-{props['to']}.bin",
            "parents": ["appDataFolder"],
            "appProperties": props,
        }
        body = (
            (
                f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
                + encode(meta)
                + f"\r\n--{boundary}\r\nContent-Type: application/octet-stream\r\n\r\n"
            ).encode()
            + data
            + f"\r\n--{boundary}--\r\n".encode()
        )
        response = await self.request(
            "POST",
            UPLOAD,
            query={"uploadType": "multipart", "fields": "id"},
            body=body,
            content_type="multipart/related; boundary=" + boundary,
            ok_conflict=True,
        )
        if response is None:
            present = await self.request(
                "GET", API + "/files/" + remote_id, query={"fields": "id,appProperties"}
            )
            if present.get("appProperties") != props:
                raise ValueError("ID загрузки в Drive уже занят другим пакетом.")


class DeviceSync:
    def __init__(self, coordinator, identity, transport=None):
        self.host = coordinator
        self.store = coordinator.store
        self.db = self.store.db
        self.identity = identity
        self.transport = transport or DriveTransport(identity)
        self.replica = Replica(self.store, coordinator.graph)
        self.guard = asyncio.Lock()
        self.error = ""
        self.worker = None
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS drive_seen(remote_id TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS drive_outbox(id TEXT PRIMARY KEY,properties TEXT NOT NULL,data BLOB NOT NULL);
        """)
        self.replica.recover()

    def status(self):
        return {
            **self.identity.status(),
            "sync_error": self.error,
            "device": self.replica.device,
            "primary": self.store.setting("primary_device"),
            "last_sync": self.store.setting("last_sync"),
            "enabled": self.store.setting("sync_enabled") == "1",
            "busy": self.guard.locked(),
            "conflicts": len(self.replica.conflicts()),
        }

    def open(self):
        self.worker = asyncio.create_task(self.background())

    async def close(self):
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)

    async def background(self):
        while True:
            await asyncio.sleep(45)
            if self.store.setting("sync_enabled") == "1" and not self.guard.locked():
                try:
                    await self.sync()
                except ValueError as exc:
                    self.error = str(exc)
                    self.host.changed()

    async def configure(self, key_text=None, first=False):
        owner = self.store.setting("owner_sub")
        if not owner:
            raise ValueError("Сначала войдите через Google.")
        async with self.guard:
            files = await self.transport.list()
            if key_text:
                key = unpack_key(key_text)
            elif first and not files:
                existing = await self.identity.secret("sync/" + owner)
                key = (
                    unpack_key(existing)
                    if existing
                    else AESGCM.generate_key(bit_length=256)
                )
            else:
                raise ValueError(
                    "Для подключения устройства введите код восстановления с первого устройства."
                )
            primary = self.replica.device
            if files:
                head = unseal(await self.transport.get(files[0]), key, owner)
                primary = head["primary"]
            await self.identity.secret("sync/" + owner, b64url(key))
            self.store.settings({"primary_device": primary, "sync_enabled": "1"})
        await self.sync()
        return self.status()

    async def sync(self):
        async with self.guard:
            owner = self.store.setting("owner_sub")
            primary = self.store.setting("primary_device")
            if not owner or self.store.setting("sync_enabled") != "1" or not primary:
                raise ValueError("Синхронизация ещё не подключена.")
            key = unpack_key(await self.identity.secret("sync/" + owner) or "")
            self.error = ""
            try:
                await self.transfer(owner, primary, key)
                self.store.settings({"last_sync": str(time.time())})
            except ValueError as exc:
                self.error = str(exc)
                raise
            finally:
                self.host.wake()
        return self.status()

    @staticmethod
    def required_chunks(packet):
        return {
            part
            for record in packet["records"]
            if record["bucket"] == "native_rollouts" and record["data"]
            for part in json.loads(record["data"]["chunks"])
        }

    async def upload_chunks(self, packet, key, owner):
        archive = self.host.archive
        objects = {}
        for sha in sorted(self.required_chunks(packet)):
            cached = self.db.execute("SELECT remote FROM cloud_chunks WHERE digest=?", (sha,)).fetchone()
            if cached:
                objects[sha] = json.loads(cached[0])
                continue
            pending = self.db.execute("SELECT remote,cipher FROM chunk_uploads WHERE digest=?", (sha,)).fetchone()
            if not pending:
                raw = await asyncio.to_thread(archive.chunk_path(sha).read_bytes)
                if hashlib.sha256(raw).hexdigest() != sha:
                    raise ValueError("Повреждён фрагмент для синхронизации.")
                nonce = os.urandom(12)
                cipher = nonce + AESGCM(key).encrypt(nonce, raw, ("sofia/blob/1/"+owner+"/"+sha).encode())
                remote = await self.transport.reserve_id()
                with self.db:
                    self.db.execute("INSERT INTO chunk_uploads VALUES(?,?,?)", (sha, remote, cipher))
            else:
                remote, cipher = pending
            props = {"application": "sofia-blob-v1", "device": self.replica.device, "to": remote, "digest": hashlib.sha256(cipher).hexdigest()}
            await self.transport.put(remote, props, cipher)
            descriptor = {"id": remote, "size": len(cipher), "appProperties": props}
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO cloud_chunks VALUES(?,?)", (sha, encode(descriptor)))
                self.db.execute("DELETE FROM chunk_uploads WHERE digest=?", (sha,))
            objects[sha] = descriptor
        packet["objects"] = objects

    async def download_chunks(self, packet, key, owner):
        for sha in self.required_chunks(packet):
            archive = self.host.archive
            descriptor = packet.get("objects", {}).get(sha)
            if not descriptor or descriptor.get("appProperties", {}).get("application") != "sofia-blob-v1":
                raise ValueError("Отсутствует указатель на файл беседы.")
            if not archive.chunk_path(sha).exists():
                cipher = await self.transport.get(descriptor)
                try:
                    raw = AESGCM(key).decrypt(cipher[:12], cipher[12:], ("sofia/blob/1/"+owner+"/"+sha).encode())
                except InvalidTag:
                    raise ValueError("Фрагмент не принадлежит этому аккаунту или был изменён.") from None
                await asyncio.to_thread(archive.save_chunk, sha, raw)
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO cloud_chunks VALUES(?,?)", (sha, encode(descriptor)))

    async def transfer(self, owner, primary, key):
        self.replica.recover()
        for file in await self.transport.list():
            if self.db.execute(
                "SELECT 1 FROM drive_seen WHERE remote_id=?", (file["id"],)
            ).fetchone():
                continue
            packet = unseal(await self.transport.get(file), key, owner)
            if packet["primary"] != primary:
                raise ValueError(
                    "Обнаружены две машины-координатора. Проверьте привязку устройств."
                )
            device = packet["device"]
            start = packet["start"]
            end = packet["sequence"]
            seen = int(self.store.setting("seen_seq/" + device) or 0)
            if start > seen:
                raise ValueError(
                    "Ожидаю недостающий пакет предыдущих изменений устройства."
                )
            if end > seen:
                await self.download_chunks(packet, key, owner)
                self.replica.ingest(packet)
            with self.db:
                self.db.execute(
                    "INSERT OR IGNORE INTO drive_seen VALUES(?)", (file["id"],)
                )
                self.db.execute(
                    "INSERT OR REPLACE INTO settings VALUES(?,?)",
                    ("seen_seq/" + device, str(max(end, seen))),
                )
        pending = self.db.execute("SELECT * FROM drive_outbox").fetchone()
        if not pending:
            if getattr(self.host, "archive", None) and self.store.is_coordinator() and not self.host.current:
                await self.host.archive.capture(self.host.rpc)
            packet = self.replica.export()
            last = int(self.store.setting("published_seq") or 0)
            if packet["sequence"] <= last:
                return
            packet.update(start=last, primary=primary)
            if last:
                packet["records"] = [
                    r
                    for r in packet["records"]
                    if r["version"].get(self.replica.device, 0) > last
                ]
            if self.required_chunks(packet):
                await self.upload_chunks(packet, key, owner)
            data = seal(packet, key, owner)
            remote_id = await self.transport.reserve_id()
            props = {
                "application": "sofia-v1",
                "device": self.replica.device,
                "to": str(packet["sequence"]),
                "digest": hashlib.sha256(data).hexdigest(),
            }
            with self.db:
                self.db.execute(
                    "INSERT INTO drive_outbox VALUES(?,?,?)",
                    (remote_id, encode(props), data),
                )
            pending = self.db.execute("SELECT * FROM drive_outbox").fetchone()
        props = json.loads(pending["properties"])
        await self.transport.put(pending["id"], props, pending["data"])
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO drive_seen VALUES(?)", (pending["id"],)
            )
            self.db.execute(
                "INSERT OR REPLACE INTO settings VALUES('published_seq',?)",
                (props["to"],),
            )
            self.db.execute(
                "INSERT OR REPLACE INTO settings VALUES(?,?)",
                ("seen_seq/" + self.replica.device, props["to"]),
            )
            self.db.execute("DELETE FROM drive_outbox WHERE id=?", (pending["id"],))

"""Transactional conversation routing, working claims and Telegram delivery."""

import hmac
import re
import sqlite3
import time
from pathlib import Path
from uuid import uuid4

from . import ASSISTANT_NAME
from .routing import Routing
from .schedules import Schedules
from .team import DEFAULT_ROLES, TEAM_SCHEMA


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA foreign_keys=ON;
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS chats(
                id TEXT PRIMARY KEY, thread TEXT UNIQUE, title TEXT NOT NULL,
                created REAL NOT NULL, closed REAL);
            CREATE UNIQUE INDEX IF NOT EXISTS live_chat ON chats((1)) WHERE closed IS NULL;
            CREATE TABLE IF NOT EXISTS chat_activity(chat TEXT,turn TEXT,item TEXT,label TEXT,detail TEXT,status TEXT,PRIMARY KEY(chat,turn,item));
            CREATE TABLE IF NOT EXISTS erased_chats(id TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS pending_thread_deletes(thread TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS chat_projects(chat TEXT PRIMARY KEY REFERENCES chats(id) ON DELETE CASCADE,path TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS native_thread_ids(thread TEXT PRIMARY KEY,chat TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS native_rollouts(thread TEXT PRIMARY KEY,chat TEXT NOT NULL,
                suffix TEXT NOT NULL,digest TEXT NOT NULL,chunks TEXT NOT NULL,size INTEGER NOT NULL,attachments TEXT NOT NULL,native_name TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS messages(
                seq INTEGER PRIMARY KEY, chat TEXT NOT NULL REFERENCES chats(id), mid TEXT NOT NULL,
                role TEXT NOT NULL, author TEXT NOT NULL, text TEXT NOT NULL, status TEXT NOT NULL,
                turn TEXT, error TEXT, created REAL NOT NULL, UNIQUE(chat,mid));
            CREATE INDEX IF NOT EXISTS messages_chat ON messages(chat,seq);
            CREATE TABLE IF NOT EXISTS interactive_senders(
                chat TEXT NOT NULL,mid TEXT NOT NULL,bot TEXT NOT NULL,uid INTEGER NOT NULL,
                PRIMARY KEY(chat,mid),FOREIGN KEY(chat,mid) REFERENCES messages(chat,mid));
            CREATE TABLE IF NOT EXISTS claims(
                id TEXT PRIMARY KEY, chat TEXT NOT NULL REFERENCES chats(id), source TEXT NOT NULL,
                domain TEXT NOT NULL, text TEXT NOT NULL, version INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS recall_requests(
                chat TEXT NOT NULL, user_mid TEXT NOT NULL, PRIMARY KEY(chat,user_mid),
                FOREIGN KEY(chat,user_mid) REFERENCES messages(chat,mid));
            CREATE TABLE IF NOT EXISTS recall_facts(
                chat TEXT NOT NULL, user_mid TEXT NOT NULL, ref TEXT NOT NULL, memory TEXT NOT NULL,
                id TEXT NOT NULL, version INTEGER NOT NULL, domain TEXT NOT NULL, scope TEXT NOT NULL,
                source_chat TEXT NOT NULL, source_mid TEXT NOT NULL, text TEXT,
                PRIMARY KEY(chat,user_mid,ref), FOREIGN KEY(chat,user_mid) REFERENCES recall_requests(chat,user_mid));
            CREATE TABLE IF NOT EXISTS telegram_peers(
                bot TEXT NOT NULL, uid INTEGER NOT NULL, allowed INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(bot,uid));
            CREATE TABLE IF NOT EXISTS telegram_cursor(bot TEXT PRIMARY KEY, offset INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS deliveries(
                id INTEGER PRIMARY KEY, bot TEXT NOT NULL, uid INTEGER NOT NULL, body TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', retry_after REAL NOT NULL DEFAULT 0);
        """)
        with self.db:
            if "retry_at" not in {
                col[1] for col in self.db.execute("PRAGMA table_info(messages)")
            }:
                self.db.execute(
                    "ALTER TABLE messages ADD COLUMN retry_at REAL NOT NULL DEFAULT 0"
                )
            if "answer_seq" not in {
                col[1] for col in self.db.execute("PRAGMA table_info(deliveries)")
            }:
                self.db.execute(
                    "ALTER TABLE deliveries ADD COLUMN answer_seq INTEGER REFERENCES messages(seq)"
                )
            if "chat" not in {r[1] for r in self.db.execute("PRAGMA table_info(deliveries)")} :
                self.db.execute("ALTER TABLE deliveries ADD COLUMN chat TEXT")
            if "scope" not in {
                col[1] for col in self.db.execute("PRAGMA table_info(claims)")
            }:
                self.db.execute(
                    "ALTER TABLE claims ADD COLUMN scope TEXT NOT NULL DEFAULT ''"
                )
            if "parked" not in {r[1] for r in self.db.execute("PRAGMA table_info(chats)")}:
                self.db.execute("ALTER TABLE chats ADD COLUMN parked INTEGER NOT NULL DEFAULT 0")
            recall_columns = {r[1] for r in self.db.execute("PRAGMA table_info(recall_requests)")}
            if "required" not in recall_columns:
                self.db.execute("ALTER TABLE recall_requests ADD COLUMN required INTEGER NOT NULL DEFAULT 0")
            if "eligible_turn" not in recall_columns:
                self.db.execute("ALTER TABLE recall_requests ADD COLUMN eligible_turn TEXT")
            self.db.execute(
                "UPDATE deliveries SET status='uncertain' WHERE status='sending'"
            )
            if not self.current():
                self._new_chat()
            legacy = self.setting("workspace")
            if legacy:
                self.db.execute("INSERT OR IGNORE INTO chat_projects VALUES(?,?)", (self.current()["id"], legacy))
                self.db.execute("DELETE FROM settings WHERE key='workspace'")

        self.schedules = Schedules(self)
        if "native_name" not in {col[1] for col in self.db.execute("PRAGMA table_info(native_rollouts)")}:
            self.db.execute("ALTER TABLE native_rollouts ADD COLUMN native_name TEXT NOT NULL DEFAULT ''")
        self.db.executescript(TEAM_SCHEMA)
        with self.db:
            if "knowledge" not in {r[1] for r in self.db.execute("PRAGMA table_info(worker_roles)")}:
                self.db.execute("ALTER TABLE worker_roles ADD COLUMN knowledge TEXT NOT NULL DEFAULT ''")
            self.db.executemany("INSERT OR IGNORE INTO worker_roles(id,title,instructions,knowledge,version) VALUES(?,?,?,?,1)", DEFAULT_ROLES)
        self.routing = Routing(self)

    def setting(self, key):
        row = self.db.execute(
            "SELECT value FROM settings WHERE key=?", (key,)
        ).fetchone()
        return row[0] if row else ""

    def settings(self, values):
        with self.db:
            self.db.executemany(
                "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                values.items(),
            )

    def allowed(self, bot, uid):
        return bool(
            self.db.execute(
                "SELECT 1 FROM telegram_peers WHERE bot=? AND uid=? AND allowed=1",
                (bot, uid),
            ).fetchone()
        )

    def is_coordinator(self):
        return self.setting("sync_enabled") != "1" or self.setting(
            "primary_device"
        ) == self.setting("device_id")

    def current(self):
        return self.db.execute("SELECT * FROM chats WHERE closed IS NULL").fetchone()

    def _new_chat(self):
        cid = str(uuid4())
        self.db.execute(
            "INSERT INTO chats(id,title,created) VALUES(?,'Новая беседа',?)", (cid, time.time())
        )
        return cid

    def _rotate(self):
        cid = self.current()["id"]
        self.schedules.expire_chat(cid)
        self.db.execute("UPDATE chats SET closed=?,parked=0 WHERE id=?", (time.time(), cid))
        self.db.execute("DELETE FROM claims WHERE chat=?", (cid,))
        self.db.execute(
            "UPDATE recall_facts SET text=NULL WHERE chat=? AND memory='chat'", (cid,)
        )
        self.db.execute(
            "UPDATE messages SET status='cancelled' WHERE chat=? AND status IN ('queued','sending','active')",
            (cid,),
        )
        return self._new_chat()

    def project(self, chat):
        row = self.db.execute("SELECT path FROM chat_projects WHERE chat=?", (chat,)).fetchone()
        return row[0] if row else None

    def bind_project(self, chat, path):
        if path is None:
            self.db.execute("DELETE FROM chat_projects WHERE chat=?", (chat,))
        else:
            self.db.execute("INSERT OR REPLACE INTO chat_projects VALUES(?,?)", (chat, str(path)))

    def clean(self, expected, project=None):
        with self.db:
            self._require_active(expected)
            cid = self._rotate()
            self.bind_project(cid, project)
            return cid

    def switch_chat(self, expected, *, target=None, project=None):
        with self.db:
            self._require_active(expected)
            if target == expected:
                return target
            if target and not self.db.execute(
                "SELECT 1 FROM chats WHERE id=? AND id NOT IN (SELECT id FROM erased_chats)",
                (target,),
            ).fetchone():
                raise KeyError(target)
            self.db.execute(
                "UPDATE chats SET closed=?,parked=1 WHERE id=?", (time.time(), expected)
            )
            if target:
                self.db.execute(
                    "UPDATE chats SET closed=NULL,parked=0 WHERE id=?", (target,)
                )
                return target
            cid = self._new_chat()
            self.bind_project(cid, project)
            return cid

    def erase_chat(self, cid):
        if not self.db.execute("SELECT 1 FROM chats WHERE id=?", (cid,)).fetchone():
            raise KeyError(cid)
        with self.db:
            if self.current() and self.current()["id"] == cid:
                self._rotate()
            self.db.execute("INSERT OR IGNORE INTO erased_chats VALUES(?)", (cid,))
            self.purge_chat_content(cid)

    def purge_chat_content(self, cid):
        # Keep a scrubbed chat identity so a stale replica cannot resurrect its history.
        for query in (
            "INSERT OR IGNORE INTO pending_thread_deletes SELECT thread FROM native_thread_ids WHERE chat=?",
            "INSERT OR IGNORE INTO pending_thread_deletes SELECT thread FROM chats WHERE id=? AND thread IS NOT NULL",
            "DELETE FROM deliveries WHERE answer_seq IN (SELECT seq FROM messages WHERE chat=?)",
            "DELETE FROM occurrences WHERE chat=?",
            "DELETE FROM work_messages WHERE worker IN (SELECT id FROM work_runs WHERE chat=?)",
            "DELETE FROM work_requests WHERE worker IN (SELECT id FROM work_runs WHERE chat=?)",
        ):
            self.db.execute(query, (cid,))
        for table in ("chat_activity", "deliveries", "recall_facts", "recall_requests", "claims", "interactive_senders", "messages",
                      "native_thread_ids", "native_rollouts", "work_runs", "work_groups", "chat_projects", "schedules"):
            self.db.execute(f"DELETE FROM {table} WHERE chat=?", (cid,))
        self.db.execute("UPDATE chats SET thread=NULL,title='',closed=COALESCE(closed,created),parked=0 WHERE id=?", (cid,))

    def _require_active(self, cid):
        if self.current()["id"] != cid:
            raise ValueError("Эта беседа завершена. Откройте текущую беседу.")

    def snapshot(self, cid=None):
        active = self.current()["id"]
        cid = cid or active
        chats = [
            dict(r)
            for r in self.db.execute("SELECT * FROM chats WHERE id NOT IN (SELECT id FROM erased_chats) ORDER BY created DESC")
        ]
        if not any(chat["id"] == cid for chat in chats):
            raise KeyError(cid)
        messages = [
            dict(r)
            for r in self.db.execute(
                "SELECT * FROM messages WHERE chat=? ORDER BY seq", (cid,)
            )
        ]
        for message in messages:
            if message["role"] == "assistant" and message["author"] == "Координатор":
                message["author"] = ASSISTANT_NAME
        return {"active": active, "selected": cid, "chats": chats, "messages": messages}

    def _delivery(self, bot, uid, body, answer_seq=None, chat=None):
        self.db.executemany(
            "INSERT INTO deliveries(bot,uid,body,answer_seq,chat) VALUES(?,?,?,?,?)",
            [
                (
                    bot,
                    uid,
                    body[i : i + 2000],
                    answer_seq if i + 2000 >= len(body) else None,
                    chat,
                )
                for i in range(0, len(body), 2000)
            ],
        )

    def _broadcast(self, body, except_peer=None, answer_seq=None):
        for row in self.db.execute(
            "SELECT bot,uid FROM telegram_peers WHERE allowed=1 AND bot=?",
            (self.setting("active_bot"),),
        ):
            if tuple(row) != except_peer:
                self._delivery(row["bot"], row["uid"], body, answer_seq, self.current()["id"])

    def _enqueue(self, cid, mid, author, text, except_peer=None, *, local_owner=False):
        text = text.strip()
        if not text or len(text) > 120_000 or not mid or len(mid) > 240:
            raise ValueError("Проверьте текст сообщения и его ID.")
        self._require_active(cid)
        existing = self.db.execute(
            "SELECT text,author FROM messages WHERE chat=? AND mid=?", (cid, mid)
        ).fetchone()
        if existing:
            if tuple(existing) != (text, author):
                raise ValueError("Этот ID уже принадлежит другому сообщению.")
            return
        self.db.execute(
            "INSERT INTO messages(chat,mid,role,author,text,status,created) VALUES(?,?,'user',?,?,'queued',?)",
            (cid, mid, author, text, time.time()),
        )
        if except_peer or local_owner:
            self.db.execute(
                "INSERT INTO interactive_senders VALUES(?,?,?,?)",
                (cid, mid, *(except_peer or ("", 0))),
            )
        self.db.execute(
            "UPDATE chats SET title=? WHERE id=? AND title='Новая беседа'",
            (text[:72], cid),
        )
        self._broadcast(f"{author}: {text}", except_peer)
        if re.match(r"^/loop(?:\s|$)", text) and not mid.startswith("cron:"):
            try:
                job = self.schedules.loop(text, mid, cid, author, time.time())
                reply = f"Я создала цикл «{job['title']}». Интервал {job['spec']} с. ID {job['id']}."
            except ValueError as exc:
                reply = str(exc)
            self.db.execute(
                "UPDATE messages SET status='done' WHERE chat=? AND mid=?", (cid, mid)
            )
            self.db.execute(
                "INSERT INTO messages(chat,mid,role,author,text,status,created) VALUES(?,?,'assistant',?,?,'done',?)",
                (cid, "loop:" + mid, ASSISTANT_NAME, reply, time.time()),
            )
            self._broadcast(reply)

    def enqueue(self, cid, mid, author, text, *, local_owner=False):
        with self.db:
            self._enqueue(cid, mid, author, text, local_owner=local_owner)

    def model_settings_owner(self, chat, mid):
        sender = self.db.execute(
            "SELECT bot,uid FROM interactive_senders WHERE chat=? AND mid=?",
            (chat, mid),
        ).fetchone()
        return bool(
            sender
            and (
                not sender["bot"]
                or (
                    sender["bot"] == self.setting("active_bot")
                    and str(sender["uid"]) == self.setting("telegram_owner")
                    and self.allowed(sender["bot"], sender["uid"])
                )
            )
        )

    def bind(self, cid, thread):
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO native_thread_ids SELECT thread,id FROM chats WHERE id=? AND thread IS NOT NULL", (cid,)
            )
            self.db.execute(
                "UPDATE chats SET thread=? WHERE id=? AND closed IS NULL", (thread, cid)
            )
            self.db.execute("INSERT OR IGNORE INTO native_thread_ids VALUES(?,?)", (thread, cid))

    def chat_for(self, thread):
        return self.db.execute(
            "SELECT * FROM chats WHERE thread=?", (thread,)
        ).fetchone()

    def pending(self):
        return self.db.execute(
            "SELECT m.*,c.thread FROM messages m JOIN chats c ON c.id=m.chat WHERE c.closed IS NULL AND m.status='queued' AND m.retry_at<=unixepoch() ORDER BY EXISTS(SELECT 1 FROM occurrences o WHERE o.chat=m.chat AND o.mid=m.mid),seq LIMIT 1"
        ).fetchone()

    def status(self, seq, state, *, turn=None, error=None):
        with self.db:
            self.db.execute(
                "UPDATE messages SET status=?,turn=COALESCE(?,turn),error=? WHERE seq=? AND status IN ('queued','sending','active','uncertain')",
                (state, turn, error, seq),
            )

    def assistant(self, chat, mid, text, turn):
        if not text.strip():
            return
        with self.db:
            inserted = self.db.execute(
                "INSERT OR IGNORE INTO messages(chat,mid,role,author,text,status,turn,created) VALUES(?,?,'assistant',?,?,'done',?,?)",
                (chat["id"], mid, ASSISTANT_NAME, text, turn, time.time()),
            )
            if inserted.rowcount and self.current()["id"] == chat["id"]:
                self._broadcast(text, answer_seq=inserted.lastrowid)

    def begin_recall(self, chat, user_mid, required):
        with self.db:
            self._require_active(chat)
            self.db.execute(
                """INSERT INTO recall_requests(chat,user_mid,required) VALUES(?,?,?)
                ON CONFLICT(chat,user_mid) DO UPDATE SET required=excluded.required,eligible_turn=NULL""",
                (chat, user_mid, required),
            )
            self.db.execute(
                "DELETE FROM recall_facts WHERE chat=? AND user_mid=?", (chat, user_mid)
            )

    def recall_verified(self, chat, user_mid, turn):
        row = self.db.execute(
            "SELECT required,eligible_turn FROM recall_requests WHERE chat=? AND user_mid=?",
            (chat, user_mid),
        ).fetchone()
        return row is None or not row["required"] or row["eligible_turn"] == turn

    def remember_search(self, chat, user_mid, packets, *, verified_turn=None):
        with self.db:
            self._require_active(chat)
            self.db.executemany(
                """INSERT OR IGNORE INTO recall_facts VALUES(:chat,:user_mid,:ref,:memory,:id,:version,:domain,:scope,:source_chat,:source_mid,:text)""",
                ({**p, "chat": chat, "user_mid": user_mid} for p in packets),
            )
            if verified_turn:
                self.db.execute(
                    "UPDATE recall_requests SET eligible_turn=? WHERE chat=? AND user_mid=?",
                    (verified_turn, chat, user_mid),
                )

    def recalled(self, chat, mid):
        answer = self.db.execute(
            "SELECT text,turn FROM messages WHERE chat=? AND mid=? AND role='assistant'",
            (chat, mid),
        ).fetchone()
        if answer is None:
            raise KeyError(mid)
        request = self.db.execute(
            """SELECT r.user_mid FROM recall_requests r JOIN messages m
                ON m.chat=r.chat AND m.mid=r.user_mid WHERE r.chat=? AND m.turn=?""",
            (chat, answer["turn"]),
        ).fetchone()
        if not request:
            return {"recorded": False, "facts": []}
        citations = set(re.findall(r"\[(C[0-9a-f]{10})\]", answer["text"]))
        facts = [
            {**dict(row), "cited": row["ref"] in citations}
            for row in self.db.execute(
                "SELECT ref,memory,id,version,domain,scope,source_chat,source_mid,text FROM recall_facts WHERE chat=? AND user_mid=? ORDER BY rowid",
                (chat, request[0]),
            )
        ]
        return {"recorded": True, "facts": facts}

    def claim(
        self, cid, source, domain, text, *, claim_id=None, version=None, scope=None
    ):
        domain, text = domain.strip(), text.strip()
        if not domain or not text:
            raise ValueError("Нужны домен и текст утверждения.")
        with self.db:
            self._require_active(cid)
            if not self.db.execute(
                "SELECT 1 FROM messages WHERE chat=? AND mid=?", (cid, source)
            ).fetchone():
                raise ValueError("Источник отсутствует в этой беседе.")
            if claim_id is None:
                claim_id = str(uuid4())
                self.db.execute(
                    "INSERT INTO claims(id,chat,source,domain,text,version,scope) VALUES(?,?,?,?,?,1,?)",
                    (claim_id, cid, source, domain, text, scope or ""),
                )
            else:
                changed = self.db.execute(
                    "UPDATE claims SET text=?,domain=?,source=?,scope=COALESCE(?,scope),version=version+1 WHERE id=? AND chat=? AND version=?",
                    (text, domain, source, scope, claim_id, cid, version),
                )
                if not changed.rowcount:
                    raise ValueError("Утверждение уже изменено или удалено.")
        return dict(
            self.db.execute("SELECT * FROM claims WHERE id=?", (claim_id,)).fetchone()
        )

    def claims(self, cid):
        return [
            dict(r)
            for r in self.db.execute(
                "SELECT * FROM claims WHERE chat=? ORDER BY rowid", (cid,)
            )
        ]

    def delete_claim(self, cid, claim_id, version):
        with self.db:
            self._require_active(cid)
            if not self.db.execute(
                "DELETE FROM claims WHERE id=? AND chat=? AND version=?",
                (claim_id, cid, version),
            ).rowcount:
                raise ValueError("Утверждение уже изменено или удалено.")

    def offset(self, bot):
        row = self.db.execute(
            "SELECT offset FROM telegram_cursor WHERE bot=?", (bot,)
        ).fetchone()
        return row[0] if row else 0

    def telegram_update(self, bot, update, password):
        """Apply one polled update and advance its cursor in one transaction."""
        uid_update = update["update_id"]
        with self.db:
            if uid_update < self.offset(bot):
                return
            self.db.execute(
                "INSERT INTO telegram_cursor VALUES(?,?) ON CONFLICT(bot) DO UPDATE SET offset=excluded.offset",
                (bot, uid_update + 1),
            )
            cb = update.get("callback_query", {})
            if cb.get("data", "").startswith("recall:"):
                uid = cb.get("from", {}).get("id")
                target = cb.get("message", {}).get("chat", {})
                sequence = cb["data"].removeprefix("recall:")
                if (
                    target.get("type") == "private"
                    and target.get("id") == uid
                    and self.allowed(bot, uid)
                    and sequence.isascii()
                    and sequence.isdigit()
                    and len(sequence) < 19
                ):
                    answer = self.db.execute(
                        """SELECT m.mid,m.chat FROM deliveries d JOIN messages m
                        ON m.seq=d.answer_seq WHERE d.bot=? AND d.uid=? AND d.answer_seq=? LIMIT 1""",
                        (bot, uid, int(sequence)),
                    ).fetchone()
                    if answer:
                        recall = self.recalled(answer["chat"], answer["mid"])
                        if not recall["recorded"]:
                            message = (
                                "Для этого ответа состав контекста не записывался."
                            )
                        elif not recall["facts"]:
                            message = "Для этого ответа нет результатов поиска в памяти."
                        else:
                            lines = []
                            for fact in recall["facts"]:
                                source = self.db.execute(
                                    "SELECT text FROM messages WHERE chat=? AND mid=?",
                                    (fact["source_chat"], fact["source_mid"]),
                                ).fetchone()
                                summary = fact["text"] or "Рабочее утверждение очищено"
                                lines.append(
                                    (
                                        "Я сослалась · "
                                        if fact["cited"]
                                        else "В контексте · "
                                    )
                                    + summary
                                    + "\nИсточник: "
                                    + (source[0][:280] if source else "не указан")
                                )
                            message = "\n\n".join(lines)
                        self._delivery(bot, uid, message)
                return
            msg = update.get("message", {})
            src = msg.get("from", {})
            uid = src.get("id")
            if (
                not isinstance(uid, int)
                or src.get("is_bot")
                or msg.get("chat", {}).get("type") != "private"
                or msg["chat"]["id"] != uid
            ):
                return
            peer = self.db.execute(
                "SELECT allowed FROM telegram_peers WHERE bot=? AND uid=?", (bot, uid)
            ).fetchone()
            text = msg.get("text", "")
            if peer is None:
                self.db.execute("INSERT INTO telegram_peers VALUES(?,?,0)", (bot, uid))
                self._delivery(
                    bot,
                    uid,
                    f"Привет, я {ASSISTANT_NAME}. Введите пароль для доступа к общей беседе.",
                )
            elif not peer["allowed"]:
                if password and hmac.compare_digest(text.encode(), password.encode()):
                    self.db.execute(
                        "UPDATE telegram_peers SET allowed=1 WHERE bot=? AND uid=?",
                        (bot, uid),
                    )
                    self._delivery(
                        bot, uid, "Я открыла вам доступ к общей беседе. Чем помочь?"
                    )
                else:
                    self._delivery(bot, uid, "Неверный пароль. Попробуйте ещё раз.")
            elif text.strip() == "/clean":
                self._rotate()
                self._broadcast("Я начала новую общую беседу.")
            elif text.strip():
                self._enqueue(
                    self.current()["id"],
                    f"telegram:{bot}:{uid_update}",
                    src.get("first_name") or str(uid),
                    text,
                    (bot, uid),
                )

    def next_delivery(self, bot):
        with self.db:
            row = self.db.execute(
                """SELECT d.* FROM deliveries d WHERE d.bot=? AND d.status='pending'
                AND d.retry_after<=? AND NOT EXISTS(SELECT 1 FROM deliveries p WHERE p.bot=d.bot AND p.uid=d.uid
                AND p.id<d.id AND p.status IN ('pending','sending')) ORDER BY d.id LIMIT 1""",
                (bot, time.time()),
            ).fetchone()
            if row:
                self.db.execute(
                    "UPDATE deliveries SET status='sending' WHERE id=?", (row["id"],)
                )
            return row

    def delivery_status(self, did, status, delay=0):
        with self.db:
            self.db.execute(
                "UPDATE deliveries SET status=?,retry_after=? WHERE id=?",
                (status, time.time() + delay, did),
            )

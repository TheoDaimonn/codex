"""Persistent schedules. Accepting an occurrence and queuing its message is atomic."""

import math
import re
import time
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import CroniterBadCronError, CroniterBadDateError, croniter

ANNUAL = "annual-graph-review"
REVIEW = "Приведи графовую базу в порядок, поисследуй связи и оптимизируй её."
SCHEMA = """
CREATE TABLE IF NOT EXISTS schedules(
    id TEXT PRIMARY KEY, title TEXT NOT NULL, prompt TEXT NOT NULL, kind TEXT NOT NULL,
    spec TEXT NOT NULL, zone TEXT NOT NULL, due REAL, chat TEXT REFERENCES chats(id),
    state TEXT NOT NULL, version INTEGER NOT NULL, actor TEXT NOT NULL,
    max_runs INTEGER NOT NULL, runs INTEGER NOT NULL DEFAULT 0, model TEXT NOT NULL DEFAULT '',
    request_id TEXT UNIQUE, updated REAL NOT NULL);
CREATE INDEX IF NOT EXISTS schedules_due ON schedules(state,due);
CREATE TABLE IF NOT EXISTS occurrences(
    run_id TEXT PRIMARY KEY, job TEXT NOT NULL REFERENCES schedules(id), due REAL NOT NULL,
    chat TEXT NOT NULL, mid TEXT NOT NULL, UNIQUE(job,due), FOREIGN KEY(chat,mid) REFERENCES messages(chat,mid));
"""


def schedule_tool():
    fields = {
        k: {"type": "string"}
        for k in (
            "id",
            "request_id",
            "title",
            "prompt",
            "kind",
            "spec",
            "zone",
            "model",
        )
    }
    fields.update(
        operation={
            "type": "string",
            "enum": [
                "list",
                "get",
                "preview",
                "sleep",
                "create",
                "update",
                "pause",
                "resume",
                "delete",
                "runs",
            ],
        },
        version={"type": "integer"},
        max_runs={"type": "integer"},
    )
    return {
        "type": "function",
        "name": "schedules",
        "description": "Manage the owner's durable schedules and loops. To suspend work call sleep with title, prompt and a Unix wake timestamp in spec, then finish the turn. The scheduler delivers the saved prompt. kind is once, interval (seconds), or cron (five fields and IANA zone). On completion of a loop, pause it. Changes to an existing schedule require its version.",
        "inputSchema": {
            "type": "object",
            "properties": fields,
            "required": ["operation"],
            "additionalProperties": False,
        },
    }


def next_due(kind, spec, zone, now):
    try:
        local = ZoneInfo(zone)
    except (ValueError, TypeError, ZoneInfoNotFoundError):
        raise ValueError("Укажите часовой пояс IANA, например Europe/Moscow.") from None
    if kind == "once":
        try:
            stamp = float(spec)
        except (ValueError, TypeError):
            raise ValueError("Укажите время запуска в секундах Unix.") from None
        if not math.isfinite(stamp) or stamp <= now or stamp > 253402300799:
            raise ValueError("Однократный запуск должен быть в будущем.")
        return stamp
    if kind == "interval":
        if (
            not str(spec).isascii()
            or not str(spec).isdigit()
            or not 1 <= int(spec) <= 10 * 365 * 86400
        ):
            raise ValueError(
                "Интервал задаётся положительным числом секунд, до 10 лет."
            )
        return now + int(spec)
    if kind != "cron" or not isinstance(spec, str) or len(spec.split()) != 5:
        raise ValueError("Для cron укажите пять полей.")
    try:
        return (
            croniter(spec, datetime.fromtimestamp(now, local))
            .get_next(datetime)
            .timestamp()
        )
    except (
        ValueError,
        CroniterBadCronError,
        CroniterBadDateError,
        OverflowError,
    ) as exc:
        raise ValueError("Некорректное выражение cron.") from exc


class Schedules:
    def __init__(self, store):
        self.store = store
        self.db = store.db
        self.db.executescript(SCHEMA)
        now = time.time()
        with self.db:
            self.db.execute(
                """INSERT OR IGNORE INTO schedules(id,title,prompt,kind,spec,zone,due,state,version,actor,max_runs,updated)
                            VALUES(?,?,?,'cron','0 3 1 1 *','UTC',?,'active',1,'sofia',0,?)""",
                (
                    ANNUAL,
                    "Годовая ревизия",
                    REVIEW,
                    next_due("cron", "0 3 1 1 *", "UTC", now),
                    now,
                ),
            )

    def get(self, ident):
        row = self.db.execute(
            "SELECT * FROM schedules WHERE id=? AND state!='deleted'", (ident,)
        ).fetchone()
        if not row:
            raise KeyError(ident)
        return dict(row)

    def expire_chat(self, cid):
        self.db.execute(
            "UPDATE schedules SET state='finished',due=NULL,version=version+1 WHERE chat=? AND state IN ('active','paused')",
            (cid,),
        )

    def action(self, args, actor, cid=None, now=None):
        op = args["operation"]
        if op == "sleep":
            args = {**args, "operation": "create", "kind": "once"}
            op = "create"
        now = time.time() if now is None else now
        if op == "list":
            return [
                dict(row)
                for row in self.db.execute(
                    "SELECT * FROM schedules WHERE state!='deleted' ORDER BY due IS NULL,due,id"
                )
            ]
        if op == "preview":
            times = []
            for _ in range(1 if args["kind"] == "once" else 3):
                now = next_due(args["kind"], args["spec"], args.get("zone", "UTC"), now)
                times.append(now)
            return times
        if op == "get":
            return self.get(args["id"])
        if op == "runs":
            return [
                dict(row)
                for row in self.db.execute(
                    """SELECT o.run_id,o.due,o.chat,o.mid,m.status,m.error FROM occurrences o
                    JOIN messages m ON m.chat=o.chat AND m.mid=o.mid WHERE o.job=? ORDER BY o.due DESC LIMIT 100""",
                    (args["id"],),
                )
            ]
        with self.db:
            return self.change(args, actor, cid, now)

    def change(self, args, actor, cid, now):
        op = args["operation"]
        if op == "create":
            request = args.get("request_id") or str(uuid4())
            hit = self.db.execute(
                "SELECT * FROM schedules WHERE request_id=?", (request,)
            ).fetchone()
            if hit:
                return dict(hit)
            row = {
                "id": str(uuid4()),
                "chat": cid,
                "state": "active",
                "actor": actor,
                "version": 1,
                "updated": now,
                "request_id": request,
                "kind": "once",
                "spec": "",
                "zone": "UTC",
                "model": "",
                "title": "",
                "prompt": "",
                "max_runs": 0,
            }
            if cid:
                self.store._require_active(cid)
        elif op in ("pause", "resume", "delete", "update"):
            row = self.get(args["id"])
            if args.get("version") != row["version"]:
                raise ValueError("Расписание изменилось. Обновите карточку.")
            if row["id"] == ANNUAL and (
                op != "update" or set(args) - {"id", "version", "operation", "model"}
            ):
                raise ValueError("Для годовой ревизии можно выбрать модель.")
            row.update(version=row["version"] + 1, actor=actor, updated=now)
        else:
            raise ValueError("Неизвестная операция расписания.")
        if op in ("create", "update"):
            for key in ("title", "prompt", "zone", "model", "kind", "spec", "max_runs"):
                if key in args:
                    row[key] = args[key]
            if not all(
                isinstance(row[k], str) and len(row[k]) <= limit
                for k, limit in (
                    ("title", 200),
                    ("prompt", 16000),
                    ("model", 200),
                    ("spec", 300),
                )
            ):
                raise ValueError("Проверьте длину полей расписания.")
            if not row["title"].strip() or not row["prompt"].strip():
                raise ValueError("Заполните название и поручение.")
            if type(row["max_runs"]) is not int or row["max_runs"] < 0:
                raise ValueError("Лимит повторов должен быть целым числом от нуля.")
            if op == "create" or any(k in args for k in ("kind", "spec", "zone")):
                due = next_due(row["kind"], row["spec"], row["zone"], now)
                row["due"] = due if row["state"] == "active" else None
        elif op == "resume":
            if row["state"] != "paused":
                raise ValueError("Возобновить можно приостановленное расписание.")
            if row["chat"]:
                self.store._require_active(row["chat"])
            row.update(
                state="active", due=next_due(row["kind"], row["spec"], row["zone"], now)
            )
        else:
            row.update(state="paused" if op == "pause" else "deleted", due=None)
        if op == "create":
            self.db.execute(
                """INSERT INTO schedules(id,title,prompt,kind,spec,zone,due,chat,state,version,actor,max_runs,model,request_id,updated)
                         VALUES(:id,:title,:prompt,:kind,:spec,:zone,:due,:chat,:state,:version,:actor,:max_runs,:model,:request_id,:updated)""",
                row,
            )
        else:
            self.db.execute(
                """UPDATE schedules SET title=:title,prompt=:prompt,kind=:kind,spec=:spec,zone=:zone,due=:due,
                            state=:state,version=:version,actor=:actor,max_runs=:max_runs,model=:model,updated=:updated WHERE id=:id""",
                row,
            )
            if op in ("pause", "delete"):
                self.db.execute(
                    """UPDATE messages SET status='cancelled' WHERE status='queued' AND EXISTS(
                            SELECT 1 FROM occurrences o WHERE o.job=? AND o.mid=messages.mid AND o.chat=messages.chat)""",
                    (row["id"],),
                )
        return row

    def loop(self, text, mid, cid, actor, now):
        match = re.fullmatch(
            r"/loop\s+([1-9][0-9]{0,7})([smhd])\s+(.+)", text, re.DOTALL
        )
        if not match:
            raise ValueError("Формат команды: /loop 15m проверяй готовность отчёта")
        n, unit, prompt = match.groups()
        return self.change(
            {
                "operation": "create",
                "request_id": mid,
                "kind": "interval",
                "spec": str(int(n) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]),
                "title": prompt[:100],
                "prompt": prompt,
            },
            actor,
            cid,
            now,
        )

    def release_due(self, now=None):
        now = time.time() if now is None else now
        count = 0
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            jobs = self.db.execute(
                """SELECT s.* FROM schedules s LEFT JOIN chats c ON c.id=s.chat
                WHERE s.state='active' AND s.due<=? AND COALESCE(c.parked,0)=0
                ORDER BY s.due,s.id LIMIT 100""",
                (now,),
            ).fetchall()
            for job in jobs:
                running = self.db.execute(
                    """SELECT 1 FROM occurrences o JOIN messages m ON m.chat=o.chat AND m.mid=o.mid WHERE o.job=?
                        AND m.status IN ('sending','active','queued','uncertain') LIMIT 1""",
                    (job["id"],),
                ).fetchone()
                if running:
                    continue
                cid = job["chat"] or self.store.current()["id"]
                if self.store.current()["id"] != cid:
                    self.expire_chat(cid)
                    continue
                run_id = f"cron:{job['id']}:{job['due']:.6f}"
                prompt = job["prompt"]
                if job["kind"] != "once" and job["id"] != ANNUAL:
                    prompt += f"\n\nРасписание {job['id']}. Если поручение выполнено и повторы больше не нужны, приостанови его через schedules."
                self.store._enqueue(cid, run_id, "Расписание · " + job["title"], prompt)
                self.db.execute(
                    "INSERT INTO occurrences VALUES(?,?,?,?,?)",
                    (run_id, job["id"], job["due"], cid, run_id),
                )
                finished = (
                    job["kind"] == "once" or 0 < job["max_runs"] <= job["runs"] + 1
                )
                due = (
                    None
                    if finished
                    else next_due(job["kind"], job["spec"], job["zone"], now)
                )
                self.db.execute(
                    "UPDATE schedules SET runs=runs+1,due=?,state=? WHERE id=?",
                    (due, "finished" if finished else "active", job["id"]),
                )
                count += 1
        return count

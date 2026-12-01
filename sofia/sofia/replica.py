"""Versioned logical records exchanged by an owner's devices."""

import json
from uuid import uuid4

from .knowledge import FIELDS

# Order follows SQLite foreign keys. Only owner data crosses the device boundary.
TABLES = {
    "erased_chats": ("id", "id"),
    "chats": ("id", "id thread title created closed parked"),
    "chat_activity": ("chat turn item", "chat turn item label detail status"),
    "messages": ("chat mid", "chat mid role author text status turn error created"),
    "interactive_senders": ("chat mid", "chat mid bot uid"),
    "claims": ("id", "id chat source domain text version scope"),
    "recall_requests": ("chat user_mid", "chat user_mid required eligible_turn"),
    "recall_facts": (
        "chat user_mid ref",
        "chat user_mid ref memory id version domain scope source_chat source_mid text",
    ),
    "native_thread_ids": ("thread", "thread chat"),
    "native_rollouts": ("thread", "thread chat suffix digest chunks size attachments native_name"),
    "worker_roles": ("id", "id title instructions version deleted knowledge"),
    "work_groups": ("id", "id chat question expected delivered"),
    "work_runs": ("id", "id chat thread role instructions prompt model provider status turn result error request group_id created updated"),
    "work_requests": ("request", "request worker prompt"),
    "work_messages": ("worker turn item", "worker turn item text"),
    "model_runs": ("run", "run profile model stamp"),
}
GRAPH = {
    "Knowledge": FIELDS,
    "Change": (
        "id",
        "object_id",
        "revision",
        "action",
        "reason",
        "actor",
        "stamp",
        "payload",
    ),
    "GraphUse": ("id", "oid", "revision", "chat", "day", "weight", "stamp"),
    "ReviewBatch": ("id", "stamp", "eligible", "metric"),
    "ReviewItem": (
        "id",
        "batch",
        "oid",
        "revision",
        "position",
        "score",
        "signals",
        "verdict",
        "reason",
    ),
    "NativeBinding": ("id", "oid", "digest", "updated_version"),
}
ORDER = (*TABLES, *GRAPH, "edges")


def encode(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def record_key(bucket, row):
    keys = (
        TABLES[bucket][0].split()
        if bucket in TABLES
        else ("src", "kind", "dst")
        if bucket == "edges"
        else ("id",)
    )
    return encode([row[k] for k in keys])


def dominates(left, right):
    return all(left.get(device, 0) >= counter for device, counter in right.items())


def priority(bucket, record):
    data = record["data"] or {}
    ended = bucket == "chats" and data.get("closed") is not None and not data.get("parked")
    erased = record["data"] is None or bool(data.get("deleted"))
    complete = bucket == "messages" and data.get("status") in (
        "done",
        "cancelled",
        "failed",
    )
    weight = data.get("weight", 0) if bucket == "GraphUse" else 0
    return (ended, erased, complete, weight, record["writer"], encode(data))


class Replica:
    def __init__(self, store, graph):
        self.store = store
        self.db = store.db
        self.graph = graph
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS replica_entries(bucket TEXT,key TEXT,record TEXT NOT NULL,materialized TEXT,
            PRIMARY KEY(bucket,key));
        CREATE TABLE IF NOT EXISTS replica_conflicts(bucket TEXT,key TEXT,record TEXT NOT NULL,
            PRIMARY KEY(bucket,key,record));
        CREATE TABLE IF NOT EXISTS replica_inbox(id INTEGER PRIMARY KEY CHECK(id=1),packet TEXT NOT NULL);
        """)
        if not store.setting("device_id"):
            store.settings({"device_id": str(uuid4())})
        self.device = store.setting("device_id")

    def current(self):
        for table, (_, fields) in TABLES.items():
            for row in self.db.execute(
                f"SELECT {','.join(fields.split())} FROM {table}"
            ):
                data = dict(row)
                yield table, record_key(table, data), data
        for label, fields in GRAPH.items():
            for (node,) in self.graph.rows(f"MATCH (n:{label}) RETURN n"):
                data = {k: node[k] for k in fields}
                yield label, record_key(label, data), data
        for src, kind, dst in self.graph.rows(
            "MATCH (a:Knowledge)-[r:Edge]->(b:Knowledge) RETURN a.id,r.kind,b.id"
        ):
            data = {"src": src, "kind": kind, "dst": dst}
            yield "edges", record_key("edges", data), data

    def database(self):
        return {
            (r["bucket"], r["key"]): (json.loads(r["record"]), r["materialized"])
            for r in self.db.execute("SELECT * FROM replica_entries")
        }

    def save(self, bucket, key, record, materialized):
        self.db.execute(
            "INSERT OR REPLACE INTO replica_entries VALUES(?,?,?,?)",
            (bucket, key, encode(record), materialized),
        )

    def capture(self):
        previous = self.database()
        current = {(b, k): v for b, k, v in self.current()}
        counter = int(self.store.setting("replica_seq") or 0)
        with self.db:
            for pair in sorted(set(previous) | set(current)):
                row = current.get(pair)
                materialized = encode(row) if row is not None else None
                old, base = previous.get(pair, ({}, None))
                if materialized == base:
                    continue
                counter += 1
                version = {**old.get("version", {}), self.device: counter}
                self.save(
                    *pair,
                    {"version": version, "writer": self.device, "data": row},
                    materialized,
                )
            self.db.execute(
                "INSERT OR REPLACE INTO settings VALUES('replica_seq',?)",
                (str(counter),),
            )

    def export(self):
        self.recover()
        self.capture()
        records = [
            {"bucket": b, "key": k, **v}
            for (b, k), (v, _) in sorted(self.database().items())
        ]
        parked = any(
            r["bucket"] == "chats" and r["data"] and r["data"].get("parked")
            for r in records
        )
        return {
            "format": 2 if parked else 1,
            "active": self.store.current()["id"],
            "device": self.device,
            "sequence": int(self.store.setting("replica_seq") or 0),
            "records": records,
        }

    def recover(self):
        pending = self.db.execute(
            "SELECT packet FROM replica_inbox WHERE id=1"
        ).fetchone()
        if pending:
            self._apply(json.loads(pending[0]))

    def ingest(self, packet):
        self.recover()
        if packet.get("format") not in (1, 2) or not isinstance(packet.get("records"), list):
            raise ValueError("Неизвестный формат реплики.")
        self.capture()
        for row in packet["records"]:
            bucket = row["bucket"]
            data = row["data"]
            if bucket not in ORDER or (
                data is not None and record_key(bucket, data) != row["key"]
            ):
                raise ValueError("Повреждён идентификатор записи.")
            clock = row["version"]
            if (
                not isinstance(clock, dict)
                or not clock
                or row["writer"] not in clock
                or any(type(v) is not int or v < 1 for v in clock.values())
            ):
                raise ValueError("Повреждена версия записи.")
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO replica_inbox VALUES(1,?)", (encode(packet),)
            )
        self._apply(packet)

    def _apply(self, packet):
        state = self.database()
        changed = set()
        conflicts = []
        for remote in packet["records"]:
            pair = remote["bucket"], remote["key"]
            new = {k: remote[k] for k in ("data", "writer", "version")}
            local = state.get(pair, ({}, None))[0]
            if local and dominates(local["version"], new["version"]):
                continue
            if local and not dominates(new["version"], local["version"]):
                winner = max((new, local), key=lambda obj: priority(pair[0], obj))
                if new["data"] != local["data"] and pair[0] in ("claims", "Knowledge"):
                    conflicts.extend(
                        (pair[0], pair[1], encode(obj)) for obj in (new, local)
                    )
                clock = {
                    k: max(local["version"].get(k, 0), new["version"].get(k, 0))
                    for k in set(local["version"]) | set(new["version"])
                }
                new = {**winner, "version": clock}
            state[pair] = (new, None)
            changed.add(pair)
        # Multiple fresh devices can each start with an empty chat. Select the most
        # recent real conversation, with a stable ID tie-break, before SQLite upserts.
        messages = {
            v["data"]["chat"]
            for (b, _), (v, _) in state.items()
            if b == "messages" and v["data"]
        }
        active = sorted(
            (v["data"]["id"] in messages, v["data"]["created"], v["data"]["id"])
            for (b, _), (v, _) in state.items()
            if b == "chats" and v["data"] and v["data"]["closed"] is None
        )
        if active:
            primary = self.store.setting("primary_device")
            preferred = (
                packet.get("active")
                if primary and packet.get("device") == primary
                else self.store.current()["id"]
                if primary == self.device
                else None
            )
            active.sort(key=lambda row: (row[2] == preferred, *row))
            for _, _, cid in active[:-1]:
                pair = ("chats", encode([cid]))
                v, _ = state[pair]
                state[pair] = (
                    {
                        **v,
                        "data": {
                            **v["data"],
                            "closed": max(v["data"]["created"], active[-1][1]),
                            "parked": 1,
                        },
                    },
                    None,
                )
                changed.add(pair)
        closed = {
            v["data"]["id"]
            for (b, _), (v, _) in state.items()
            if b == "chats" and v["data"] and v["data"]["closed"] is not None
            and not v["data"].get("parked")
        }
        for pair, (v, _) in state.items():
            data = v["data"]
            if not data or data.get("chat") not in closed:
                continue
            if pair[0] == "claims" or (
                pair[0] == "recall_facts"
                and data["memory"] == "chat"
                and data["text"] is not None
            ):
                state[pair] = (
                    {
                        **v,
                        "data": None if pair[0] == "claims" else {**data, "text": None},
                    },
                    None,
                )
                changed.add(pair)
        self.apply_graph(state, changed)
        with self.db:
            erased = {v["data"]["id"] for (b, _), (v, _) in state.items() if b == "erased_chats" and v["data"]}
            for cid in erased:
                self.store.purge_chat_content(cid)
            # Deletes must run child-first before replaying parent-first upserts.
            for bucket in reversed(TABLES):
                for b, k in changed:
                    if b == bucket and state[(b, k)][0]["data"] is None:
                        self.apply_sql(b, k, None)
            for bucket in TABLES:
                changes = [
                    (k, state[(b, k)][0]["data"]) for b, k in changed if b == bucket and state[(b,k)][0]["data"] is not None
                ]
                if bucket == "chats":
                    changes.sort(
                        key=lambda pair: (
                            pair[1] is not None and pair[1]["closed"] is None
                        )
                    )
                for key, row in changes:
                    self.apply_sql(bucket, key, row)
            for cid in erased:
                self.store.purge_chat_content(cid)
            for pair in changed:
                rec = state[pair][0]
                self.save(
                    *pair, rec, None if rec["data"] is None else encode(rec["data"])
                )
            self.db.executemany(
                "INSERT OR IGNORE INTO replica_conflicts VALUES(?,?,?)", conflicts
            )
            self.db.execute("DELETE FROM replica_inbox WHERE id=1")

    def apply_sql(self, bucket, key, row):
        keyfields, attrs = TABLES[bucket]
        keys = keyfields.split()
        cols = attrs.split()
        if row is None:
            self.db.execute(
                f"DELETE FROM {bucket} WHERE " + " AND ".join(k + "=?" for k in keys),
                json.loads(key),
            )
            return
        update = ", ".join(k + "=excluded." + k for k in cols if k not in keys)
        tail = "DO UPDATE SET " + update if update else "DO NOTHING"
        if bucket == "chats":
            row = {"parked": 0, **row}
        elif bucket == "recall_requests":
            row = {"required": 0, "eligible_turn": None, **row}
        elif bucket == "worker_roles":
            row = {"knowledge": "", **row}
        self.db.execute(
            f"INSERT INTO {bucket}({','.join(cols)}) VALUES({','.join('?' for _ in cols)}) ON CONFLICT({','.join(keys)}) {tail}",
            [row[key] for key in cols],
        )

    def apply_graph(self, state, changed):
        if not any(b in GRAPH or b == "edges" for b, _ in changed):
            return
        with self.graph.transaction():
            for label, fields in GRAPH.items():
                for bucket, key in changed:
                    if bucket != label:
                        continue
                    data = state[(bucket, key)][0]["data"]
                    if data is None:
                        self.graph.rows(
                            f"MATCH (n:{label} {{id:$id}}) DETACH DELETE n",
                            {"id": json.loads(key)[0]},
                        )
                    else:
                        updates = ",".join(f"n.{k}=${k}" for k in fields if k != "id")
                        self.graph.rows(
                            f"MERGE (n:{label} {{id:$id}}) SET {updates}",
                            {k: data[k] for k in fields},
                        )
            for bucket, key in changed:
                if bucket != "edges":
                    continue
                src, kind, dst = json.loads(key)
                params = {"a": src, "b": dst, "kind": kind}
                if state[(bucket, key)][0]["data"] is None:
                    self.graph.rows(
                        "MATCH (a:Knowledge {id:$a})-[r:Edge {kind:$kind}]->(b:Knowledge {id:$b}) DELETE r",
                        params,
                    )
                else:
                    self.graph.rows(
                        "MATCH (a:Knowledge {id:$a}),(b:Knowledge {id:$b}) WHERE NOT a.deleted AND NOT b.deleted MERGE (a)-[:Edge {kind:$kind}]->(b)",
                        params,
                    )
            self.graph.rows(
                "MATCH (a:Knowledge)-[r:Edge]->(b:Knowledge) WHERE a.deleted OR b.deleted DELETE r"
            )

    def conflicts(self):
        return [
            {"bucket": b, "key": json.loads(k), "record": json.loads(r)}
            for b, k, r in self.db.execute(
                "SELECT bucket,key,record FROM replica_conflicts ORDER BY bucket,key"
            )
        ]

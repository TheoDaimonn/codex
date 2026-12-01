"""Local usage observations from native Codex token notifications."""

import json
import time

FIELDS = (
    "inputTokens",
    "cachedInputTokens",
    "outputTokens",
    "reasoningOutputTokens",
    "totalTokens",
)


class Usage:
    def __init__(self, store):
        self.db = store.db
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS usage_checkpoints(thread TEXT PRIMARY KEY, counters TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS usage_samples(
                stamp REAL NOT NULL, model TEXT NOT NULL, source TEXT NOT NULL, thread TEXT NOT NULL, turn TEXT NOT NULL,
                input INTEGER NOT NULL, cached INTEGER NOT NULL, output INTEGER NOT NULL, reasoning INTEGER NOT NULL, total INTEGER NOT NULL);
            CREATE INDEX IF NOT EXISTS usage_by_time ON usage_samples(stamp);
        """)

    def observe(self, params, model, source):
        data = params["tokenUsage"]
        total = [int(data["total"].get(key, 0)) for key in FIELDS]
        last = [int(data["last"].get(key, 0)) for key in FIELDS]
        thread = params["threadId"]
        with self.db:
            row = self.db.execute(
                "SELECT counters FROM usage_checkpoints WHERE thread=?", (thread,)
            ).fetchone()
            previous = json.loads(row[0]) if row else None
            if previous == total:
                return
            # A first observation can belong to a resumed conversation. Bill only the reported last response.
            delta = (
                [max(0, v - p) for v, p in zip(total, previous)]
                if previous and total[-1] >= previous[-1]
                else last
            )
            self.db.execute(
                "INSERT OR REPLACE INTO usage_checkpoints VALUES(?,?)",
                (thread, json.dumps(total)),
            )
            if any(delta):
                self.db.execute(
                    "INSERT INTO usage_samples VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        time.time(),
                        model or "Модель не указана",
                        source,
                        thread,
                        params["turnId"],
                        *delta,
                    ),
                )

    def report(self, days):
        if days not in (7, 30, 90):
            raise ValueError("Выбери 7, 30 или 90 дней.")
        since = self.db.execute(
            "SELECT unixepoch('now','localtime','start of day',?,'utc')",
            (f"-{days - 1} days",),
        ).fetchone()[0]
        sums = ", ".join(
            f"COALESCE(SUM({c}),0) AS {c}"
            for c in ("input", "cached", "output", "reasoning", "total")
        )

        def grouped(field):
            return [
                dict(row)
                for row in self.db.execute(
                    f"SELECT {field} AS name, {sums} FROM usage_samples WHERE stamp>=? GROUP BY name ORDER BY total DESC,name",
                    (since,),
                )
            ]

        totals = dict(
            self.db.execute(
                "SELECT " + sums + " FROM usage_samples WHERE stamp>=?", (since,)
            ).fetchone()
        )
        return {
            "days": days,
            "totals": totals,
            "models": grouped("model"),
            "sources": grouped("source"),
            "daily": grouped("date(stamp,'unixepoch','localtime')"),
        }

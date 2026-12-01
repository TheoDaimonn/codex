"""Model popularity and the interactive reserve for each provider pool."""

import time

QUOTA_FRESH_SECONDS = 300


class Routing:
    def __init__(self, store):
        self.store = store
        self.db = store.db
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS routes(profile TEXT NOT NULL, model TEXT NOT NULL,pool TEXT NOT NULL,
            PRIMARY KEY(profile,model));
        CREATE TABLE IF NOT EXISTS model_runs(run TEXT PRIMARY KEY,profile TEXT NOT NULL,model TEXT NOT NULL,stamp REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS quota_pools(pool TEXT PRIMARY KEY,remaining REAL, observed REAL NOT NULL,reset REAL);
        CREATE TABLE IF NOT EXISTS quota_preferences(pool TEXT PRIMARY KEY,reserve INTEGER NOT NULL);
        """)

    def register(self, profile, model, pool=None):
        if not model:
            return
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO routes VALUES(?,?,?)",
                (profile, model, pool or profile),
            )

    def observe(self, pool, snapshot, now=None):
        now = time.time() if now is None else now
        windows = [
            w
            for w in (snapshot.get("primary"), snapshot.get("secondary"))
            if w
            and isinstance(w.get("usedPercent"), (int, float))
            and (not w.get("resetsAt") or w["resetsAt"] > now)
        ]
        if not windows:
            return
        window = max(windows, key=lambda w: w["usedPercent"])
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO quota_pools VALUES(?,?,?,?)",
                (
                    pool,
                    max(0, min(100, 100 - window["usedPercent"])),
                    now,
                    window.get("resetsAt"),
                ),
            )

    def vote(self, run, profile, model, now=None):
        if not model:
            return
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO model_runs VALUES(?,?,?,?)",
                (run, profile, model, time.time() if now is None else now),
            )

    def reserve(self, pool, amount):
        if not pool or type(amount) is not int or not 0 <= amount <= 100:
            raise ValueError("Резерв задаётся целым процентом от 0 до 100.")
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO quota_preferences VALUES(?,?)", (pool, amount)
            )

    def ranked(self, profile, default=None, preferred=None, now=None):
        now = time.time() if now is None else now
        profiles = (profile,) if isinstance(profile, str) else tuple(profile)
        if not profiles:
            return []
        marks = ",".join("?" for _ in profiles)
        rows = [
            dict(row)
            for row in self.db.execute(
                f"""SELECT r.*,COALESCE(p.reserve,0) AS reserve,q.remaining,q.observed,q.reset,
                 COUNT(v.run) AS uses,MAX(v.stamp) AS last_use FROM routes r
                 LEFT JOIN quota_pools q ON q.pool=r.pool LEFT JOIN quota_preferences p ON p.pool=r.pool
                 LEFT JOIN model_runs v ON v.profile=r.profile AND v.model=r.model AND v.stamp>=?
                 WHERE r.profile IN ({marks}) GROUP BY r.profile,r.model""",
                (now - 30 * 86400, *profiles),
            )
        ]
        for row in rows:
            stale = (
                row["observed"] is None
                or now - row["observed"] > QUOTA_FRESH_SECONDS
                or (row["reset"] is not None and row["reset"] <= now)
            )
            if row["remaining"] == 0 and row["reset"] and now < row["reset"]:
                stale = False
            row["fresh"] = not stale
            row["reason"] = ""
            if stale and row["reserve"]:
                row["reason"] = "Нужен свежий остаток квоты"
            elif not stale and row["remaining"] <= row["reserve"]:
                row["reason"] = (
                    "Квота исчерпана"
                    if not row["remaining"]
                    else "Резерв для разговора"
                )
        rows.sort(
            key=lambda r: (
                bool(r["reason"]),
                r["model"] != preferred,
                not r["fresh"],
                -r["uses"],
                -(r["last_use"] or 0),
                r["model"] != default,
                r["model"],
            )
        )
        return rows

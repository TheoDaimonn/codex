"""Yearly graph review with a frozen, explainable bottom quartile."""

import json
import time
from datetime import datetime, timezone


class Review:
    def __init__(self, graph):
        self.graph = graph
        self.rows = graph.rows
        for schema in [
            "GraphUse(id STRING PRIMARY KEY, oid STRING, revision INT64, chat STRING, day INT64, weight DOUBLE, stamp DOUBLE)",
            "ReviewBatch(id STRING PRIMARY KEY, stamp DOUBLE, eligible INT64, metric STRING)",
            "ReviewItem(id STRING PRIMARY KEY, batch STRING, oid STRING, revision INT64, position INT64, score DOUBLE, signals STRING, verdict STRING, reason STRING)",
        ]:
            self.rows("CREATE NODE TABLE IF NOT EXISTS " + schema)

    def signal(self, oid, revision, chat, strong=False, now=None):
        now = time.time() if now is None else now
        day = int(now // 86400)
        key = json.dumps([oid, chat, day], separators=(",", ":"))
        weight = 1.0 if strong else 0.25
        self.rows(
            """MERGE (s:GraphUse {id:$id}) ON CREATE SET s.oid=$oid,s.revision=$version,s.chat=$chat,
            s.day=$day,s.weight=$weight,s.stamp=$stamp ON MATCH SET
            s.revision=CASE WHEN $weight>s.weight THEN $version ELSE s.revision END,
            s.stamp=CASE WHEN $weight>s.weight THEN $stamp ELSE s.stamp END,
            s.weight=CASE WHEN $weight>s.weight THEN $weight ELSE s.weight END""",
            {
                "id": key,
                "oid": oid,
                "version": revision,
                "chat": chat,
                "day": day,
                "weight": weight,
                "stamp": now,
            },
        )

    def rank(self, now):
        nodes = {
            oid: {
                "id": oid,
                "version": version,
                "title": title,
                "uses": 0.0,
                "chats": set(),
                "incoming": set(),
                "replaced": False,
                "last": 0.0,
            }
            for oid, version, title in self.rows(
                "MATCH (n:Knowledge) WHERE NOT n.deleted AND NOT n.pinned AND n.kind IN ['claim','skill','mcp'] RETURN n.id,n.version,n.title"
            )
        }
        for oid, chat, weight, stamp in self.rows(
            "MATCH (s:GraphUse) WHERE s.stamp>=$start AND s.stamp<=$until RETURN s.oid,s.chat,s.weight,s.stamp",
            {"start": now - 365 * 86400, "until": now},
        ):
            if oid not in nodes:
                continue
            item = nodes[oid]
            item["uses"] += weight * 2 ** (-(now - stamp) / (86400 * 180))
            item["last"] = max(item["last"], stamp)
            if weight == 1:
                item["chats"].add(chat)
        for a, b, relation in self.rows(
            "MATCH (a:Knowledge)-[r:Edge]->(b:Knowledge) WHERE NOT a.deleted AND NOT b.deleted AND r.kind IN ['requires','source','supersedes','supports'] RETURN a.id,b.id,r.kind"
        ):
            # a supports b, while a requires/references b.
            target = a if relation == "supports" else b
            if target not in nodes:
                continue
            if relation == "supersedes":
                nodes[target]["replaced"] = True
            else:
                nodes[target]["incoming"].add(b if relation == "supports" else a)
        for item in nodes.values():
            signals = {
                "U": min(1, item.pop("uses") / 4),
                "B": min(1, len(item.pop("chats")) / 3),
                "D": min(1, len(item.pop("incoming")) / 3),
                "S": int(item.pop("replaced")),
            }
            item.update(
                signals=signals,
                score=45 * signals["U"]
                + 20 * signals["B"]
                + 35 * signals["D"]
                - 50 * signals["S"],
            )
        return sorted(
            nodes.values(), key=lambda item: (item["score"], item["last"], item["id"])
        )

    def preview(self, offset=0):
        ranked = self.rank(time.time())
        return {
            "eligible": len(ranked),
            "total": len(ranked) // 4,
            "items": ranked[: len(ranked) // 4][offset : offset + 40],
        }

    def freeze(self, scheduled):
        batch = str(datetime.fromtimestamp(scheduled, timezone.utc).year)
        with self.graph.transaction():
            if self.rows("MATCH (b:ReviewBatch {id:$id}) RETURN b.id", {"id": batch}):
                return batch
            now = time.time()
            rows = self.rank(now)
            self.rows(
                "CREATE (:ReviewBatch {id:$id,stamp:$stamp,eligible:$eligible,metric:'45U+20B+35D-50S/v1'})",
                {"id": batch, "stamp": now, "eligible": len(rows)},
            )
            for index, node in enumerate(rows[: len(rows) // 4]):
                self.rows(
                    """CREATE (:ReviewItem {id:$id,batch:$batch,oid:$oid,revision:$version,position:$rank,score:$score,
                    signals:$signals,verdict:'pending',reason:''})""",
                    {
                        "id": batch + "/" + node["id"],
                        "batch": batch,
                        "oid": node["id"],
                        "version": node["version"],
                        "rank": index + 1,
                        "score": node["score"],
                        "signals": json.dumps(node["signals"]),
                    },
                )
        return batch

    def snapshot(self, batch=None, offset=0):
        exists = self.rows(
            "MATCH (b:ReviewBatch) RETURN b.id,b.stamp,b.eligible,b.metric ORDER BY b.id DESC"
        )
        if not exists:
            return {"batches": [], "items": []}
        batch = batch or exists[0][0]
        rows = self.rows(
            "MATCH (i:ReviewItem {batch:$batch}) RETURN i.oid,i.revision,i.position,i.score,i.signals,i.verdict,i.reason ORDER BY i.position SKIP $offset LIMIT 40",
            {"batch": batch, "offset": offset},
        )
        return {
            "batches": [
                {"id": b, "stamp": t, "eligible": n, "metric": m}
                for b, t, n, m in exists
            ],
            "batch": batch,
            "items": [
                {
                    "id": i,
                    "version": v,
                    "position": p,
                    "score": s,
                    "signals": json.loads(signals),
                    "verdict": d,
                    "reason": r,
                }
                for i, v, p, s, signals, d, r in rows
            ],
        }

    def decide(self, batch, oid, verdict, reason, actor):
        if (
            verdict not in ("keep", "delete")
            or not isinstance(reason, str)
            or not 1 <= len(reason.strip()) <= 2000
        ):
            raise ValueError("Укажите решение и его основание.")
        key = batch + "/" + oid
        with self.graph.transaction():
            match = self.rows(
                "MATCH (i:ReviewItem {id:$id}) RETURN i.revision,i.verdict", {"id": key}
            )
            if not match:
                raise KeyError(key)
            version, old = match[0]
            if old != "pending":
                return {"id": oid, "verdict": old}
            if verdict == "delete":
                node = self.graph.record(oid)
                if node["version"] != version or node["pinned"]:
                    raise ValueError("Запись изменилась после годового среза.")
                self.graph.action(
                    {
                        "operation": "delete",
                        "id": oid,
                        "version": version,
                        "reason": reason,
                    },
                    actor,
                    in_transaction=True,
                )
            self.rows(
                "MATCH (i:ReviewItem {id:$id}) SET i.verdict=$verdict,i.reason=$reason",
                {"id": key, "verdict": verdict, "reason": reason},
            )
        return {"id": oid, "verdict": verdict}

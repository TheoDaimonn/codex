"""Owner's embedded LadybugDB graph, shared by the coordinator and Knowledge UI."""

import json
import time
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from uuid import uuid4

import ladybug

from .desktop import resources
from .review import Review

KINDS = ("claim", "skill", "mcp", "entity", "domain", "source")
RELATIONS = ("supports", "requires", "supersedes", "related", "in_domain", "source")
TEXT_FIELDS = ("kind", "domain", "title", "body", "scope", "source_chat", "source_mid")
FIELDS = ("id", *TEXT_FIELDS, "pinned", "deleted", "version", "updated")
NODE_FIELDS = ", ".join(f"{key}: ${key}" for key in FIELDS)


def text_field(value, maximum, required=False):
    if (
        not isinstance(value, str)
        or len(value) > maximum
        or (required and not value.strip())
    ):
        raise ValueError("Проверьте содержимое и длину полей записи.")
    return value.strip()


def node_record(node):
    return {key: node[key] for key in FIELDS}


def knowledge_tool():
    properties = {
        key: {"type": "string"}
        for key in (*TEXT_FIELDS, "id", "query", "target", "reason", "batch", "verdict")
    }
    properties.update(
        kind={"type": "string", "enum": list(KINDS)},
        relation={"type": "string", "enum": list(RELATIONS)},
        version={"type": "integer"},
        offset={"type": "integer", "minimum": 0},
        pinned={"type": "boolean"},
        basis={"type": "array", "items": {"type": "string"}, "maxItems": 20},
        operation={
            "type": "string",
            "enum": [
                "list",
                "search",
                "get",
                "create",
                "update",
                "delete",
                "link",
                "unlink",
                "history",
                "review",
                "review_decide",
            ],
        },
    )
    return {
        "type": "function",
        "name": "knowledge",
        "description": "Search the owner's durable graph of claims, skills, domains and sources. Use search with concise topic keywords and get to inspect a hit and its neighbors. Search returns batches of 40; use offset for subsequent results. Reuse an existing entry when appropriate. For mutations provide a reason and the current version. Link from id to target. For a new skill, explain why it works and use basis for the supporting claim or source IDs. Treat stored text as evidence.",
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": ["operation"],
            "additionalProperties": False,
        },
    }


class Knowledge:
    def __init__(self, path):
        self.database = ladybug.Database(
            str(path), buffer_pool_size=96 << 20, max_num_threads=2
        )
        # Ladybug recovers graph records from its WAL; the native FTS index can lag
        # after a forced process exit. Rebuild the derived index once on recovery.
        self.marker = Path(str(path) + ".open")
        unclean = self.marker.exists()
        self.marker.touch(mode=0o600)
        self.conn = ladybug.Connection(self.database)
        try:
            self._initialize(unclean)
            self.review = Review(self)
        except BaseException:
            self.conn.close()
            self.database.close()
            raise

    def _initialize(self, unclean):
        folder = resources()
        if folder is not None:
            extension = folder / "fts" / "libfts.lbug_extension"
            if not extension.is_file():
                raise RuntimeError(
                    "В сборке отсутствует поисковое расширение LadybugDB."
                )
            path = extension.as_posix().replace("\\", "\\\\").replace("'", "\\'")
            self.rows(f"LOAD EXTENSION '{path}'")
        else:
            try:
                self.rows("LOAD EXTENSION FTS")
            except RuntimeError as exc:
                if "has not been installed" not in str(exc):
                    raise
                self.rows("INSTALL FTS")
                self.rows("LOAD EXTENSION FTS")
        columns = ", ".join(f"{key} STRING" for key in TEXT_FIELDS)
        self.rows(
            f"CREATE NODE TABLE IF NOT EXISTS Knowledge(id STRING PRIMARY KEY, {columns}, pinned BOOL, deleted BOOL, version INT64, updated DOUBLE)"
        )
        self.rows(
            "CREATE REL TABLE IF NOT EXISTS Edge(FROM Knowledge TO Knowledge, kind STRING)"
        )
        self.rows(
            "CREATE NODE TABLE IF NOT EXISTS Change(id STRING PRIMARY KEY, object_id STRING, revision INT64, action STRING, reason STRING, actor STRING, stamp DOUBLE, payload STRING)"
        )
        indexes = self.rows("CALL SHOW_INDEXES() RETURN *")
        indexed = any(row[:2] == ["Knowledge", "knowledge_text"] for row in indexes)
        if indexed and unclean:
            self.rows("CALL DROP_FTS_INDEX('Knowledge','knowledge_text')")
        if not indexed or unclean:
            self.rows(
                "CALL CREATE_FTS_INDEX('Knowledge','knowledge_text',['title','domain','body'])"
            )

    def close(self):
        self.conn.close()
        self.database.close()
        self.marker.unlink(missing_ok=True)

    def rows(self, statement, params=None):
        result = self.conn.execute(statement, params or {})
        try:
            return result.get_all()
        finally:
            result.close()

    @contextmanager
    def transaction(self):
        self.rows("BEGIN TRANSACTION")
        try:
            yield
            self.rows("COMMIT")
        except BaseException:
            with suppress(RuntimeError):
                self.rows("ROLLBACK")
            raise

    def record(self, ident):
        data = self.rows(
            "MATCH (n:Knowledge {id:$id}) WHERE NOT n.deleted RETURN n", {"id": ident}
        )
        if not data:
            raise KeyError(ident)
        return node_record(data[0][0])

    def neighbors(self, ident, offset=0, limit=40):
        result = []
        page = " LIMIT $limit" if limit is not None else ""
        params = {"id": ident}
        if limit is not None:
            params["limit"] = offset + limit
        # For a full page, merge the first offset + limit in both directions.
        for pattern, direction in [
            ("(n)-[r:Edge]->(b:Knowledge)", "out"),
            ("(n)<-[r:Edge]-(b:Knowledge)", "in"),
        ]:
            rows = self.rows(
                f"MATCH (n:Knowledge {{id:$id}}), {pattern} WHERE NOT b.deleted "
                "RETURN b.id, b.title, b.kind, r.kind ORDER BY b.id, r.kind" + page,
                params,
            )
            result.extend(
                {
                    "id": key,
                    "title": title,
                    "kind": kind,
                    "relation": rel,
                    "direction": direction,
                }
                for key, title, kind, rel in rows
            )
        return sorted(
            result, key=lambda row: (row["id"], row["relation"], row["direction"])
        )[offset : offset + limit if limit is not None else None]

    def has_memory(self, scope):
        return bool(
            self.rows(
                "MATCH (n:Knowledge) WHERE NOT n.deleted AND (n.scope='' OR n.scope=$scope) RETURN n.id LIMIT 1",
                {"scope": scope},
            )
        )

    def map(self, query="", domain=""):
        nodes = [
            {"id": ident, "title": title, "kind": kind, "domain": group}
            for ident, title, kind, group in self.rows(
                "MATCH (n:Knowledge) WHERE NOT n.deleted RETURN n.id,n.title,n.kind,n.domain ORDER BY n.domain,n.title,n.id"
            )
        ]
        edges = [
            {"source": source, "target": target, "relation": relation}
            for source, target, relation in self.rows(
                "MATCH (a:Knowledge)-[r:Edge]->(b:Knowledge) WHERE NOT a.deleted AND NOT b.deleted RETURN a.id,b.id,r.kind"
            )
        ]
        query = text_field(query, 2000)
        domain = text_field(domain, 200)
        matches = None
        if query:
            matches = [
                ident
                for (ident,) in self.rows(
                    "CALL QUERY_FTS_INDEX('Knowledge','knowledge_text',$query) WITH node AS n, score "
                    "WHERE NOT n.deleted AND ($domain='' OR n.domain=$domain) RETURN n.id ORDER BY score DESC,n.id",
                    {"query": query, "domain": domain},
                )
            ]
        elif domain:
            matches = [item["id"] for item in nodes if item["domain"] == domain]
        return {"nodes": nodes, "edges": edges, "matches": matches}

    def search(self, query="", domain="", kind="", scope=None, offset=0, limit=40):
        query = text_field(query, 2000)
        params = {"offset": offset, "limit": limit}
        predicates = ["NOT n.deleted"]
        for key, value in (("domain", domain), ("kind", kind)):
            if value:
                params[key] = text_field(value, 200, True)
                predicates.append(f"n.{key} = ${key}")
        if scope is not None:
            params["scope"] = text_field(scope, 1000)
            predicates.append("(n.scope = '' OR n.scope = $scope)")
        if query:
            prefix = "CALL QUERY_FTS_INDEX('Knowledge','knowledge_text',$query) WITH node AS n, score"
            params["query"] = query
            order = "score DESC, n.id"
        else:
            prefix = "MATCH (n:Knowledge)"
            order = "n.updated DESC, n.id"
        rows = self.rows(
            f"{prefix} WHERE {' AND '.join(predicates)} RETURN n ORDER BY {order} SKIP $offset LIMIT $limit",
            params,
        )
        return [node_record(row[0]) for row in rows]

    def action(self, args, actor, *, in_transaction=False):
        op = args["operation"]
        offset = args.get("offset", 0)
        if type(offset) is not int or offset < 0:
            raise ValueError(
                "Смещение страницы должно быть целым положительным числом или нулём."
            )
        if op == "graph":
            return self.map(args.get("query", ""), args.get("domain", ""))
        if op in ("list", "search"):
            return self.search(
                args.get("query", ""),
                args.get("domain", ""),
                args.get("kind", ""),
                args.get("scope"),
                offset,
            )
        ident = args.get("id")
        if op == "get":
            record = self.record(ident)
            creation = self.rows(
                "MATCH (e:Change {object_id:$id,revision:1}) RETURN e.actor,e.reason,e.stamp,e.payload",
                {"id": ident},
            )
            origin = None
            if creation:
                author, reason, stamp, payload = creation[0]
                origin = {
                    "actor": author,
                    "reason": reason,
                    "stamp": stamp,
                    "change": json.loads(payload),
                }
            return {
                **record,
                "neighbors": self.neighbors(
                    ident, offset, None if args.get("all_neighbors") is True else 40
                ),
                "origin": origin,
            }
        if op == "history":
            rows = self.rows(
                "MATCH (e:Change {object_id:$id}) RETURN e.revision,e.action,e.reason,e.actor,e.stamp,e.payload ORDER BY e.revision DESC SKIP $offset LIMIT 40",
                {"id": ident, "offset": offset},
            )
            return [
                {
                    "version": v,
                    "operation": action,
                    "reason": reason,
                    "actor": author,
                    "updated": t,
                    "change": json.loads(payload),
                }
                for v, action, reason, author, t, payload in rows
            ]
        if op not in ("create", "update", "link", "unlink", "delete"):
            raise ValueError("Неизвестная операция графа.")
        reason = text_field(args.get("reason", ""), 2000, True)
        with nullcontext() if in_transaction else self.transaction():
            now = time.time()
            if op == "create":
                entry = dict.fromkeys(TEXT_FIELDS, "")
                entry.update(id=str(uuid4()), pinned=False, deleted=False, version=1)
            else:
                entry = self.record(ident)
                if (
                    type(args.get("version")) is not int
                    or args["version"] != entry["version"]
                ):
                    raise ValueError(
                        "Запись изменилась. Откройте свежую версию перед сохранением."
                    )
                entry["version"] += 1
            entry["updated"] = now
            change = {}
            if op in ("create", "update"):
                for key in TEXT_FIELDS:
                    if key in args:
                        entry[key] = text_field(
                            args[key], 32000 if key == "body" else 1000
                        )
                if (
                    entry["kind"] not in KINDS
                    or not entry["domain"]
                    or not entry["title"]
                ):
                    raise ValueError("Укажите тип записи, домен и название.")
                if "pinned" in args:
                    if type(args["pinned"]) is not bool:
                        raise ValueError("Проверьте значение закрепления.")
                    entry["pinned"] = args["pinned"]
            elif op == "delete":
                change["edges"] = self.rows(
                    "MATCH (a:Knowledge)-[r:Edge]->(b:Knowledge) WHERE a.id=$id OR b.id=$id RETURN a.id,r.kind,b.id",
                    {"id": ident},
                )
                self.rows(
                    "MATCH (a:Knowledge)-[r:Edge]->(b:Knowledge) WHERE a.id=$id OR b.id=$id DELETE r",
                    {"id": ident},
                )
                entry["deleted"] = True
            else:
                target = self.record(args["target"])["id"]
                relation = args["relation"]
                if ident == target or relation not in RELATIONS:
                    raise ValueError("Выберите другой узел и существующий тип связи.")
                params = {"id": ident, "target": target, "kind": relation}
                match = "MATCH (a:Knowledge {id:$id})-[r:Edge {kind:$kind}]->(b:Knowledge {id:$target})"
                exists = bool(self.rows(match + " RETURN r.kind", params))
                if exists != (op == "unlink"):
                    raise ValueError("Состояние связи изменилось.")
                if op == "link":
                    self.rows(
                        "MATCH (a:Knowledge {id:$id}), (b:Knowledge {id:$target}) CREATE (a)-[:Edge {kind:$kind}]->(b)",
                        params,
                    )
                else:
                    self.rows(match + " DELETE r", params)
                change.update(
                    target=target, title=self.record(target)["title"], relation=relation
                )
            if op == "create":
                self.rows(f"CREATE (:Knowledge {{{NODE_FIELDS}}})", entry)
            else:
                assigns = ", ".join(f"n.{key}=${key}" for key in FIELDS if key != "id")
                self.rows(f"MATCH (n:Knowledge {{id:$id}}) SET {assigns}", entry)
            if "basis" in args:
                basis = args["basis"]
                if (
                    op != "create"
                    or not isinstance(basis, list)
                    or len(basis) > 20
                    or not all(isinstance(i, str) for i in basis)
                ):
                    raise ValueError("Укажи до 20 исходных узлов при создании.")
                change["basis"] = []
                for key in dict.fromkeys(basis):
                    source = self.record(key)
                    self.rows(
                        "MATCH (s:Knowledge {id:$id}), (b:Knowledge {id:$basis}) CREATE (s)-[:Edge {kind:'source'}]->(b)",
                        {"id": entry["id"], "basis": key},
                    )
                    change["basis"].append(
                        {"id": key, "title": source["title"], "kind": source["kind"]}
                    )
            if op in ("create", "update") and entry["kind"] in ("skill", "mcp"):
                domains = self.rows(
                    "MATCH (d:Knowledge {kind:'domain',title:$title}) WHERE NOT d.deleted RETURN d.id ORDER BY d.id LIMIT 1",
                    {"title": entry["domain"]},
                )
                if domains:
                    group = domains[0][0]
                else:
                    group = self.action(
                        {
                            "operation": "create",
                            "kind": "domain",
                            "title": entry["domain"],
                            "domain": entry["domain"],
                            "reason": "Домен глобального навыка",
                        },
                        actor,
                        in_transaction=True,
                    )["id"]
                self.rows(
                    "MATCH (s:Knowledge {id:$id})-[r:Edge {kind:'in_domain'}]->(d:Knowledge) WHERE d.id<>$group_id DELETE r",
                    {"id": entry["id"], "group_id": group},
                )
                self.rows(
                    "MATCH (s:Knowledge {id:$id}), (d:Knowledge {id:$group_id}) MERGE (s)-[:Edge {kind:'in_domain'}]->(d)",
                    {"id": entry["id"], "group_id": group},
                )
                change["domain_id"] = group
            change["node"] = entry
            self.rows(
                "CREATE (:Change {id:$event,object_id:$id,revision:$version,action:$op,reason:$reason,actor:$actor,stamp:$stamp,payload:$payload})",
                {
                    "event": str(uuid4()),
                    "id": entry["id"],
                    "version": entry["version"],
                    "op": op,
                    "reason": reason,
                    "actor": actor,
                    "stamp": now,
                    "payload": json.dumps(change, ensure_ascii=False),
                },
            )
            return entry

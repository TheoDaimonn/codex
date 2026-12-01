"""Small, source-linked evidence packets for native Codex turns."""

import hashlib
import json
import re


def select_claims(store, graph, row, workspace, budget=6000):
    query = " ".join(re.findall(r"[^\W_]+", row["text"][:1500].casefold())[:48])
    words = set(query.split())
    working = store.claims(row["chat"])
    working.sort(
        key=lambda claim: (
            len(
                words.intersection(
                    re.findall(
                        r"[^\W_]+", (claim["domain"] + " " + claim["text"]).casefold()
                    )
                )
            ),
            claim["version"],
        ),
        reverse=True,
    )
    durable = (
        graph.search(query, kind="claim", scope=workspace, limit=8) if query else []
    )
    packets = []
    cost = 0
    for i in range(max(len(working), len(durable))):
        for kind, entries in (("chat", working), ("graph", durable)):
            if i >= len(entries):
                continue
            entry = entries[i]
            key = hashlib.sha256(
                f"{row['mid']}/{kind}/{entry['id']}/{entry['version']}".encode()
            ).hexdigest()[:10]
            body = (
                entry["text"]
                if kind == "chat"
                else (entry["title"] + "\n" + entry["body"]).strip()
            )
            if kind == "chat" and entry.get("scope") and entry["scope"] != workspace:
                continue
            packet = {
                "ref": "C" + key,
                "memory": kind,
                "id": entry["id"],
                "version": entry["version"],
                "domain": entry["domain"],
                "scope": entry.get("scope", ""),
                "source_chat": entry["chat"]
                if kind == "chat"
                else entry["source_chat"],
                "source_mid": entry["source"]
                if kind == "chat"
                else entry["source_mid"],
                "text": body,
            }
            size = len(additional_value(packet).encode("utf-8"))
            if size > budget - cost:
                continue
            packets.append(packet)
            cost += size
            if len(packets) == 8:
                return packets
    return packets


def additional_value(packet):
    return json.dumps(
        {
            "ref": "[" + packet["ref"] + "]",
            "domain": packet["domain"],
            "scope": packet["scope"],
            "fact": packet["text"],
        },
        ensure_ascii=False,
    )

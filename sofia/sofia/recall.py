"""Source-linked evidence returned by the agent's memory tools."""

import hashlib

WORKING = 1
DURABLE = 2
RETRY_PREFIX = "sofia-memory-retry:"
MISSING_SEARCH = "Модель не выполнила обязательный поиск в памяти. Повтори сообщение или выбери другую модель."


def memory_packet(user_mid, memory, entry):
    working = memory == "chat"
    key = hashlib.sha256(
        f"{user_mid}/{memory}/{entry['id']}/{entry['version']}".encode()
    ).hexdigest()[:10]
    return {
        "ref": "C" + key,
        "memory": memory,
        "id": entry["id"],
        "version": entry["version"],
        "domain": entry["domain"],
        "scope": entry.get("scope", ""),
        "source_chat": entry["chat"] if working else entry["source_chat"],
        "source_mid": entry["source"] if working else entry["source_mid"],
        "text": entry["text"]
        if working
        else (entry["title"] + "\n" + entry["body"]).strip(),
    }

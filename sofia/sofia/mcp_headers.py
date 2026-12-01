"""Supply one MCP server's HTTP credentials to the native Codex header helper."""

import json
import os
import shlex
import sys
from pathlib import Path
from uuid import UUID

import keyring

SERVICE = "sofia/mcp-pat"


def command(reference):
    parts = [sys.executable]
    if getattr(sys, "frozen", False):
        parts += ["--mcp-headers", reference]
    else:
        parts += ["-I", str(Path(__file__).resolve()), reference]
    if os.name == "nt":
        if any(any(c in p for c in '%!"\r\n') for p in parts):
            raise ValueError(
                "Для этого пути Windows используй PAT из переменной окружения."
            )
        return " ".join('"' + p + '"' for p in parts)
    return shlex.join(parts)


def write_headers(reference):
    reference = str(UUID(reference))
    token = keyring.get_password(SERVICE, reference)
    if not token:
        raise ValueError("Токен MCP недоступен в системном хранилище.")
    os.write(1, json.dumps({"Authorization": "Bearer " + token}).encode() + b"\n")


if __name__ == "__main__":
    write_headers(sys.argv[1])

"""Read-only BFCL fixture server. Record calls for the evaluator."""

import json
from pathlib import Path
import sys


def main():
    definitions = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    log = Path(sys.argv[2])
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        method = request.get("method")
        if method == "initialize":
            result = {
                "protocolVersion": request["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "bfcl", "version": "1"},
            }
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": d["name"],
                        "description": d["description"],
                        "inputSchema": d["parameters"],
                        "annotations": {"readOnlyHint": True},
                    }
                    for d in definitions
                ]
            }
            with log.open("a", encoding="utf-8") as file:
                file.write(json.dumps({"discovered": True}) + "\n")
        elif method == "tools/call":
            params = request["params"]
            with log.open("a", encoding="utf-8") as file:
                file.write(
                    json.dumps(
                        {
                            "name": params["name"],
                            "arguments": params.get("arguments", {}),
                        }
                    )
                    + "\n"
                )
            result = {"content": [{"type": "text", "text": "Function call recorded."}]}
        elif method == "ping":
            result = {}
        else:
            print(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": request["id"],
                        "error": {"code": -32601, "message": "Unsupported method"},
                    }
                ),
                flush=True,
            )
            continue
        print(
            json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}),
            flush=True,
        )


if __name__ == "__main__":
    main()

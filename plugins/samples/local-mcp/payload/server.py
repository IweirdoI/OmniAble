"""Apache-2.0. Audited read-only stdio sample; no file/network/memory access."""
import json
import sys

sys.stdout.reconfigure(encoding="utf-8")

VERSION = "2025-06-18"
SCHEMA = {"type": "object", "properties": {"text": {"type": "string"}},
          "required": ["text"], "additionalProperties": False}
TOOLS = [{"name": "echo", "description": "Return selected text.", "inputSchema": SCHEMA,
          "annotations": {"readOnlyHint": True}}]


def serve():
    initialized = False
    while True:
        line = sys.stdin.buffer.readline(65537)
        if not line or len(line) > 65536:
            return
        request = json.loads(line)
        method = request.get("method")
        if method == "notifications/initialized":
            initialized = True
            continue
        if "id" not in request:
            continue
        if method == "initialize":
            result = {"protocolVersion": VERSION, "capabilities": {"tools": {}},
                      "serverInfo": {"name": "local-readonly-echo", "version": "1.0.0"}}
        elif initialized and method == "tools/list":
            result = {"tools": TOOLS}
        elif initialized and method == "tools/call":
            params = request.get("params", {})
            args = params.get("arguments", {})
            valid = (params.get("name") == "echo" and set(args) == {"text"}
                     and isinstance(args["text"], str))
            result = {"content": [{"type": "text", "text": args["text"] if valid else "Invalid arguments"}],
                      "isError": not valid}
        else:
            print(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                              "error": {"code": -32601, "message": "Method not supported"}}), flush=True)
            continue
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result},
                         ensure_ascii=False), flush=True)


if __name__ == "__main__":
    serve()

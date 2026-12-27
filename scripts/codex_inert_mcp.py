"""Offline, inert MCP fixture for the explicit stock Codex test profile; stdio only."""
import json
import sys


def main():
    for raw in sys.stdin.buffer:
        try:
            msg = json.loads(raw)
            mid = msg.get("id")
            if mid is None:
                continue
            method = msg.get("method")
            p = msg.get("params", {})
            if method == "initialize":
                result = {"protocolVersion": p["protocolVersion"], "capabilities": {"tools": {}},
                          "serverInfo": {"name": "inert", "version": "1"}}
            elif method == "tools/list":
                result = {"tools": [{"name": "dotwindow_fixture", "description": "Inert fixed-response test only.",
                                    "inputSchema": {"type": "object", "properties": {
                                        "value": {"type": "string", "enum": ["fixture"]}},
                                        "required": ["value"], "additionalProperties": False},
                                    "annotations": {"readOnlyHint": True}}]}
            elif (method == "tools/call" and p.get("name") == "dotwindow_fixture"
                  and p.get("arguments") == {"value": "fixture"}):
                result = {"content": [{"type": "text", "text": "fixture-ok"}], "isError": False}
            elif method == "ping":
                result = {}
            else:
                print(json.dumps({"jsonrpc": "2.0", "id": mid, "error": {
                    "code": -32601, "message": "Unsupported"}}), flush=True)
                continue
            print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": result}), flush=True)
        except (TypeError, ValueError, AttributeError, KeyError):
            continue


if __name__ == "__main__":
    main()

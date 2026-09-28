"""Call the Fusion MCP over HTTP. usage: fmcp.py script <file.py> | fmcp.py shot <out.png> [direction]"""
import base64, json, sys, urllib.request

U = "http://127.0.0.1:27182/mcp"
HDR = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


def post(body, sid=None, timeout=900):
    h = dict(HDR)
    if sid:
        h["MCP-Session-Id"] = sid
    r = urllib.request.urlopen(urllib.request.Request(U, json.dumps(body).encode(), h), timeout=timeout)
    raw = r.read().decode()
    if raw.startswith("event:") or raw.startswith("data:"):
        raw = "\n".join(l[5:] for l in raw.splitlines() if l.startswith("data:"))
    return r.headers.get("MCP-Session-Id"), (json.loads(raw) if raw.strip() else None)


sid, _ = post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "cc", "version": "1"}}})
post({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)


def call(name, args):
    _, r = post({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": name, "arguments": args}}, sid)
    return r


if sys.argv[1] == "script":
    r = call("fusion_mcp_execute", {"featureType": "script", "object": {"script": open(sys.argv[2]).read()}})
else:
    args = {"queryType": "screenshot", "direction": sys.argv[3] if len(sys.argv) > 3 else "current",
            "width": 1200, "height": 900, "transparentBackground": False}
    r = call("fusion_mcp_read", args)
for c in (r.get("result") or {}).get("content", []):
    if c.get("type") == "image":
        open(sys.argv[2], "wb").write(base64.b64decode(c["data"]))
        print("saved", sys.argv[2])
    else:
        print(c.get("text", c))
if "error" in r:
    print("ERROR", r["error"])

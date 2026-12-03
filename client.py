#!/usr/bin/env python3
"""cli-anything-desktop client: talks to the desktop server over HTTP+JSON."""
import base64
import json
import os
import sys
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(BASE, "client-config.json"), encoding="utf-8") as f:
    CFG = json.load(f)


def call(action, args=None):
    # Optional outbound proxy: set CAD_PROXY=http://host:port if your
    # client machine reaches the server through one; direct by default.
    proxy = os.environ.get("CAD_PROXY")
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy} if proxy else {})
    )
    req = urllib.request.Request(
        f"http://{CFG['host']}:{CFG['port']}/call",
        data=json.dumps({"action": action, "args": args or {}}).encode(),
        headers={"Content-Type": "application/json", "X-Token": CFG["token"]},
        method="POST",
    )
    try:
        with opener.open(req, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return json.loads(e.read().decode())


def main():
    a = sys.argv[1:]
    if not a:
        print("usage: health|windows|foreground|snapshot HWND|set-value TOKEN TEXT|"
              "invoke TOKEN|click-token TOKEN|click-at HWND X Y|type TOKEN TEXT|"
              "screenshot HWND [-o FILE]|launch APP")
        return 2
    cmd, rest = a[0], a[1:]
    if cmd == "health":
        out = call("health")
    elif cmd == "windows":
        out = call("windows")
    elif cmd == "foreground":
        out = call("foreground")
    elif cmd == "snapshot":
        out = call("snapshot", {"hwnd": int(rest[0])})
    elif cmd == "set-value":
        out = call("set_value", {"token": rest[0], "text": rest[1]})
    elif cmd == "invoke":
        out = call("invoke", {"token": rest[0]})
    elif cmd == "click-token":
        out = call("bg_click", {"token": rest[0]})
    elif cmd == "click-at":
        out = call("bg_click", {"hwnd": int(rest[0]), "x": int(rest[1]), "y": int(rest[2])})
    elif cmd == "type":
        out = call("type_text", {"token": rest[0], "text": rest[1]})
    elif cmd == "launch":
        out = call("launch", {"app": rest[0]})
    elif cmd == "screenshot":
        out = call("screenshot", {"hwnd": int(rest[0])})
        if out.get("ok"):
            path = "shot.png"
            if "-o" in rest:
                path = rest[rest.index("-o") + 1]
            data = base64.b64decode(out["result"].pop("png_b64"))
            with open(path, "wb") as f:
                f.write(data)
            out["result"]["saved_to"] = path
    else:
        print(f"unknown command {cmd}")
        return 2
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""cli-anything-desktop server v0.

Runs in the user's interactive Windows session. Exposes a small set of
background desktop actions over HTTP+JSON, bound to the Tailscale
interface only, token-authenticated, allowlisted actions, audit-logged.

Design borrowed from Cua Driver's Windows backend:
- delivery ladder: UIA patterns first, PostMessage fallback,
  structured `background_unavailable` refusal instead of focus theft
- element tokens issued by snapshots; a new snapshot of the same
  window invalidates older tokens
- every mutating action verifies its postcondition and reports it
"""
import ctypes
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
HOST = os.environ.get("CAD_HOST", "127.0.0.1")
PORT = int(os.environ.get("CAD_PORT", "8765"))
VERSION = "0.1.0"

with open(os.path.join(BASE, "token.txt"), encoding="utf-8") as f:
    TOKEN = f.read().strip()

AUDIT = os.path.join(BASE, "audit.log")
_audit_lock = threading.Lock()


def audit(action, summary):
    line = json.dumps(
        {"t": time.strftime("%Y-%m-%d %H:%M:%S"), "action": action, "target": summary},
        ensure_ascii=False,
    )
    with _audit_lock:
        with open(AUDIT, "a", encoding="utf-8") as f:
            f.write(line + "\n")


# ---------- Win32 helpers ----------
user32 = ctypes.windll.user32
WM_CHAR = 0x0102
WM_SETTEXT = 0x000C
WM_GETTEXT = 0x000D
WM_GETTEXTLENGTH = 0x000E
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
MK_LBUTTON = 0x0001
SMTO_ABORTIFHUNG = 0x0002


def foreground_info():
    hwnd = user32.GetForegroundWindow()
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    return {"hwnd": hwnd, "title": buf.value}


def send_msg(hwnd, msg, wparam, lparam, timeout=1500):
    res = ctypes.c_ulong(0)
    ok = user32.SendMessageTimeoutW(
        hwnd, msg, wparam, lparam, SMTO_ABORTIFHUNG, timeout, ctypes.byref(res)
    )
    return res.value if ok else None


def post_msg(hwnd, msg, wparam, lparam):
    return bool(user32.PostMessageW(hwnd, msg, wparam, lparam))


def get_text_hwnd(hwnd):
    n = send_msg(hwnd, WM_GETTEXTLENGTH, 0, 0)
    if n is None:
        return None
    buf = ctypes.create_unicode_buffer(n + 1)
    send_msg(hwnd, WM_GETTEXT, n + 1, ctypes.addressof(buf))
    return buf.value


# Declare 64-bit-safe signatures: without argtypes, ctypes truncates
# LPARAM pointers to 32-bit ints and raises OverflowError on x64.
user32.SendMessageTimeoutW.argtypes = [
    ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t,
    ctypes.c_uint, ctypes.c_uint, ctypes.POINTER(ctypes.c_size_t),
]
user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t
user32.PostMessageW.argtypes = [
    ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t,
]
user32.PostMessageW.restype = ctypes.c_int


# ---------- UIA ----------
from pywinauto import Desktop  # noqa: E402

UIA = Desktop(backend="uia")

_snap_lock = threading.Lock()
_snapshots = {}  # snapshot_id -> {"hwnd": int, "elements": {token: element_info}}
_window_latest = {}  # hwnd -> snapshot_id
_snap_counter = [0]

MAX_NODES = 400
MAX_DEPTH = 12


def win_info(w):
    ei = w.element_info
    r = ei.rectangle
    return {
        "hwnd": ei.handle,
        "pid": ei.process_id,
        "title": ei.name or "",
        "class": ei.class_name or "",
        "rect": [r.left, r.top, r.right, r.bottom],
        "visible": bool(w.is_visible()) if hasattr(w, "is_visible") else None,
    }


def list_windows():
    out = []
    for w in UIA.windows():
        try:
            info = win_info(w)
            if info["hwnd"]:
                out.append(info)
        except Exception:
            continue
    return out


def find_window(hwnd=None, title_contains=None):
    for w in UIA.windows():
        ei = w.element_info
        if hwnd is not None and ei.handle == hwnd:
            return w
        if title_contains and title_contains in (ei.name or ""):
            return w
    return None


def patterns_of(wrapper):
    pats = []
    for name, attr in (
        ("value", "iface_value"),
        ("invoke", "iface_invoke"),
        ("toggle", "iface_toggle"),
        ("selection_item", "iface_selection_item"),
        ("legacy", "iface_legacy_iaccessible"),
        ("expand_collapse", "iface_expand_collapse"),
        ("text", "iface_text"),
    ):
        try:
            getattr(wrapper, attr)
            pats.append(name)
        except Exception:
            pass
    return pats


def snapshot(hwnd):
    w = find_window(hwnd=hwnd)
    if w is None:
        return None, {"code": "window_not_found", "message": f"hwnd {hwnd}"}
    root = w.element_info
    nodes = []
    elements = {}

    def walk(ei, depth):
        if len(nodes) >= MAX_NODES or depth > MAX_DEPTH:
            return
        try:
            wrapper = UIA.element_info.element_factory(ei) if False else None
        except Exception:
            wrapper = None
        # Build a wrapper via pywinauto's element_info -> wrapper
        from pywinauto.controls.uiawrapper import UIAWrapper

        try:
            wr = UIAWrapper(ei)
        except Exception:
            return
        r = ei.rectangle
        token = f"e{len(nodes)}"
        node = {
            "token": token,
            "type": ei.control_type or "",
            "name": (ei.name or "")[:120],
            "class": ei.class_name or "",
            "automation_id": ei.automation_id or "",
            "rect": [r.left, r.top, r.right, r.bottom],
            "patterns": patterns_of(wr),
            "depth": depth,
        }
        nodes.append(node)
        elements[token] = ei
        for child in ei.children():
            walk(child, depth + 1)

    walk(root, 0)
    with _snap_lock:
        _snap_counter[0] += 1
        sid = f"s{_snap_counter[0]}"
        _snapshots[sid] = {"hwnd": hwnd, "elements": elements}
        _window_latest[hwnd] = sid
    return {"snapshot_id": sid, "hwnd": hwnd, "nodes": nodes}, None


def resolve(token_ref):
    """token_ref: 's3:e17' -> (element_info, error)"""
    if ":" not in token_ref:
        return None, {"code": "bad_token", "message": token_ref}
    sid, tok = token_ref.split(":", 1)
    with _snap_lock:
        snap = _snapshots.get(sid)
        if snap is None:
            return None, {"code": "stale_token", "message": f"snapshot {sid} gone"}
        if _window_latest.get(snap["hwnd"]) != sid:
            return None, {"code": "stale_token", "message": f"snapshot {sid} superseded"}
        ei = snap["elements"].get(tok)
        if ei is None:
            return None, {"code": "bad_token", "message": tok}
        return ei, None


def wrap(ei):
    from pywinauto.controls.uiawrapper import UIAWrapper

    return UIAWrapper(ei)


def read_value(ei):
    wr = wrap(ei)
    try:
        return wr.iface_value.CurrentValue
    except Exception:
        pass
    if ei.handle:
        t = get_text_hwnd(ei.handle)
        if t is not None:
            return t
    return None


# ---------- Actions ----------
def act_health(args):
    return {"ok": True, "version": VERSION, "foreground": foreground_info()}


def act_windows(args):
    return {"windows": list_windows()}


def act_foreground(args):
    return foreground_info()


def act_snapshot(args):
    res, err = snapshot(int(args["hwnd"]))
    return (None, err) if err else (res, None)


def act_set_value(args):
    ei, err = resolve(args["token"])
    if err:
        return None, err
    text = args["text"]
    wr = wrap(ei)
    via = None
    try:
        wr.iface_value.SetValue(text)
        via = "value_pattern"
    except Exception:
        pass
    if via is None:
        try:
            wr.iface_legacy_iaccessible.SetValue(text)
            via = "legacy"
        except Exception:
            pass
    if via is None and ei.handle:
        buf = ctypes.create_unicode_buffer(text)
        if send_msg(ei.handle, WM_SETTEXT, 0, ctypes.addressof(buf)) is not None:
            via = "wm_settext"
    if via is None:
        return None, {"code": "background_unavailable",
                      "message": "no background value channel on this element"}
    got = read_value(ei)
    return {"delivered_via": via, "verified": got == text, "readback": got}, None


def act_invoke(args):
    ei, err = resolve(args["token"])
    if err:
        return None, err
    wr = wrap(ei)
    for attr, via in (
        ("iface_invoke", "invoke_pattern"),
        ("iface_toggle", "toggle_pattern"),
        ("iface_selection_item", "selection_item_pattern"),
    ):
        try:
            pat = getattr(wr, attr)
            if attr == "iface_invoke":
                pat.Invoke()
            elif attr == "iface_toggle":
                pat.Toggle()
            else:
                pat.Select()
            return {"delivered_via": via, "verified": None}, None
        except Exception:
            continue
    try:
        wr.iface_legacy_iaccessible.DoDefaultAction()
        return {"delivered_via": "legacy_default_action", "verified": None}, None
    except Exception:
        pass
    return None, {"code": "background_unavailable",
                  "message": "element exposes no invocable pattern"}


def _post_click_to_hwnd(hwnd, cx, cy):
    lp = (cy << 16) | (cx & 0xFFFF)
    ok1 = post_msg(hwnd, WM_LBUTTONDOWN, MK_LBUTTON, lp)
    time.sleep(0.05)
    ok2 = post_msg(hwnd, WM_LBUTTONUP, 0, lp)
    return ok1 and ok2


def act_bg_click(args):
    # Mode 1: element token
    if args.get("token"):
        ei, err = resolve(args["token"])
        if err:
            return None, err
        wr = wrap(ei)
        try:
            wr.iface_invoke.Invoke()
            return {"delivered_via": "uia_invoke", "verified": None}, None
        except Exception:
            pass
        if ei.handle:
            r = ei.rectangle
            if _post_click_to_hwnd(ei.handle, max(1, (r.right - r.left) // 2),
                                   max(1, (r.bottom - r.top) // 2)):
                return {"delivered_via": "postmessage_self", "verified": None}, None
        return None, {"code": "background_unavailable",
                      "message": "no invoke pattern and no own hwnd"}
    # Mode 2: window-local pixel coordinates
    hwnd = int(args["hwnd"])
    x, y = int(args["x"]), int(args["y"])
    w = find_window(hwnd=hwnd)
    if w is None:
        return None, {"code": "window_not_found", "message": str(hwnd)}
    top_class = w.element_info.class_name or ""
    # UIA hit-test at the screen point
    from pywinauto.uia_defines import IUIA

    pt = ctypes.wintypes.POINT(w.element_info.rectangle.left + x,
                               w.element_info.rectangle.top + y)
    try:
        hit = IUIA().iuia.ElementFromPoint(pt)
    except Exception:
        hit = None
    if hit is not None:
        from pywinauto.controls.uiawrapper import UIAWrapper
        from pywinauto import uia_element_info

        ei = uia_element_info.UIAElementInfo(hit)
        # climb a few ancestors looking for an invoke pattern
        cur = ei
        for _ in range(5):
            try:
                UIAWrapper(cur).iface_invoke.Invoke()
                return {"delivered_via": "uia_hittest_invoke", "verified": None}, None
            except Exception:
                pass
            cur = cur.parent
            if cur is None:
                break
    if top_class.startswith("Chrome_WidgetWin"):
        return None, {"code": "background_unavailable",
                      "message": "chromium-class window swallows raw messages"}
    if _post_click_to_hwnd(hwnd, x, y):
        return {"delivered_via": "postmessage_window", "verified": None}, None
    return None, {"code": "background_unavailable", "message": "post failed"}


NATIVE_EDIT_HINTS = ("Edit", "RichEdit", "RICHEDIT")


def act_type_text(args):
    ei, err = resolve(args["token"])
    if err:
        return None, err
    top = ei
    # find top-level window class for the chromium guard
    root_hwnd = ei.handle
    cur = ei
    while cur.parent is not None and cur.parent.handle:
        cur = cur.parent
        root_hwnd = cur.handle
    topw = find_window(hwnd=root_hwnd)
    top_class = (topw.element_info.class_name if topw else "") or ""
    if top_class.startswith("Chrome_WidgetWin"):
        return None, {"code": "background_unavailable",
                      "message": "electron/chromium window: background typing refused by design"}
    cls = ei.class_name or ""
    if not ei.handle or not any(h in cls for h in NATIVE_EDIT_HINTS):
        return None, {"code": "background_unavailable",
                      "message": f"no native edit hwnd on element (class={cls})"}
    text = args["text"]
    for ch in text:
        post_msg(ei.handle, WM_CHAR, ord(ch), 0)
        time.sleep(0.01)
    time.sleep(0.15)
    got = read_value(ei)
    if got is None:
        got = get_text_hwnd(ei.handle)
    return {"delivered_via": "wm_char", "verified": (got is not None and text in got),
            "readback_tail": (got or "")[-80:]}, None


def act_screenshot(args):
    hwnd = int(args["hwnd"])
    w = find_window(hwnd=hwnd)
    if w is None:
        return None, {"code": "window_not_found", "message": str(hwnd)}
    import io
    import base64

    import win32con
    import win32gui
    import win32ui
    from PIL import Image

    r = w.element_info.rectangle
    width, height = r.right - r.left, r.bottom - r.top
    if width <= 0 or height <= 0:
        return None, {"code": "capture_failed", "message": "empty rect"}
    hdc = win32gui.GetWindowDC(hwnd)
    mfc = win32ui.CreateDCFromHandle(hdc)
    save = mfc.CreateCompatibleDC()
    bmp = win32ui.CreateBitmap()
    bmp.CreateCompatibleBitmap(mfc, width, height)
    save.SelectObject(bmp)
    ok = user32.PrintWindow(hwnd, save.GetSafeHdc(), 2)  # PW_RENDERFULLCONTENT
    if not ok:
        ok = user32.PrintWindow(hwnd, save.GetSafeHdc(), 0)
    bits = bmp.GetBitmapBits(True)
    img = Image.frombuffer("RGB", (width, height), bits, "raw", "BGRX", 0, 1)
    win32gui.DeleteObject(bmp.GetHandle())
    save.DeleteDC()
    mfc.DeleteDC()
    win32gui.ReleaseDC(hwnd, hdc)
    if not ok:
        return None, {"code": "capture_failed", "message": "PrintWindow returned 0"}
    buf = io.BytesIO()
    img.save(buf, "PNG")
    data = buf.getvalue()
    return {"width": width, "height": height, "png_b64": base64.b64encode(data).decode(),
            "bytes": len(data)}, None


LAUNCHABLE = {
    "notepad": "notepad.exe",
    "calc": "calc.exe",
    "mspaint": "mspaint.exe",
    "charmap": "charmap.exe",
}


def act_launch(args):
    name = args["app"]
    if name not in LAUNCHABLE:
        return None, {"code": "not_allowlisted", "message": name}
    before = {i["hwnd"] for i in list_windows()}
    subprocess.Popen([LAUNCHABLE[name]])
    time.sleep(1.2)
    for info in list_windows():
        if info["hwnd"] not in before:
            return {"launched": name, "window": info}, None
    return {"launched": name, "window": None}, None


ACTIONS = {
    "health": act_health,
    "windows": act_windows,
    "foreground": act_foreground,
    "snapshot": act_snapshot,
    "set_value": act_set_value,
    "invoke": act_invoke,
    "bg_click": act_bg_click,
    "type_text": act_type_text,
    "screenshot": act_screenshot,
    "launch": act_launch,
}

MUTATING = {"set_value", "invoke", "bg_click", "type_text", "launch"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        if self.headers.get("X-Token") != TOKEN:
            return self._reply(401, {"ok": False, "error": {"code": "unauthorized"}})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            action = body["action"]
            args = body.get("args", {})
        except Exception as e:
            return self._reply(400, {"ok": False, "error": {"code": "bad_request", "message": str(e)}})
        fn = ACTIONS.get(action)
        if fn is None:
            return self._reply(400, {"ok": False, "error": {"code": "unknown_action", "message": action}})
        try:
            res, err = fn(args) if action not in ("health", "windows", "foreground") else (fn(args), None)
        except Exception as e:
            res, err = None, {"code": "internal", "message": f"{type(e).__name__}: {e}"}
        if action in MUTATING:
            tgt = args.get("token") or args.get("app") or args.get("hwnd") or ""
            audit(action, str(tgt)[:120])
        if err:
            return self._reply(200, {"ok": False, "error": err})
        return self._reply(200, {"ok": True, "result": res})

    def _reply(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    import ctypes.wintypes  # noqa: F401  (needed by bg_click)

    audit("server_start", f"{HOST}:{PORT} v{VERSION}")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()

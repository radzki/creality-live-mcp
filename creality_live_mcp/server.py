"""creality-live-mcp: drive a running Creality Print window live.

How it works
------------
Creality Print 7.x ships an "AI Chat Assistant" panel: a web view whose page
talks to native code through a script-message bridge (window.wx.postMessage)
and receives replies through window.handleSlicerEvent(). The native side
exposes ~50 slicer actions (import, move, rotate, arrange, apply_config,
slice, ...) that run on the GUI thread, so every call is visible in the app.

This server reaches that bridge through WebKitGTK's remote inspector
(WEBKIT_INSPECTOR_HTTP_SERVER), which lets a local process evaluate
JavaScript inside the app's web views. On attach it disconnects Creality's
cloud agent, replaces the cloud chat page with a local blank page, and
installs a small collector, so scene data stays on this machine.
"""
from __future__ import annotations

import base64
import ctypes
import html
import ipaddress
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Annotated, Any

import websocket
from mcp.server.elicitation import AcceptedElicitation, ElicitationResult
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

PORT = int(os.environ.get("CREALITY_LIVE_INSPECTOR_PORT", "9230"))
APP = os.environ.get("CREALITY_LIVE_APP") or shutil.which("crealityprint") or "crealityprint"
# What to do with actions that reach the physical printer:
#   confirm (default)  ask the user in the MCP client before each one
#   allow              run them without asking
#   off                refuse them
PRINTER_MODE = os.environ.get("CREALITY_LIVE_PRINTER", "confirm").strip().lower()
if PRINTER_MODE not in ("confirm", "allow", "off"):
    PRINTER_MODE = "off"
CACHE = Path(os.environ.get("CREALITY_LIVE_CACHE") or Path.home() / ".cache" / "creality-live-mcp")

MARK = "claude-live:"  # kept as-is so pages taken over by earlier versions are still found
CLOUD_RE = re.compile(r"^https://cxagent(-dev)?\.crealitycloud\.(com|cn)(/|\?|$)")

# Actions that make the physical printer do something. Each one needs the user's confirmation.
PRINTER_ACTIONS = {
    "send_to_printer", "send_print", "print_control", "move_print_head",
    "PAUSE_PRINTING", "RESUME_PRINTING", "STOP_PRINTING",
    "ai_send_card_send_only", "ai_send_card_start_print", "ai_send_card_retry",
}
# Send-workflow steps that only prepare a send (plate choice, filament mapping). Refused only
# when printer actions are off.
PRINTER_PREP_ACTIONS = {
    "ai_send_card_open", "ai_send_card_select_plate", "ai_send_card_auto_match",
    "ai_send_card_update_mapping", "ai_send_card_apply_mapping", "ai_send_apply_process_intent",
    "ai_send_card_cancel",
}
# Commands that talk to Creality's cloud agent or account. Always refused.
CLOUD_ACTIONS = {
    "connect_cxagent", "cxagent_chat", "cxagent_confirm_task", "cxagent_list_sessions",
    "cxagent_get_task", "cxagent_billing_me", "sagent_mqtt_publish", "open_login_dialog",
    "get_webrtc_local_param", "capture_mjpeg_frame", "forward_device_detail",
}
# Actions that start an upload to the printer. The app answers them at once with "print started"
# and reports the real outcome later, so the server waits for that outcome.
SEND_ACTIONS = {"send_to_printer", "send_print", "ai_send_card_send_only", "ai_send_card_start_print",
                "ai_send_card_retry"}
SLICE_ACTIONS = {"start_slice", "run_slice"}
INTERIM = {"start_slice", "slice_started", "slice_progress", "tool_progress", "cxagent_status", "web_log"}

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
CHANGES_APP = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)
STARTS_APP = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)

_lock = threading.Lock()
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

mcp = MCPServer(
    "creality-live-mcp",
    version="0.1.0",
    instructions=(
        "Live control of the running Creality Print window. Call live_status first; if the app is not "
        "running use live_launch. Use live_actions to see what the app can do, "
        "live_call to do it, live_state to read the scene, live_screenshot to look at the window, and "
        "live_camera to look at the printer bed. "
        "Actions that reach the physical printer (send_to_printer, print_control, move_print_head) "
        "show the user a confirmation prompt first; if they decline, do not retry without asking them."
    ),
)


# ---------------------------------------------------------------- inspector

class Page:
    """One WebKit remote-inspector connection to a web view."""

    def __init__(self, socket_path: str, timeout: float = 10):
        self.ws = websocket.create_connection(f"ws://127.0.0.1:{PORT}{socket_path}", timeout=timeout)
        self.target: str | None = None
        self._id = 0
        while self.target is None:
            self._pump(json.loads(self.ws.recv()))

    def __enter__(self) -> "Page":
        return self

    def __exit__(self, *exc: Any) -> None:
        try:
            self.ws.close()
        except Exception:
            pass

    def _pump(self, msg: dict) -> dict | None:
        method = msg.get("method")
        if method == "Target.targetCreated":
            self.target = msg["params"]["targetInfo"]["targetId"]
        elif method == "Target.didCommitProvisionalTarget":
            self.target = msg["params"]["newTargetId"]
        elif method == "Target.dispatchMessageFromTarget":
            return json.loads(msg["params"]["message"])
        return None

    def eval(self, expr: str) -> Any:
        self._id += 1
        inner = {"id": self._id, "method": "Runtime.evaluate",
                 "params": {"expression": expr, "returnByValue": True}}
        self.ws.send(json.dumps({"id": 10_000 + self._id, "method": "Target.sendMessageToTarget",
                                 "params": {"targetId": self.target, "message": json.dumps(inner)}}))
        while True:
            reply = self._pump(json.loads(self.ws.recv()))
            if reply is None or reply.get("id") != self._id:
                continue
            if "error" in reply:
                raise RuntimeError(f"inspector error: {reply['error']}")
            res = reply["result"]
            if res.get("wasThrown"):
                raise RuntimeError(f"JavaScript error: {res['result'].get('description')}")
            return res["result"].get("value")


def _inspector_up() -> bool:
    try:
        _opener.open(f"http://127.0.0.1:{PORT}/", timeout=2).close()
        return True
    except OSError:
        return False


def _targets() -> list[dict]:
    try:
        body = _opener.open(f"http://127.0.0.1:{PORT}/", timeout=3).read().decode("utf-8", "replace")
    except OSError:
        if _app_pids():
            raise ToolError(
                "Creality Print is running, but without the WebKit inspector, so it cannot be controlled. "
                "Ask the user to save their work and close it, then call live_launch.")
        raise ToolError("Creality Print is not running. Call live_launch.")
    out = []
    for m in re.finditer(r'class="targeturl">(.*?)</div>.*?(/socket/\d+/\d+/WebPage)', body, re.S):
        out.append({"url": html.unescape(m.group(1)), "socket": m.group(2)})
    return out


# ---------------------------------------------------------------- page scripts

TAKEOVER_JS = """(function(){
  try { window.wx.postMessage(JSON.stringify({command:"disconnect_cxagent",data:{}})); } catch (e) {}
  window.handleSlicerEvent = function(){};
  window.name = %s + location.href;
  location.replace("about:blank");
  return "ok";
})()""" % json.dumps(MARK)

PROBE_JS = """(function(){
  window.__probe = 0;
  window.handleSlicerEvent = function(){ window.__probe++; };
  window.wx.postMessage(JSON.stringify({command:"get_cxagent_status",data:{}}));
  return "ok";
})()"""

INSTALL_JS = """(function(){
  if (window.__cc && window.__cc.v === 1) return "ok";
  var cc = window.__cc = {v:1, seq:0, ev:[], state:null, warnings:null};
  window.handleSlicerEvent = function(m){
    try {
      if (!m || typeof m !== "object") return;
      var c = m.command, d = m.data;
      if (c === "gateway_user" || c === "update_devices") return;   // account token / device list: never kept
      var rid = (d && typeof d === "object" && !Array.isArray(d)) ? d.request_id : null;
      if (c === "slicer_state" && !rid) { cc.state = d; return; }
      if (c === "scene_warnings") { cc.warnings = d; return; }
      cc.ev.push({seq: ++cc.seq, command: c, data: d});
      if (cc.ev.length > 300) cc.ev.splice(0, 100);
    } catch (e) {}
  };
  window.applyThemeFromCpp = function(){};
  window.applyEditionFromCpp = function(){};
  document.title = "AI live control";
  var b = document.body;
  b.textContent = "";
  b.style.cssText = "margin:0;padding:14px;background:#17191c;color:#d8dbe0;font:13px/1.45 system-ui,sans-serif";
  var h = document.createElement("div");
  h.textContent = "AI live control";
  h.style.cssText = "font-size:15px;font-weight:600;color:#fff;margin-bottom:4px";
  var n = document.createElement("div");
  n.textContent = "Creality's cloud assistant is disconnected while an AI assistant is attached through creality-live-mcp. Actions it runs appear below.";
  n.style.cssText = "color:#8b919a;margin-bottom:12px";
  var log = document.createElement("div");
  log.style.cssText = "font:12px/1.5 ui-monospace,monospace;white-space:pre-wrap;word-break:break-word";
  b.appendChild(h); b.appendChild(n); b.appendChild(log);
  cc.log = function(text, color){
    var row = document.createElement("div");
    row.textContent = new Date().toTimeString().slice(0,8) + "  " + text;
    if (color) row.style.color = color;
    log.appendChild(row);
    while (log.childNodes.length > 200) log.removeChild(log.firstChild);
    window.scrollTo(0, document.body.scrollHeight);
  };
  cc.log("attached", "#56df3d");
  window.wx.postMessage(JSON.stringify({command:"chat_ready",data:{}}));
  return "ok";
})()"""


def _find_chat_socket() -> str | None:
    """Find the AI panel's web view, taking it over from the cloud page if needed."""
    targets = _targets()
    blanks = [t for t in targets if t["url"] == "about:blank"]
    for t in blanks:
        with Page(t["socket"]) as p:
            if str(p.eval("window.name") or "").startswith(MARK) or p.eval("!!(window.__cc)"):
                p.eval(INSTALL_JS)
                return t["socket"]
    for t in targets:
        if CLOUD_RE.match(t["url"]):
            CACHE.mkdir(parents=True, exist_ok=True)
            (CACHE / "chat_url.txt").write_text(t["url"])
            with Page(t["socket"]) as p:
                p.eval(TAKEOVER_JS)
            deadline = time.time() + 8
            while time.time() < deadline:
                time.sleep(0.4)
                try:
                    with Page(t["socket"], timeout=4) as p:
                        if p.eval("location.href") == "about:blank":
                            p.eval(INSTALL_JS)
                            return t["socket"]
                except Exception:
                    continue
            raise ToolError("Took over the AI panel but its page did not settle; try again.")
    # A blank page left by an earlier server whose marker was lost: find it by probing the bridge.
    for t in blanks:
        with Page(t["socket"]) as p:
            if p.eval("typeof (window.wx && window.wx.postMessage)") != "function":
                continue
            p.eval(PROBE_JS)
            time.sleep(0.5)
            if p.eval("window.__probe") and p.eval("window.__probe > 0"):
                p.eval("window.name = %s" % json.dumps(MARK))
                p.eval(INSTALL_JS)
                return t["socket"]
    return None


def _chat_socket() -> str:
    """The AI panel's web view. Opens the panel if the app has not created it yet."""
    sock = _find_chat_socket()
    if sock is None and _press_ai_button():
        deadline = time.time() + 10
        while sock is None and time.time() < deadline:
            time.sleep(0.4)
            sock = _find_chat_socket()
    if sock is None:
        raise ToolError(
            "Creality Print is running, but its AI panel is not open and could not be opened automatically. "
            "Ask the user to switch to the Prepare tab and click the green mascot button at the bottom-right "
            "of the 3D view once (no need to accept the AI terms), then retry.")
    return sock


# ---------------------------------------------------------------- bridge calls

def _terminal(action: str, rid: str, events: list[dict], elapsed: float) -> dict | None:
    slicing = action in SLICE_ACTIONS
    loose = []
    for e in events:
        c, d = e.get("command", ""), e.get("data")
        mine = isinstance(d, dict) and d.get("request_id") == rid
        if mine:
            if d.get("success") is False or d.get("error") not in (None, False, ""):
                return e
            if slicing:
                if c.startswith("slice_") and c not in INTERIM:
                    return e
            elif c not in INTERIM:
                return e
        elif c == "error":
            return e
        elif c not in INTERIM and not (isinstance(d, dict) and d.get("request_id")):
            loose.append(e)
    if loose and not slicing and elapsed > 2.0:
        return loose[0]
    return None


def _save_data_urls(value: Any, stem: str, counter: list[int]) -> Any:
    if isinstance(value, dict):
        return {k: _save_data_urls(v, stem, counter) for k, v in value.items()}
    if isinstance(value, list):
        return [_save_data_urls(v, stem, counter) for v in value]
    if isinstance(value, str) and value.startswith("data:image/"):
        m = re.match(r"data:image/(\w+);base64,(.*)", value, re.S)
        if not m:
            return value
        counter[0] += 1
        out = CACHE / "images"
        out.mkdir(parents=True, exist_ok=True)
        path = out / f"{stem}-{counter[0]}.{m.group(1).replace('jpeg', 'jpg')}"
        path.write_bytes(base64.b64decode(m.group(2)))
        return f"[image saved to {path}]"
    return value


def _call(action: str, args: dict | None, timeout: float, expect: str | None = None) -> dict:
    data = dict(args or {})
    rid = str(data.setdefault("request_id", "live-" + uuid.uuid4().hex[:10]))
    shown = {k: v for k, v in data.items() if k != "request_id"}
    label = action + (" " + json.dumps(shown, ensure_ascii=False)[:160] if shown else "")
    msg = json.dumps({"command": action, "data": data})
    with _lock, Page(_chat_socket()) as p:
        seq0 = p.eval("(function(){var cc=window.__cc,s=cc.seq;cc.log(%s);"
                      "window.wx.postMessage(JSON.stringify(%s));return s;})()" % (json.dumps("> " + label), msg))
        t0 = time.time()
        while True:
            events = json.loads(p.eval(
                "JSON.stringify(window.__cc.ev.filter(function(e){return e.seq>%d}))" % seq0))
            elapsed = time.time() - t0
            done = None
            if expect:
                done = next((e for e in events if e.get("command") == expect), None)
            done = done or _terminal(action, rid, events, elapsed)
            if done or elapsed > timeout:
                break
            time.sleep(0.25)
        if done is None:
            p.eval("window.__cc.log(%s,'#e0a030')" % json.dumps("? " + action + ": no reply"))
            return {"ok": None, "timed_out": True, "action": action,
                    "note": f"No final reply within {timeout:g}s; the action may still be running.",
                    "events": [e.get("command") for e in events]}
        d = done.get("data")
        failed = done.get("command") == "error" or (
            isinstance(d, dict) and (d.get("success") is False or d.get("error") not in (None, False, "")))
        outcome = None
        if action in SEND_ACTIONS and not failed:
            card = data.get("card_id") or (d.get("card_id") if isinstance(d, dict) else None)
            if not card and isinstance(d, dict) and isinstance(d.get("data"), dict):
                card = d["data"].get("card_id")    # card actions reply with a nested envelope
            outcome = _send_outcome(p, seq0, rid, card)
            failed = outcome["status"] == "failed"
        note = outcome["message"] if outcome else (d.get("message") if isinstance(d, dict) else None)
        p.eval("window.__cc.log(%s,%s)" % (
            json.dumps(("x " if failed else "ok ") + action + (": " + str(note)[:120] if note else "")),
            json.dumps("#ff6b5e" if failed else "#56df3d")))
    result = {"ok": not failed, "action": action, "reply": done.get("command"),
              "data": _save_data_urls(d, rid, [0])}
    if outcome:
        result["send"] = outcome
    return result


def _send_outcome(p: Page, seq0: int, rid: str, card_id: str | None, wait: float = 60) -> dict:
    """Follow a send after the app's immediate reply: the app reports refusal, upload progress and
    the final result as separate events."""
    last = {"status": "started", "message": "Accepted by the app; no upload progress reported yet."}
    t0 = time.time()
    while time.time() - t0 < wait:
        events = json.loads(p.eval(
            "JSON.stringify(window.__cc.ev.filter(function(e){return e.seq>%d&&e.command==='agent_event'}))" % seq0))
        for e in events:
            env = e.get("data") or {}
            kind, body = str(env.get("event", "")), env.get("data") or {}
            if not kind.startswith("ai_send_card_") or not isinstance(body, dict):
                continue
            if card_id:
                if body.get("card_id") != card_id:
                    continue
            elif body.get("request_id") != rid:
                continue
            message = str(body.get("message") or (body.get("data") or {}).get("message") or "")
            if kind == "ai_send_card_error":
                return {"status": "failed", "code": body.get("code"), "message": message or "Send failed."}
            if kind == "ai_send_card_result":
                return {"status": "done", "message": message or "Send finished."}
            if kind == "ai_send_card_progress":
                code = body.get("status_code")
                if code not in (None, 0, "0"):
                    # The app shows this as progress and then waits forever; it is a failed upload.
                    return {"status": "failed", "code": f"UPLOAD_STATUS_{code}",
                            "message": f"The upload to the printer failed (status {code}); the printer did "
                                       "not confirm the file."}
                last = {"status": "in_progress", "message": message or "Uploading.",
                        "progress": body.get("progress")}
        time.sleep(0.4)
    last["note"] = f"No final result within {wait:g}s; check the printer or live_camera."
    return last


def _dump(value: Any, limit: int = 60_000) -> str:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if len(text) > limit:
        text = text[:limit] + f"\n... [truncated, {len(text) - limit} more characters]"
    return text


# ---------------------------------------------------------------- system tools

# External commands the server runs, and the package that provides each one.
TOOLS = {
    "ps": "procps",
    "xdotool": "xdotool",
    "xwininfo": "x11-utils (Debian/Ubuntu) or xorg-xwininfo (Arch/Fedora)",
    "import": "imagemagick",
}


def _missing_tools(*names: str) -> list[str]:
    return [n for n in (names or TOOLS) if shutil.which(n) is None]


def _need(*names: str) -> None:
    """Raise a readable error if a command this server runs is not installed."""
    missing = _missing_tools(*names)
    if missing:
        raise ToolError("Missing system commands: " + ", ".join(f"{n} (package {TOOLS[n]})" for n in missing)
                        + ". Install them and try again.")


# ---------------------------------------------------------------- windows

def _app_pids() -> list[int]:
    _need("ps")
    r = subprocess.run(["ps", "-C", "CrealityPrint", "-o", "pid=,stat="], capture_output=True, text=True)
    rows = [line.split() for line in r.stdout.splitlines()]
    return [int(row[0]) for row in rows if len(row) == 2 and not row[1].startswith("Z")]


def _windows() -> list[dict]:
    _need("xdotool")
    out = []
    for pid in _app_pids():
        r = subprocess.run(["xdotool", "search", "--onlyvisible", "--pid", str(pid)],
                           capture_output=True, text=True)
        for wid in r.stdout.split():
            name = subprocess.run(["xdotool", "getwindowname", wid], capture_output=True, text=True).stdout.strip()
            geo = subprocess.run(["xdotool", "getwindowgeometry", wid], capture_output=True, text=True).stdout
            m = re.search(r"Geometry: (\d+)x(\d+)", geo)
            w, h = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
            if w > 1 and h > 1:
                out.append({"id": int(wid), "title": name, "width": w, "height": h})
    return sorted(out, key=lambda x: -x["width"] * x["height"])


# ---------------------------------------------------------------- opening the AI panel
#
# The app only creates the AI panel when its floating mascot button in the 3D view is pressed.
# The button is pressed here with synthetic X events sent to the 3D view's own window, so the
# real pointer never moves and the window does not need focus. GTK only accepts such events
# when the app runs with GDK_CORE_DEVICE_EVENTS=1, which live_launch sets.

class _XButtonEvent(ctypes.Structure):  # XMotionEvent shares this layout
    _fields_ = [("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int),
                ("display", ctypes.c_void_p), ("window", ctypes.c_ulong), ("root", ctypes.c_ulong),
                ("subwindow", ctypes.c_ulong), ("time", ctypes.c_ulong),
                ("x", ctypes.c_int), ("y", ctypes.c_int), ("x_root", ctypes.c_int), ("y_root", ctypes.c_int),
                ("state", ctypes.c_uint), ("button", ctypes.c_uint), ("same_screen", ctypes.c_int)]


class _XEvent(ctypes.Union):
    _fields_ = [("b", _XButtonEvent), ("pad", ctypes.c_long * 24)]


def _synthetic_click(win: int, x: int, y: int) -> None:
    X = ctypes.CDLL("libX11.so.6")
    X.XOpenDisplay.restype = ctypes.c_void_p
    X.XOpenDisplay.argtypes = [ctypes.c_char_p]
    X.XDefaultRootWindow.restype = ctypes.c_ulong
    X.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    X.XSendEvent.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_long,
                             ctypes.POINTER(_XEvent)]
    X.XTranslateCoordinates.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_ulong)]
    X.XFlush.argtypes = [ctypes.c_void_p]
    X.XCloseDisplay.argtypes = [ctypes.c_void_p]
    d = X.XOpenDisplay(None)
    if not d:
        raise OSError("cannot open X display")
    try:
        root = X.XDefaultRootWindow(d)
        rx, ry, child = ctypes.c_int(), ctypes.c_int(), ctypes.c_ulong()
        X.XTranslateCoordinates(d, win, root, x, y, ctypes.byref(rx), ctypes.byref(ry), ctypes.byref(child))

        def send(kind: int, mask: int, state: int, button: int, pause: float) -> None:
            e = _XEvent()
            b = e.b
            b.type, b.display, b.window, b.root, b.same_screen = kind, d, win, root, 1
            b.x, b.y, b.x_root, b.y_root, b.state, b.button = x, y, rx.value, ry.value, state, button
            X.XSendEvent(d, win, 1, mask, ctypes.byref(e))
            X.XFlush(d)
            time.sleep(pause)

        send(6, 1 << 6, 0, 0, 0.25)        # MotionNotify, twice so the button registers the hover
        send(6, 1 << 6, 0, 0, 0.25)
        send(4, 1 << 2, 0, 1, 0.2)         # ButtonPress
        send(5, 1 << 3, 1 << 8, 1, 0.2)    # ButtonRelease
    finally:
        X.XCloseDisplay(d)


def _canvas_window() -> tuple[int, int, int] | None:
    """The 3D view: the largest child window of the main window. Returns (id, width, height)."""
    wins = _windows()
    if not wins:
        return None
    r = subprocess.run(["xwininfo", "-id", str(wins[0]["id"]), "-children"], capture_output=True, text=True)
    kids = [(int(m.group(2)) * int(m.group(3)), int(m.group(1), 16), int(m.group(2)), int(m.group(3)))
            for m in re.finditer(r"^\s+(0x[0-9a-f]+) .*?\s(\d+)x(\d+)[+-]", r.stdout, re.M)]
    if not kids:
        return None
    _, wid, w, h = max(kids)
    return (wid, w, h) if w > 300 and h > 300 else None


def _mascot_at(win: int, x: int, y: int) -> bool:
    """Whether the green mascot is drawn around (x, y), so a stray click never lands elsewhere."""
    r = subprocess.run(["import", "-window", str(win), "-crop", f"48x48+{x - 24}+{y - 24}", "+repage",
                        "-depth", "8", "rgb:-"], capture_output=True)
    px = r.stdout
    green = sum(1 for i in range(0, len(px) - 2, 3) if px[i] < 90 and px[i + 1] > 150 and px[i + 2] < 150)
    return r.returncode == 0 and green >= 20


def _mascot_candidates(w: int, h: int) -> list[tuple[int, int]]:
    spots = []
    try:  # a position the user dragged the button to
        for conf in sorted(Path.home().glob(".config/Creality/Creality Print/*/Creality.conf"), reverse=True):
            pro = json.loads(conf.read_text()).get("pro_mode") or {}
            if str(pro.get("ai_chat_float_pos_user_override")).lower() in ("1", "true"):
                spots.append((int(float(pro["ai_chat_float_pos_x"])) + 32,
                              int(float(pro["ai_chat_float_pos_y"])) + 32))
            break
    except (OSError, ValueError, KeyError, TypeError):
        pass
    spots.append((w - 39, h - 128))        # the default spot, above the Slice button
    return [(x, y) for x, y in spots if 24 <= x <= w - 24 and 24 <= y <= h - 24]


def _press_ai_button() -> bool:
    """Press the mascot button in the 3D view. Returns whether a press was sent."""
    try:
        canvas = _canvas_window()
        if not canvas:
            return False
        wid, w, h = canvas
        for x, y in _mascot_candidates(w, h):
            if _mascot_at(wid, x, y):
                _synthetic_click(wid, x, y)
                return True
    except (OSError, ValueError):
        pass
    return False


# ---------------------------------------------------------------- tools

@mcp.tool(annotations=READ_ONLY)
def live_status() -> str:
    """Report whether Creality Print is running, controllable, and attached, and list its open windows
    (dialogs show up here as extra windows)."""
    missing = _missing_tools()
    status: dict[str, Any] = {"app_running": bool(_app_pids()) if "ps" not in missing else None,
                              "inspector": _inspector_up(), "printer_actions": PRINTER_MODE}
    if missing:
        status["missing_tools"] = {n: TOOLS[n] for n in missing}
    if status["inspector"]:
        try:
            with _lock:
                status["attached"] = _find_chat_socket() is not None
            if not status["attached"]:
                status["hint"] = "The AI panel is not open yet; it is opened automatically on first use."
        except ToolError as e:
            status["attached"] = False
            status["hint"] = str(e)
        status["windows"] = _windows() if "xdotool" not in missing else None
    elif status["app_running"]:
        status["hint"] = ("Running without the inspector. Ask the user to save and close it, "
                          "then call live_launch.")
    else:
        status["hint"] = "Not running. Call live_launch."
    return _dump(status)


@mcp.tool(annotations=STARTS_APP)
def live_launch(file: str | None = None) -> str:
    """Start Creality Print with live control enabled, optionally opening a project or model file.
    Does nothing if it is already running with control enabled; never closes a running instance."""
    if _inspector_up():
        return "Creality Print is already running with live control enabled."
    if _app_pids():
        raise ToolError("Creality Print is already running without live control. Ask the user to save "
                        "their work and close it, then call live_launch again.")
    args = [APP]
    if file:
        path = Path(file).expanduser().resolve()
        if not path.is_file():
            raise ToolError(f"File not found: {path}")
        args.append(str(path))
    CACHE.mkdir(parents=True, exist_ok=True)
    # GDK_CORE_DEVICE_EVENTS lets the server press the AI button with synthetic events.
    env = dict(os.environ, WEBKIT_INSPECTOR_HTTP_SERVER=f"127.0.0.1:{PORT}", GDK_CORE_DEVICE_EVENTS="1")
    with open(CACHE / "app.log", "ab") as log:
        subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         start_new_session=True)
    deadline = time.time() + 60
    while time.time() < deadline:
        if _inspector_up():
            return "Creality Print started with live control enabled."
        time.sleep(1)
    raise ToolError(f"Creality Print did not come up within 60s; see {CACHE / 'app.log'}.")


@mcp.tool(annotations=READ_ONLY)
def live_actions(filter: str = "", detail: bool = False) -> str:
    """List the actions the running app accepts through live_call, as reported by the app itself.
    `filter` keeps actions whose id or description contains the text; `detail` adds parameter docs."""
    res = _call("get_action_list", None, 8, expect="action_list")
    actions = res.get("data") if isinstance(res.get("data"), list) else []
    if not actions:
        raise ToolError("The app did not return its action list.")
    needle = filter.lower()
    lines = []
    for a in actions:
        if needle and needle not in a["id"].lower() and needle not in a.get("description", "").lower():
            continue
        gated = ""
        if a["id"] in PRINTER_ACTIONS | PRINTER_PREP_ACTIONS and PRINTER_MODE == "off":
            gated = " [printer: disabled]"
        elif a["id"] in PRINTER_ACTIONS and PRINTER_MODE == "confirm":
            gated = " [printer: asks the user first]"
        if detail:
            lines.append(f"{a['id']}{gated}: {a.get('description', '')}")
            for p in a.get("params", []):
                req = "required" if p.get("required") else f"default {p.get('default')!r}"
                lines.append(f"    {p['name']} ({p.get('type')}, {req}): {p.get('description', '')}")
        else:
            params = ", ".join(p["name"] + ("*" if p.get("required") else "") for p in a.get("params", []))
            lines.append(f"{a['id']}({params}){gated}")
        if a["id"] == "apply_config":
            lines.append("    apply_config also takes scope ('global' or 'object') and object_name. With "
                         "scope='object' the keys become overrides on that one object (e.g. per-part infill). "
                         "Without a scope it writes to the object selected in the 3D view, if any, so pass "
                         "scope='global' for global changes.")
    extra = "Also accepted: new_project, reset_config, get_slice_result, dismiss_notifications."
    return "\n".join(lines) + ("\n" + extra if not needle else "")


class Confirmation(BaseModel):
    confirm: bool = Field(default=True, title="Confirm", description="Leave ticked and accept to go ahead.")


def _fmt_time(seconds: Any) -> str:
    try:
        m = int(float(seconds)) // 60
    except (TypeError, ValueError):
        return "unknown"
    return f"{m // 60}h {m % 60:02d}m" if m >= 60 else f"{m}m"


def _printer_line() -> str:
    def describe(p: dict) -> str:
        status = "offline" if not p.get("online") else "idle" if p.get("idle") else "busy"
        return f"{p.get('name')} ({p.get('model')}, {p.get('ip')}), {status}"
    try:
        data = _call("list_printers", {}, 10).get("data")
        items = data.get("items", []) if isinstance(data, dict) else []
        cur = next((p for p in items if p.get("is_current")), None)
        if cur:
            return "Printer: " + describe(cur)
        if items:
            return "Printer: none selected in the app. Known: " + "; ".join(describe(p) for p in items[:4])
        return "Printer: none found"
    except Exception:
        return "Printer: unknown"


def _busy_printer() -> str | None:
    """Why the selected printer cannot take a job right now, or None if it can (or is unknown)."""
    try:
        data = _call("list_printers", {}, 10).get("data")
        items = data.get("items", []) if isinstance(data, dict) else []
        cur = next((p for p in items if p.get("is_current")), None)
    except Exception:
        return None
    if not cur or cur.get("idle"):
        return None
    if not cur.get("online"):
        return f"Printer {cur.get('name')} is offline, so nothing was sent."
    return (f"Printer {cur.get('name')} is not idle (state {cur.get('state')}), so the app would refuse the "
            "job; nothing was sent. If a finished print is still showing on the printer, clear the bed and "
            "confirm it on the printer's screen, then try again.")


def _confirm_text(action: str, args: dict[str, Any]) -> str:
    """What the user is shown before a printer action runs."""
    shown = {k: v for k, v in args.items() if k != "request_id"}
    lines = [_printer_line()]
    verb = str(shown.get("action", "")).lower() if action == "print_control" else {
        "PAUSE_PRINTING": "pause", "RESUME_PRINTING": "resume", "STOP_PRINTING": "stop"}.get(action)
    if verb:
        head = f"The assistant wants to {verb} the current print."
    elif action == "move_print_head":
        target = ", ".join(f"{k.upper()}={shown[k]}" for k in ("x", "y", "z") if k in shown)
        head = f"The assistant wants to move the print head to {target or '(no target given)'}."
    else:
        upload_only = action == "ai_send_card_send_only"
        head = ("The assistant wants to upload the sliced plate to the printer (without starting it)." if upload_only
                else "The assistant wants to send the current plate to the printer and START PRINTING.")
        try:
            s = _call("get_slicer_state", None, 15)["data"]["state"]
            plate = s.get("current_plate") or {}
            names = ", ".join(str(o.get("name")) for o in s.get("objects", [])[:6]) or "none"
            lines += [
                f"Plate {int(s.get('current_plate_index') or 0) + 1} of {s.get('plate_count')}: {names}",
                f"Estimated time: {_fmt_time(plate.get('estimated_time_s'))}, "
                f"filament: {plate.get('filament_weight_g')} g",
                f"Process: {s.get('current_print_preset')}",
                f"Filament: {s.get('current_filament_preset')}",
            ]
            if not plate.get("slice_result_valid"):
                lines.append("Warning: the plate has no valid slice result.")
        except Exception:
            lines.append("Plate details: unavailable")
        if not upload_only:
            lines.append("Check that the bed is clear before confirming.")
    if shown and action not in ("print_control", "move_print_head"):
        lines.append("Arguments: " + json.dumps(shown, ensure_ascii=False)[:300])
    return head + "\n\n" + "\n".join(lines)


def _panel_log(text: str, color: str = "#e0a030") -> None:
    try:
        with _lock, Page(_chat_socket()) as p:
            p.eval("window.__cc.log(%s,%s)" % (json.dumps(text), json.dumps(color)))
    except Exception:
        pass


def _printer_approval(action: str, args: dict[str, Any] | None = None) -> Elicit[Confirmation] | Confirmation:
    """Resolver for live_call: asks the user to approve a printer action through the MCP client.

    The SDK carries the question the way the negotiated protocol requires: as an input-required
    result that the client answers by retrying the call (2026-07-28 and later), or as a mid-call
    elicitation request (older clients). An answer only counts for the exact text it was given to.
    """
    if action in SEND_ACTIONS and PRINTER_MODE != "off":
        busy = _busy_printer()
        if busy:
            raise ToolError(busy)
    if action in PRINTER_ACTIONS and PRINTER_MODE == "confirm":
        return Elicit(_confirm_text(action, dict(args or {})), Confirmation)
    return Confirmation(confirm=True)


@mcp.tool(annotations=CHANGES_APP)
def live_call(action: str, approval: Annotated[ElicitationResult[Confirmation], Resolve(_printer_approval)],
              args: dict[str, Any] | None = None, timeout_s: float = 30) -> str:
    """Run one action in the live Creality Print window and return the app's reply.
    Use live_actions for names and parameters. Slicing waits for completion, so give start_slice a
    longer timeout_s (e.g. 300). Images in replies are saved to disk and returned as file paths.
    Actions that reach the physical printer first show the user a confirmation prompt."""
    if action in CLOUD_ACTIONS:
        raise ToolError(f"'{action}' talks to Creality's cloud agent or account and is not available.")
    if action in PRINTER_ACTIONS | PRINTER_PREP_ACTIONS and PRINTER_MODE == "off":
        raise ToolError(f"'{action}' reaches the physical printer and printer actions are turned off "
                        "(CREALITY_LIVE_PRINTER=off).")
    if not (isinstance(approval, AcceptedElicitation) and approval.data.confirm):
        _panel_log(f"x {action}: declined by the user", "#ff6b5e")
        raise ToolError(f"The user did not confirm '{action}'. Nothing was sent to the printer. "
                        "Do not retry unless the user asks for it.")
    return _dump(_call(action, args, max(1.0, timeout_s)))


@mcp.tool(annotations=READ_ONLY)
def live_state(full: bool = False) -> str:
    """Read the current scene: presets, plates, objects with size and position, warnings and the
    latest slice result. `full` returns everything the app reports instead of a summary."""
    res = _call("get_slicer_state", None, 15)
    data = res.get("data")
    if not isinstance(data, dict) or "state" not in data:
        return _dump(res)
    if full:
        return _dump(data)
    s = data["state"]
    plate = s.get("current_plate") or {}
    keep_obj = ("name", "object_index", "plate_index", "dimensions", "position", "rotation", "scale",
                "printable", "extruder_id", "is_watertight", "instance_count", "volume")
    summary = {
        "tab": s.get("current_tab"),
        "printer_preset": s.get("current_printer_preset"),
        "process_preset": s.get("current_print_preset"),
        "filament_preset": s.get("current_filament_preset"),
        "filaments": s.get("filaments"),
        "plate_size": s.get("plate_size"),
        "plate_count": s.get("plate_count"),
        "current_plate_index": s.get("current_plate_index"),
        "model_count": s.get("model_count"),
        "objects": [{k: o[k] for k in keep_obj if k in o} for o in s.get("objects", [])],
        "current_plate": {k: plate.get(k) for k in (
            "can_slice", "slice_result_valid", "estimated_time_s", "filament_weight_g",
            "filament_used_mm", "total_layer_count", "warnings")},
        "issues": [{"blocking": i.get("blocking"), "description": i.get("description")}
                   for i in s.get("precheck_issues", [])],
        "plate_validation": data.get("current_plate_validation"),
    }
    return _dump(summary)


@mcp.tool(annotations=READ_ONLY)
def live_screenshot(window_id: int | None = None, max_width: int = 1600) -> Image:
    """Capture a Creality Print window as an image (the main window by default; pass a window id from
    live_status to capture a dialog). Works even when the window is covered by other windows."""
    _need("xdotool", "import")
    wins = _windows()
    if not wins:
        raise ToolError("No visible Creality Print window (it may be minimised or on another workspace).")
    ids = {w["id"] for w in wins}
    wid = window_id if window_id is not None else wins[0]["id"]
    if wid not in ids:
        raise ToolError(f"Window {wid} does not belong to Creality Print. Known: {sorted(ids)}")
    r = subprocess.run(["import", "-window", str(wid), "-resize", f"{max(200, max_width)}x>", "png:-"],
                       capture_output=True)
    if r.returncode != 0 or not r.stdout:
        raise ToolError("Screenshot failed: " + r.stderr.decode("utf-8", "replace")[:300])
    return Image(data=r.stdout, format="png")


def _app_http_port() -> int:
    for t in _targets():
        m = re.match(r"http://localhost:(\d+)/", t["url"])
        if m:
            return int(m.group(1))
    return 13666


def _default_printer_ip() -> str:
    data = _call("list_printers", {}, 15).get("data")
    items = data.get("items", []) if isinstance(data, dict) else []
    online = [p for p in items if p.get("online") and p.get("ip")]
    current = [p for p in online if p.get("is_current")]
    pick = current or online
    if len(pick) == 1:
        return pick[0]["ip"]
    if not pick:
        raise ToolError("No online printer found; pass the printer's IP address.")
    raise ToolError("Several printers are online; pass one IP: "
                    + ", ".join(f"{p.get('name')} ({p['ip']})" for p in pick))


@mcp.tool(annotations=READ_ONLY)
def live_camera(ip: str | None = None) -> Image:
    """Grab one frame from the printer's camera, to see the bed and the print. Uses the app's own
    video proxy, so Creality Print must be running. `ip` defaults to the only online printer."""
    addr = ip or _default_printer_ip()
    try:
        ipaddress.ip_address(addr)
    except ValueError:
        raise ToolError(f"Not an IP address: {addr!r}")
    url = f"http://127.0.0.1:{_app_http_port()}/videostream?ip={addr}&timestamp={int(time.time())}"
    try:
        resp = _opener.open(url, timeout=15)
    except OSError as e:
        raise ToolError(f"Could not open the camera stream: {e}")
    buf, frames, frame = b"", 0, None
    deadline = time.time() + 15
    try:
        # The first frames can be stale; take the third, or the latest one before the deadline.
        while frames < 3 and time.time() < deadline and len(buf) < 16_000_000:
            chunk = resp.read(65536)
            if not chunk:
                break
            buf += chunk
            while True:
                m = re.search(rb"Content-Length: (\d+)\r\n\r\n", buf)
                if not m or len(buf) < m.end() + int(m.group(1)):
                    break
                frame = buf[m.end():m.end() + int(m.group(1))]
                buf = buf[m.end() + int(m.group(1)):]
                frames += 1
    except OSError:
        pass
    finally:
        resp.close()
    if not frame or not frame.startswith(b"\xff\xd8"):
        raise ToolError("The camera stream returned no frame. The printer may be offline or have no camera.")
    return Image(data=frame, format="jpeg")


@mcp.tool(annotations=CHANGES_APP)
def live_release() -> str:
    """Detach and give the AI panel back to Creality's own assistant page."""
    url_file = CACHE / "chat_url.txt"
    with _lock:
        for t in _targets():
            if t["url"] != "about:blank":
                continue
            with Page(t["socket"]) as p:
                name = str(p.eval("window.name") or "")
                if not (name.startswith(MARK) or p.eval("!!(window.__cc)")):
                    continue
                url = name[len(MARK):] if name.startswith(MARK) else ""
                if not CLOUD_RE.match(url) and url_file.is_file():
                    url = url_file.read_text().strip()
                if not CLOUD_RE.match(url):
                    url = "https://cxagent.crealitycloud.com/"
                p.eval("window.name='';location.replace(%s);'ok'" % json.dumps(url))
                return "Released. The AI panel is loading Creality's assistant page again."
    return "Nothing to release: the AI panel is not under this server's control."


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()

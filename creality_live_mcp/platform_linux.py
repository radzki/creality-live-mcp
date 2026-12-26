"""Linux: WebKitGTK's remote inspector and X11 tools."""
from __future__ import annotations

import ctypes
import html
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import websocket
from mcp.server.mcpserver.exceptions import ToolError

from .common import PORT, opener

INSPECTOR = "WebKit inspector"
CACHE_DIR = Path.home() / ".cache" / "creality-live-mcp"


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


def inspector_up() -> bool:
    try:
        opener.open(f"http://127.0.0.1:{PORT}/", timeout=2).close()
        return True
    except OSError:
        return False


def targets() -> list[dict]:
    """The app's web views. Raises OSError when the inspector is not reachable."""
    body = opener.open(f"http://127.0.0.1:{PORT}/", timeout=3).read().decode("utf-8", "replace")
    out = []
    for m in re.finditer(r'class="targeturl">(.*?)</div>.*?(/socket/\d+/\d+/WebPage)', body, re.S):
        out.append({"url": html.unescape(m.group(1)), "socket": m.group(2)})
    return out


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

def app_pids() -> list[int]:
    _need("ps")
    r = subprocess.run(["ps", "-C", "CrealityPrint", "-o", "pid=,stat="], capture_output=True, text=True)
    rows = [line.split() for line in r.stdout.splitlines()]
    return [int(row[0]) for row in rows if len(row) == 2 and not row[1].startswith("Z")]


def windows() -> list[dict]:
    _need("xdotool")
    out = []
    for pid in app_pids():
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
#
# GTK also drops pointer events while it believes the pointer is outside the app's top-level
# window, which is the case when the real pointer is elsewhere or the screen is locked. An
# EnterNotify sent to the top-level window first makes it accept the press.

class _XButtonEvent(ctypes.Structure):  # XMotionEvent shares this layout
    _fields_ = [("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int),
                ("display", ctypes.c_void_p), ("window", ctypes.c_ulong), ("root", ctypes.c_ulong),
                ("subwindow", ctypes.c_ulong), ("time", ctypes.c_ulong),
                ("x", ctypes.c_int), ("y", ctypes.c_int), ("x_root", ctypes.c_int), ("y_root", ctypes.c_int),
                ("state", ctypes.c_uint), ("button", ctypes.c_uint), ("same_screen", ctypes.c_int)]


class _XCrossingEvent(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int),
                ("display", ctypes.c_void_p), ("window", ctypes.c_ulong), ("root", ctypes.c_ulong),
                ("subwindow", ctypes.c_ulong), ("time", ctypes.c_ulong),
                ("x", ctypes.c_int), ("y", ctypes.c_int), ("x_root", ctypes.c_int), ("y_root", ctypes.c_int),
                ("mode", ctypes.c_int), ("detail", ctypes.c_int), ("same_screen", ctypes.c_int),
                ("focus", ctypes.c_int), ("state", ctypes.c_uint)]


class _XEvent(ctypes.Union):
    _fields_ = [("b", _XButtonEvent), ("c", _XCrossingEvent), ("pad", ctypes.c_long * 24)]


def click(win: int, x: int, y: int) -> None:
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
    X.XQueryTree.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint)]
    X.XFree.argtypes = [ctypes.c_void_p]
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

        # EnterNotify on the top-level window (the 3D view's parent), at the same spot.
        tree_root, top, kids, count = ctypes.c_ulong(), ctypes.c_ulong(), ctypes.c_void_p(), ctypes.c_uint()
        if X.XQueryTree(d, win, ctypes.byref(tree_root), ctypes.byref(top), ctypes.byref(kids),
                        ctypes.byref(count)):
            if kids:
                X.XFree(kids)
            if top.value and top.value != root:
                tx, ty = ctypes.c_int(), ctypes.c_int()
                X.XTranslateCoordinates(d, win, top.value, x, y, ctypes.byref(tx), ctypes.byref(ty),
                                        ctypes.byref(child))
                e = _XEvent()
                c = e.c
                c.type, c.display, c.window, c.root, c.same_screen, c.focus = 7, d, top.value, root, 1, 1
                c.x, c.y, c.x_root, c.y_root, c.detail = tx.value, ty.value, rx.value, ry.value, 3
                X.XSendEvent(d, top.value, 1, 1 << 4, ctypes.byref(e))   # detail 3: NotifyNonlinear
                X.XFlush(d)
                time.sleep(0.2)

        send(6, 1 << 6, 0, 0, 0.25)        # MotionNotify, twice so the button registers the hover
        send(6, 1 << 6, 0, 0, 0.25)
        send(4, 1 << 2, 0, 1, 0.2)         # ButtonPress
        send(5, 1 << 3, 1 << 8, 1, 0.2)    # ButtonRelease
    finally:
        X.XCloseDisplay(d)


def canvas_window() -> tuple[int, int, int] | None:
    """The 3D view: the largest child window of the main window. Returns (id, width, height)."""
    wins = windows()
    if not wins:
        return None
    r = subprocess.run(["xwininfo", "-id", str(wins[0]["id"]), "-children"], capture_output=True, text=True)
    kids = [(int(m.group(2)) * int(m.group(3)), int(m.group(1), 16), int(m.group(2)), int(m.group(3)))
            for m in re.finditer(r"^\s+(0x[0-9a-f]+) .*?\s(\d+)x(\d+)[+-]", r.stdout, re.M)]
    if not kids:
        return None
    _, wid, w, h = max(kids)
    return (wid, w, h) if w > 300 and h > 300 else None


def check_screenshot_tools() -> None:
    _need("xdotool", "import")


def ui_scale(window: int) -> float:
    return 1.0


def pixels(window: int, x: int, y: int, w: int, h: int) -> bytes:
    """RGB bytes of a rectangle in a window."""
    r = subprocess.run(["import", "-window", str(window), "-crop", f"{w}x{h}+{x}+{y}", "+repage",
                        "-depth", "8", "rgb:-"], capture_output=True)
    if r.returncode != 0:
        raise OSError("import failed")
    return r.stdout


def screenshot(window: int, max_width: int) -> bytes:
    check_screenshot_tools()
    r = subprocess.run(["import", "-window", str(window), "-resize", f"{max_width}x>", "png:-"],
                       capture_output=True)
    if r.returncode != 0 or not r.stdout:
        raise OSError(r.stderr.decode("utf-8", "replace")[:300])
    return r.stdout


# ---------------------------------------------------------------- the app

def config_files() -> list[Path]:
    return sorted(Path.home().glob(".config/Creality/Creality Print/*/Creality.conf"), reverse=True)


def default_app() -> str:
    return shutil.which("crealityprint") or "crealityprint"


def launch(args: list[str], log: Any) -> str:
    # GDK_CORE_DEVICE_EVENTS lets the server press the AI button with synthetic events.
    env = dict(os.environ, WEBKIT_INSPECTOR_HTTP_SERVER=f"127.0.0.1:{PORT}", GDK_CORE_DEVICE_EVENTS="1")
    subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    return ""

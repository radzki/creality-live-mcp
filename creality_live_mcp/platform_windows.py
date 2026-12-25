"""Windows: WebView2's DevTools port and Win32 calls.

Creality Print's web views are WebView2 controls. WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS makes
their browser process open a Chrome DevTools Protocol port on 127.0.0.1.
"""
from __future__ import annotations

import ctypes
import io
import json
import os
import shutil
import subprocess
import winreg
from ctypes import wintypes as wt
from pathlib import Path
from typing import Any

import websocket
from PIL import Image as PILImage

from .common import PORT, opener

INSPECTOR = "WebView2 debugging port"
TOOLS: dict[str, str] = {}  # no external commands needed
CACHE_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "creality-live-mcp"
EXE = "CrealityPrint.exe"
BROWSER_ARGS = "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_dwmapi = ctypes.WinDLL("dwmapi")
_ENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)


def _declare(lib: Any, name: str, res: Any, *args: Any) -> None:
    fn = getattr(lib, name)
    fn.restype, fn.argtypes = res, args


class _ProcessEntry(ctypes.Structure):
    _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
                ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", wt.LONG), ("dwFlags", wt.DWORD),
                ("szExeFile", wt.WCHAR * 260)]


class _BitmapInfoHeader(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG), ("biPlanes", wt.WORD),
                ("biBitCount", wt.WORD), ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD),
                ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                ("biClrImportant", wt.DWORD)]


_declare(_user32, "EnumWindows", wt.BOOL, _ENUMPROC, wt.LPARAM)
_declare(_user32, "EnumChildWindows", wt.BOOL, wt.HWND, _ENUMPROC, wt.LPARAM)
_declare(_user32, "GetWindowThreadProcessId", wt.DWORD, wt.HWND, ctypes.POINTER(wt.DWORD))
_declare(_user32, "IsWindowVisible", wt.BOOL, wt.HWND)
_declare(_user32, "IsIconic", wt.BOOL, wt.HWND)
_declare(_user32, "GetWindowRect", wt.BOOL, wt.HWND, ctypes.POINTER(wt.RECT))
_declare(_user32, "GetClientRect", wt.BOOL, wt.HWND, ctypes.POINTER(wt.RECT))
_declare(_user32, "ClientToScreen", wt.BOOL, wt.HWND, ctypes.POINTER(wt.POINT))
_declare(_user32, "GetWindowTextW", ctypes.c_int, wt.HWND, wt.LPWSTR, ctypes.c_int)
_declare(_user32, "GetClassNameW", ctypes.c_int, wt.HWND, wt.LPWSTR, ctypes.c_int)
_declare(_user32, "GetAncestor", wt.HWND, wt.HWND, wt.UINT)
_declare(_user32, "GetDpiForWindow", wt.UINT, wt.HWND)
_declare(_user32, "PostMessageW", wt.BOOL, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
_declare(_user32, "GetDC", wt.HDC, wt.HWND)
_declare(_user32, "ReleaseDC", ctypes.c_int, wt.HWND, wt.HDC)
_declare(_user32, "PrintWindow", wt.BOOL, wt.HWND, wt.HDC, wt.UINT)
_declare(_user32, "SetThreadDpiAwarenessContext", ctypes.c_void_p, ctypes.c_void_p)
_declare(_gdi32, "CreateCompatibleDC", wt.HDC, wt.HDC)
_declare(_gdi32, "CreateCompatibleBitmap", wt.HBITMAP, wt.HDC, ctypes.c_int, ctypes.c_int)
_declare(_gdi32, "SelectObject", wt.HGDIOBJ, wt.HDC, wt.HGDIOBJ)
_declare(_gdi32, "DeleteObject", wt.BOOL, wt.HGDIOBJ)
_declare(_gdi32, "DeleteDC", wt.BOOL, wt.HDC)
_declare(_gdi32, "GetDIBits", ctypes.c_int, wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p,
         ctypes.c_void_p, wt.UINT)
_declare(_kernel32, "CreateToolhelp32Snapshot", wt.HANDLE, wt.DWORD, wt.DWORD)
_declare(_kernel32, "Process32FirstW", wt.BOOL, wt.HANDLE, ctypes.POINTER(_ProcessEntry))
_declare(_kernel32, "Process32NextW", wt.BOOL, wt.HANDLE, ctypes.POINTER(_ProcessEntry))
_declare(_kernel32, "CloseHandle", wt.BOOL, wt.HANDLE)
_declare(_kernel32, "IsProcessInJob", wt.BOOL, wt.HANDLE, wt.HANDLE, ctypes.POINTER(wt.BOOL))
_declare(_dwmapi, "DwmGetWindowAttribute", ctypes.c_long, wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD)


def _physical_pixels() -> None:
    """Work in real pixels on this thread (per-monitor DPI awareness v2). Tools run on worker threads."""
    _user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))


# ---------------------------------------------------------------- inspector

class Page:
    """One DevTools connection to a web view."""

    def __init__(self, socket_path: str, timeout: float = 10):
        self.ws = websocket.create_connection(f"ws://127.0.0.1:{PORT}{socket_path}", timeout=timeout,
                                              suppress_origin=True)
        self._id = 0

    def __enter__(self) -> "Page":
        return self

    def __exit__(self, *exc: Any) -> None:
        try:
            self.ws.close()
        except Exception:
            pass

    def eval(self, expr: str) -> Any:
        self._id += 1
        self.ws.send(json.dumps({"id": self._id, "method": "Runtime.evaluate",
                                 "params": {"expression": expr, "returnByValue": True}}))
        while True:
            reply = json.loads(self.ws.recv())
            if reply.get("id") != self._id:
                continue
            if "error" in reply:
                raise RuntimeError(f"inspector error: {reply['error']}")
            res = reply["result"]
            if "exceptionDetails" in res:
                raise RuntimeError(f"JavaScript error: {res['result'].get('description')}")
            return res["result"].get("value")


def inspector_up() -> bool:
    try:
        with opener.open(f"http://127.0.0.1:{PORT}/json/version", timeout=2) as r:
            return "webSocketDebuggerUrl" in json.load(r)
    except (OSError, ValueError):
        return False


def targets() -> list[dict]:
    """The app's web views. Raises OSError when the inspector is not reachable."""
    with opener.open(f"http://127.0.0.1:{PORT}/json/list", timeout=3) as r:
        return [{"url": t["url"], "socket": f"/devtools/page/{t['id']}"}
                for t in json.load(r) if t.get("type") == "page"]


# ---------------------------------------------------------------- windows

def app_pids() -> list[int]:
    snap = _kernel32.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if snap in (None, ctypes.c_void_p(-1).value):
        raise OSError("cannot list processes")
    try:
        entry, pids = _ProcessEntry(dwSize=ctypes.sizeof(_ProcessEntry)), []
        more = _kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while more:
            if entry.szExeFile.lower() == EXE.lower():
                pids.append(entry.th32ProcessID)
            more = _kernel32.Process32NextW(snap, ctypes.byref(entry))
        return pids
    finally:
        _kernel32.CloseHandle(snap)


def _size(hwnd: int) -> tuple[int, int]:
    r = wt.RECT()
    _user32.GetWindowRect(hwnd, ctypes.byref(r))
    return r.right - r.left, r.bottom - r.top


def _text(fn: Any, hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(512)
    fn(hwnd, buf, 512)
    return buf.value


def windows() -> list[dict]:
    _physical_pixels()
    pids, out = set(app_pids()), []

    def visit(hwnd: int, _: int) -> bool:
        pid, cloaked = wt.DWORD(), wt.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids and _user32.IsWindowVisible(hwnd) and not _user32.IsIconic(hwnd):
            _dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), 4)  # DWMWA_CLOAKED
            w, h = _size(hwnd)
            if not cloaked.value and w > 1 and h > 1:
                out.append({"id": int(hwnd), "title": _text(_user32.GetWindowTextW, hwnd), "width": w, "height": h})
        return True

    if pids:
        _user32.EnumWindows(_ENUMPROC(visit), 0)
    return sorted(out, key=lambda x: -x["width"] * x["height"])


def _capture(hwnd: int) -> PILImage.Image:
    """A top-level window's pixels, including OpenGL and web content, even when it is covered."""
    _physical_pixels()
    w, h = _size(hwnd)
    if w < 1 or h < 1:
        raise OSError("the window is gone")
    screen = _user32.GetDC(None)
    dc = _gdi32.CreateCompatibleDC(screen)
    bmp = _gdi32.CreateCompatibleBitmap(screen, w, h)
    old = _gdi32.SelectObject(dc, bmp)
    try:
        if not _user32.PrintWindow(hwnd, dc, 2):  # PW_RENDERFULLCONTENT
            raise OSError("PrintWindow failed")
        _gdi32.SelectObject(dc, old)
        head = _BitmapInfoHeader(biSize=ctypes.sizeof(_BitmapInfoHeader), biWidth=w, biHeight=-h,
                                 biPlanes=1, biBitCount=32)
        buf = ctypes.create_string_buffer(w * h * 4)
        if _gdi32.GetDIBits(dc, bmp, 0, h, buf, ctypes.byref(head), 0) != h:
            raise OSError("GetDIBits failed")
        return PILImage.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1)
    finally:
        _gdi32.DeleteObject(bmp)
        _gdi32.DeleteDC(dc)
        _user32.ReleaseDC(None, screen)


def screenshot(window: int, max_width: int) -> bytes:
    img = _capture(window)
    if img.width > max_width:
        img = img.resize((max_width, max(1, round(img.height * max_width / img.width))), PILImage.LANCZOS)
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


# ---------------------------------------------------------------- 3D view

def canvas_window() -> tuple[int, int, int] | None:
    """The 3D view: the largest visible OpenGL child of the main window. Returns (id, width, height)."""
    wins = windows()
    if not wins:
        return None
    kids = []

    def visit(hwnd: int, _: int) -> bool:
        if _user32.IsWindowVisible(hwnd) and "glcanvas" in _text(_user32.GetClassNameW, hwnd).lower():
            r = wt.RECT()
            _user32.GetClientRect(hwnd, ctypes.byref(r))
            kids.append((r.right * r.bottom, int(hwnd), r.right, r.bottom))
        return True

    _user32.EnumChildWindows(wins[0]["id"], _ENUMPROC(visit), 0)
    if not kids:
        return None
    _, wid, w, h = max(kids)
    return (wid, w, h) if w > 300 and h > 300 else None


def check_screenshot_tools() -> None:
    pass  # nothing external is needed


def ui_scale(window: int) -> float:
    return (_user32.GetDpiForWindow(window) or 96) / 96


def pixels(window: int, x: int, y: int, w: int, h: int) -> bytes:
    """RGB bytes of a rectangle in a child window, cut from its top-level window."""
    _physical_pixels()
    top = _user32.GetAncestor(window, 2)  # GA_ROOT
    origin, r = wt.POINT(0, 0), wt.RECT()
    _user32.ClientToScreen(window, ctypes.byref(origin))
    _user32.GetWindowRect(top, ctypes.byref(r))
    left, upper = origin.x - r.left + x, origin.y - r.top + y
    return _capture(top).crop((left, upper, left + w, upper + h)).tobytes()


def click(window: int, x: int, y: int) -> None:
    """Click with messages posted to the window itself, so the real pointer never moves.
    Posted without pauses: with pauses between them the app often misses the click."""
    at = (y & 0xFFFF) << 16 | (x & 0xFFFF)
    for msg, keys in ((0x200, 0), (0x200, 0), (0x201, 1), (0x202, 0)):  # move, move, button down, button up
        if not _user32.PostMessageW(window, msg, keys, at):
            raise ctypes.WinError(ctypes.get_last_error())


# ---------------------------------------------------------------- the app

def config_files() -> list[Path]:
    root = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    return sorted(root.glob("Creality/Creality Print/*/Creality.conf"), reverse=True)


def default_app() -> str:
    """The installed CrealityPrint.exe, newest version first, from the uninstall entries."""
    found = []
    base = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"
    for hive, view in ((winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_32KEY),
                       (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_64KEY), (winreg.HKEY_CURRENT_USER, 0)):
        try:
            with winreg.OpenKey(hive, base, 0, winreg.KEY_READ | view) as root:
                for i in range(winreg.QueryInfoKey(root)[0]):
                    try:
                        with winreg.OpenKey(root, winreg.EnumKey(root, i)) as key:
                            if not str(winreg.QueryValueEx(key, "DisplayName")[0]).startswith("Creality Print"):
                                continue
                            icon = str(winreg.QueryValueEx(key, "DisplayIcon")[0]).split(",")[0].strip('" ')
                            version = str(winreg.QueryValueEx(key, "DisplayVersion")[0])
                    except OSError:
                        continue
                    exe = Path(icon).with_name(EXE)
                    if exe.is_file():
                        found.append(([int(n) if n.isdigit() else 0 for n in version.split(".")], str(exe)))
        except OSError:
            continue
    return max(found)[1] if found else shutil.which("CrealityPrint") or EXE


def launch(args: list[str], log: Any) -> str:
    """Start the app. Returns a warning for the user, or an empty string."""
    extra = f"--remote-debugging-port={PORT}"
    env = dict(os.environ, **{BROWSER_ARGS: f"{os.environ.get(BROWSER_ARGS, '')} {extra}".strip()})
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    kwargs: dict[str, Any] = dict(env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    try:  # so that closing the MCP client does not close the app, where the client allows it
        app = subprocess.Popen(args, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kwargs)
    except PermissionError:
        app = subprocess.Popen(args, creationflags=flags, **kwargs)
    in_job = wt.BOOL()
    _kernel32.IsProcessInJob(int(app._handle), None, ctypes.byref(in_job))
    if not in_job.value:
        return ""
    return (" WARNING, tell the user: this MCP client may close the programs it started when it exits. Creality "
            "Print would then close with it and unsaved work would be lost. Save often, or start the app yourself "
            "as described in the README.")

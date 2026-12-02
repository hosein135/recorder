#!/usr/bin/env python3
"""Linux (X11) backend: window list, geometry, BGRA grabs, pointer/key state.

``gui.py`` and ``capture.py`` talk to this API through ``desktop.py``. The
implementation uses libX11 (XQueryTree, XGetWindowProperty, XGetImage) so the
recorder needs no extra Python packages beyond the Nix shell.

Works on an X11 session and on the XWayland server a Wayland desktop provides
(X11 clients only). A pure Wayland session has no windows to enumerate here:
``DISPLAY`` is required.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import threading
import time
from dataclasses import dataclass

import numpy as np

Window = ctypes.c_ulong
Atom = ctypes.c_ulong

Z_PIXMAP = 2
IS_VIEWABLE = 2
LSB_FIRST = 0
XA_CARDINAL = 6
XA_ATOM = 4
PROP_MODE_REPLACE = 0


class XWindowAttributes(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("border_width", ctypes.c_int),
        ("depth", ctypes.c_int),
        ("visual", ctypes.c_void_p),
        ("root", Window),
        ("class_", ctypes.c_int),
        ("bit_gravity", ctypes.c_int),
        ("win_gravity", ctypes.c_int),
        ("backing_store", ctypes.c_int),
        ("backing_planes", ctypes.c_ulong),
        ("backing_pixel", ctypes.c_ulong),
        ("save_under", ctypes.c_int),
        ("colormap", ctypes.c_ulong),
        ("map_installed", ctypes.c_int),
        ("map_state", ctypes.c_int),
        ("all_event_masks", ctypes.c_long),
        ("your_event_mask", ctypes.c_long),
        ("do_not_propagate_mask", ctypes.c_long),
        ("override_redirect", ctypes.c_int),
        ("screen", ctypes.c_void_p),
    ]


class XImage(ctypes.Structure):
    _fields_ = [
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("xoffset", ctypes.c_int),
        ("format", ctypes.c_int),
        ("data", ctypes.c_void_p),
        ("byte_order", ctypes.c_int),
        ("bitmap_unit", ctypes.c_int),
        ("bitmap_bit_order", ctypes.c_int),
        ("bitmap_pad", ctypes.c_int),
        ("depth", ctypes.c_int),
        ("bytes_per_line", ctypes.c_int),
        ("bits_per_pixel", ctypes.c_int),
        ("red_mask", ctypes.c_ulong),
        ("green_mask", ctypes.c_ulong),
        ("blue_mask", ctypes.c_ulong),
    ]


class XErrorEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("resourceid", ctypes.c_ulong),
        ("serial", ctypes.c_ulong),
        ("error_code", ctypes.c_ubyte),
        ("request_code", ctypes.c_ubyte),
        ("minor_code", ctypes.c_ubyte),
    ]


def _load_x11() -> ctypes.CDLL:
    name = ctypes.util.find_library("X11") or "libX11.so.6"
    try:
        return ctypes.CDLL(name)
    except OSError as exc:  # pragma: no cover - host without X11
        raise RuntimeError(
            f"Cannot load libX11 ({name}): {exc}. Install libX11 "
            "(on NixOS: nix develop, which puts it on LD_LIBRARY_PATH)."
        ) from exc


xlib = _load_x11()

xlib.XOpenDisplay.restype = ctypes.c_void_p
xlib.XOpenDisplay.argtypes = [ctypes.c_char_p]
xlib.XCloseDisplay.argtypes = [ctypes.c_void_p]
xlib.XDefaultRootWindow.restype = Window
xlib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
xlib.XQueryTree.argtypes = [
    ctypes.c_void_p,
    Window,
    ctypes.POINTER(Window),
    ctypes.POINTER(Window),
    ctypes.POINTER(ctypes.POINTER(Window)),
    ctypes.POINTER(ctypes.c_uint),
]
xlib.XQueryTree.restype = ctypes.c_int
xlib.XFree.argtypes = [ctypes.c_void_p]
xlib.XFree.restype = ctypes.c_int
xlib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
xlib.XInternAtom.restype = Atom
xlib.XGetWindowProperty.argtypes = [
    ctypes.c_void_p,
    Window,
    Atom,
    ctypes.c_long,
    ctypes.c_long,
    ctypes.c_int,
    Atom,
    ctypes.POINTER(Atom),
    ctypes.POINTER(ctypes.c_int),
    ctypes.POINTER(ctypes.c_ulong),
    ctypes.POINTER(ctypes.c_ulong),
    ctypes.POINTER(ctypes.c_void_p),
]
xlib.XGetWindowProperty.restype = ctypes.c_int
xlib.XGetWindowAttributes.argtypes = [
    ctypes.c_void_p,
    Window,
    ctypes.POINTER(XWindowAttributes),
]
xlib.XGetWindowAttributes.restype = ctypes.c_int
xlib.XTranslateCoordinates.argtypes = [
    ctypes.c_void_p,
    Window,
    Window,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.POINTER(ctypes.c_int),
    ctypes.POINTER(ctypes.c_int),
    ctypes.POINTER(Window),
]
xlib.XTranslateCoordinates.restype = ctypes.c_int
xlib.XQueryPointer.argtypes = [
    ctypes.c_void_p,
    Window,
    ctypes.POINTER(Window),
    ctypes.POINTER(Window),
    ctypes.POINTER(ctypes.c_int),
    ctypes.POINTER(ctypes.c_int),
    ctypes.POINTER(ctypes.c_int),
    ctypes.POINTER(ctypes.c_int),
    ctypes.POINTER(ctypes.c_uint),
]
xlib.XQueryPointer.restype = ctypes.c_int
xlib.XGetImage.argtypes = [
    ctypes.c_void_p,
    Window,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_uint,
    ctypes.c_uint,
    ctypes.c_ulong,
    ctypes.c_int,
]
xlib.XGetImage.restype = ctypes.POINTER(XImage)
xlib.XDestroyImage.argtypes = [ctypes.POINTER(XImage)]
xlib.XDestroyImage.restype = ctypes.c_int
xlib.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
xlib.XSync.restype = ctypes.c_int
xlib.XSetErrorHandler.argtypes = [ctypes.c_void_p]
xlib.XSetErrorHandler.restype = ctypes.c_void_p
xlib.XQueryKeymap.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
xlib.XStringToKeysym.argtypes = [ctypes.c_char_p]
xlib.XStringToKeysym.restype = ctypes.c_ulong
xlib.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
xlib.XKeysymToKeycode.restype = ctypes.c_ubyte
xlib.XDisplayWidth.argtypes = [ctypes.c_void_p, ctypes.c_int]
xlib.XDisplayHeight.argtypes = [ctypes.c_void_p, ctypes.c_int]
xlib.XDefaultScreen.argtypes = [ctypes.c_void_p]
xlib.XDefaultScreen.restype = ctypes.c_int

_LOCK = threading.RLock()
_DPY: int | None = None
_ATOMS: dict[str, Atom] = {}
_LAST_X_ERROR = 0
_ERROR_HANDLER_SET = False
_ALLPLANES = ctypes.c_ulong(~0).value


@ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(XErrorEvent))
def _quiet_x_error(_dpy, event) -> int:  # noqa: ANN001
    """Swallow X errors (BadMatch from XGetImage) so the default handler
    does not dump to stderr and abort the request stream."""
    global _LAST_X_ERROR
    try:
        _LAST_X_ERROR = int(event.contents.error_code)
    except Exception:
        _LAST_X_ERROR = -1
    return 0


def _install_x_error_handler() -> None:
    global _ERROR_HANDLER_SET
    if _ERROR_HANDLER_SET:
        return
    xlib.XSetErrorHandler(_quiet_x_error)
    _ERROR_HANDLER_SET = True


def _display() -> int:
    """One shared connection; every call holds the lock (Xlib is not threaded)."""
    global _DPY
    with _LOCK:
        if _DPY:
            return _DPY
        if not os.environ.get("DISPLAY"):
            raise RuntimeError(
                "No DISPLAY set. This build captures X11 windows; log in to an "
                "X11 session (or run under XWayland) rather than a bare Wayland "
                "compositor."
            )
        dpy = xlib.XOpenDisplay(None)
        if not dpy:
            raise RuntimeError(
                f"Cannot open X display {os.environ.get('DISPLAY')!r}."
            )
        _install_x_error_handler()
        _DPY = int(dpy)
        return _DPY


def _screen_size() -> tuple[int, int]:
    with _LOCK:
        dpy = _display()
        screen = xlib.XDefaultScreen(dpy)
        return (
            int(xlib.XDisplayWidth(dpy, screen)),
            int(xlib.XDisplayHeight(dpy, screen)),
        )


def _atom(name: str) -> Atom:
    if name not in _ATOMS:
        _ATOMS[name] = xlib.XInternAtom(_display(), name.encode(), 0)
    return _ATOMS[name]


def _root() -> int:
    return int(xlib.XDefaultRootWindow(_display()))


def _prop(window: int, name: str, req_type: Atom = 0) -> bytes | None:
    """Raw property bytes, or None when unset."""
    with _LOCK:
        dpy = _display()
        actual_type = Atom(0)
        actual_format = ctypes.c_int(0)
        nitems = ctypes.c_ulong(0)
        bytes_after = ctypes.c_ulong(0)
        data = ctypes.c_void_p()
        status = xlib.XGetWindowProperty(
            dpy,
            window,
            _atom(name),
            0,
            65536,
            0,
            req_type,
            ctypes.byref(actual_type),
            ctypes.byref(actual_format),
            ctypes.byref(nitems),
            ctypes.byref(bytes_after),
            ctypes.byref(data),
        )
        if status != 0 or not data.value:
            return None
        try:
            # Format 32 is an array of C longs (8 bytes on LP64), not 4-byte ints.
            # Using nitems*4 truncates _NET_CLIENT_LIST and every window id is garbage.
            fmt = int(actual_format.value)
            n = int(nitems.value)
            if fmt == 32:
                size = n * ctypes.sizeof(ctypes.c_long)
            elif fmt == 16:
                size = n * 2
            else:
                size = n * max(1, fmt // 8)
            if size <= 0:
                return None
            return ctypes.string_at(data.value, size)
        finally:
            xlib.XFree(data)


def _attr(window: int) -> XWindowAttributes | None:
    with _LOCK:
        attrs = XWindowAttributes()
        if not xlib.XGetWindowAttributes(_display(), window, ctypes.byref(attrs)):
            return None
        return attrs


def _title(window: int) -> str:
    raw = _prop(window, "_NET_WM_NAME")
    if raw:
        return raw.rstrip(b"\x00").decode("utf-8", "replace").strip()
    raw = _prop(window, "WM_NAME")
    if raw:
        return raw.rstrip(b"\x00").decode("utf-8", "replace").strip()
    return ""


def _class_name(window: int) -> str:
    raw = _prop(window, "WM_CLASS")
    if not raw:
        return ""
    parts = [p for p in raw.split(b"\x00") if p]
    if len(parts) >= 2:
        return parts[1].decode("utf-8", "replace")
    return parts[0].decode("utf-8", "replace") if parts else ""


def _pid(window: int) -> int:
    raw = _prop(window, "_NET_WM_PID", XA_CARDINAL)
    # Format-32 properties are stored as C longs (8 bytes on LP64).
    step = ctypes.sizeof(ctypes.c_long)
    if not raw or len(raw) < step:
        return 0
    return int.from_bytes(raw[:step], "little") & 0xFFFFFFFF


def _exe(pid: int) -> str:
    if pid <= 0:
        return ""
    try:
        return os.path.basename(os.readlink(f"/proc/{pid}/exe"))
    except OSError:
        return ""


def _state_atoms(window: int) -> set[str]:
    raw = _prop(window, "_NET_WM_STATE", XA_ATOM)
    if not raw:
        return set()
    names: set[str] = set()
    for i in range(0, len(raw) - 7, 8):
        atom = int.from_bytes(raw[i : i + 8], "little")
        # Atom -> name needs XGetAtomName; compare against the ones we care about.
        for known, key in (
            ("_NET_WM_STATE_MAXIMIZED_VERT", "max_v"),
            ("_NET_WM_STATE_MAXIMIZED_HORZ", "max_h"),
            ("_NET_WM_STATE_HIDDEN", "hidden"),
            ("_NET_WM_STATE_FULLSCREEN", "full"),
        ):
            if atom == _atom(known):
                names.add(key)
    return names


def _root_xy(window: int) -> tuple[int, int]:
    with _LOCK:
        dpy = _display()
        x = ctypes.c_int(0)
        y = ctypes.c_int(0)
        child = Window(0)
        if not xlib.XTranslateCoordinates(
            dpy, window, _root(), 0, 0, ctypes.byref(x), ctypes.byref(y), ctypes.byref(child)
        ):
            return 0, 0
        return int(x.value), int(y.value)


@dataclass
class WindowInfo:
    hwnd: int
    title: str
    pid: int
    exe: str
    x: int
    y: int
    width: int
    height: int
    class_name: str = ""
    minimized: bool = False
    maximized: bool = False
    cloaked: bool = False
    is_desktop: bool = False

    @property
    def even_size(self) -> tuple[int, int]:
        w = max(2, self.width - (self.width % 2))
        h = max(2, self.height - (self.height % 2))
        return w, h

    def state_text(self) -> str:
        if self.is_desktop:
            return ""
        parts = []
        if self.minimized:
            parts.append("minimized")
        elif self.maximized:
            parts.append("maximized")
        if self.cloaked:
            parts.append("cloaked")
        return ", ".join(parts) or "open"

    def search_blob(self) -> str:
        return " ".join(
            [
                self.title,
                self.exe,
                self.class_name,
                self.state_text(),
                f"hwnd:{self.hwnd}",
            ]
        ).lower()

    def label(self) -> str:
        if self.is_desktop:
            return "Entire screen"
        proc = self.exe or f"pid {self.pid}"
        geo = f"{self.width}x{self.height}"
        title = self.title.replace("\n", " ").strip() or f"({proc})"
        if len(title) > 80:
            title = title[:77] + "..."
        extra = self.state_text()
        if extra and extra != "open":
            return f"{title}  [{extra}]  -  {proc}  ({geo})"
        return f"{title}  -  {proc}  ({geo})"


@dataclass
class WindowRestore:
    """No-op token: X11 capture never minimizes, restores or re-stacks a window."""

    hwnd: int
    was_minimized: bool = False

    @property
    def capture_hidden(self) -> bool:
        return False

    def ensure_composing(self) -> None:
        return

    def revert(self) -> None:
        return


def _info_from_window(window: int) -> WindowInfo | None:
    attrs = _attr(window)
    if attrs is None:
        return None
    # Tiny / empty drawables are not useful capture targets.
    if attrs.width < 2 or attrs.height < 2:
        return None
    pid = _pid(window)
    if pid and pid == os.getpid():
        return None
    exe = _exe(pid)
    title = _title(window)
    class_name = _class_name(window)
    states = _state_atoms(window)
    x, y = _root_xy(window)
    minimized = attrs.map_state != IS_VIEWABLE or "hidden" in states
    # Keep windows that have any identifying string; skip nameless override-redirect
    # tooltips/menus that clutter the picker.
    if not title and not exe and not class_name:
        return None
    if attrs.override_redirect and not title and not exe:
        return None
    return WindowInfo(
        hwnd=window,
        title=title or class_name or f"{exe or 'window'} 0x{window:x}",
        pid=pid,
        exe=exe or class_name,
        x=x,
        y=y,
        width=attrs.width,
        height=attrs.height,
        class_name=class_name,
        minimized=minimized,
        maximized="max_v" in states and "max_h" in states,
    )


def _virtual_screen() -> WindowInfo:
    w, h = _screen_size()
    return WindowInfo(
        hwnd=0,
        title="Entire screen",
        pid=0,
        exe="",
        x=0,
        y=0,
        width=max(2, w),
        height=max(2, h),
        is_desktop=True,
    )


def _parse_window_ids(raw: bytes) -> list[int]:
    # Property format 32 is stored as an array of C longs (8 bytes on LP64).
    step = ctypes.sizeof(ctypes.c_long)
    if len(raw) < step:
        return []
    return [
        int.from_bytes(raw[i : i + step], "little") & 0xFFFFFFFF
        for i in range(0, len(raw) - step + 1, step)
    ]


def _query_tree_ids(parent: int) -> list[int]:
    with _LOCK:
        dpy = _display()
        root_return = Window(0)
        parent_return = Window(0)
        children = ctypes.POINTER(Window)()
        count = ctypes.c_uint(0)
        ok = xlib.XQueryTree(
            dpy,
            parent,
            ctypes.byref(root_return),
            ctypes.byref(parent_return),
            ctypes.byref(children),
            ctypes.byref(count),
        )
        if not ok:
            return []
        try:
            return [int(children[i]) for i in range(int(count.value))]
        finally:
            if children:
                xlib.XFree(children)


def _client_list_ids() -> list[int]:
    """EWMH client windows (front→back), then root children as a fallback."""
    ids: list[int] = []
    for atom_name in ("_NET_CLIENT_LIST_STACKING", "_NET_CLIENT_LIST"):
        raw = _prop(_root(), atom_name)
        if not raw:
            continue
        ids = _parse_window_ids(raw)
        if atom_name.endswith("STACKING"):
            ids.reverse()  # STACKING is bottom→top
        if ids:
            break
    if not ids:
        ids = list(reversed(_query_tree_ids(_root())))
    # De-dupe while keeping order.
    seen: set[int] = set()
    out: list[int] = []
    for wid in ids:
        if wid in seen or wid == 0:
            continue
        seen.add(wid)
        out.append(wid)
    return out


def _walk_tree(parent: int, acc: list[int], seen: set[int], depth: int = 0) -> None:
    """Every descendant that looks like an application window."""
    if depth > 6:
        return
    for child in _query_tree_ids(parent):
        if child in seen or child == 0:
            continue
        seen.add(child)
        info = _info_from_window(child)
        if info is not None:
            acc.append(child)
        _walk_tree(child, acc, seen, depth + 1)


def _x11_windows() -> list[WindowInfo]:
    found: list[WindowInfo] = []
    seen_info: set[int] = set()
    ordered = _client_list_ids()
    walked: list[int] = []
    walk_seen: set[int] = set(ordered)
    _walk_tree(_root(), walked, walk_seen)
    for window in ordered + walked:
        info = _info_from_window(window)
        if info is None or info.hwnd in seen_info:
            continue
        seen_info.add(info.hwnd)
        found.append(info)
    return found


def list_windows() -> list[WindowInfo]:
    """Entire screen, then host Wayland windows, then X11/XWayland clients.

    Host GUI apps are Wayland windows. XQueryTree only returns X clients, which
    on a Wayland desktop are mostly Nix apps. The host list is queried from the
    session (accessibility bus, GNOME, KDE, sway, Hyprland). An X11 window with
    the same title is kept, because X11 capture works for that one.
    """
    from compositor import refresh_host_windows

    x11_found = _x11_windows()
    x11_titles = {info.title.strip().lower() for info in x11_found if info.title.strip()}
    host_found: list[WindowInfo] = []
    for host in refresh_host_windows():
        if host.title.strip().lower() in x11_titles:
            continue
        host_found.append(
            WindowInfo(
                hwnd=host.hid,
                title=host.title,
                pid=0,
                exe=host.app or host.backend,
                x=host.x,
                y=host.y,
                width=host.width,
                height=host.height,
                class_name=host.backend,
            )
        )
    return [_virtual_screen()] + host_found + x11_found


def window_at_point(x: int, y: int, exclude_hwnds: set[int] | None = None) -> WindowInfo | None:
    exclude = exclude_hwnds or set()
    with _LOCK:
        dpy = _display()
        root = Window(0)
        child = Window(0)
        rx = ctypes.c_int(0)
        ry = ctypes.c_int(0)
        wx = ctypes.c_int(0)
        wy = ctypes.c_int(0)
        mask = ctypes.c_uint(0)
        if not xlib.XQueryPointer(
            dpy,
            _root(),
            ctypes.byref(root),
            ctypes.byref(child),
            ctypes.byref(rx),
            ctypes.byref(ry),
            ctypes.byref(wx),
            ctypes.byref(wy),
            ctypes.byref(mask),
        ):
            return None
        window = int(child.value)
    if not window or window in exclude:
        return None
    return _info_from_window(window)


def refresh_geometry(info: WindowInfo) -> WindowInfo:
    if info.is_desktop:
        return _virtual_screen()
    fresh = _info_from_window(info.hwnd)
    return fresh or info


def window_is_minimized(hwnd: int) -> bool:
    from compositor import is_host_window

    if is_host_window(hwnd):
        return False
    attrs = _attr(hwnd) if hwnd else None
    if attrs is None:
        return True
    return attrs.map_state != IS_VIEWABLE or "hidden" in _state_atoms(hwnd)


def window_is_maximized(hwnd: int) -> bool:
    if not hwnd:
        return False
    states = _state_atoms(hwnd)
    return "max_v" in states and "max_h" in states


def prepare_for_capture(info: WindowInfo) -> WindowRestore:
    return WindowRestore(hwnd=info.hwnd, was_minimized=window_is_minimized(info.hwnd))


def grab_source_rect(hwnd: int) -> tuple[int, int, int, int]:
    attrs = _attr(hwnd)
    if attrs is None:
        return 0, 0, 0, 0
    x, y = _root_xy(hwnd)
    return x, y, attrs.width, attrs.height


def _read_image(dpy: int, drawable: int, x: int, y: int, w: int, h: int) -> np.ndarray | None:
    """XGetImage -> BGRA uint8 array (h, w, 4). Never raises on BadMatch."""
    global _LAST_X_ERROR
    if w < 1 or h < 1:
        return None
    with _LOCK:
        _install_x_error_handler()
        _LAST_X_ERROR = 0
        image = xlib.XGetImage(
            dpy,
            drawable,
            int(x),
            int(y),
            int(w),
            int(h),
            _ALLPLANES,
            Z_PIXMAP,
        )
        # Flush so a BadMatch is delivered to our handler instead of later stderr spam.
        xlib.XSync(dpy, 0)
        if not image:
            return None
        try:
            head = image.contents
            iw, ih = int(head.width), int(head.height)
            stride = int(head.bytes_per_line)
            bpp = int(head.bits_per_pixel)
            byte_order = int(head.byte_order)
            raw = ctypes.string_at(head.data, stride * ih)
        finally:
            xlib.XDestroyImage(image)
    if iw <= 0 or ih <= 0:
        return None
    rows = np.frombuffer(raw, dtype=np.uint8).reshape(ih, stride)
    if bpp == 32:
        arr = rows[:, : iw * 4].reshape(ih, iw, 4).copy()
        if byte_order != LSB_FIRST:
            arr = arr[:, :, [3, 2, 1, 0]]
    elif bpp == 24:
        bgr = rows[:, : iw * 3].reshape(ih, iw, 3)
        arr = np.empty((ih, iw, 4), dtype=np.uint8)
        if byte_order == LSB_FIRST:
            arr[:, :, 0] = bgr[:, :, 0]
            arr[:, :, 1] = bgr[:, :, 1]
            arr[:, :, 2] = bgr[:, :, 2]
        else:
            arr[:, :, 0] = bgr[:, :, 2]
            arr[:, :, 1] = bgr[:, :, 1]
            arr[:, :, 2] = bgr[:, :, 0]
        arr[:, :, 3] = 255
    else:
        raise RuntimeError(f"Unsupported X11 pixel format: {bpp} bits per pixel")
    return arr


def _clip_root_rect(x: int, y: int, w: int, h: int) -> tuple[int, int, int, int] | None:
    """Clip a root-relative rectangle to the visible screen; None if empty."""
    sw, sh = _screen_size()
    x0 = max(0, int(x))
    y0 = max(0, int(y))
    x1 = min(sw, int(x) + int(w))
    y1 = min(sh, int(y) + int(h))
    cw = x1 - x0
    ch = y1 - y0
    if cw < 2 or ch < 2:
        return None
    return x0, y0, cw - (cw % 2), ch - (ch % 2)


def _grab_root_bgra(x: int, y: int, w: int, h: int) -> np.ndarray | None:
    clipped = _clip_root_rect(x, y, w, h)
    if clipped is None:
        return None
    cx, cy, cw, ch = clipped
    return _read_image(_display(), _root(), cx, cy, cw, ch)


def _resize(arr: np.ndarray, out_w: int, out_h: int) -> np.ndarray:
    """Bilinear resize of an (h, w, 4) BGRA frame."""
    src_h, src_w = arr.shape[:2]
    if (src_w, src_h) == (out_w, out_h) or src_w < 1 or src_h < 1:
        return arr
    ys = (np.arange(out_h, dtype=np.float32) + 0.5) * (src_h / out_h) - 0.5
    xs = (np.arange(out_w, dtype=np.float32) + 0.5) * (src_w / out_w) - 0.5
    ys = np.clip(ys, 0, src_h - 1)
    xs = np.clip(xs, 0, src_w - 1)
    y0 = ys.astype(np.intp)
    x0 = xs.astype(np.intp)
    y1 = np.minimum(y0 + 1, src_h - 1)
    x1 = np.minimum(x0 + 1, src_w - 1)
    wy = (ys - y0)[:, None, None]
    wx = (xs - x0)[None, :, None]
    top = arr[y0][:, x0].astype(np.float32) * (1.0 - wx) + arr[y0][:, x1].astype(np.float32) * wx
    bottom = arr[y1][:, x0].astype(np.float32) * (1.0 - wx) + arr[y1][:, x1].astype(np.float32) * wx
    out = top * (1.0 - wy) + bottom * wy
    return np.ascontiguousarray(out.astype(np.uint8))


def _fit_rect(src_w: int, src_h: int, dst_w: int, dst_h: int) -> tuple[int, int, int, int]:
    if src_w < 2 or src_h < 2:
        return 0, 0, dst_w, dst_h
    scale = min(dst_w / src_w, dst_h / src_h)
    w = max(2, min(dst_w, int(src_w * scale)))
    h = max(2, min(dst_h, int(src_h * scale)))
    return (dst_w - w) // 2, (dst_h - h) // 2, w - (w % 2), h - (h % 2)


def grab_hwnd_bgra(hwnd: int, out_w: int, out_h: int, *, letterbox: bool = False) -> bytes:
    """One BGRA frame of out_w x out_h.

    Host Wayland windows are captured with the compositor screenshot API.
    X11 windows use a root-window crop (compositing WMs reject XGetImage on
    the client window itself with BadMatch).
    """
    from compositor import grab_host_bgra, is_host_window

    if is_host_window(hwnd):
        shot = grab_host_bgra(hwnd)
        if shot is None:
            from compositor import host_window

            win = host_window(hwnd)
            name = f"“{win.title}”" if win is not None else "that window"
            if win is not None and not win.has_geometry:
                raise RuntimeError(
                    f"{name} is a host Wayland window listed without screen coordinates, "
                    "so it cannot be cropped. Pick Entire screen, or a window that shows a size."
                )
            raise RuntimeError(
                f"The desktop did not return pixels for {name}. "
                "It is a Wayland window; X11 cannot see it."
            )
        blob, src_w, src_h = shot
        need = src_w * src_h * 4
        raw = np.frombuffer(blob, dtype=np.uint8)
        if raw.size < need:
            raise RuntimeError("Host screenshot was shorter than the window")
        frame = raw[:need].reshape(src_h, src_w, 4)
        if frame.shape[0] != out_h or frame.shape[1] != out_w or letterbox:
            if letterbox:
                canvas = np.zeros((out_h, out_w, 4), dtype=np.uint8)
                x, y, w, h = _fit_rect(frame.shape[1], frame.shape[0], out_w, out_h)
                canvas[y : y + h, x : x + w] = _resize(frame, w, h)
                return canvas.tobytes()
            frame = _resize(frame, out_w, out_h)
        return np.ascontiguousarray(frame).tobytes()

    attrs = _attr(hwnd)
    if attrs is None:
        raise RuntimeError("Window closed during capture")
    rx, ry = _root_xy(hwnd)
    src_w = int(attrs.width)
    src_h = int(attrs.height)

    # 1) Root crop (compositor output — reliable on host desktops).
    frame = _grab_root_bgra(rx, ry, src_w, src_h)

    # 2) Direct window grab as a fallback (non-composited / simple WMs).
    if frame is None:
        grab_w = src_w - (src_w % 2)
        grab_h = src_h - (src_h % 2)
        if grab_w >= 2 and grab_h >= 2:
            frame = _read_image(_display(), hwnd, 0, 0, grab_w, grab_h)

    if frame is None:
        raise RuntimeError(
            "X11 could not read that window (BadMatch / hidden / off-screen). "
            "Try 'Entire screen', or run on the host X session (DISPLAY=:0)."
        )
    if frame.shape[0] != out_h or frame.shape[1] != out_w or letterbox:
        if letterbox:
            canvas = np.zeros((out_h, out_w, 4), dtype=np.uint8)
            x, y, w, h = _fit_rect(frame.shape[1], frame.shape[0], out_w, out_h)
            canvas[y : y + h, x : x + w] = _resize(frame, w, h)
            return canvas.tobytes()
        frame = _resize(frame, out_w, out_h)
    return np.ascontiguousarray(frame).tobytes()


def grab_screen_bgra(x: int, y: int, src_w: int, src_h: int, out_w: int, out_h: int) -> bytes:
    """BGRA of a screen rectangle.

    On Wayland the X root only contains XWayland (Nix) clients. The whole
    desktop is read from the compositor instead, then scaled to out_w x out_h.
    """
    from compositor import grab_host_screen, wayland_session

    if wayland_session() and int(x) <= 0 and int(y) <= 0:
        shot = grab_host_screen()
        if shot is not None:
            blob, sw, sh = shot
            raw = np.frombuffer(blob, dtype=np.uint8)
            need = sw * sh * 4
            if raw.size >= need:
                frame = raw[:need].reshape(sh, sw, 4)
                return np.ascontiguousarray(_resize(frame, out_w, out_h)).tobytes()
    frame = _grab_root_bgra(x, y, src_w, src_h)
    if frame is None:
        return b"\x00" * (out_w * out_h * 4)
    return np.ascontiguousarray(_resize(frame, out_w, out_h)).tobytes()


def _nearly_black(bgra: bytes) -> bool:
    if not bgra:
        return True
    arr = np.frombuffer(bgra, dtype=np.uint8)
    if arr.size < 16:
        return True
    sample = arr.reshape(-1, 4)[::16, :3]
    return int(sample.max()) < 12


class WindowGrabber:
    """Window capture that never moves, restores or focuses the target."""

    def __init__(self, hwnd: int, out_w: int, out_h: int) -> None:
        self.hwnd = hwnd
        self.out_w = out_w
        self.out_h = out_h
        self._last = b"\x00" * (out_w * out_h * 4)

    def grab(self) -> tuple[bytes, str | None]:
        minimized = window_is_minimized(self.hwnd)
        try:
            frame = grab_hwnd_bgra(self.hwnd, self.out_w, self.out_h, letterbox=True)
        except RuntimeError:
            if minimized:
                return self._last, "minimized"
            raise
        if not _nearly_black(frame):
            self._last = frame
        elif not _nearly_black(self._last):
            frame = self._last
        if minimized:
            return frame, "minimized"
        if window_is_maximized(self.hwnd):
            return frame, "maximized"
        return frame, "open"

    def close(self) -> None:
        return


def bgra_to_ppm(bgra: bytes, width: int, height: int) -> bytes:
    expected = width * height * 4
    arr = np.frombuffer(bgra, dtype=np.uint8)
    if arr.size < expected:
        arr = np.pad(arr, (0, expected - int(arr.size)))
    rgb = arr[:expected].reshape(height, width, 4)[:, :, [2, 1, 0]]
    header = f"P6\n{width} {height}\n255\n".encode("ascii")
    return header + rgb.tobytes()


def placeholder_ppm(width: int, height: int) -> bytes:
    rgb = bytes([45, 48, 56]) * (width * height)
    return f"P6\n{width} {height}\n255\n".encode("ascii") + rgb


def grab_thumb_ppm(
    hwnd: int,
    out_w: int,
    out_h: int,
    screen: tuple[int, int, int, int] | None = None,
) -> bytes:
    """Small PPM for the picker. Never raises."""
    try:
        if hwnd == 0 and screen is not None:
            x, y, w, h = screen
            data = grab_screen_bgra(x, y, w, h, out_w, out_h)
        else:
            data = grab_hwnd_bgra(hwnd, out_w, out_h)
        if _nearly_black(data):
            return placeholder_ppm(out_w, out_h)
        return bgra_to_ppm(data, out_w, out_h)
    except Exception:
        return placeholder_ppm(out_w, out_h)


def cursor_pos() -> tuple[int, int]:
    with _LOCK:
        dpy = _display()
        root = Window(0)
        child = Window(0)
        rx = ctypes.c_int(0)
        ry = ctypes.c_int(0)
        wx = ctypes.c_int(0)
        wy = ctypes.c_int(0)
        mask = ctypes.c_uint(0)
        if not xlib.XQueryPointer(
            dpy,
            _root(),
            ctypes.byref(root),
            ctypes.byref(child),
            ctypes.byref(rx),
            ctypes.byref(ry),
            ctypes.byref(wx),
            ctypes.byref(wy),
            ctypes.byref(mask),
        ):
            return 0, 0
        return int(rx.value), int(ry.value)


def _pointer_mask() -> int:
    with _LOCK:
        dpy = _display()
        root = Window(0)
        child = Window(0)
        rx = ctypes.c_int(0)
        ry = ctypes.c_int(0)
        wx = ctypes.c_int(0)
        wy = ctypes.c_int(0)
        mask = ctypes.c_uint(0)
        if not xlib.XQueryPointer(
            dpy,
            _root(),
            ctypes.byref(root),
            ctypes.byref(child),
            ctypes.byref(rx),
            ctypes.byref(ry),
            ctypes.byref(wx),
            ctypes.byref(wy),
            ctypes.byref(mask),
        ):
            return 0
        return int(mask.value)


def left_button_down() -> bool:
    return bool(_pointer_mask() & (1 << 8))  # Button1Mask


def escape_pressed() -> bool:
    with _LOCK:
        dpy = _display()
        keys = ctypes.create_string_buffer(32)
        xlib.XQueryKeymap(dpy, keys)
        blob = keys.raw
    keycode = int(xlib.XKeysymToKeycode(dpy, xlib.XStringToKeysym(b"Escape")))
    if keycode <= 0:
        return False
    return bool(blob[keycode // 8] & (1 << (keycode % 8)))

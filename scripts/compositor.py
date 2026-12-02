#!/usr/bin/env python3
"""Host-desktop windows that are not X11 clients.

Nix apps are X11 (or XWayland). A normal GNOME, KDE, or Sway session runs its
own apps as Wayland windows, so XQueryTree never sees them — the picker looks
like it "only knows Nix windows". This module asks the host session (sway,
Hyprland, GNOME, KDE, or the accessibility bus) for those windows and grabs
pixels through the compositor, not XGetImage.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

# Synthetic ids, above real X window ids.
HOST_ID_BASE = 0x7F000000

_HOST: dict[int, "HostWindow"] = {}
_NOTE = "host desktop: not queried yet"
_AREA_BACKEND = ""
_FULL_BACKEND = ""

Row = tuple[str, str, int, int, int, int, str, bool]


@dataclass
class HostWindow:
    hid: int
    title: str
    app: str
    x: int
    y: int
    width: int
    height: int
    backend: str
    has_geometry: bool = True


def is_host_window(hwnd: int) -> bool:
    return int(hwnd) in _HOST


def host_window(hwnd: int) -> HostWindow | None:
    return _HOST.get(int(hwnd))


def host_list_note() -> str:
    """One line for the activity log: which desktop backend answered."""
    return _NOTE


def wayland_session() -> bool:
    if os.environ.get("WAYLAND_DISPLAY"):
        return True
    return os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"


def _desktop_blob() -> str:
    return " ".join(
        os.environ.get(key, "")
        for key in (
            "XDG_CURRENT_DESKTOP",
            "XDG_SESSION_DESKTOP",
            "DESKTOP_SESSION",
            "GDMSESSION",
        )
    ).lower()


def _bin(*names: str) -> str | None:
    for name in names:
        found = shutil.which(name)
        if found:
            return found
        for root in ("/usr/bin", "/usr/local/bin", "/bin"):
            path = os.path.join(root, name)
            if os.access(path, os.X_OK):
                return path
    return None


def _host_env() -> dict[str, str]:
    """Environment for host binaries.

    The Nix shell's LD_LIBRARY_PATH makes /usr/bin/gdbus and busctl load the
    wrong libraries and exit before they can see the session.
    """
    env = os.environ.copy()
    for key in ("LD_LIBRARY_PATH", "LD_PRELOAD", "PYTHONPATH", "PYTHONHOME"):
        env.pop(key, None)
    return env


def _run(
    cmd: list[str],
    timeout: float = 3.0,
    *,
    host: bool = True,
) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            env=_host_env() if host else None,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _session_bus_args() -> list[str]:
    addr = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "").strip()
    if addr:
        return ["--address", addr]
    return ["--user"]


def _busctl_json(args: list[str], address: str | None = None, timeout: float = 3.0) -> tuple[dict | None, str]:
    tool = _bin("busctl")
    if not tool:
        return None, "busctl is not installed"
    cmd = [tool, "--json=short"]
    if address:
        cmd += ["--address", address]
    else:
        cmd += _session_bus_args()
    cmd += args
    proc = _run(cmd, timeout=timeout)
    if proc is None:
        return None, "busctl timed out"
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        return None, (err[-1] if err else f"busctl exited {proc.returncode}")[:180]
    parsed = _parse_json(proc.stdout or "")
    if parsed is None:
        return None, "busctl returned no JSON"
    return parsed, ""


def _parse_json(text: str) -> dict | None:
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{") or line.startswith("["):
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            return value if isinstance(value, dict) else {"data": value}
    return None


def _data(obj: dict | None) -> object:
    if not isinstance(obj, dict):
        return None
    return obj.get("data")


def _strings(data: object) -> list[str]:
    found: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, str):
            found.append(node)
        elif isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict) and "data" in node:
            walk(node["data"])

    walk(data)
    return found


def _pairs(data: object) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []

    def walk(node: object) -> None:
        if isinstance(node, dict) and "data" in node:
            walk(node["data"])
            return
        if isinstance(node, list) and len(node) == 2 and all(isinstance(x, str) for x in node):
            found.append((node[0], node[1]))
            return
        if isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    return found


def _ints(data: object) -> list[int]:
    found: list[int] = []

    def walk(node: object) -> None:
        if isinstance(node, bool):
            return
        if isinstance(node, int):
            found.append(node)
        elif isinstance(node, float):
            found.append(int(node))
        elif isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict) and "data" in node:
            walk(node["data"])
        elif isinstance(node, str):
            found.extend(int(n) for n in re.findall(r"-?\d+", node))

    walk(data)
    return found


def _gdbus(method_args: list[str], address: str | None = None, timeout: float = 3.0) -> tuple[str, str]:
    tool = _bin("gdbus")
    if not tool:
        return "", "gdbus is not installed"
    cmd = [tool, "call"]
    if address:
        cmd += ["--address", address]
    else:
        cmd += ["--session"]
    cmd += method_args
    proc = _run(cmd, timeout=timeout)
    if proc is None:
        return "", "gdbus timed out"
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        return "", (err[-1] if err else f"gdbus exited {proc.returncode}")[:180]
    return proc.stdout or "", ""


def _sway_windows() -> list[tuple[str, str, int, int, int, int]]:
    tool = _bin("swaymsg")
    if not tool or not os.environ.get("SWAYSOCK"):
        return []
    proc = _run([tool, "-t", "get_tree"])
    if not proc or proc.returncode != 0 or not proc.stdout.strip():
        return []
    try:
        tree = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return []
    found: list[tuple[str, str, int, int, int, int]] = []

    def walk(node: object) -> None:
        if not isinstance(node, dict):
            return
        if node.get("type") == "con" and not node.get("nodes") and node.get("name"):
            rect = node.get("rect") or {}
            w = int(rect.get("width") or 0)
            h = int(rect.get("height") or 0)
            if w >= 2 and h >= 2:
                app = str(node.get("app_id") or node.get("window_properties", {}).get("class") or "")
                found.append(
                    (str(node.get("name")), app, int(rect.get("x") or 0), int(rect.get("y") or 0), w, h)
                )
        for child in list(node.get("nodes") or []) + list(node.get("floating_nodes") or []):
            walk(child)

    walk(tree)
    return found


def _hypr_windows() -> list[tuple[str, str, int, int, int, int]]:
    tool = _bin("hyprctl")
    if not tool or not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        return []
    proc = _run([tool, "clients", "-j"])
    if not proc or proc.returncode != 0 or not proc.stdout.strip():
        return []
    try:
        clients = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return []
    found: list[tuple[str, str, int, int, int, int]] = []
    for client in clients if isinstance(clients, list) else []:
        box = client.get("at") or [0, 0]
        size = client.get("size") or [0, 0]
        w, h = int(size[0]), int(size[1])
        if w < 2 or h < 2:
            continue
        title = str(client.get("title") or client.get("class") or "window")
        app = str(client.get("class") or client.get("initialClass") or "")
        found.append((title, app, int(box[0]), int(box[1]), w, h))
    return found


def _gnome_eval() -> tuple[list[tuple[str, str, int, int, int, int]], str]:
    """GNOME Shell.Eval. Works on older GNOME; 41+ blocks it unless unsafe mode is on."""
    script = (
        "JSON.stringify(global.get_window_actors().map(function(a){"
        "var w=a.meta_window; if(!w) return null;"
        "var r=w.get_frame_rect();"
        "return {title:w.get_title()||'', app:w.get_wm_class()||'', x:r.x, y:r.y, w:r.width, h:r.height};"
        "}).filter(function(x){return x && x.w>=2 && x.h>=2;}))"
    )
    raw, err = _gdbus(
        [
            "--dest",
            "org.gnome.Shell",
            "--object-path",
            "/org/gnome/Shell",
            "--method",
            "org.gnome.Shell.Eval",
            script,
        ]
    )
    if not raw:
        return [], err or "GNOME shell did not answer"
    if re.search(r"\bfalse\b", raw[:40]) and "true" not in raw[:30]:
        return [], "GNOME Shell.Eval is blocked (normal on GNOME 41+)"
    start = raw.find("[{")
    end = raw.rfind("}]")
    if start < 0 or end <= start:
        return [], "GNOME shell returned no window list"
    blob = raw[start : end + 2].replace("\\'", "'").replace("\\\\", "\\")
    try:
        items = json.loads(blob)
    except json.JSONDecodeError:
        return [], "could not parse the GNOME window list"
    found: list[tuple[str, str, int, int, int, int]] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        w, h = int(item.get("w") or 0), int(item.get("h") or 0)
        if w < 2 or h < 2:
            continue
        found.append(
            (
                str(item.get("title") or item.get("app") or "window"),
                str(item.get("app") or ""),
                int(item.get("x") or 0),
                int(item.get("y") or 0),
                w,
                h,
            )
        )
    return found, ""


def _gnome_introspect() -> tuple[list[tuple[str, str, int, int, int, int]], str]:
    raw, err = _gdbus(
        [
            "--dest",
            "org.gnome.Shell",
            "--object-path",
            "/org/gnome/Shell/Introspect",
            "--method",
            "org.gnome.Shell.Introspect.GetWindows",
        ]
    )
    if not raw:
        return [], err or "GNOME Introspect did not answer"
    if "AccessDenied" in raw or "Error" in raw or "not allowed" in raw.lower():
        return [], "GNOME Introspect.GetWindows is blocked for normal apps"
    titles = re.findall(r"'title'\s*,\s*<'([^']*)'>", raw)
    classes = re.findall(r"'wm-class'\s*,\s*<'([^']*)'>", raw)
    widths = [int(n) for n in re.findall(r"'width'\s*,\s*<uint32 (\d+)>", raw)]
    heights = [int(n) for n in re.findall(r"'height'\s*,\s*<uint32 (\d+)>", raw)]
    found: list[tuple[str, str, int, int, int, int]] = []
    for i, title in enumerate(titles):
        w = widths[i] if i < len(widths) else 0
        h = heights[i] if i < len(heights) else 0
        app = classes[i] if i < len(classes) else ""
        if title and w >= 2 and h >= 2:
            found.append((title, app, 0, 0, w, h))
    if not found:
        return [], "GNOME Introspect returned no windows"
    return found, ""


_KWIN_JS = r"""
var wins = workspace.windowList ? workspace.windowList() : workspace.clientList();
var rows = [];
for (var i = 0; i < wins.length; i++) {
  var w = wins[i];
  if (!w || w.desktopWindow || w.dock) continue;
  var title = String(w.caption || "");
  if (!title) continue;
  var g = w.frameGeometry || w.geometry || null;
  var x = 0, y = 0, ww = 0, hh = 0;
  if (g) { x = g.x; y = g.y; ww = g.width; hh = g.height; }
  if (ww < 2 || hh < 2) continue;
  rows.push([title, String(w.resourceClass || w.resourceName || ""), x, y, ww, hh]);
}
print("RECORDER_WINDOWS " + JSON.stringify(rows));
"""


def _kwin_windows() -> tuple[list[tuple[str, str, int, int, int, int]], str]:
    tool = _bin("busctl")
    if not tool:
        return [], "busctl is not installed"
    fd, path = tempfile.mkstemp(prefix="recorder-kwin-", suffix=".js")
    try:
        os.write(fd, _KWIN_JS.encode())
    finally:
        os.close(fd)
    os.chmod(path, 0o644)
    try:
        loaded, err = _busctl_json(
            [
                "call",
                "org.kde.KWin",
                "/Scripting",
                "org.kde.kwin.Scripting",
                "loadScript",
                "ss",
                path,
                "recorderwindows",
            ]
        )
        if loaded is None:
            loaded, err = _busctl_json(
                [
                    "call",
                    "org.kde.KWin",
                    "/Scripting",
                    "org.kde.kwin.Scripting",
                    "loadScript",
                    "s",
                    path,
                ]
            )
        if loaded is None:
            return [], err or "KWin did not load the window script"
        ids = _ints(_data(loaded))
        script_id = str(ids[0] if ids else 0)
        for object_path in (f"/Scripting/Script{script_id}", f"/{script_id}"):
            _busctl_json(
                ["call", "org.kde.KWin", object_path, "org.kde.kwin.Script", "run"],
                timeout=4,
            )
        time.sleep(0.25)
        text = ""
        journal = _bin("journalctl")
        if journal:
            proc = _run(
                [journal, "--user", "-o", "cat", "--since", "15 seconds ago", "-n", "80"],
                timeout=4,
            )
            text = (proc.stdout if proc else "") or ""
            if "RECORDER_WINDOWS" not in text:
                proc = _run(
                    [journal, "-o", "cat", "--since", "15 seconds ago", "-n", "80"],
                    timeout=4,
                )
                text = (proc.stdout if proc else "") or ""
        for object_path in (f"/Scripting/Script{script_id}", f"/{script_id}"):
            _busctl_json(
                ["call", "org.kde.KWin", object_path, "org.kde.kwin.Script", "stop"],
            )
        _busctl_json(
            [
                "call",
                "org.kde.KWin",
                "/Scripting",
                "org.kde.kwin.Scripting",
                "unloadScript",
                "s",
                "recorderwindows",
            ]
        )
        marker = text.rfind("RECORDER_WINDOWS")
        if marker < 0:
            return [], "KWin ran but did not report windows"
        blob = text[marker:].split("RECORDER_WINDOWS", 1)[1]
        start = blob.find("[")
        end = blob.rfind("]")
        if start < 0 or end <= start:
            return [], "KWin window report was empty"
        try:
            items = json.loads(blob[start : end + 1])
        except json.JSONDecodeError:
            return [], "could not parse the KWin window list"
        found: list[tuple[str, str, int, int, int, int]] = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, list) or len(item) < 6:
                continue
            title, app, x, y, w, h = item[:6]
            if int(w) < 2 or int(h) < 2:
                continue
            found.append((str(title), str(app), int(x), int(y), int(w), int(h)))
        return found, ""
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _a11y_address() -> tuple[str, str]:
    obj, err = _busctl_json(
        ["call", "org.a11y.Bus", "/org/a11y/bus", "org.a11y.Bus", "GetAddress"]
    )
    if obj is None:
        raw, gerr = _gdbus(
            [
                "--dest",
                "org.a11y.Bus",
                "--object-path",
                "/org/a11y/bus",
                "--method",
                "org.a11y.Bus.GetAddress",
            ]
        )
        quoted = re.findall(r"'([^']*)'", raw)
        if quoted:
            return quoted[0], ""
        return "", err or gerr or "accessibility bus is not running"
    strings = _strings(_data(obj))
    if not strings:
        return "", "accessibility bus returned no address"
    return strings[0], ""


def _a11y_children(address: str, dest: str, path: str) -> list[tuple[str, str]]:
    obj, _err = _busctl_json(
        ["call", dest, path, "org.a11y.atspi.Accessible", "GetChildren"],
        address=address,
    )
    pairs = _pairs(_data(obj))
    if pairs:
        return pairs[:12]
    obj, _err = _busctl_json(
        ["call", dest, path, "org.a11y.atspi.Accessible", "GetChildCount"],
        address=address,
    )
    counts = _ints(_data(obj))
    if not counts:
        return []
    found: list[tuple[str, str]] = []
    for i in range(min(counts[0], 8)):
        child, _err = _busctl_json(
            [
                "call",
                dest,
                path,
                "org.a11y.atspi.Accessible",
                "GetChildAtIndex",
                "i",
                str(i),
            ],
            address=address,
        )
        got = _pairs(_data(child))
        if got:
            found.append(got[0])
    return found


def _a11y_text(address: str, dest: str, path: str, kind: str) -> str:
    if kind == "name":
        obj, _err = _busctl_json(
            ["get-property", dest, path, "org.a11y.atspi.Accessible", "Name"],
            address=address,
        )
        strings = _strings(_data(obj))
        if strings:
            return strings[0]
        obj, _err = _busctl_json(
            ["call", dest, path, "org.a11y.atspi.Accessible", "GetName"],
            address=address,
        )
        strings = _strings(_data(obj))
        return strings[0] if strings else ""
    obj, _err = _busctl_json(
        ["call", dest, path, "org.a11y.atspi.Accessible", "GetRoleName"],
        address=address,
    )
    strings = _strings(_data(obj))
    return (strings[0] if strings else "").lower()


def _a11y_extents(address: str, dest: str, path: str) -> tuple[int, int, int, int] | None:
    obj, _err = _busctl_json(
        ["call", dest, path, "org.a11y.atspi.Component", "GetExtents", "u", "0"],
        address=address,
    )
    nums = _ints(_data(obj))
    if len(nums) < 4:
        return None
    x, y, w, h = nums[:4]
    if w < 2 or h < 2 or w > 20000 or h > 20000:
        return None
    return x, y, w, h


_SKIP_APPS = {
    "gnome-shell",
    "mutter",
    "gala",
    "plasmashell",
    "kwin_wayland",
    "kwin_x11",
    "ksmserver",
    "at-spi2-registryd",
    "xdg-desktop-portal",
    "xdg-desktop-portal-gnome",
    "xdg-desktop-portal-gtk",
    "xdg-desktop-portal-kde",
}


def _a11y_one(address: str, dest: str, path: str, app_name: str) -> tuple[str, str, int, int, int, int] | None:
    role = _a11y_text(address, dest, path, "role")
    # "application" is the app root, not a window. Empty role still counts when
    # the toolkit did not answer GetRoleName but did give a real rectangle.
    if role and role not in {"frame", "window", "dialog"}:
        return None
    title = _a11y_text(address, dest, path, "name").strip()
    app = app_name.strip()
    if app.lower() in _SKIP_APPS and (not title or title.lower() == app.lower()):
        return None
    extents = _a11y_extents(address, dest, path)
    if extents is None:
        if role not in {"frame", "window", "dialog"}:
            return None
        return (title or app or "window", app, 0, 0, 0, 0)
    x, y, w, h = extents
    if w < 40 or h < 40:
        return None
    return (title or app or "window", app, x, y, w, h)


def _a11y_windows() -> tuple[list[tuple[str, str, int, int, int, int]], str]:
    address, err = _a11y_address()
    if not address:
        return [], err
    apps = _a11y_children(address, "org.a11y.atspi.Registry", "/org/a11y/atspi/accessible/root")
    if not apps:
        return [], "accessibility bus has no applications (toolkit-accessibility may be off)"

    def app_name(pair: tuple[str, str]) -> str:
        return _a11y_text(address, pair[0], pair[1], "name")

    with ThreadPoolExecutor(max_workers=8) as pool:
        names = list(pool.map(app_name, apps[:30]))

    frames: list[tuple[str, str, str]] = []
    for pair, name in zip(apps[:30], names):
        children = _a11y_children(address, pair[0], pair[1])
        if not children:
            frames.append((pair[0], pair[1], name))
            continue
        for dest, path in children[:8]:
            frames.append((dest, path, name))

    def describe(item: tuple[str, str, str]) -> tuple[str, str, int, int, int, int] | None:
        dest, path, name = item
        return _a11y_one(address, dest, path, name)

    with ThreadPoolExecutor(max_workers=8) as pool:
        described = list(pool.map(describe, frames))
    found = [row for row in described if row is not None]
    if not found:
        return [], "accessibility bus is up but no host windows are exported yet"
    return found, ""


def _name_on_bus(name: str) -> bool:
    tool = _bin("busctl")
    if not tool:
        return False
    proc = _run([tool, *_session_bus_args(), "status", name], timeout=2)
    return bool(proc and proc.returncode == 0)


def _enable_toolkit_a11y() -> bool:
    tool = _bin("gsettings")
    if not tool:
        return False
    proc = _run(
        [tool, "set", "org.gnome.desktop.interface", "toolkit-accessibility", "true"],
        timeout=4,
    )
    return bool(proc and proc.returncode == 0)


def _tag(
    rows: list[tuple[str, str, int, int, int, int]],
    backend: str,
    *,
    geometry: bool,
) -> list[Row]:
    return [(*row, backend, geometry) for row in rows]


def refresh_host_windows() -> list[HostWindow]:
    """Replace the host-window table. X11 windows are listed separately."""
    global _HOST, _NOTE
    desktop = _desktop_blob()
    gnome = any(bit in desktop for bit in ("gnome", "ubuntu", "unity", "budgie"))
    kde = any(bit in desktop for bit in ("kde", "plasma"))
    if not desktop.strip() and not gnome and not kde:
        gnome = _name_on_bus("org.gnome.Shell")
        kde = not gnome and _name_on_bus("org.kde.KWin")
    unknown = not desktop.strip() and not gnome and not kde
    notes: list[str] = []
    rows: list[Row] = []

    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        rows = _tag(_hypr_windows(), "hyprland", geometry=True)
    if not rows and os.environ.get("SWAYSOCK"):
        rows = _tag(_sway_windows(), "sway", geometry=True)
    if not rows and (gnome or unknown) and not kde:
        found, err = _gnome_eval()
        if found:
            rows = _tag(found, "gnome", geometry=True)
        elif err:
            notes.append(err)
    if not rows and (kde or unknown) and not gnome:
        found, err = _kwin_windows()
        if found:
            rows = _tag(found, "kwin", geometry=True)
        elif err:
            notes.append(err)
    if not rows:
        found, err = _a11y_windows()
        if not found and (gnome or unknown):
            if _enable_toolkit_a11y():
                notes.append(
                    "turned on GNOME toolkit-accessibility; reopen host apps if they are still missing"
                )
                found, err = _a11y_windows()
        if found:
            rows = _tag(found, "a11y", geometry=True)
        elif err:
            notes.append(err)
    if not rows and (gnome or unknown):
        found, err = _gnome_introspect()
        if found:
            # Titles only — this interface often omits coordinates.
            rows = _tag(found, "gnome", geometry=False)
        elif err and err not in notes:
            notes.append(err)

    table: dict[int, HostWindow] = {}
    out: list[HostWindow] = []
    seen: set[tuple[str, str, int, int]] = set()
    for title, app, x, y, w, h, backend, geometry in rows:
        key = (title.strip().lower(), app.strip().lower(), w, h)
        if key in seen:
            continue
        seen.add(key)
        hid = HOST_ID_BASE + len(out) + 1
        win = HostWindow(
            hid,
            title.strip() or app or "window",
            app,
            int(x),
            int(y),
            int(w),
            int(h),
            backend,
            geometry and int(w) >= 2 and int(h) >= 2,
        )
        table[hid] = win
        out.append(win)
    _HOST = table
    if out:
        where = out[0].backend
        _NOTE = f"host desktop: {len(out)} window(s) via {where}"
        if notes:
            _NOTE += " (" + "; ".join(notes[:2]) + ")"
    else:
        detail = "; ".join(notes[:3]) or "no compositor answered"
        _NOTE = (
            "host desktop: 0 windows — "
            + detail
            + ". Wayland apps are invisible to X11, so the list otherwise only has Nix/XWayland clients."
        )
    return out


def _png_size(data: bytes) -> tuple[int, int] | None:
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    w = int.from_bytes(data[16:20], "big")
    h = int.from_bytes(data[20:24], "big")
    if w < 1 or h < 1:
        return None
    return w, h


def _png_file_to_bgra(png_path: str) -> tuple[bytes, int, int] | None:
    try:
        with open(png_path, "rb") as handle:
            header = handle.read(24)
    except OSError:
        return None
    size = _png_size(header)
    if size is None:
        return None
    ffmpeg = os.environ.get("FFMPEG", "").strip() or shutil.which("ffmpeg") or ""
    if not ffmpeg:
        return None
    try:
        raw = subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                png_path,
                "-f",
                "rawvideo",
                "-pix_fmt",
                "bgra",
                "-",
            ],
            capture_output=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    w, h = size
    if raw.returncode != 0 or len(raw.stdout) < w * h * 4:
        return None
    return raw.stdout[: w * h * 4], w, h


def _ppm_to_bgra(data: bytes) -> tuple[bytes, int, int] | None:
    if not data.startswith(b"P6"):
        return None
    i = 2
    vals: list[int] = []
    n = len(data)
    while len(vals) < 3 and i < n:
        c = data[i : i + 1]
        if c in (b" ", b"\n", b"\r", b"\t"):
            i += 1
            continue
        if c == b"#":
            while i < n and data[i : i + 1] != b"\n":
                i += 1
            continue
        j = i
        while j < n and data[j : j + 1] not in (b" ", b"\n", b"\r", b"\t"):
            j += 1
        try:
            vals.append(int(data[i:j]))
        except ValueError:
            return None
        i = j
    if len(vals) < 3:
        return None
    while i < n and data[i : i + 1] in (b" ", b"\n", b"\r", b"\t"):
        i += 1
    w, h, _maxval = vals
    need = w * h * 3
    raw = data[i : i + need]
    if w < 2 or h < 2 or len(raw) < need:
        return None
    try:
        import numpy as np
    except ImportError:
        return None
    rgb = np.frombuffer(raw, dtype=np.uint8).reshape(h, w, 3)
    bgra = np.empty((h, w, 4), dtype=np.uint8)
    bgra[:, :, 0] = rgb[:, :, 2]
    bgra[:, :, 1] = rgb[:, :, 1]
    bgra[:, :, 2] = rgb[:, :, 0]
    bgra[:, :, 3] = 255
    return np.ascontiguousarray(bgra).tobytes(), w, h


def _tmp_png() -> str:
    folder = "/dev/shm" if os.path.isdir("/dev/shm") else None
    fd, path = tempfile.mkstemp(prefix="rec-shot-", suffix=".png", dir=folder)
    os.close(fd)
    return path


def _shot_grim(x: int | None, y: int | None, w: int | None, h: int | None) -> tuple[bytes, int, int] | None:
    grim = _bin("grim")
    if not grim:
        return None
    cmd = [grim, "-t", "ppm"]
    if x is not None and y is not None and w and h:
        cmd += ["-g", f"{int(x)},{int(y)} {int(w)}x{int(h)}"]
    cmd.append("-")
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=4,
            check=False,
            env=_host_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return _ppm_to_bgra(proc.stdout)


def _shot_gnome(x: int | None, y: int | None, w: int | None, h: int | None) -> tuple[bytes, int, int] | None:
    path = _tmp_png()
    try:
        if x is None:
            raw, _err = _gdbus(
                [
                    "--dest",
                    "org.gnome.Shell.Screenshot",
                    "--object-path",
                    "/org/gnome/Shell/Screenshot",
                    "--method",
                    "org.gnome.Shell.Screenshot.Screenshot",
                    "boolean:false",
                    "boolean:false",
                    f"string:{path}",
                ],
                timeout=4,
            )
        else:
            raw, _err = _gdbus(
                [
                    "--dest",
                    "org.gnome.Shell.Screenshot",
                    "--object-path",
                    "/org/gnome/Shell/Screenshot",
                    "--method",
                    "org.gnome.Shell.Screenshot.ScreenshotArea",
                    f"int32:{int(x)}",
                    f"int32:{int(y or 0)}",
                    f"int32:{int(w or 0)}",
                    f"int32:{int(h or 0)}",
                    "boolean:false",
                    f"string:{path}",
                ],
                timeout=4,
            )
        if raw and os.path.isfile(path) and os.path.getsize(path) > 32:
            return _png_file_to_bgra(path)
        tool = _bin("gnome-screenshot")
        if tool and x is None:
            proc = _run([tool, "-f", path], timeout=6)
            if proc and proc.returncode == 0 and os.path.isfile(path) and os.path.getsize(path) > 32:
                return _png_file_to_bgra(path)
        return None
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _shot_kde(x: int | None, y: int | None, w: int | None, h: int | None) -> tuple[bytes, int, int] | None:
    if x is None:
        obj, _err = _busctl_json(
            ["call", "org.kde.KWin", "/Screenshot", "org.kde.kwin.Screenshot", "screenshotFullscreen"],
            timeout=4,
        )
    else:
        obj, _err = _busctl_json(
            [
                "call",
                "org.kde.KWin",
                "/Screenshot",
                "org.kde.kwin.Screenshot",
                "screenshotArea",
                "iiii",
                str(int(x)),
                str(int(y or 0)),
                str(int(w or 0)),
                str(int(h or 0)),
            ],
            timeout=4,
        )
    paths = [p for p in _strings(_data(obj)) if p.endswith(".png") or p.startswith("/")]
    for path in paths:
        if os.path.isfile(path) and os.path.getsize(path) > 32:
            shot = _png_file_to_bgra(path)
            try:
                os.unlink(path)
            except OSError:
                pass
            if shot:
                return shot
    if x is not None:
        return None
    tool = _bin("spectacle")
    if not tool:
        return None
    path = _tmp_png()
    try:
        proc = _run([tool, "-b", "-n", "-f", "-o", path], timeout=8)
        if proc and proc.returncode == 0 and os.path.isfile(path) and os.path.getsize(path) > 32:
            return _png_file_to_bgra(path)
        return None
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _capture(x: int | None, y: int | None, w: int | None, h: int | None, *, full: bool) -> tuple[bytes, int, int] | None:
    global _AREA_BACKEND, _FULL_BACKEND
    remembered = _FULL_BACKEND if full else _AREA_BACKEND
    order = [name for name in (remembered, "grim", "gnome", "kde") if name]
    seen: set[str] = set()
    for name in order:
        if name in seen:
            continue
        seen.add(name)
        if name == "grim":
            shot = _shot_grim(x, y, w, h)
        elif name == "gnome":
            shot = _shot_gnome(x, y, w, h)
        else:
            shot = _shot_kde(x, y, w, h)
        if shot:
            if full:
                _FULL_BACKEND = name
            else:
                _AREA_BACKEND = name
            return shot
    if remembered:
        if full:
            _FULL_BACKEND = ""
        else:
            _AREA_BACKEND = ""
    return None


def grab_host_screen() -> tuple[bytes, int, int] | None:
    """Full host desktop as raw BGRA, or None if the compositor refused."""
    return _capture(None, None, None, None, full=True)


def grab_host_bgra(hwnd: int) -> tuple[bytes, int, int] | None:
    """Raw BGRA of a host window, or None if hwnd is not one or capture failed."""
    win = host_window(hwnd)
    if win is None or not win.has_geometry:
        return None
    w = max(2, int(win.width) - (int(win.width) % 2))
    h = max(2, int(win.height) - (int(win.height) % 2))
    return _capture(win.x, win.y, w, h, full=False)

#!/usr/bin/env python3
"""Linux/X11 window and pixel API used by ``gui.py`` and ``capture.py``.

Capture needs an X11 session (or Wayland with XWayland so DISPLAY is set).
"""

from __future__ import annotations

import sys

if not sys.platform.startswith("linux"):  # pragma: no cover
    raise RuntimeError(
        f"No capture backend for {sys.platform}. This recorder runs on Linux (X11) only."
    )

from x11 import (
    WindowGrabber,
    WindowInfo,
    WindowRestore,
    cursor_pos,
    escape_pressed,
    grab_hwnd_bgra,
    grab_screen_bgra,
    grab_thumb_ppm,
    left_button_down,
    list_windows,
    prepare_for_capture,
    refresh_geometry,
    window_at_point,
    window_is_maximized,
    window_is_minimized,
)

__all__ = [
    "WindowGrabber",
    "WindowInfo",
    "WindowRestore",
    "cursor_pos",
    "escape_pressed",
    "grab_hwnd_bgra",
    "grab_screen_bgra",
    "grab_thumb_ppm",
    "left_button_down",
    "list_windows",
    "prepare_for_capture",
    "refresh_geometry",
    "window_at_point",
    "window_is_maximized",
    "window_is_minimized",
]

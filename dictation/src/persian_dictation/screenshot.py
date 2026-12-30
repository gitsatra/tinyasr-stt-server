"""Capture a GTK4 window rendered through the X11 backend (XWayland).

GNOME 50 Wayland blocks non-portal screen capture, so preview screenshots are
captured from the same GTK4 HUD rendered on the X11 backend via XGetImage.
"""

from __future__ import annotations

import ctypes
import ctypes.util
from pathlib import Path

X11 = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
X11.XOpenDisplay.restype = ctypes.c_void_p
X11.XOpenDisplay.argtypes = [ctypes.c_char_p]
X11.XDefaultRootWindow.restype = ctypes.c_ulong
X11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
X11.XQueryTree.argtypes = [
    ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
    ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)),
    ctypes.POINTER(ctypes.c_uint),
]
X11.XFetchName.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_char_p)]
X11.XFree.argtypes = [ctypes.c_void_p]
X11.XGetWindowAttributes.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p]
X11.XGetImage.restype = ctypes.c_void_p
X11.XGetImage.argtypes = [
    ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
    ctypes.c_uint, ctypes.c_uint, ctypes.c_ulong, ctypes.c_int,
]
X11.XGetPixel.restype = ctypes.c_ulong
X11.XGetPixel.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
X11.XDestroyImage.argtypes = [ctypes.c_void_p]
X11.XFree.argtypes = [ctypes.c_void_p]


class _XWindowAttributes(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("border_width", ctypes.c_int),
        ("depth", ctypes.c_int),
        ("visual", ctypes.c_void_p),
        ("root", ctypes.c_ulong),
        ("c_class", ctypes.c_int),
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


def _find_window(display, window: int, title: str) -> int | None:
    name = ctypes.c_char_p()
    if X11.XFetchName(display, window, ctypes.byref(name)) and name.value:
        found = name.value.decode("utf-8", "replace") == title
        X11.XFree(name)
        if found:
            return window
    root, parent = ctypes.c_ulong(), ctypes.c_ulong()
    children = ctypes.POINTER(ctypes.c_ulong)()
    nchildren = ctypes.c_uint()
    if not X11.XQueryTree(display, window, ctypes.byref(root), ctypes.byref(parent), ctypes.byref(children), ctypes.byref(nchildren)):
        return None
    try:
        for i in range(nchildren.value):
            result = _find_window(display, children[i], title)
            if result:
                return result
    finally:
        if children:
            X11.XFree(children)
    return None


def capture_window(title: str, out_path: Path | str) -> tuple[int, int]:
    """Find an X11 window by title and save its pixels as a PNG."""
    from gi.repository import GdkPixbuf, GLib

    display = X11.XOpenDisplay(None)
    if not display:
        raise RuntimeError("cannot open X11 display (set GDK_BACKEND=x11 and DISPLAY)")
    try:
        root = X11.XDefaultRootWindow(display)
        win = _find_window(display, root, title)
        if not win:
            raise RuntimeError(f"window {title!r} not found")
        attrs = _XWindowAttributes()
        if not X11.XGetWindowAttributes(display, win, ctypes.byref(attrs)):
            raise RuntimeError("XGetWindowAttributes failed")
        width, height = attrs.width, attrs.height
        if width <= 0 or height <= 0:
            raise RuntimeError("window has empty geometry")
        image = X11.XGetImage(display, win, 0, 0, width, height, ctypes.c_ulong(-1).value, 2)
        if not image:
            raise RuntimeError("XGetImage failed")
        try:
            buf = bytearray(width * height * 3)
            pos = 0
            for y in range(height):
                for x in range(width):
                    pixel = X11.XGetPixel(image, x, y)
                    buf[pos] = (pixel >> 16) & 0xFF
                    buf[pos + 1] = (pixel >> 8) & 0xFF
                    buf[pos + 2] = pixel & 0xFF
                    pos += 3
            pixbuf = GdkPixbuf.Pixbuf.new_from_bytes(
                GLib.Bytes.new(bytes(buf)), GdkPixbuf.Colorspace.RGB, False, 8, width, height, width * 3
            )
            out_path = Path(out_path)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            pixbuf.savev(str(out_path), "png", [], [])
            return width, height
        finally:
            X11.XDestroyImage(image)
    finally:
        pass

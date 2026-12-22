"""Linux X11 platform probe, window identity guards and XI2 input monitor.

The probe only reads an explicit local X display (``DISPLAY``) with verified
window-manager support, session D-Bus, AT-SPI accessibility bus, XRandR layout
and XInput2 monitoring.  It fails closed on Wayland/XWayland, missing display,
missing WM/EWMH properties, missing accessibility/session services, rotated
layout, lock screen or unidentifiable injected-input devices.  It never falls
back to shell automation, global coordinate clicks or a shared user desktop.
"""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Generator, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...safety.stop import StopController
from ...safety.stop import WatchdogUnavailable as SafetyWatchdogUnavailable
from .handles import normalize_role
from .platform import (
    DisplayLayout,
    DisplayMonitor,
    FocusedControl,
    PlatformBlockedError,
    PlatformCapabilities,
    PlatformMismatchError,
    PlatformProbe,
    PlatformUnavailable,
    Rect,
    WindowInfo,
    platform_fingerprint,
    window_ref,
)
from .watcher import (
    InputWatcher,
    XiDevice,
    injected_input_distinguishable,
    install_x_error_handler,
    verify_xi2_monitoring,
    x_error_count,
    xtest_virtual_devices,
)

__all__ = [
    "LinuxX11Probe",
    "X11WindowError",
]

_DEFAULT_XFT_DPI = 96.0
_LOCAL_DISPLAY_RE = re.compile(r"^:(\d+)(?:\.(\d+))?$")
_XFT_DPI_RE = re.compile(r"(?:^|\n)\s*Xft\.dpi:\s*([0-9]+(?:\.[0-9]+)?)")
_ATTR_LIST = "WM_CLASS"
_ATSPI_BUS_KEYS = (
    "PATH",
    "LD_LIBRARY_PATH",
    "HOME",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "XDG_RUNTIME_DIR",
    "AT_SPI_BUS_ADDRESS",
    "DBUS_SESSION_BUS_ADDRESS",
)
_ATSPI_FOCUS_HELPER = r"""
import ctypes
import json
import sys

class Rect(ctypes.Structure):
    _fields_ = [("x", ctypes.c_int), ("y", ctypes.c_int),
                ("width", ctypes.c_int), ("height", ctypes.c_int)]

candidates = json.loads(sys.argv[1])
pid = int(sys.argv[2])
window = json.loads(sys.argv[3])
lib = None
for name in candidates:
    try:
        lib = ctypes.CDLL(name, mode=ctypes.RTLD_GLOBAL)
        break
    except OSError:
        continue
if lib is None:
    raise SystemExit(2)
lib.atspi_init.argtypes = []
lib.atspi_init.restype = ctypes.c_int
lib.atspi_get_desktop.argtypes = [ctypes.c_int]
lib.atspi_get_desktop.restype = ctypes.c_void_p
lib.atspi_accessible_get_child_count.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
lib.atspi_accessible_get_child_count.restype = ctypes.c_int
lib.atspi_accessible_get_child_at_index.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
lib.atspi_accessible_get_child_at_index.restype = ctypes.c_void_p
lib.atspi_accessible_get_process_id.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
lib.atspi_accessible_get_process_id.restype = ctypes.c_uint
lib.atspi_accessible_get_role_name.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
lib.atspi_accessible_get_role_name.restype = ctypes.c_char_p
lib.atspi_accessible_get_name.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
lib.atspi_accessible_get_name.restype = ctypes.c_char_p
lib.atspi_accessible_get_state_set.argtypes = [ctypes.c_void_p]
lib.atspi_accessible_get_state_set.restype = ctypes.c_void_p
lib.atspi_state_set_contains.argtypes = [ctypes.c_void_p, ctypes.c_int]
lib.atspi_state_set_contains.restype = ctypes.c_int
lib.atspi_accessible_get_component_iface.argtypes = [ctypes.c_void_p]
lib.atspi_accessible_get_component_iface.restype = ctypes.c_void_p
lib.atspi_component_get_extents.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
lib.atspi_component_get_extents.restype = ctypes.POINTER(Rect)
if lib.atspi_init() != 0:
    raise SystemExit(3)
desktop = lib.atspi_get_desktop(0)
if not desktop:
    raise SystemExit(4)

def text(node, getter):
    raw = getter(node, None)
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)

def state(state_set, value):
    return bool(state_set) and bool(lib.atspi_state_set_contains(state_set, value))

found = []
visited = [0]

def walk(node, depth):
    if depth > 12 or visited[0] >= 3000:
        return
    visited[0] += 1
    states = lib.atspi_accessible_get_state_set(node)
    if state(states, 12):
        component = lib.atspi_accessible_get_component_iface(node)
        if component:
            pointer = lib.atspi_component_get_extents(component, 0, None)
            if pointer:
                rect = pointer.contents
                bounds = (int(rect.x), int(rect.y), int(rect.width), int(rect.height))
                if bounds[2] > 0 and bounds[3] > 0 and (
                    window is None or (
                        bounds[0] < window[0] + window[2]
                        and bounds[0] + bounds[2] > window[0]
                        and bounds[1] < window[1] + window[3]
                        and bounds[1] + bounds[3] > window[1]
                    )
                ):
                    found.append({
                        "role": text(node, lib.atspi_accessible_get_role_name),
                        "name": text(node, lib.atspi_accessible_get_name),
                        "x": bounds[0],
                        "y": bounds[1],
                        "width": bounds[2],
                        "height": bounds[3],
                        "focused": True,
                        "editable": state(states, 7),
                        "enabled": state(states, 8),
                        "showing": state(states, 25),
                    })
    count = lib.atspi_accessible_get_child_count(node, None)
    for index in range(max(0, min(int(count), 512))):
        child = lib.atspi_accessible_get_child_at_index(node, index, None)
        if child:
            walk(child, depth + 1)

apps = lib.atspi_accessible_get_child_count(desktop, None)
for index in range(max(0, min(int(apps), 256))):
    app = lib.atspi_accessible_get_child_at_index(desktop, index, None)
    if not app:
        continue
    if int(lib.atspi_accessible_get_process_id(app, None)) == pid:
        walk(app, 0)
print(json.dumps(found, separators=(",", ":")))
"""


class X11WindowError(RuntimeError):
    """Internal Xlib property/window read failure; converted to probe refusals."""


# ---------------------------------------------------------------------------
# ctypes Xlib / XRandR bindings (no X11 connection is opened at import time)
# ---------------------------------------------------------------------------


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


class _XRRScreenResources(ctypes.Structure):
    _fields_ = [
        ("timestamp", ctypes.c_ulong),
        ("configTimestamp", ctypes.c_ulong),
        ("ncrtc", ctypes.c_int),
        ("crtcs", ctypes.POINTER(ctypes.c_ulong)),
        ("noutput", ctypes.c_int),
        ("outputs", ctypes.POINTER(ctypes.c_ulong)),
        ("nmode", ctypes.c_int),
        ("modes", ctypes.c_void_p),
    ]


class _XRROutputInfo(ctypes.Structure):
    _fields_ = [
        ("timestamp", ctypes.c_ulong),
        ("crtc", ctypes.c_ulong),
        ("name", ctypes.c_char_p),
        ("nameLen", ctypes.c_int),
        ("mm_width", ctypes.c_ulong),
        ("mm_height", ctypes.c_ulong),
        ("connection", ctypes.c_int),
        ("subpixel_order", ctypes.c_int),
        ("ncrtc", ctypes.c_int),
        ("crtcs", ctypes.POINTER(ctypes.c_ulong)),
        ("nclone", ctypes.c_int),
        ("clones", ctypes.POINTER(ctypes.c_ulong)),
        ("nmode", ctypes.c_int),
        ("npreferred", ctypes.c_int),
        ("modes", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _XRRCrtcInfo(ctypes.Structure):
    _fields_ = [
        ("timestamp", ctypes.c_ulong),
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("width", ctypes.c_uint),
        ("height", ctypes.c_uint),
        ("mode", ctypes.c_ulong),
        ("rotation", ctypes.c_ushort),
        ("noutput", ctypes.c_int),
        ("outputs", ctypes.POINTER(ctypes.c_ulong)),
        ("rotations", ctypes.c_ushort),
        ("npossible", ctypes.c_int),
        ("possible", ctypes.POINTER(ctypes.c_ulong)),
    ]


@dataclass(frozen=True)
class _Prop:
    type_atom: int
    format: int
    items: tuple[int, ...] | bytes


def _configure_x11(x11: Any) -> None:
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    x11.XCloseDisplay.restype = ctypes.c_int
    x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    x11.XDefaultRootWindow.restype = ctypes.c_ulong
    x11.XDefaultScreen.argtypes = [ctypes.c_void_p]
    x11.XDefaultScreen.restype = ctypes.c_int
    x11.XDisplayWidth.argtypes = [ctypes.c_void_p, ctypes.c_int]
    x11.XDisplayWidth.restype = ctypes.c_int
    x11.XDisplayHeight.argtypes = [ctypes.c_void_p, ctypes.c_int]
    x11.XDisplayHeight.restype = ctypes.c_int
    x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    x11.XInternAtom.restype = ctypes.c_ulong
    x11.XGetWindowProperty.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_long,
        ctypes.c_long,
        ctypes.c_int,
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.POINTER(ctypes.c_ubyte)),
    ]
    x11.XGetWindowProperty.restype = ctypes.c_int
    x11.XFree.argtypes = [ctypes.c_void_p]
    x11.XFree.restype = ctypes.c_int
    x11.XGetWindowAttributes.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(_XWindowAttributes),
    ]
    x11.XGetWindowAttributes.restype = ctypes.c_int
    x11.XTranslateCoordinates.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_ulong),
    ]
    x11.XTranslateCoordinates.restype = ctypes.c_int
    x11.XQueryExtension.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
    ]
    x11.XQueryExtension.restype = ctypes.c_int


def _configure_xrandr(xrandr: Any) -> None:
    xrandr.XRRQueryExtension.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
    ]
    xrandr.XRRQueryExtension.restype = ctypes.c_int
    xrandr.XRRQueryVersion.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
    ]
    xrandr.XRRQueryVersion.restype = ctypes.c_int
    xrandr.XRRGetScreenResourcesCurrent.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    xrandr.XRRGetScreenResourcesCurrent.restype = ctypes.POINTER(_XRRScreenResources)
    xrandr.XRRFreeScreenResources.argtypes = [ctypes.POINTER(_XRRScreenResources)]
    xrandr.XRRFreeScreenResources.restype = None
    xrandr.XRRGetOutputInfo.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_XRRScreenResources),
        ctypes.c_ulong,
    ]
    xrandr.XRRGetOutputInfo.restype = ctypes.POINTER(_XRROutputInfo)
    xrandr.XRRFreeOutputInfo.argtypes = [ctypes.POINTER(_XRROutputInfo)]
    xrandr.XRRFreeOutputInfo.restype = None
    xrandr.XRRGetCrtcInfo.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_XRRScreenResources),
        ctypes.c_ulong,
    ]
    xrandr.XRRGetCrtcInfo.restype = ctypes.POINTER(_XRRCrtcInfo)
    xrandr.XRRFreeCrtcInfo.argtypes = [ctypes.POINTER(_XRRCrtcInfo)]
    xrandr.XRRFreeCrtcInfo.restype = None
    xrandr.XRRGetOutputPrimary.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    xrandr.XRRGetOutputPrimary.restype = ctypes.c_ulong


class _XConnection:
    """One short-lived Xlib connection with atom/property helpers."""

    def __init__(self, x11: Any, display_ptr: int) -> None:
        self.x11 = x11
        self.display = display_ptr
        self.root = int(x11.XDefaultRootWindow(display_ptr))
        self.screen = int(x11.XDefaultScreen(display_ptr))
        self._atoms: dict[str, int] = {}

    def atom(self, name: str) -> int:
        cached = self._atoms.get(name)
        if cached is not None:
            return cached
        value = int(self.x11.XInternAtom(self.display, name.encode("utf-8"), 0))
        if value == 0:
            raise X11WindowError(f"cannot intern atom {name}")
        self._atoms[name] = value
        return value

    def prop(self, window: int, name: str) -> _Prop | None:
        atom = self.atom(name)
        actual_type = ctypes.c_ulong(0)
        actual_format = ctypes.c_int(0)
        nitems = ctypes.c_ulong(0)
        bytes_after = ctypes.c_ulong(0)
        data = ctypes.POINTER(ctypes.c_ubyte)()
        status = self.x11.XGetWindowProperty(
            self.display,
            window,
            atom,
            0,
            4096,
            0,
            0,
            ctypes.byref(actual_type),
            ctypes.byref(actual_format),
            ctypes.byref(nitems),
            ctypes.byref(bytes_after),
            ctypes.byref(data),
        )
        if status != 0:
            raise X11WindowError(f"XGetWindowProperty failed for {name}")
        if not data:
            return None
        try:
            if actual_format.value == 32:
                count = int(nitems.value)
                ptr32 = ctypes.cast(data, ctypes.POINTER(ctypes.c_ulong))
                items32 = tuple(int(ptr32[index]) for index in range(count))
                return _Prop(int(actual_type.value), 32, items32)
            if actual_format.value == 8:
                raw = ctypes.string_at(data, int(nitems.value))
                return _Prop(int(actual_type.value), 8, raw)
            if actual_format.value == 16:
                count = int(nitems.value)
                ptr16 = ctypes.cast(data, ctypes.POINTER(ctypes.c_ushort))
                items16 = tuple(int(ptr16[index]) for index in range(count))
                return _Prop(int(actual_type.value), 16, items16)
            return _Prop(int(actual_type.value), int(actual_format.value), ())
        finally:
            self.x11.XFree(data)

    def window_bounds(self, window: int) -> Rect | None:
        attrs = _XWindowAttributes()
        if not self.x11.XGetWindowAttributes(self.display, window, ctypes.byref(attrs)):
            return None
        dest_x = ctypes.c_int(0)
        dest_y = ctypes.c_int(0)
        child = ctypes.c_ulong(0)
        if not self.x11.XTranslateCoordinates(
            self.display,
            window,
            self.root,
            0,
            0,
            ctypes.byref(dest_x),
            ctypes.byref(dest_y),
            ctypes.byref(child),
        ):
            return None
        width = int(attrs.width)
        height = int(attrs.height)
        if width <= 0 or height <= 0:
            return None
        return Rect(int(dest_x.value), int(dest_y.value), width, height)

    def has_x_extension(self, name: str) -> bool:
        opcode = ctypes.c_int(0)
        event = ctypes.c_int(0)
        error = ctypes.c_int(0)
        return bool(
            self.x11.XQueryExtension(
                self.display,
                name.encode("ascii"),
                ctypes.byref(opcode),
                ctypes.byref(event),
                ctypes.byref(error),
            )
        )

    def close(self) -> None:
        if self.display:
            with contextlib.suppress(Exception):
                self.x11.XCloseDisplay(self.display)
            self.display = 0


_SYSTEM_ATOM_NAMES = (
    "_NET_ACTIVE_WINDOW",
    "_NET_CLIENT_LIST",
    "_NET_SUPPORTED",
    "_NET_SUPPORTING_WM_CHECK",
    "_NET_WM_PID",
    "_NET_WM_NAME",
    "_NET_WM_STATE",
    "_NET_WM_STATE_MODAL",
    "_NET_WM_WINDOW_TYPE",
    "_NET_WM_WINDOW_TYPE_DIALOG",
    "_NET_WM_WINDOW_TYPE_NORMAL",
    "_NET_WM_WINDOW_TYPE_UTILITY",
    "_NET_WM_WINDOW_TYPE_POPUP_MENU",
    "WM_NAME",
    "WM_CLASS",
    "WM_TRANSIENT_FOR",
    "UTF8_STRING",
    "RESOURCE_MANAGER",
)


def _boot_id() -> str | None:
    try:
        text = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return None
    return text or None


def _proc_identity(pid: int) -> tuple[int, int] | None:
    """Return (uid, start_ticks) for a live process owned by the current user."""
    if type(pid) is not int or pid <= 0:
        return None
    try:
        owner = os.stat(f"/proc/{pid}").st_uid
    except OSError:
        return None
    if owner != os.getuid():
        return None
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    close_index = stat_text.rfind(")")
    if close_index < 0:
        return None
    fields = stat_text[close_index + 1 :].split()
    # Fields after comm start at field 3; starttime is field 22 => index 19.
    if len(fields) < 20:
        return None
    if fields[0] in ("Z", "X", "x"):
        return None
    try:
        start_ticks = int(fields[19])
    except ValueError:
        return None
    if start_ticks < 0:
        return None
    return (owner, start_ticks)


def _title_fingerprint(title: str) -> str:
    return hashlib.sha256(title.encode("utf-8")).hexdigest()


class LinuxX11Probe(PlatformProbe):
    """Live Linux X11 capability probe and foreground/window guard."""

    name = "linux-x11"

    def __init__(
        self,
        *,
        display: str | None = None,
        libx11_path: str | None = None,
        libxi_path: str | None = None,
        libxrandr_path: str | None = None,
        libatspi_path: str | None = None,
        gdbus_path: str | None = None,
        lock_probe: Callable[[], bool] | None = None,
        require_isolated_display: bool = True,
        _x11: Any = None,
        _xrandr: Any = None,
    ) -> None:
        raw_display = display if display is not None else os.environ.get("DISPLAY", "")
        if not isinstance(raw_display, str) or not raw_display.strip():
            raise PlatformUnavailable("DISPLAY is required for the Linux X11 probe")
        self.display = raw_display.strip()
        if require_isolated_display and not self._is_local_display(self.display):
            raise PlatformUnavailable(
                "Linux X11 backend requires a local isolated X display such as :99"
            )
        self._libx11_path = libx11_path or os.environ.get("DESKAGENT_LIBX11_PATH")
        self._libxi_path = libxi_path or os.environ.get("DESKAGENT_LIBXI_PATH")
        self._libxrandr_path = libxrandr_path or os.environ.get("DESKAGENT_LIBXRANDR_PATH")
        self._libatspi_path = libatspi_path or os.environ.get("DESKAGENT_LIBATSPI_PATH")
        self._gdbus_path = gdbus_path or os.environ.get("DESKAGENT_GDBUS")
        self._lock_probe = lock_probe
        self._require_isolated_display = require_isolated_display
        self._lock = threading.RLock()
        self._x11 = _x11
        self._xrandr = _xrandr
        self._display_load_error: str | None = None
        self._watchers: list[InputWatcher] = []

    # -- library/setup helpers ------------------------------------------------
    @staticmethod
    def _is_local_display(display: str) -> bool:
        match = _LOCAL_DISPLAY_RE.fullmatch(display.strip())
        if match is None:
            return False
        number = int(match.group(1))
        socket_path = Path(f"/tmp/.X11-unix/X{number}")
        return socket_path.exists()

    @staticmethod
    def display_number(display: str) -> int | None:
        match = _LOCAL_DISPLAY_RE.fullmatch(display.strip())
        return int(match.group(1)) if match is not None else None

    def _get_x11(self) -> Any:
        with self._lock:
            if self._x11 is not None:
                return self._x11
            names: list[str] = []
            if self._libx11_path:
                names.append(self._libx11_path)
            env_path = os.environ.get("DESKAGENT_LIBX11_PATH")
            if env_path:
                names.append(env_path)
            for entry in os.environ.get("LD_LIBRARY_PATH", "").split(":"):
                if entry:
                    names.append(os.path.join(entry, "libX11.so.6"))
            names.extend(["libX11.so.6", "libX11.so"])
            library = None
            for name in dict.fromkeys(names):
                try:
                    library = ctypes.CDLL(name, mode=ctypes.RTLD_GLOBAL)
                    break
                except OSError:
                    continue
            if library is None:
                raise PlatformUnavailable("libX11 is unavailable on this host")
            _configure_x11(library)
            install_x_error_handler(library)
            self._x11 = library
            return library

    def _get_xrandr(self) -> Any:
        with self._lock:
            if self._xrandr is not None:
                return self._xrandr
            names: list[str] = []
            if self._libxrandr_path:
                names.append(self._libxrandr_path)
            for entry in os.environ.get("LD_LIBRARY_PATH", "").split(":"):
                if entry:
                    names.append(os.path.join(entry, "libXrandr.so.2"))
            names.extend(["libXrandr.so.2", "libXrandr.so"])
            library = None
            for name in dict.fromkeys(names):
                try:
                    library = ctypes.CDLL(name, mode=ctypes.RTLD_GLOBAL)
                    break
                except OSError:
                    continue
            if library is None:
                raise PlatformUnavailable("libXrandr is unavailable on this host")
            _configure_xrandr(library)
            self._xrandr = library
            return library

    def _atspi_library_candidates(self) -> list[str]:
        names: list[str] = []
        if self._libatspi_path:
            names.append(self._libatspi_path)
        env_path = os.environ.get("DESKAGENT_LIBATSPI_PATH")
        if env_path:
            names.append(env_path)
        for entry in os.environ.get("LD_LIBRARY_PATH", "").split(":"):
            if entry:
                names.append(os.path.join(entry, "libatspi.so.0"))
        names.extend(["libatspi.so.0", "libatspi.so"])
        return list(dict.fromkeys(names))

    def focused_control_evidence(
        self,
        pid: int,
        window_bounds: Rect | None = None,
    ) -> tuple[FocusedControl, ...]:
        """Return fresh OS/AT-SPI FOCUSED evidence for controls owned by *pid*.

        A short-lived private helper process inspects the isolated
        accessibility bus with libatspi so global AT-SPI state never leaks
        across sessions.  Missing libatspi, an uninitialized bus, helper
        failure or malformed output raises ``PlatformUnavailable``; success
        with no focused control returns an empty tuple.
        """
        if type(pid) is not int or pid <= 0:
            raise ValueError("pid must be a positive integer")
        if not (
            os.environ.get("AT_SPI_BUS_ADDRESS", "").strip()
            or os.environ.get("DBUS_SESSION_BUS_ADDRESS", "").strip()
        ):
            raise PlatformUnavailable("accessibility bus address is unavailable")
        window_payload = (
            [window_bounds.x, window_bounds.y, window_bounds.width, window_bounds.height]
            if window_bounds is not None
            else None
        )
        env = {key: os.environ[key] for key in _ATSPI_BUS_KEYS if os.environ.get(key) is not None}
        command = [
            sys.executable,
            "-c",
            _ATSPI_FOCUS_HELPER,
            json.dumps(self._atspi_library_candidates()),
            str(pid),
            json.dumps(window_payload),
        ]
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=2.5,
                env=env,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PlatformUnavailable("AT-SPI focus inspection helper failed") from exc
        if result.returncode != 0:
            raise PlatformUnavailable("AT-SPI focus inspection is unavailable")
        try:
            raw_items = json.loads(result.stdout or "")
        except json.JSONDecodeError as exc:
            raise PlatformUnavailable("AT-SPI focus inspection returned malformed data") from exc
        if not isinstance(raw_items, list):
            raise PlatformUnavailable("AT-SPI focus inspection returned malformed data")
        evidence: list[FocusedControl] = []
        for item in raw_items:
            if not isinstance(item, dict):
                raise PlatformUnavailable("AT-SPI focus inspection returned malformed data")
            try:
                bounds = Rect(
                    x=int(item["x"]),
                    y=int(item["y"]),
                    width=int(item["width"]),
                    height=int(item["height"]),
                )
                role = normalize_role(str(item["role"]))
                name = str(item.get("name", ""))
            except (KeyError, TypeError, ValueError) as exc:
                raise PlatformUnavailable(
                    "AT-SPI focus inspection returned malformed data"
                ) from exc
            evidence.append(
                FocusedControl(
                    pid=pid,
                    role=role,
                    name=name,
                    bounds=bounds,
                    focused=item.get("focused") is True,
                    editable=item.get("editable") is True,
                    enabled=item.get("enabled") is True,
                    showing=item.get("showing") is True,
                )
            )
        return tuple(evidence)

    @contextlib.contextmanager
    def _connection(self) -> Generator[_XConnection, None, None]:
        x11 = self._get_x11()
        display_ptr = x11.XOpenDisplay(self.display.encode("utf-8"))
        if not display_ptr:
            raise PlatformUnavailable("could not open the isolated X11 DISPLAY")
        connection = _XConnection(x11, int(display_ptr))
        try:
            yield connection
        finally:
            connection.close()

    # -- D-Bus / accessibility helpers ---------------------------------------
    def _gdbus(self) -> str | None:
        candidates = [
            self._gdbus_path,
            os.environ.get("DESKAGENT_GDBUS"),
            shutil.which("gdbus"),
        ]
        for candidate in candidates:
            if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
                return candidate
        return None

    @staticmethod
    def _gdbus_env() -> dict[str, str]:
        keep = (
            "PATH",
            "LD_LIBRARY_PATH",
            "HOME",
            "TMPDIR",
            "LANG",
            "LC_ALL",
            "XDG_RUNTIME_DIR",
            "XDG_DATA_DIRS",
            "XDG_CONFIG_DIRS",
            "XDG_DATA_HOME",
            "DBUS_SESSION_BUS_ADDRESS",
            "AT_SPI_BUS_ADDRESS",
            "GSETTINGS_BACKEND",
            "GSETTINGS_SCHEMA_DIR",
            "FONTCONFIG_FILE",
            "GI_TYPELIB_PATH",
        )
        env: dict[str, str] = {}
        for key in keep:
            value = os.environ.get(key)
            if value is not None:
                env[key] = value
        return env

    def _gdbus_call(
        self,
        *,
        action: str | None,
        address: str | None,
        destination: str,
        object_path: str,
        method: str,
        arguments: Iterable[str] = (),
        timeout_s: float = 2.0,
    ) -> tuple[bool, str]:
        binary = self._gdbus()
        if binary is None:
            return (False, "gdbus is unavailable")
        command = [binary, "call"]
        if action is not None:
            command.append(action)
        if address is not None:
            command.extend(["--address", address])
        command.extend(
            [
                "--dest",
                destination,
                "--object-path",
                object_path,
                "--method",
                method,
                *arguments,
            ]
        )
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                env=self._gdbus_env(),
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return (False, f"gdbus call failed: {type(exc).__name__}")
        if result.returncode != 0:
            return (False, "gdbus call returned nonzero")
        return (True, result.stdout.strip())

    def _session_bus_address(self) -> str | None:
        value = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "").strip()
        return value or None

    @staticmethod
    def _address_socket_exists(address: str) -> bool:
        for part in address.split(";"):
            # D-Bus addresses commonly append ',guid=...' and other comma
            # separated options; inspect only the transport/location pair.
            text = part.strip().split(",", 1)[0].strip()
            if text.startswith("unix:path="):
                path = text[len("unix:path=") :]
                if path and Path(path).exists():
                    return True
            elif (
                text.startswith("unix:abstract=")
                or text.startswith("unix:tmpdir=")
                or text.startswith("unix:dir=")
                or text.startswith("tcp:host=127.0.0.1")
                or text.startswith("tcp:host=localhost")
            ):
                return True
        return False

    def _session_bus_check(self) -> tuple[bool, str | None]:
        address = self._session_bus_address()
        if address is None:
            return (False, "session_bus_missing")
        if not self._address_socket_exists(address):
            return (False, "session_bus_unreachable")
        ok, output = self._gdbus_call(
            action="--session",
            address=None,
            destination="org.freedesktop.DBus",
            object_path="/org/freedesktop/DBus",
            method="org.freedesktop.DBus.NameHasOwner",
            arguments=("org.freedesktop.DBus",),
        )
        if not ok or "true" not in output:
            return (False, "session_bus_unreachable")
        return (True, None)

    def _accessibility_address(self) -> tuple[str | None, str | None]:
        direct = os.environ.get("AT_SPI_BUS_ADDRESS", "").strip()
        if direct:
            return (direct, None)
        ok, output = self._gdbus_call(
            action="--session",
            address=None,
            destination="org.a11y.Bus",
            object_path="/org/a11y/bus",
            method="org.a11y.Bus.GetAddress",
        )
        if not ok:
            return (None, "accessibility_bus_unknown")
        match = re.search(r"['\"]([^'\"]+)['\"]", output)
        if match is None or not match.group(1).strip():
            return (None, "accessibility_bus_address_missing")
        return (match.group(1).strip(), None)

    def _accessibility_check(self) -> tuple[bool, str | None]:
        address, error = self._accessibility_address()
        if error is not None or address is None:
            return (False, error or "accessibility_bus_unknown")
        if not self._address_socket_exists(address):
            return (False, "accessibility_bus_unreachable")
        ok, output = self._gdbus_call(
            address=address,
            action=None,
            destination="org.freedesktop.DBus",
            object_path="/org/freedesktop/DBus",
            method="org.freedesktop.DBus.NameHasOwner",
            arguments=("org.a11y.atspi.Registry",),
        )
        if not ok or "true" not in output:
            return (False, "accessibility_bridge_unavailable")
        return (True, None)

    def _dbus_lock_probe(self) -> bool:
        address = self._session_bus_address()
        if address is None:
            return True
        services = (
            (
                "org.freedesktop.ScreenSaver",
                "/org/freedesktop/ScreenSaver",
                "org.freedesktop.ScreenSaver.GetActive",
            ),
            (
                "org.gnome.ScreenSaver",
                "/org/gnome/ScreenSaver",
                "org.gnome.ScreenSaver.GetActive",
            ),
        )
        queried = False
        for name, object_path, method in services:
            ok, output = self._gdbus_call(
                action="--session",
                address=None,
                destination="org.freedesktop.DBus",
                object_path="/org/freedesktop/DBus",
                method="org.freedesktop.DBus.NameHasOwner",
                arguments=(name,),
            )
            if not ok:
                return True
            queried = True
            if "true" not in output:
                continue
            active_ok, active_output = self._gdbus_call(
                action="--session",
                address=None,
                destination=name,
                object_path=object_path,
                method=method,
            )
            if not active_ok:
                return True
            if "true" in active_output.lower():
                return True
        ok, output = self._gdbus_call(
            action="--session",
            address=None,
            destination="org.freedesktop.DBus",
            object_path="/org/freedesktop/DBus",
            method="org.freedesktop.DBus.NameHasOwner",
            arguments=("org.gnome.Shell.ScreenShield",),
        )
        if ok:
            queried = True
            if "true" in output:
                shield_ok, shield_output = self._gdbus_call(
                    action="--session",
                    address=None,
                    destination="org.gnome.Shell.ScreenShield",
                    object_path="/org/gnome/Shell/ScreenShield",
                    method="org.freedesktop.DBus.Properties.Get",
                    arguments=("org.gnome.Shell.ScreenShield", "Active"),
                )
                if not shield_ok:
                    return True
                if "true" in shield_output.lower():
                    return True
        return not queried

    def locked(self) -> bool:
        """Fail closed unless display and session lock state are verifiably inactive."""
        if not self._is_local_display(self.display):
            return True
        try:
            with self._connection():
                pass
        except Exception:
            return True
        if self._lock_probe is not None:
            try:
                return bool(self._lock_probe())
            except Exception:
                return True
        try:
            return self._dbus_lock_probe()
        except Exception:
            return True

    # -- X11 window/display readers ------------------------------------------
    def _wm_check(self, connection: _XConnection) -> tuple[bool, str | None]:
        check_prop = connection.prop(connection.root, "_NET_SUPPORTING_WM_CHECK")
        if check_prop is None or check_prop.format != 32 or not check_prop.items:
            return (False, "window_manager_missing")
        assert isinstance(check_prop.items, tuple)
        wm_window = int(check_prop.items[0])
        if wm_window <= 0:
            return (False, "window_manager_missing")
        wm_prop = connection.prop(wm_window, "_NET_SUPPORTING_WM_CHECK")
        if (
            wm_prop is None
            or wm_prop.format != 32
            or not wm_prop.items
            or int(wm_prop.items[0]) != wm_window
        ):
            return (False, "window_manager_unverifiable")
        supported = connection.prop(connection.root, "_NET_SUPPORTED")
        if supported is None or supported.format != 32 or not supported.items:
            return (False, "window_manager_ewmh_missing")
        assert isinstance(supported.items, tuple)
        supported_set = {int(item) for item in supported.items}
        required = {
            "_NET_ACTIVE_WINDOW",
            "_NET_CLIENT_LIST",
            "_NET_WM_PID",
            "_NET_WM_STATE",
            "_NET_SUPPORTING_WM_CHECK",
        }
        if any(connection.atom(name) not in supported_set for name in required):
            return (False, "window_manager_ewmh_incomplete")
        return (True, None)

    def _window_title(self, connection: _XConnection, window: int) -> str | None:
        utf8 = connection.atom("UTF8_STRING")
        net_name = connection.prop(window, "_NET_WM_NAME")
        if net_name is not None and net_name.format == 8:
            raw = net_name.items
            assert isinstance(raw, bytes)
            if net_name.type_atom == utf8:
                try:
                    return raw.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise X11WindowError("window title is not valid UTF-8") from exc
            return raw.decode("utf-8", errors="replace")
        wm_name = connection.prop(window, "WM_NAME")
        if wm_name is not None and wm_name.format == 8:
            raw = wm_name.items
            assert isinstance(raw, bytes)
            return raw.decode("latin-1")
        return None

    def _window_type(self, connection: _XConnection, window: int) -> str | None:
        prop = connection.prop(window, "_NET_WM_WINDOW_TYPE")
        if prop is None or prop.format != 32 or not prop.items:
            return None
        assert isinstance(prop.items, tuple)
        names = {
            connection.atom("_NET_WM_WINDOW_TYPE_DIALOG"): "dialog",
            connection.atom("_NET_WM_WINDOW_TYPE_NORMAL"): "normal",
            connection.atom("_NET_WM_WINDOW_TYPE_UTILITY"): "utility",
            connection.atom("_NET_WM_WINDOW_TYPE_POPUP_MENU"): "popup_menu",
        }
        for item in prop.items:
            mapped = names.get(int(item))
            if mapped is not None:
                return mapped
        return "other"

    def _window_is_modal(self, connection: _XConnection, window: int) -> bool:
        state = connection.prop(window, "_NET_WM_STATE")
        if state is not None and state.format == 32 and state.items:
            assert isinstance(state.items, tuple)
            if connection.atom("_NET_WM_STATE_MODAL") in {int(item) for item in state.items}:
                return True
        window_type = self._window_type(connection, window)
        if window_type == "dialog":
            return True
        if window_type == "popup_menu":
            return True
        transient = connection.prop(window, "WM_TRANSIENT_FOR")
        return bool(
            transient is not None
            and transient.format == 32
            and transient.items
            and int(transient.items[0]) != 0
            and window_type in ("dialog", "utility", "other")
        )

    def _app_name(self, connection: _XConnection, window: int) -> str | None:
        prop = connection.prop(window, "WM_CLASS")
        if prop is None or prop.format != 8 or not isinstance(prop.items, bytes):
            return None
        parts = [part.decode("utf-8", errors="replace") for part in prop.items.split(b"\x00")]
        parts = [part for part in parts if part]
        return parts[-1] if parts else None

    def _window_info(
        self,
        connection: _XConnection,
        window: int,
        *,
        active_id: int = 0,
        z_index: int | None = None,
        display_fingerprint: str = "",
        scale: float = 1.0,
        require_active: bool = False,
    ) -> WindowInfo:
        if window <= 0:
            raise X11WindowError("window id is not positive")
        pid_prop = connection.prop(window, "_NET_WM_PID")
        if (
            pid_prop is None
            or pid_prop.format != 32
            or not isinstance(pid_prop.items, tuple)
            or not pid_prop.items
        ):
            raise X11WindowError("window has no _NET_WM_PID")
        pid = int(pid_prop.items[0])
        if pid <= 0:
            raise X11WindowError("window pid is invalid")
        identity = _proc_identity(pid)
        if identity is None:
            raise X11WindowError("window process identity is unverifiable")
        _uid, start_ticks = identity
        title = self._window_title(connection, window)
        if title is None:
            raise X11WindowError("window has no verifiable title")
        bounds = connection.window_bounds(window)
        if bounds is None:
            raise X11WindowError("window bounds are unavailable")
        modal = self._window_is_modal(connection, window)
        window_type = self._window_type(connection, window)
        app_name = self._app_name(connection, window)
        is_active = active_id != 0 and window == active_id
        if require_active and not is_active:
            raise X11WindowError("window is not the active window")
        return WindowInfo(
            window_id=window,
            pid=pid,
            pid_start_ticks=start_ticks,
            title=title,
            title_fingerprint=_title_fingerprint(title),
            bounds=bounds,
            app_name=app_name,
            z_index=z_index,
            is_on_screen=True,
            modal=modal,
            active=is_active,
            window_type=window_type,
            boot_id=_boot_id(),
            display_fingerprint=display_fingerprint,
            scale=scale,
        )

    def _active_window_id(self, connection: _XConnection) -> int | None:
        prop = connection.prop(connection.root, "_NET_ACTIVE_WINDOW")
        if prop is None:
            return None
        if prop.format != 32 or not isinstance(prop.items, tuple) or not prop.items:
            raise X11WindowError("malformed _NET_ACTIVE_WINDOW")
        return int(prop.items[0])

    def _client_list(self, connection: _XConnection) -> list[int]:
        prop = connection.prop(connection.root, "_NET_CLIENT_LIST")
        if prop is None:
            return []
        if prop.format != 32 or not isinstance(prop.items, tuple):
            raise X11WindowError("malformed _NET_CLIENT_LIST")
        return [int(item) for item in prop.items if int(item) > 0]

    def _xft_dpi(self, connection: _XConnection) -> float | None:
        prop = connection.prop(connection.root, "RESOURCE_MANAGER")
        if prop is None or prop.format != 8 or not isinstance(prop.items, bytes):
            return None
        text = prop.items.decode("utf-8", errors="replace")
        match = _XFT_DPI_RE.search(text)
        if match is None:
            return None
        try:
            dpi = float(match.group(1))
        except ValueError:
            return None
        return dpi if dpi > 0 and dpi == dpi and abs(dpi) != float("inf") else None

    def _display_layout_conn(self, connection: _XConnection) -> DisplayLayout:
        xrandr = self._get_xrandr()
        display_ptr = connection.display
        if not connection.has_x_extension("RANDR"):
            raise PlatformUnavailable("XRandR extension is unavailable on the display")
        event_base = ctypes.c_int(0)
        error_base = ctypes.c_int(0)
        if not xrandr.XRRQueryExtension(
            display_ptr, ctypes.byref(event_base), ctypes.byref(error_base)
        ):
            raise PlatformUnavailable("XRandR query failed on the display")
        major = ctypes.c_int(0)
        minor = ctypes.c_int(0)
        xrandr.XRRQueryVersion(display_ptr, ctypes.byref(major), ctypes.byref(minor))
        resources = xrandr.XRRGetScreenResourcesCurrent(display_ptr, connection.root)
        if not resources:
            raise PlatformUnavailable("XRandR screen resources are unavailable")
        try:
            res = resources.contents
            primary_output = int(xrandr.XRRGetOutputPrimary(display_ptr, connection.root))
            monitors: list[DisplayMonitor] = []
            seen: set[tuple[int, int, int, int]] = set()
            for index in range(int(res.ncrtc)):
                crtc = int(res.crtcs[index])
                crtc_ptr = xrandr.XRRGetCrtcInfo(display_ptr, resources, crtc)
                if not crtc_ptr:
                    continue
                try:
                    crtc_info = crtc_ptr.contents
                    width = int(crtc_info.width)
                    height = int(crtc_info.height)
                    mode = int(crtc_info.mode)
                    if width <= 0 or height <= 0 or mode == 0:
                        continue
                    rotation_bits = int(crtc_info.rotation)
                    if rotation_bits & 2:
                        rotation = 90
                    elif rotation_bits & 4:
                        rotation = 180
                    elif rotation_bits & 8:
                        rotation = 270
                    elif rotation_bits & 1:
                        rotation = 0
                    else:
                        raise PlatformUnavailable("display rotation is unknown")
                    x = int(crtc_info.x)
                    y = int(crtc_info.y)
                    key = (x, y, width, height)
                    if key in seen:
                        continue
                    seen.add(key)
                    outputs: set[int] = set()
                    if crtc_info.noutput > 0 and crtc_info.outputs:
                        for out_index in range(int(crtc_info.noutput)):
                            outputs.add(int(crtc_info.outputs[out_index]))
                    monitors.append(
                        DisplayMonitor(
                            name=f"crtc-{crtc}",
                            x=x,
                            y=y,
                            width=width,
                            height=height,
                            primary=primary_output in outputs,
                            rotation=rotation,
                            scale=1.0,
                            mm_width=None,
                            mm_height=None,
                        )
                    )
                finally:
                    xrandr.XRRFreeCrtcInfo(crtc_ptr)
            if not monitors:
                raise PlatformUnavailable("no active display output could be verified")
            dpi = self._xft_dpi(connection)
            scale = round(dpi / _DEFAULT_XFT_DPI, 6) if dpi is not None else 1.0
            if scale <= 0.0:
                raise PlatformUnavailable("display scale is invalid")
            if not any(monitor.primary for monitor in monitors):
                first = monitors[0]
                monitors[0] = DisplayMonitor(
                    name=first.name,
                    x=first.x,
                    y=first.y,
                    width=first.width,
                    height=first.height,
                    primary=True,
                    rotation=first.rotation,
                    scale=scale,
                    mm_width=first.mm_width,
                    mm_height=first.mm_height,
                )
            monitors = [
                DisplayMonitor(
                    name=monitor.name,
                    x=monitor.x,
                    y=monitor.y,
                    width=monitor.width,
                    height=monitor.height,
                    primary=monitor.primary,
                    rotation=monitor.rotation,
                    scale=scale,
                    mm_width=monitor.mm_width,
                    mm_height=monitor.mm_height,
                )
                for monitor in monitors
            ]
            min_x = min(monitor.x for monitor in monitors)
            min_y = min(monitor.y for monitor in monitors)
            max_x = max(monitor.x + monitor.width for monitor in monitors)
            max_y = max(monitor.y + monitor.height for monitor in monitors)
            layout = DisplayLayout(
                monitors=tuple(monitors),
                width=max_x - min_x,
                height=max_y - min_y,
                scale=scale,
                fingerprint="",
                xft_dpi=dpi,
                origin_x=min_x,
                origin_y=min_y,
                units="x11_pixels",
            )
            return DisplayLayout(
                monitors=layout.monitors,
                width=layout.width,
                height=layout.height,
                scale=layout.scale,
                fingerprint=layout.compute_fingerprint(),
                xft_dpi=dpi,
                origin_x=layout.origin_x,
                origin_y=layout.origin_y,
                units="x11_pixels",
            )
        finally:
            xrandr.XRRFreeScreenResources(resources)

    # -- public PlatformProbe methods ----------------------------------------
    def display_layout(self) -> DisplayLayout:
        if not self._is_local_display(self.display):
            raise PlatformUnavailable("local X11 display socket is unavailable")
        with self._connection() as connection:
            wm_ok, reason = self._wm_check(connection)
            if not wm_ok:
                raise PlatformUnavailable(reason or "window_manager_unavailable")
            return self._display_layout_conn(connection)

    def front_window(self) -> WindowInfo | None:
        if not self._is_local_display(self.display):
            raise PlatformUnavailable("local X11 display socket is unavailable")
        with self._connection() as connection:
            wm_ok, reason = self._wm_check(connection)
            if not wm_ok:
                raise PlatformUnavailable(reason or "window_manager_unavailable")
            layout = self._display_layout_conn(connection)
            active_id = self._active_window_id(connection)
            if active_id is None or active_id <= 0:
                return None
            return self._window_info(
                connection,
                active_id,
                active_id=active_id,
                z_index=None,
                display_fingerprint=layout.fingerprint,
                scale=layout.scale,
                require_active=True,
            )

    def list_windows(self) -> tuple[WindowInfo, ...]:
        if not self._is_local_display(self.display):
            raise PlatformUnavailable("local X11 display socket is unavailable")
        with self._connection() as connection:
            wm_ok, reason = self._wm_check(connection)
            if not wm_ok:
                raise PlatformUnavailable(reason or "window_manager_unavailable")
            layout = self._display_layout_conn(connection)
            active_id = self._active_window_id(connection) or 0
            windows: list[WindowInfo] = []
            client_list = self._client_list(connection)
            seen: set[int] = set()
            for z_index, window in enumerate(client_list):
                if window in seen:
                    continue
                seen.add(window)
                try:
                    windows.append(
                        self._window_info(
                            connection,
                            window,
                            active_id=active_id,
                            z_index=z_index,
                            display_fingerprint=layout.fingerprint,
                            scale=layout.scale,
                        )
                    )
                except X11WindowError:
                    if window == active_id:
                        raise
                    continue
            if active_id > 0 and active_id not in seen:
                windows.append(
                    self._window_info(
                        connection,
                        active_id,
                        active_id=active_id,
                        z_index=len(windows),
                        display_fingerprint=layout.fingerprint,
                        scale=layout.scale,
                        require_active=True,
                    )
                )
            windows.sort(key=lambda item: item.z_index if item.z_index is not None else -1)
            return tuple(windows)

    def window_by_ref(self, ref: str) -> WindowInfo | None:
        if not isinstance(ref, str) or ":" not in ref:
            return None
        pid_text, _, window_text = ref.partition(":")
        if not (pid_text.isdigit() and window_text.isdigit()):
            return None
        window_id = int(window_text)
        for window in self.list_windows():
            if window.window_id == window_id and window.pid == int(pid_text):
                return window
        return None

    def session_fingerprint(self) -> str:
        a11y_address, _error = self._accessibility_address()
        layout_fp: str | None = None
        with contextlib.suppress(Exception):
            layout_fp = self.display_layout().fingerprint
        payload = {
            "platform": "linux-x11",
            "uid": os.getuid(),
            "boot_id": _boot_id(),
            "display": self.display,
            "session_bus": self._session_bus_address(),
            "accessibility_bus": a11y_address,
            "layout": layout_fp,
        }
        return platform_fingerprint(payload)

    def capabilities(self) -> PlatformCapabilities:
        checks: dict[str, bool] = {
            "display": False,
            "not_wayland": False,
            "window_manager": False,
            "active_window_pid": False,
            "display_layout": False,
            "session_bus": False,
            "accessibility_bridge": False,
            "xi2_monitoring": False,
            "injected_input_distinguishable": False,
            "unlocked": False,
        }
        reasons: dict[str, str] = {}
        if not self._is_local_display(self.display):
            return PlatformCapabilities.unavailable(
                platform="linux-x11",
                backend="x11",
                reason="DISPLAY socket is missing or not a local X display",
                checks=checks,
                display=self.display,
            )
        connection: _XConnection | None = None
        try:
            ctx = self._connection()
            connection = ctx.__enter__()
        except Exception as exc:
            reason = str(exc) if isinstance(exc, PlatformUnavailable) else "display unavailable"
            return PlatformCapabilities.unavailable(
                platform="linux-x11",
                backend="x11",
                reason=reason,
                checks=checks,
                display=self.display,
            )
        try:
            checks["display"] = True
            wayland_env = bool(os.environ.get("WAYLAND_DISPLAY")) or (
                os.environ.get("XDG_SESSION_TYPE", "").strip().lower() == "wayland"
            )
            xwayland_ext = connection.has_x_extension("XWAYLAND")
            if wayland_env or xwayland_ext:
                reasons["not_wayland"] = "Wayland/XWayland sessions are out of scope; fail closed"
            else:
                checks["not_wayland"] = True

            wm_ok, wm_reason = self._wm_check(connection)
            checks["window_manager"] = wm_ok
            if not wm_ok:
                reasons["window_manager"] = wm_reason or "window_manager_unavailable"

            layout: DisplayLayout | None = None
            try:
                layout = self._display_layout_conn(connection)
                if layout.rotated:
                    reasons["display_layout"] = "rotated display configuration is unsupported"
                elif not layout.known_units:
                    reasons["display_layout"] = "display coordinate units are unknown"
                else:
                    checks["display_layout"] = True
            except Exception as exc:
                reasons["display_layout"] = str(exc) or "display layout unavailable"

            active_id: int | None = None
            if wm_ok:
                try:
                    active_id = self._active_window_id(connection)
                    if active_id is None or active_id <= 0:
                        reasons["active_window_pid"] = "no active window with verifiable PID"
                    elif layout is None:
                        reasons["active_window_pid"] = "display layout unavailable"
                    else:
                        info = self._window_info(
                            connection,
                            active_id,
                            active_id=active_id,
                            display_fingerprint=layout.fingerprint,
                            scale=layout.scale,
                            require_active=True,
                        )
                        checks["active_window_pid"] = (
                            info.pid > 0 and info.pid_start_ticks >= 0 and bool(info.title)
                        )
                        if not checks["active_window_pid"]:
                            reasons["active_window_pid"] = "active window PID/title unverifiable"
                except Exception as exc:
                    reasons["active_window_pid"] = str(exc) or "active window unverifiable"
            else:
                reasons["active_window_pid"] = "window manager check failed"

            bus_ok, bus_reason = self._session_bus_check()
            checks["session_bus"] = bus_ok
            if not bus_ok:
                reasons["session_bus"] = bus_reason or "session bus unavailable"
            a11y_ok, a11y_reason = self._accessibility_check()
            checks["accessibility_bridge"] = a11y_ok
            if not a11y_ok:
                reasons["accessibility_bridge"] = a11y_reason or "accessibility bridge unavailable"

            devices: tuple[XiDevice, ...] = ()
            try:
                devices = verify_xi2_monitoring(
                    self.display,
                    libx11_path=self._libx11_path,
                    libxi_path=self._libxi_path,
                )
                checks["xi2_monitoring"] = True
            except (SafetyWatchdogUnavailable, OSError, ValueError) as exc:
                reasons["xi2_monitoring"] = str(exc) or "XI2 monitoring unavailable"
            if checks["xi2_monitoring"]:
                if injected_input_distinguishable(devices) and xtest_virtual_devices(devices):
                    checks["injected_input_distinguishable"] = True
                else:
                    reasons["injected_input_distinguishable"] = (
                        "cannot distinguish injected XTEST input from physical input"
                    )

            if self.locked():
                reasons["unlocked"] = "screen is locked or lock state is unverifiable"
            else:
                checks["unlocked"] = True
        finally:
            connection.close()

        missing = tuple(sorted(name for name, ok in checks.items() if not ok))
        available = not missing
        if available:
            return PlatformCapabilities(
                platform="linux-x11",
                backend="x11",
                available=True,
                reason=None,
                checks=checks,
                missing=(),
                display=self.display,
            )
        first_missing = next(name for name in checks if not checks[name])
        reason = reasons.get(first_missing, first_missing.replace("_", " "))
        detail = "; ".join(f"{name}: {reasons.get(name, 'failed')}" for name in missing)
        return PlatformCapabilities(
            platform="linux-x11",
            backend="x11",
            available=False,
            reason=reason,
            checks=checks,
            missing=missing,
            display=self.display,
            detail=detail,
        )

    def watch_input(
        self,
        stop: Any = None,
        *,
        virtual_devices: Iterable[Any] | None = None,
        expected_motion: Callable[[int, int], bool] | None = None,
        poll_interval_ms: float = 5.0,
        check_suspend: bool = False,
    ) -> InputWatcher:
        """Start XI2 monitoring with exact virtual-device exclusion.

        ``stop`` may be a :class:`StopController` (tripped by input) or a
        :class:`threading.Event` set when the watcher trips.  ``virtual_devices``
        defaults to the discovered XTEST pointer/keyboard devices; if those
        cannot be identified the probe refuses to start.
        """
        if not self._is_local_display(self.display):
            raise PlatformUnavailable("local X11 display socket is unavailable")
        try:
            devices = verify_xi2_monitoring(
                self.display,
                libx11_path=self._libx11_path,
                libxi_path=self._libxi_path,
            )
        except SafetyWatchdogUnavailable as exc:
            raise PlatformUnavailable(str(exc)) from exc
        if not injected_input_distinguishable(devices):
            raise PlatformUnavailable(
                "cannot distinguish injected X11 input: XTEST pointer/keyboard devices missing"
            )
        if virtual_devices is None:
            chosen = xtest_virtual_devices(devices)
            if not chosen:
                raise PlatformUnavailable("no identifiable virtual input devices to exclude")
        else:
            from ...safety.stop import VirtualDevice

            chosen = tuple(
                item
                if isinstance(item, VirtualDevice)
                else VirtualDevice(
                    int(item[0]), str(item[1]), str(item[2]) if len(item) > 2 else None
                )
                for item in virtual_devices
            )
        controller: StopController | None = None
        stop_event: threading.Event | None = None
        if isinstance(stop, StopController):
            controller = stop
        elif isinstance(stop, threading.Event):
            stop_event = stop
        elif stop is None:
            pass
        elif hasattr(stop, "is_set") and hasattr(stop, "set"):
            stop_event = stop
        else:
            raise TypeError("stop must be a StopController, threading.Event or None")
        from ...safety.stop import LinuxX11Watchdog

        source = LinuxX11Watchdog(
            self.display,
            virtual_devices=tuple(chosen),
            expected_motion=expected_motion,
            libx11_path=self._libx11_path,
            libxi_path=self._libxi_path,
        )
        watcher = InputWatcher(
            source,
            controller=controller,
            stop_event=stop_event,
            poll_interval_ms=poll_interval_ms,
            check_suspend=check_suspend,
        )
        baseline_errors = x_error_count()
        try:
            watcher.start()
        except SafetyWatchdogUnavailable as exc:
            raise PlatformUnavailable(str(exc)) from exc
        if x_error_count() != baseline_errors:
            with contextlib.suppress(Exception):
                watcher.close()
            raise PlatformUnavailable(
                "XI2 raw-event selection failed or conflicted with another client"
            )
        with self._lock:
            self._watchers.append(watcher)
        return watcher

    def verify_dispatch_target(
        self,
        expected: WindowInfo,
        *,
        expected_layout: DisplayLayout,
        session_fingerprint: str | None = None,
    ) -> WindowInfo:
        """Recheck foreground, frame, PID, layout, modal and session before dispatch."""
        if not self._is_local_display(self.display):
            raise PlatformUnavailable("local X11 display socket is unavailable")
        if self.locked():
            raise PlatformBlockedError("screen is locked or lock state is unverifiable")
        if session_fingerprint is not None and self.session_fingerprint() != session_fingerprint:
            raise PlatformMismatchError("session identity changed since planning")
        with self._connection() as connection:
            wm_ok, reason = self._wm_check(connection)
            if not wm_ok:
                raise PlatformUnavailable(reason or "window_manager_unavailable")
            layout = self._display_layout_conn(connection)
            if layout.fingerprint != expected_layout.fingerprint:
                raise PlatformMismatchError("display configuration changed since planning")
            if layout.rotated:
                raise PlatformBlockedError("rotated display configuration is unsupported")
            if layout.scale != expected_layout.scale:
                raise PlatformMismatchError("device scale changed since planning")
            active_id = self._active_window_id(connection)
            if active_id is None or active_id <= 0:
                raise PlatformBlockedError("no verified active window")
            if active_id != expected.window_id:
                raise PlatformMismatchError("foreground window changed since planning")
            fresh = self._window_info(
                connection,
                active_id,
                active_id=active_id,
                display_fingerprint=layout.fingerprint,
                scale=layout.scale,
                require_active=True,
            )
            if not fresh.same_identity(expected):
                raise PlatformMismatchError("foreground window identity or frame changed")
            if fresh.modal:
                raise PlatformBlockedError("active modal dialog blocks input")
            for window in self._client_list(connection):
                if window == active_id:
                    continue
                try:
                    other = self._window_info(
                        connection,
                        window,
                        active_id=active_id,
                        display_fingerprint=layout.fingerprint,
                        scale=layout.scale,
                    )
                except X11WindowError:
                    continue
                if other.pid == fresh.pid and other.modal:
                    raise PlatformBlockedError("modal window is open for the target process")
            if expected.window_id not in self._client_list(connection):
                raise PlatformMismatchError("target window is no longer in the client list")
            identity = _proc_identity(fresh.pid)
            if identity is None or identity[1] != expected.pid_start_ticks:
                raise PlatformMismatchError("target process start identity changed")
            return fresh

    def target_ref(self, info: WindowInfo) -> str:
        return window_ref(info.pid, info.window_id)

    def close(self) -> None:
        with self._lock:
            watchers = list(self._watchers)
            self._watchers.clear()
        for watcher in watchers:
            with contextlib.suppress(Exception):
                watcher.close()

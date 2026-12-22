"""Input-monitor lifecycle and X11 XI2 device discovery.

``InputWatcher`` wraps the ticket-03 watchdog sources with an explicit
``StopController`` lifecycle, health reporting, stop latency and graceful
close.  Linux X11 discovery identifies XTEST virtual devices so agent-injected
pointer input can be distinguished from physical user input; when that
distinction cannot be established the probe fails closed.
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.util
import os
import threading
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from ...safety.stop import (
    StopController,
    StopReason,
    VirtualDevice,
    WatchdogHealth,
    WatchdogSource,
    WatchdogSupervisor,
    WatchdogUnavailable,
)

__all__ = [
    "XI_DEVICE_USE_MASTER_KEYBOARD",
    "XI_DEVICE_USE_MASTER_POINTER",
    "XI_DEVICE_USE_SLAVE_KEYBOARD",
    "XI_DEVICE_USE_SLAVE_POINTER",
    "InputWatcher",
    "XiDevice",
    "discover_xi_devices",
    "injected_input_distinguishable",
    "install_x_error_handler",
    "load_xi_libraries",
    "verify_xi2_monitoring",
    "x_error_count",
    "xtest_virtual_devices",
]

XI_DEVICE_USE_MASTER_POINTER = 1
XI_DEVICE_USE_MASTER_KEYBOARD = 2
XI_DEVICE_USE_SLAVE_POINTER = 3
XI_DEVICE_USE_SLAVE_KEYBOARD = 4

_XI_ALL_DEVICES = 0
_XI_ALL_MASTER_DEVICES = 1
_XI_RAW_KEY_PRESS = 13
_XI_RAW_KEY_RELEASE = 14
_XI_RAW_BUTTON_PRESS = 15
_XI_RAW_BUTTON_RELEASE = 16
_XI_RAW_MOTION = 17
_XI_RAW_TOUCH_BEGIN = 18
_XI_RAW_TOUCH_UPDATE = 19
_XI_RAW_TOUCH_END = 20
_XI_HIERARCHY_CHANGED = 11

_XTEST_POINTER_NAME = "Virtual core XTEST pointer"
_XTEST_KEYBOARD_NAME = "Virtual core XTEST keyboard"

_X_ERROR_LOCK = threading.Lock()
_X_ERROR_COUNT = 0
_X_ERROR_INSTALLED = False


class _XErrorEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("resourceid", ctypes.c_ulong),
        ("serial", ctypes.c_ulong),
        ("error_code", ctypes.c_ubyte),
        ("request_code", ctypes.c_ubyte),
        ("minor_code", ctypes.c_ubyte),
    ]


_XErrorHandler = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)


def _record_x_error(_display: int, _event: int) -> int:
    global _X_ERROR_COUNT
    with _X_ERROR_LOCK:
        _X_ERROR_COUNT += 1
    return 0


_X_ERROR_CALLBACK = _XErrorHandler(_record_x_error)


def x_error_count() -> int:
    """Number of asynchronous X protocol errors observed by our handler."""
    with _X_ERROR_LOCK:
        return _X_ERROR_COUNT


def install_x_error_handler(x11: Any) -> None:
    """Install a non-fatal Xlib error callback so X errors fail closed."""
    global _X_ERROR_INSTALLED
    with _X_ERROR_LOCK:
        if _X_ERROR_INSTALLED:
            return
        x11.XSetErrorHandler.argtypes = [ctypes.c_void_p]
        x11.XSetErrorHandler.restype = ctypes.c_void_p
        x11.XSetErrorHandler(ctypes.cast(_X_ERROR_CALLBACK, ctypes.c_void_p))
        _X_ERROR_INSTALLED = True


@dataclass(frozen=True)
class XiDevice:
    """One XInput2 device record discovered on an explicit display."""

    device_id: int
    name: str
    use: int
    attachment: int

    @property
    def use_name(self) -> str:
        return {
            XI_DEVICE_USE_MASTER_POINTER: "master_pointer",
            XI_DEVICE_USE_MASTER_KEYBOARD: "master_keyboard",
            XI_DEVICE_USE_SLAVE_POINTER: "slave_pointer",
            XI_DEVICE_USE_SLAVE_KEYBOARD: "slave_keyboard",
        }.get(self.use, "unknown")


class _XIEventMask(ctypes.Structure):
    _fields_ = [
        ("deviceid", ctypes.c_int),
        ("mask_len", ctypes.c_int),
        ("mask", ctypes.POINTER(ctypes.c_ubyte)),
    ]


class _XiDeviceInfo(ctypes.Structure):
    _fields_ = [
        ("deviceid", ctypes.c_int),
        ("name", ctypes.c_char_p),
        ("use", ctypes.c_int),
        ("attachment", ctypes.c_int),
        ("num_classes", ctypes.c_int),
        ("classes", ctypes.c_void_p),
    ]


def _load_library(
    *,
    env_var: str,
    explicit: str | None,
    candidates: Sequence[str],
    find_name: str,
    label: str,
) -> Any:
    names: list[str] = []
    if explicit:
        names.append(str(explicit))
    env_path = os.environ.get(env_var)
    if env_path:
        names.append(env_path)
    for entry in os.environ.get("LD_LIBRARY_PATH", "").split(":"):
        if entry:
            names.append(os.path.join(entry, candidates[0]))
    names.extend(candidates)
    found = ctypes.util.find_library(find_name)
    if found:
        names.append(found)
    errors: list[str] = []
    seen: set[str] = set()
    for name in names:
        if name in seen:
            continue
        seen.add(name)
        try:
            return ctypes.CDLL(name, mode=ctypes.RTLD_GLOBAL)
        except OSError as exc:
            errors.append(str(exc))
    raise WatchdogUnavailable(
        f"{label} shared library is unavailable; {len(errors)} load attempts failed"
    )


def load_xi_libraries(
    *,
    libx11_path: str | None = None,
    libxi_path: str | None = None,
) -> tuple[Any, Any]:
    """Load Xlib and Xi libraries with explicit paths/environment override."""
    x11 = _load_library(
        env_var="DESKAGENT_LIBX11_PATH",
        explicit=libx11_path,
        candidates=["libX11.so.6", "libX11.so"],
        find_name="X11",
        label="X11",
    )
    xi = _load_library(
        env_var="DESKAGENT_LIBXI_PATH",
        explicit=libxi_path,
        candidates=["libXi.so.6", "libXi.so"],
        find_name="Xi",
        label="XInput2",
    )
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    x11.XCloseDisplay.restype = ctypes.c_int
    x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    x11.XDefaultRootWindow.restype = ctypes.c_ulong
    x11.XQueryExtension.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
    ]
    x11.XQueryExtension.restype = ctypes.c_int
    x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
    x11.XSync.restype = ctypes.c_int
    xi.XIQueryVersion.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
    ]
    xi.XIQueryVersion.restype = ctypes.c_int
    xi.XIQueryDevice.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_int),
    ]
    xi.XIQueryDevice.restype = ctypes.POINTER(_XiDeviceInfo)
    xi.XIFreeDeviceInfo.argtypes = [ctypes.POINTER(_XiDeviceInfo)]
    xi.XIFreeDeviceInfo.restype = None
    xi.XISelectEvents.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(_XIEventMask),
        ctypes.c_int,
    ]
    xi.XISelectEvents.restype = ctypes.c_int
    install_x_error_handler(x11)
    return x11, xi


def _query_xi2(x11: Any, xi: Any, display_ptr: int, display: str) -> tuple[int, int]:
    major = ctypes.c_int(2)
    minor = ctypes.c_int(0)
    if xi.XIQueryVersion(display_ptr, ctypes.byref(major), ctypes.byref(minor)) != 0:
        raise WatchdogUnavailable("XIQueryVersion failed on the isolated display")
    if major.value < 2:
        raise WatchdogUnavailable("XInput2 is unavailable on this display")
    opcode = ctypes.c_int(0)
    event = ctypes.c_int(0)
    error = ctypes.c_int(0)
    if not x11.XQueryExtension(
        display_ptr,
        b"XInputExtension",
        ctypes.byref(opcode),
        ctypes.byref(event),
        ctypes.byref(error),
    ):
        raise WatchdogUnavailable("XInputExtension is not available on this display")
    del display
    return int(major.value), int(minor.value)


def _mask_buffer(deviceid: int, evtypes: Iterable[int]) -> tuple[_XIEventMask, Any]:
    values = tuple(evtypes)
    if not values:
        raise WatchdogUnavailable("empty XI2 event mask")
    size = max(values) // 8 + 1
    buf = (ctypes.c_ubyte * size)()
    for evtype in values:
        buf[evtype // 8] |= 1 << (evtype % 8)
    mask = _XIEventMask(
        deviceid=deviceid,
        mask_len=size,
        mask=ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)),
    )
    return mask, buf


def _open_display(x11: Any, display: str) -> int:
    if not isinstance(display, str) or not display.strip():
        raise WatchdogUnavailable("an explicit isolated X11 DISPLAY is required")
    ptr = x11.XOpenDisplay(display.strip().encode("utf-8"))
    if not ptr:
        raise WatchdogUnavailable("could not open the isolated X11 display")
    return int(ptr)


def discover_xi_devices(
    display: str,
    *,
    libx11_path: str | None = None,
    libxi_path: str | None = None,
) -> tuple[XiDevice, ...]:
    """Enumerate XInput2 devices by exact id/name/use on *display*."""
    x11, xi = load_xi_libraries(libx11_path=libx11_path, libxi_path=libxi_path)
    display_ptr = _open_display(x11, display)
    try:
        _query_xi2(x11, xi, display_ptr, display)
        count = ctypes.c_int(0)
        infos = xi.XIQueryDevice(display_ptr, _XI_ALL_DEVICES, ctypes.byref(count))
        if not infos:
            raise WatchdogUnavailable("XIQueryDevice returned no device table")
        devices: list[XiDevice] = []
        try:
            for index in range(int(count.value)):
                info = infos[index]
                raw_name = info.name.decode("utf-8", errors="replace") if info.name else ""
                devices.append(
                    XiDevice(
                        device_id=int(info.deviceid),
                        name=raw_name,
                        use=int(info.use),
                        attachment=int(info.attachment),
                    )
                )
        finally:
            xi.XIFreeDeviceInfo(infos)
        return tuple(devices)
    finally:
        with contextlib.suppress(Exception):
            x11.XCloseDisplay(display_ptr)


def verify_xi2_monitoring(
    display: str,
    *,
    libx11_path: str | None = None,
    libxi_path: str | None = None,
) -> tuple[XiDevice, ...]:
    """Verify XI2 version, XTEST presence and device enumeration on *display*."""
    x11, xi = load_xi_libraries(libx11_path=libx11_path, libxi_path=libxi_path)
    display_ptr = _open_display(x11, display)
    baseline_errors = x_error_count()
    try:
        _query_xi2(x11, xi, display_ptr, display)
        opcode = ctypes.c_int(0)
        event = ctypes.c_int(0)
        error = ctypes.c_int(0)
        if not x11.XQueryExtension(
            display_ptr,
            b"XTEST",
            ctypes.byref(opcode),
            ctypes.byref(event),
            ctypes.byref(error),
        ):
            raise WatchdogUnavailable("XTEST extension is unavailable on this display")
        count = ctypes.c_int(0)
        infos = xi.XIQueryDevice(display_ptr, _XI_ALL_DEVICES, ctypes.byref(count))
        if not infos:
            raise WatchdogUnavailable("XIQueryDevice returned no device table")
        devices: list[XiDevice] = []
        try:
            for index in range(int(count.value)):
                info = infos[index]
                raw_name = info.name.decode("utf-8", errors="replace") if info.name else ""
                devices.append(
                    XiDevice(
                        device_id=int(info.deviceid),
                        name=raw_name,
                        use=int(info.use),
                        attachment=int(info.attachment),
                    )
                )
        finally:
            xi.XIFreeDeviceInfo(infos)
        x11.XSync(display_ptr, 0)
        if x_error_count() != baseline_errors:
            raise WatchdogUnavailable("X11 error while probing XI2 devices")
        return tuple(devices)
    finally:
        with contextlib.suppress(Exception):
            x11.XCloseDisplay(display_ptr)


def xtest_virtual_devices(devices: Iterable[XiDevice]) -> tuple[VirtualDevice, ...]:
    """Return exact virtual device exclusions for identified XTEST devices."""
    found: list[VirtualDevice] = []
    for device in devices:
        if device.name == _XTEST_POINTER_NAME and device.use in (
            XI_DEVICE_USE_SLAVE_POINTER,
            XI_DEVICE_USE_MASTER_POINTER,
        ):
            found.append(
                VirtualDevice(
                    device.device_id,
                    device.name,
                    "slave_pointer"
                    if device.use == XI_DEVICE_USE_SLAVE_POINTER
                    else "master_pointer",
                )
            )
        elif device.name == _XTEST_KEYBOARD_NAME and device.use in (
            XI_DEVICE_USE_SLAVE_KEYBOARD,
            XI_DEVICE_USE_MASTER_KEYBOARD,
        ):
            found.append(
                VirtualDevice(
                    device.device_id,
                    device.name,
                    "slave_keyboard"
                    if device.use == XI_DEVICE_USE_SLAVE_KEYBOARD
                    else "master_keyboard",
                )
            )
    return tuple(found)


def injected_input_distinguishable(devices: Iterable[XiDevice]) -> bool:
    """True only when identifiable XTEST pointer and keyboard devices are present."""
    names = [device.name for device in devices]
    return _XTEST_POINTER_NAME in names and _XTEST_KEYBOARD_NAME in names


class InputWatcher:
    """Started input monitor with deterministic stop and close semantics."""

    def __init__(
        self,
        source: WatchdogSource,
        *,
        controller: StopController | None = None,
        stop_event: threading.Event | None = None,
        poll_interval_ms: float = 5.0,
        check_suspend: bool = False,
        start_timeout_s: float = 2.0,
    ) -> None:
        if controller is not None and not isinstance(controller, StopController):
            raise ValueError("controller must be a StopController")
        if stop_event is not None and not isinstance(stop_event, threading.Event):
            raise ValueError("stop_event must be a threading.Event")
        self.source = source
        self.controller = controller if controller is not None else StopController()
        self.stop_event = stop_event
        self.start_timeout_s = max(0.05, float(start_timeout_s))
        self.supervisor = WatchdogSupervisor(
            self.controller,
            poll_interval_ms=poll_interval_ms,
            check_suspend=check_suspend,
        )
        self._lock = threading.RLock()
        self._started = False
        self._closed = False
        self._stop_hook: Any = None
        self._started_ns: int | None = None

    @property
    def started(self) -> bool:
        with self._lock:
            return self._started

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def tripped(self) -> bool:
        return self.controller.stopped

    @property
    def reason(self) -> StopReason | None:
        return self.controller.reason

    @property
    def stop_latency_ns(self) -> int | None:
        return self.controller.input_to_fence_ns

    def start(self) -> None:
        with self._lock:
            if self._started and not self._closed:
                return
            if self._closed:
                raise WatchdogUnavailable("input watcher is closed")
            if self.stop_event is not None and self.stop_event.is_set():
                raise WatchdogUnavailable("stop was requested before the watcher started")
            if self.stop_event is not None:

                def _hook() -> None:
                    if self.stop_event is not None:
                        self.stop_event.set()

                self._stop_hook = _hook
                self.controller.register_stop_hook("input-watcher-stop-event", _hook)
        try:
            self.supervisor.register(self.source)
            self.supervisor.start()
            deadline = time.monotonic() + self.start_timeout_s
            while time.monotonic() < deadline:
                health = self.health()
                if health.healthy:
                    with self._lock:
                        self._started = True
                        self._started_ns = time.monotonic_ns()
                    return
                if self.controller.stopped and self.controller.reason is not None:
                    break
                time.sleep(0.005)
            raise WatchdogUnavailable("input watcher did not become healthy")
        except Exception:
            self.close()
            raise

    def health(self) -> WatchdogHealth:
        with self._lock:
            closed = self._closed
        if closed:
            return WatchdogHealth(
                healthy=False,
                mode="x11",
                reason="closed",
            )
        try:
            source_health = self.source.health()
            mode = source_health.mode
        except Exception:
            source_health = WatchdogHealth(healthy=False, mode="x11", reason="source_health_failed")
            mode = "x11"
        try:
            if mode in ("x11", "native"):
                return self.supervisor.health(mode=mode)
            return self.supervisor.health()
        except Exception:
            return WatchdogHealth(healthy=False, mode=mode, reason="supervisor_health_failed")

    def wait_stopped(self, timeout_s: float = 2.0) -> bool:
        """Wait until the stop controller trips; return its latched state."""
        if self.controller.stopped:
            return True
        self.controller.stop_event.wait(max(0.0, timeout_s))
        return self.controller.stopped

    def revalidate(self) -> bool:
        if self.closed:
            return False
        try:
            return bool(self.supervisor.revalidate())
        except Exception:
            return False

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._started = False
            hook = self._stop_hook
            self._stop_hook = None
        if hook is not None:
            with contextlib.suppress(Exception):
                self.controller.unregister_stop_hook(hook)
        self.supervisor.close(trip_on_close=False)
        with contextlib.suppress(Exception):
            self.source.close()

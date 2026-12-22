"""Shared desktop platform-probe contract and platform selection.

The Linux X11 backend lives in :mod:`deskagent.drivers.desktop.linux_x11`.
macOS (ticket 09) and Windows must provide their own native probes after their
fixture suites pass; until then those platforms return an explicit
``UNAVAILABLE`` capability report and never silently fall back to a generic
or shell-based implementation.
"""

from __future__ import annotations

import hashlib
import json
import platform as platform_module
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ...contracts.errors import DeskAgentError, ErrorCode, MismatchError, UnavailableError

__all__ = [
    "DisplayLayout",
    "DisplayMonitor",
    "FocusedControl",
    "PlatformBlockedError",
    "PlatformCapabilities",
    "PlatformMismatchError",
    "PlatformProbe",
    "PlatformUnavailable",
    "Rect",
    "UnavailablePlatformProbe",
    "WindowInfo",
    "create_platform_probe",
    "platform_fingerprint",
    "register_platform_probe",
    "window_ref",
]


class PlatformUnavailable(UnavailableError):
    """The platform probe, display stack or required permission is unavailable."""

    code = ErrorCode.UNAVAILABLE


class PlatformBlockedError(DeskAgentError):
    """A live platform guard refused the operation (lock, modal, XWayland, ...)."""

    code = ErrorCode.BLOCKED


class PlatformMismatchError(MismatchError):
    """Foreground, window identity, display or session changed since planning."""

    code = ErrorCode.MISMATCH


def _require_int(value: Any, *, label: str) -> int:
    if type(value) is not int:
        raise ValueError(f"{label} must be an integer")
    return value


@dataclass(frozen=True)
class Rect:
    """Integer rectangle; window/probe bounds use signed display coordinates."""

    x: int
    y: int
    width: int
    height: int

    def __post_init__(self) -> None:
        _require_int(self.x, label="x")
        _require_int(self.y, label="y")
        _require_int(self.width, label="width")
        _require_int(self.height, label="height")
        if self.width < 0 or self.height < 0:
            raise ValueError("rectangle dimensions must be non-negative")

    @property
    def right(self) -> int:
        return self.x + self.width

    @property
    def bottom(self) -> int:
        return self.y + self.height

    @property
    def center(self) -> tuple[float, float]:
        return (self.x + self.width / 2.0, self.y + self.height / 2.0)

    def contains(self, x: int, y: int) -> bool:
        return self.x <= x < self.right and self.y <= y < self.bottom

    def as_tuple(self) -> tuple[int, int, int, int]:
        return (self.x, self.y, self.width, self.height)

    def to_dict(self) -> dict[str, int]:
        return {"x": self.x, "y": self.y, "width": self.width, "height": self.height}


def window_ref(pid: int, window_id: int) -> str:
    """Canonical opaque window reference used by Scope.windows and Frame.window_id."""
    _require_int(pid, label="pid")
    _require_int(window_id, label="window_id")
    if pid <= 0 or window_id <= 0:
        raise ValueError("window identity values must be positive integers")
    return f"{pid}:{window_id}"


def platform_fingerprint(value: Any) -> str:
    """Deterministic SHA-256 digest of JSON-able platform metadata."""
    encoded = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class DisplayMonitor:
    """One active monitor/crtc in signed virtual-desktop coordinates."""

    name: str
    x: int
    y: int
    width: int
    height: int
    primary: bool = False
    rotation: int = 0
    scale: float = 1.0
    mm_width: int | None = None
    mm_height: int | None = None

    def __post_init__(self) -> None:
        _require_int(self.x, label="monitor x")
        _require_int(self.y, label="monitor y")
        _require_int(self.width, label="monitor width")
        _require_int(self.height, label="monitor height")
        _require_int(self.rotation, label="monitor rotation")
        if self.width <= 0 or self.height <= 0:
            raise ValueError("monitor dimensions must be positive")
        if not isinstance(self.scale, (int, float)) or isinstance(self.scale, bool):
            raise ValueError("monitor scale must be numeric")
        if not (self.scale > 0.0) or self.scale != float(self.scale):
            raise ValueError("monitor scale must be positive and finite")
        if not isinstance(self.name, str) or not self.name:
            raise ValueError("monitor name must be non-empty")

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
            "primary": self.primary,
            "rotation": self.rotation,
            "scale": float(self.scale),
            "mm_width": self.mm_width,
            "mm_height": self.mm_height,
        }


@dataclass(frozen=True)
class DisplayLayout:
    """Resolved monitor layout with signed origins and a configuration fingerprint."""

    monitors: tuple[DisplayMonitor, ...]
    width: int
    height: int
    scale: float
    fingerprint: str
    xft_dpi: float | None = None
    origin_x: int = 0
    origin_y: int = 0
    units: str = "x11_pixels"

    def __post_init__(self) -> None:
        if not self.monitors:
            raise ValueError("display layout requires at least one monitor")
        tuples = tuple(self.monitors)
        object.__setattr__(self, "monitors", tuples)
        _require_int(self.width, label="layout width")
        _require_int(self.height, label="layout height")
        _require_int(self.origin_x, label="layout origin x")
        _require_int(self.origin_y, label="layout origin y")
        if self.width <= 0 or self.height <= 0:
            raise ValueError("display layout dimensions must be positive")
        if self.fingerprint == "":
            object.__setattr__(self, "fingerprint", self.compute_fingerprint())

    def compute_fingerprint(self) -> str:
        return platform_fingerprint(
            {
                "monitors": [monitor.to_dict() for monitor in self.monitors],
                "width": self.width,
                "height": self.height,
                "scale": float(self.scale),
                "xft_dpi": self.xft_dpi,
                "origin_x": self.origin_x,
                "origin_y": self.origin_y,
                "units": self.units,
            }
        )

    @property
    def rotated(self) -> bool:
        return any(monitor.rotation % 360 != 0 for monitor in self.monitors)

    @property
    def known_units(self) -> bool:
        return self.units in {"x11_pixels", "macos_points", "windows_physical_pixels"}

    @property
    def mixed_scale(self) -> bool:
        return len({float(monitor.scale) for monitor in self.monitors}) > 1

    def monitor_at(self, x: int, y: int) -> DisplayMonitor | None:
        for monitor in self.monitors:
            if (
                monitor.x <= x < monitor.x + monitor.width
                and monitor.y <= y < monitor.y + monitor.height
            ):
                return monitor
        return None

    def monitors_for_bounds(self, bounds: Rect) -> tuple[DisplayMonitor, ...]:
        """Monitors intersecting *bounds* in Quartz/global layout coordinates."""
        if bounds.width <= 0 or bounds.height <= 0:
            return ()
        hits: list[DisplayMonitor] = []
        right = bounds.x + bounds.width
        bottom = bounds.y + bounds.height
        for monitor in self.monitors:
            if (
                bounds.x < monitor.x + monitor.width
                and right > monitor.x
                and bounds.y < monitor.y + monitor.height
                and bottom > monitor.y
            ):
                hits.append(monitor)
        return tuple(hits)

    def unique_monitor_for_bounds(self, bounds: Rect) -> DisplayMonitor | None:
        """Return the one monitor fully containing *bounds*, or None when spanning/outside."""
        if bounds.width <= 0 or bounds.height <= 0:
            return None
        right = bounds.x + bounds.width
        bottom = bounds.y + bounds.height
        containing = [
            monitor
            for monitor in self.monitors
            if bounds.x >= monitor.x
            and bounds.y >= monitor.y
            and right <= monitor.x + monitor.width
            and bottom <= monitor.y + monitor.height
        ]
        if len(containing) == 1:
            return containing[0]
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "monitors": [monitor.to_dict() for monitor in self.monitors],
            "width": self.width,
            "height": self.height,
            "scale": float(self.scale),
            "fingerprint": self.fingerprint,
            "xft_dpi": self.xft_dpi,
            "origin_x": self.origin_x,
            "origin_y": self.origin_y,
            "units": self.units,
        }


@dataclass(frozen=True)
class FocusedControl:
    """OS/AT-SPI focus evidence for one accessible control in a process window."""

    pid: int
    role: str
    name: str
    bounds: Rect
    focused: bool
    editable: bool
    enabled: bool
    showing: bool


@dataclass(frozen=True)
class WindowInfo:
    """Verified top-level window identity snapshot."""

    window_id: int
    pid: int
    pid_start_ticks: int
    title: str
    title_fingerprint: str
    bounds: Rect
    app_name: str | None = None
    z_index: int | None = None
    is_on_screen: bool = True
    modal: bool = False
    active: bool = False
    window_type: str | None = None
    boot_id: str | None = None
    display_fingerprint: str = ""
    scale: float = 1.0
    bundle_id: str | None = None
    launch_time_ns: int | None = None
    cua_window_id: int | None = None
    cua_pid: int | None = None
    display_id: int | None = None
    ax_role: str | None = None
    secure_input: bool = False

    def __post_init__(self) -> None:
        _require_int(self.window_id, label="window_id")
        _require_int(self.pid, label="pid")
        _require_int(self.pid_start_ticks, label="pid_start_ticks")
        if self.window_id <= 0 or self.pid <= 0:
            raise ValueError("window and process identifiers must be positive")
        if not self.title_fingerprint:
            object.__setattr__(
                self,
                "title_fingerprint",
                hashlib.sha256(self.title.encode("utf-8", errors="strict")).hexdigest(),
            )
        if not self.display_fingerprint:
            object.__setattr__(self, "display_fingerprint", "")

    @property
    def ref(self) -> str:
        return window_ref(self.pid, self.window_id)

    @property
    def identity_key(self) -> tuple[int, int, int]:
        return (self.pid, self.pid_start_ticks, self.window_id)

    def same_identity(self, other: WindowInfo) -> bool:
        """Exact identity and frame match required before input dispatch."""
        return (
            self.pid == other.pid
            and self.pid_start_ticks == other.pid_start_ticks
            and self.window_id == other.window_id
            and self.title_fingerprint == other.title_fingerprint
            and self.bounds == other.bounds
            and self.boot_id == other.boot_id
            and self.bundle_id == other.bundle_id
            and self.launch_time_ns == other.launch_time_ns
            and self.cua_window_id == other.cua_window_id
            and self.cua_pid == other.cua_pid
            and self.display_id == other.display_id
            and self.ax_role == other.ax_role
            and self.secure_input == other.secure_input
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_id": self.window_id,
            "pid": self.pid,
            "pid_start_ticks": self.pid_start_ticks,
            "title": self.title,
            "title_fingerprint": self.title_fingerprint,
            "bounds": self.bounds.to_dict(),
            "app_name": self.app_name,
            "z_index": self.z_index,
            "is_on_screen": self.is_on_screen,
            "modal": self.modal,
            "active": self.active,
            "window_type": self.window_type,
            "boot_id": self.boot_id,
            "display_fingerprint": self.display_fingerprint,
            "scale": float(self.scale),
            "bundle_id": self.bundle_id,
            "launch_time_ns": self.launch_time_ns,
            "cua_window_id": self.cua_window_id,
            "cua_pid": self.cua_pid,
            "display_id": self.display_id,
            "ax_role": self.ax_role,
            "secure_input": self.secure_input,
        }


@dataclass(frozen=True)
class PlatformCapabilities:
    """Closed capability report; ``available`` is true only when every live check passed."""

    platform: str
    backend: str
    available: bool
    reason: str | None = None
    checks: Mapping[str, bool] = field(default_factory=dict)
    missing: tuple[str, ...] = ()
    display: str | None = None
    detail: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "checks", dict(self.checks))
        object.__setattr__(self, "missing", tuple(self.missing))

    @property
    def blocked(self) -> bool:
        return not self.available

    def require(self) -> None:
        if not self.available:
            message = self.reason or "required desktop capability is unavailable"
            missing = ",".join(self.missing)
            if missing:
                message = f"{message} (missing: {missing})"
            raise PlatformUnavailable(message)

    @classmethod
    def unavailable(
        cls,
        *,
        platform: str,
        backend: str,
        reason: str,
        checks: Mapping[str, bool] | None = None,
        display: str | None = None,
    ) -> PlatformCapabilities:
        checks_map = dict(checks or {})
        missing = tuple(sorted(name for name, ok in checks_map.items() if not ok))
        return cls(
            platform=platform,
            backend=backend,
            available=False,
            reason=reason,
            checks=checks_map,
            missing=missing,
            display=display,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "backend": self.backend,
            "available": self.available,
            "reason": self.reason,
            "checks": dict(self.checks),
            "missing": list(self.missing),
            "display": self.display,
            "detail": self.detail,
        }


InputStop = Any


class PlatformProbe(ABC):
    """Platform boundary required by the desktop driver (Linux X11 / macOS ticket 09)."""

    name: str = "platform"

    @abstractmethod
    def capabilities(self) -> PlatformCapabilities:
        """Probe live delivery/session/permission inputs without caching."""

    @abstractmethod
    def front_window(self) -> WindowInfo | None:
        """Return the verified foreground window, or None when there is none."""

    @abstractmethod
    def display_layout(self) -> DisplayLayout:
        """Return the live display layout; must fail closed when unavailable."""

    @abstractmethod
    def watch_input(self, stop: InputStop) -> Any:
        """Start the platform input monitor and return its watcher handle."""

    @abstractmethod
    def locked(self) -> bool:
        """Return True when the session is locked or lock state cannot be proven."""

    def close(self) -> None:
        """Release probe resources; stateless probes may do nothing."""
        return None


class UnavailablePlatformProbe(PlatformProbe):
    """Explicit UNAVAILABLE placeholder for platforms not yet qualified."""

    def __init__(self, *, platform: str, backend: str, reason: str) -> None:
        self.platform = platform
        self.backend = backend
        self.name = f"{platform}-unavailable"
        self._reason = reason

    def capabilities(self) -> PlatformCapabilities:
        return PlatformCapabilities.unavailable(
            platform=self.platform, backend=self.backend, reason=self._reason
        )

    def front_window(self) -> WindowInfo | None:
        raise PlatformUnavailable(self._reason)

    def display_layout(self) -> DisplayLayout:
        raise PlatformUnavailable(self._reason)

    def watch_input(self, stop: InputStop) -> Any:
        del stop
        raise PlatformUnavailable(self._reason)

    def locked(self) -> bool:
        return True


ProbeFactory = Callable[..., PlatformProbe]
_FACTORIES: dict[str, ProbeFactory] = {}
_FACTORY_LOCK = threading.Lock()


def register_platform_probe(name: str, factory: ProbeFactory) -> None:
    """Register an explicit native backend (ticket 09 registers ``darwin``)."""
    key = name.strip().lower()
    if not key:
        raise ValueError("platform probe key must be non-empty")
    with _FACTORY_LOCK:
        _FACTORIES[key] = factory


def create_platform_probe(**kwargs: Any) -> PlatformProbe:
    """Create the current host's probe, failing closed for unqualified platforms."""
    system = platform_module.system().lower()
    if system == "linux":
        from .linux_x11 import LinuxX11Probe

        return LinuxX11Probe(**kwargs)
    key = "darwin" if system == "darwin" else "windows" if system == "windows" else system
    with _FACTORY_LOCK:
        factory = _FACTORIES.get(key)
    if factory is not None:
        return factory(**kwargs)
    if system == "darwin":
        from .macos import MacOSProbe

        return MacOSProbe(**kwargs)
    if system == "windows":
        return UnavailablePlatformProbe(
            platform="windows",
            backend="windows",
            reason="Windows UI Automation backend is not qualified for desktop v1",
        )
    return UnavailablePlatformProbe(
        platform=system,
        backend="unsupported",
        reason=f"desktop platform {system!r} is not supported",
    )

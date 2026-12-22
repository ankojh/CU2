"""Scoped semantic window handles and snapshot invalidation.

Handles are bound to ``(session, window, latest snapshot, revision)``.  A new
``get_window_state`` replaces the previous snapshot and invalidates every
older element token.  Only visible, enabled actionable controls are issued,
capped at 80 nodes and with password/secret/permission controls excluded.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ...contracts.errors import DeskAgentError, ErrorCode
from ...contracts.types import Node, is_opaque_id
from ...safety.redact import mask_text
from .platform import Rect

__all__ = [
    "MAX_HANDLES",
    "ElementHandle",
    "HandleStore",
    "Snapshot",
    "StaleHandleError",
    "is_sensitive_control",
    "normalize_action",
    "normalize_role",
]

MAX_HANDLES = 80
_TOKEN_RE = re.compile(r"^s[0-9a-f]{8}:[0-9]+$")
_SENSITIVE_WORDS_RE = re.compile(
    r"(?i)(?:\bpassword\b|\bpasswd\b|\bpasscode\b|\bpassphrase\b|\bsecret\b|"
    r"\bcredential\b|\bapi[_ -]?key\b|\btoken\b|\botp\b|one[_ -]?time[_ -]?code|"
    r"\bpin\b|\bcvv\b|private[_ -]?key|session[_ -]?token|\bkeychain\b|"
    r"\bterminal\b|\bshell\b|\bconsole\b|permission[_ -]?manager|os[_ -]?settings|"
    r"system[_ -]?settings|grant\s+permissions?)"
)
_DEFAULT_BLOCKED_FIELD_KINDS = frozenset(
    {
        "password",
        "passcode",
        "passphrase",
        "secret",
        "credential",
        "api_key",
        "token",
        "otp",
        "one_time_code",
        "pin",
        "cvv",
        "private_key",
        "session_token",
    }
)
_DEFAULT_BLOCKED_ROLES = frozenset(
    {
        "password",
        "password_text",
        "passcode",
        "secret",
        "terminal",
        "shell",
        "console",
        "os_surface",
        "permissions",
        "permission_manager",
    }
)
_DEFAULT_BLOCKED_TAGS = frozenset(
    {
        "terminal",
        "arbitrary_shell",
        "permissions",
        "os_settings",
        "keychain",
    }
)
_EDITABLE_ROLES = frozenset({"text", "entry", "textbox", "text_box", "text_field", "editable_text"})


class StaleHandleError(DeskAgentError):
    """A handle or element token is not from the latest snapshot/revision."""

    code = ErrorCode.STALE


def normalize_role(role: Any) -> str:
    """Normalize a CUA/AT-SPI role into an opaque contract identifier."""
    text = str(role).strip().lower() if role is not None else ""
    text = re.sub(r"[^a-z0-9_.-]+", "_", text).strip("_.-")
    if not text:
        text = "unknown"
    if not text[0].isalnum():
        text = "r_" + text
    return text[:64]


def normalize_action(action: Any) -> str | None:
    text = str(action).strip().lower() if action is not None else ""
    text = re.sub(r"[^a-z0-9_.-]+", "_", text).strip("_.-")
    if not text or not text[0].isalnum():
        return None
    text = text[:64]
    return text if is_opaque_id(text) else None


def _tokens(value: str) -> set[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value)
    return {part for part in re.split(r"[^a-z0-9]+", spaced.lower()) if part}


def is_sensitive_control(
    *,
    role: str,
    label: str = "",
    description: str = "",
    actions: Iterable[str] = (),
    flags: Mapping[str, Any] | None = None,
    blocked_field_kinds: Iterable[str] = _DEFAULT_BLOCKED_FIELD_KINDS,
    blocked_roles: Iterable[str] = _DEFAULT_BLOCKED_ROLES,
    blocked_surface_tags: Iterable[str] = _DEFAULT_BLOCKED_TAGS,
) -> bool:
    """Return True for password/secret/permission/protected controls or labels."""
    flags = flags or {}
    if flags.get("is_password") is True or flags.get("password") is True:
        return True
    if flags.get("secret") is True:
        return True
    normalized_role = normalize_role(role)
    blocked_roles_set = {normalize_role(item) for item in blocked_roles}
    blocked_fields = {str(item).strip().lower() for item in blocked_field_kinds}
    blocked_tags = {str(item).strip().lower() for item in blocked_surface_tags}
    role_tokens = _tokens(role)
    role_tokens |= _tokens(normalized_role)
    if normalized_role in blocked_roles_set or role_tokens & (
        blocked_fields | blocked_roles_set | blocked_tags
    ):
        return True
    for text in (label, description):
        if not text:
            continue
        if _SENSITIVE_WORDS_RE.search(text):
            return True
        if _tokens(text) & (blocked_fields | blocked_roles_set | blocked_tags):
            return True
        if _SENSITIVE_WORDS_RE.search(mask_text(text)):
            return True
    for action in actions:
        tokens = _tokens(str(action))
        if tokens & {
            "secret",
            "password",
            "credential",
            "permissions",
            "shell",
        }:
            return True
    return False


@dataclass(frozen=True)
class ElementHandle:
    """One semantic element issued for a specific snapshot and revision."""

    ref: str
    element_token: str
    role: str
    raw_role: str
    label: str
    description: str
    actions: tuple[str, ...]
    enabled: bool
    visible: bool
    screenshot_bounds: Rect | None
    screen_bounds: Rect | None
    editable: bool
    focused: bool
    focus_reported: bool
    snapshot_id: str
    revision: int
    window_id: int
    pid: int
    session_id: str
    index: int
    depth: int
    parent_index: int | None

    @property
    def scope_key(self) -> tuple[str, int, int, str, int]:
        return (
            self.session_id,
            self.pid,
            self.window_id,
            self.snapshot_id,
            self.revision,
        )

    @property
    def window_key(self) -> tuple[int, int]:
        return (self.pid, self.window_id)

    def stable_identity(self) -> tuple[str, str, tuple[int, int, int, int] | None]:
        bounds = self.screenshot_bounds.as_tuple() if self.screenshot_bounds is not None else None
        return (self.role, self.label, bounds)

    def to_node(self) -> Node:
        bounds = (
            list(self.screenshot_bounds.as_tuple()) if self.screenshot_bounds is not None else None
        )
        return Node(
            ref=self.ref,
            role=self.role,
            label=self.label,
            enabled=self.enabled,
            visible=self.visible,
            bounds=bounds,
            actions=list(self.actions),
        )


@dataclass(frozen=True)
class Snapshot:
    """Latest issued snapshot metadata for one exact window."""

    session_id: str
    pid: int
    window_id: int
    snapshot_id: str
    revision: int
    capture_id: str | None
    title: str
    window_width: int
    window_height: int
    driver_width: int
    driver_height: int
    scale: float
    coordinate_frame: str
    screenshot_frame_valid: bool
    handles: tuple[ElementHandle, ...]
    total_elements: int
    filtered_elements: int
    truncated: bool

    @property
    def window_key(self) -> tuple[int, int]:
        return (self.pid, self.window_id)

    @property
    def by_ref(self) -> dict[str, ElementHandle]:
        return {handle.ref: handle for handle in self.handles}


def _rect_from(value: Any) -> Rect | None:
    if not isinstance(value, Mapping):
        return None
    keys = ("x", "y", "w", "h")
    if not all(key in value for key in keys):
        return None
    raw = [value[key] for key in keys]
    if any(type(item) is not int for item in raw):
        return None
    x, y, width, height = raw
    if width <= 0 or height <= 0:
        return None
    return Rect(x=x, y=y, width=width, height=height)


class HandleStore:
    """Tracks the latest snapshot and revision per session/window."""

    def __init__(
        self,
        session_id: str,
        *,
        max_handles: int = MAX_HANDLES,
        blocked_field_kinds: Iterable[str] = _DEFAULT_BLOCKED_FIELD_KINDS,
        blocked_roles: Iterable[str] = _DEFAULT_BLOCKED_ROLES,
        blocked_surface_tags: Iterable[str] = _DEFAULT_BLOCKED_TAGS,
    ) -> None:
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id must be non-empty")
        if type(max_handles) is not int or not (1 <= max_handles <= MAX_HANDLES):
            raise ValueError("max_handles must be between 1 and 80")
        self.session_id = session_id
        self.max_handles = max_handles
        self._blocked_fields = frozenset(blocked_field_kinds)
        self._blocked_roles = frozenset(blocked_roles)
        self._blocked_tags = frozenset(blocked_surface_tags)
        self._revisions: dict[tuple[int, int], int] = {}
        self._snapshots: dict[tuple[int, int], Snapshot] = {}
        self._by_ref: dict[tuple[int, int, str], ElementHandle] = {}
        self._invalidated: set[str] = set()

    def issue_snapshot(
        self,
        *,
        pid: int,
        window_id: int,
        snapshot_id: str,
        elements: Sequence[Mapping[str, Any]],
        total_elements: int,
        truncated: bool,
        capture_id: str | None,
        title: str,
        window_width: int,
        window_height: int,
        driver_width: int,
        driver_height: int,
        scale: float,
        coordinate_frame: str,
        screenshot_frame_valid: bool,
    ) -> Snapshot:
        window_key = (pid, window_id)
        revision = self._revisions.get(window_key, -1) + 1
        self._revisions[window_key] = revision
        handles: list[ElementHandle] = []
        filtered = 0
        for index, element in enumerate(elements):
            if len(handles) >= self.max_handles:
                break
            token = element.get("element_token")
            if not isinstance(token, str) or _TOKEN_RE.fullmatch(token) is None:
                continue
            raw_role = str(element.get("role", ""))
            role = normalize_role(raw_role)
            raw_actions = element.get("actions")
            actions_raw = raw_actions if isinstance(raw_actions, list) else []
            raw_link = element.get("label")
            label_raw = str(raw_link) if isinstance(raw_link, str) and raw_link else ""
            raw_description = element.get("description")
            description_raw = (
                str(raw_description) if isinstance(raw_description, str) and raw_description else ""
            )
            flags = {
                key: element.get(key)
                for key in ("is_password", "password", "secret")
                if key in element
            }
            if is_sensitive_control(
                role=raw_role,
                label=label_raw,
                description=description_raw,
                actions=[str(item) for item in actions_raw],
                flags=flags,
                blocked_field_kinds=self._blocked_fields,
                blocked_roles=self._blocked_roles,
                blocked_surface_tags=self._blocked_tags,
            ):
                filtered += 1
                continue
            visible = element.get("visible", True) is not False
            enabled = element.get("enabled", True) is True
            actions: list[str] = []
            for action in actions_raw:
                normalized = normalize_action(action)
                if normalized is not None and normalized not in actions:
                    actions.append(normalized)
            if not visible or not enabled or not actions:
                filtered += 1
                continue
            bounds = _rect_from(element.get("screenshot_frame"))
            screen_bounds = _rect_from(element.get("frame"))
            label = mask_text(label_raw).strip()
            description = mask_text(description_raw).strip()
            if len(label) > 512:
                label = label[:512]
            if len(description) > 512:
                description = description[:512]
            focus_reported = "focused" in element
            focused = element.get("focused") is True
            editable = role in _EDITABLE_ROLES and bool(
                set(actions) & {"activate", "press", "set_text", "settext", "click"}
            )
            raw_depth = element.get("depth", 0)
            depth = raw_depth if type(raw_depth) is int and raw_depth >= 0 else 0
            raw_parent = element.get("parent_index")
            parent_index = raw_parent if type(raw_parent) is int and raw_parent >= 0 else None
            ref = f"n{len(handles)}"
            handles.append(
                ElementHandle(
                    ref=ref,
                    element_token=token,
                    role=role,
                    raw_role=raw_role.strip().lower(),
                    label=label,
                    description=description,
                    actions=tuple(actions),
                    enabled=True,
                    visible=True,
                    screenshot_bounds=bounds,
                    screen_bounds=screen_bounds,
                    editable=editable,
                    focused=focused,
                    focus_reported=focus_reported,
                    snapshot_id=snapshot_id,
                    revision=revision,
                    window_id=window_id,
                    pid=pid,
                    session_id=self.session_id,
                    index=index,
                    depth=depth,
                    parent_index=parent_index,
                )
            )
        snapshot = Snapshot(
            session_id=self.session_id,
            pid=pid,
            window_id=window_id,
            snapshot_id=snapshot_id,
            revision=revision,
            capture_id=capture_id,
            title=title,
            window_width=window_width,
            window_height=window_height,
            driver_width=driver_width,
            driver_height=driver_height,
            scale=scale,
            coordinate_frame=coordinate_frame,
            screenshot_frame_valid=screenshot_frame_valid,
            handles=tuple(handles),
            total_elements=total_elements,
            filtered_elements=filtered,
            truncated=truncated,
        )
        # Invalidate every older snapshot for this window before publishing.
        for key in [key for key in self._by_ref if key[:2] == window_key]:
            del self._by_ref[key]
        self._snapshots[window_key] = snapshot
        for handle in handles:
            self._by_ref[(pid, window_id, handle.ref)] = handle
        return snapshot

    def current(self, pid: int, window_id: int) -> Snapshot | None:
        return self._snapshots.get((pid, window_id))

    def latest(self) -> Snapshot | None:
        if not self._snapshots:
            return None
        return max(self._snapshots.values(), key=lambda item: (item.revision, item.snapshot_id))

    def is_current(self, snapshot_id: str, pid: int, window_id: int) -> bool:
        snapshot = self.current(pid, window_id)
        return snapshot is not None and snapshot.snapshot_id == snapshot_id

    def handle(self, ref: str, window_key: tuple[int, int] | None = None) -> ElementHandle | None:
        if window_key is not None:
            handle = self._by_ref.get((window_key[0], window_key[1], ref))
        else:
            matches = [item for key, item in self._by_ref.items() if key[2] == ref]
            handle = matches[0] if len(matches) == 1 else None
        if handle is None:
            return None
        snapshot = self.current(handle.pid, handle.window_id)
        if snapshot is None or snapshot.snapshot_id != handle.snapshot_id:
            return None
        if snapshot.snapshot_id in self._invalidated:
            return None
        return handle

    def require_handle(self, ref: str, window_key: tuple[int, int] | None = None) -> ElementHandle:
        handle = self.handle(ref, window_key)
        if handle is None:
            raise StaleHandleError("node handle is not from the latest snapshot/revision")
        return handle

    def handle_for_token(self, element_token: str) -> ElementHandle | None:
        for handle in self._by_ref.values():
            if handle.element_token == element_token:
                snapshot = self.current(handle.pid, handle.window_id)
                if (
                    snapshot is not None
                    and snapshot.snapshot_id == handle.snapshot_id
                    and snapshot.snapshot_id not in self._invalidated
                ):
                    return handle
        return None

    def unique_stable_match(
        self,
        *,
        pid: int,
        window_id: int,
        role: str,
        label: str,
        screenshot_bounds: Rect | None,
    ) -> ElementHandle | None:
        snapshot = self.current(pid, window_id)
        if snapshot is None or snapshot.snapshot_id in self._invalidated:
            return None
        wanted = (role, label, screenshot_bounds.as_tuple() if screenshot_bounds else None)
        matches = [handle for handle in snapshot.handles if handle.stable_identity() == wanted]
        return matches[0] if len(matches) == 1 else None

    def invalidate(self, pid: int | None = None, window_id: int | None = None) -> int:
        count = 0
        if pid is None or window_id is None:
            for snapshot in self._snapshots.values():
                self._invalidated.add(snapshot.snapshot_id)
                count += 1
            self._by_ref.clear()
            return count
        snap_key = (pid, window_id)
        if snap_key in self._snapshots:
            snapshot = self._snapshots.pop(snap_key)
            self._invalidated.add(snapshot.snapshot_id)
            count += 1
        for ref_key in [rk for rk in self._by_ref if rk[:2] == (pid, window_id)]:
            del self._by_ref[ref_key]
        return count

    def invalidate_all(self) -> int:
        return self.invalidate()

    def invalid_snapshot_ids(self) -> frozenset[str]:
        return frozenset(self._invalidated)

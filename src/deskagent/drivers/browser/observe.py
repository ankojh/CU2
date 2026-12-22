"""Fixed packaged DOM extraction and safe browser observations.

The extraction script below is the only JavaScript the browser driver injects
into a page.  It gathers at most 80 visible interactive controls with a
role/name approximation matching Playwright's accessible locators, plus local
binding metadata (stable row key, ancestor label, enabled state and control
type).  It never returns raw HTML, cookies, hidden text, input values or form
secrets.  References are issued per observation revision and mapped in RAM to
local recipes used by the resolver.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, cast

from ...contracts.types import Lane, Node, Observation, Scope
from ...safety.redact import mask_text
from .session import (
    BrowserBlockedError,
    BrowserSession,
    BrowserTimeout,
    SiteProfile,
    surface_seed,
)

__all__ = [
    "DOM_EXTRACTION_SCRIPT",
    "MAX_CONTROLS",
    "BrowserObserver",
    "ExtractedControl",
    "FrameSnapshot",
    "LocalRecipe",
    "ObservationResult",
    "SurfaceIdentity",
]

MAX_CONTROLS = 80
DEFAULT_FRAME_EVAL_TIMEOUT_MS = 1500
_SAFE_ROLES = frozenset(
    {
        "button",
        "link",
        "textbox",
        "searchbox",
        "combobox",
        "listbox",
        "option",
        "checkbox",
        "radio",
        "switch",
        "tab",
        "menuitem",
        "menuitemcheckbox",
        "menuitemradio",
        "slider",
        "spinbutton",
        "treeitem",
    }
)
_SAFE_ACTIONS = frozenset({"click", "fill", "press", "scroll", "inspect"})
_ROW_KEY_ATTRS = frozenset(
    {
        "data-row-key",
        "data-rowkey",
        "data-order-id",
        "data-record-id",
        "data-id",
        "data-key",
        "data-item-id",
    }
)
_ROW_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_CONTROL_TYPE_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_ROLE_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")

DOM_EXTRACTION_SCRIPT = r"""() => {
  const KEY = '__deskagent_browser_v1__';
  let state = globalThis[KEY];
  if (!state || typeof state !== 'object' || !(state.tokens instanceof WeakMap)) {
    state = { tokens: new WeakMap(), next: 1, mutations: 0, observerInstalled: false };
    try {
      Object.defineProperty(globalThis, KEY, {
        value: state, writable: false, configurable: false, enumerable: false,
      });
    } catch (e) {
      globalThis[KEY] = state;
    }
  }
  if (!state.observerInstalled) {
    try {
      const observer = new MutationObserver((records) => {
        state.mutations += records.length;
      });
      observer.observe(document.documentElement || document, {
        subtree: true, childList: true, characterData: true, attributes: true,
        attributeFilter: [
          'disabled', 'aria-disabled', 'hidden', 'class', 'style', 'open',
          'aria-hidden', 'role', 'aria-modal', 'aria-label', 'for', 'href', 'type',
        ],
      });
      state.observerInstalled = true;
    } catch (e) {}
  }
  const tokenFor = (el) => {
    let token = state.tokens.get(el);
    if (!token) {
      token = 'e' + (state.next++);
      state.tokens.set(el, token);
    }
    return token;
  };
  const MAX = 80;
  const SAFE_ROLES = new Set([
    'button', 'link', 'textbox', 'searchbox', 'combobox', 'listbox', 'option',
    'checkbox', 'radio', 'switch', 'tab', 'menuitem', 'menuitemcheckbox',
    'menuitemradio', 'slider', 'spinbutton', 'treeitem',
  ]);
  const norm = (value) => String(value || '')
    .replace(/[\s\u0000-\u001f\u007f]+/g, ' ')
    .trim();
  const trunc = (value, length) => {
    const text = norm(value);
    return text.length > length ? text.slice(0, length) : text;
  };
  const styleAllowsText = (el) => {
    try {
      const style = getComputedStyle(el);
      if (style.display === 'none' || style.visibility === 'hidden' ||
          style.visibility === 'collapse' || parseFloat(style.opacity) === 0) return false;
    } catch (e) {}
    if (el.hidden || el.getAttribute('aria-hidden') === 'true') return false;
    if (el.getAttribute('inert') !== null) return false;
    return true;
  };
  const visibleText = (el, limit) => {
    const parts = [];
    let total = 0;
    const walk = (node) => {
      if (total >= limit) return;
      if (node.nodeType === Node.TEXT_NODE) {
        const value = norm(node.nodeValue || '');
        if (value) {
          parts.push(value);
          total += value.length + 1;
        }
        return;
      }
      if (node.nodeType !== Node.ELEMENT_NODE) return;
      const child = node;
      if (child.tagName === 'SCRIPT' || child.tagName === 'STYLE' ||
          child.tagName === 'NOSCRIPT' || child.tagName === 'TEMPLATE') return;
      if (!styleAllowsText(child)) return;
      if (child.tagName === 'IMG') {
        const alt = norm(child.getAttribute('alt') || '');
        if (alt) { parts.push(alt); total += alt.length + 1; }
        return;
      }
      for (const next of child.childNodes) {
        if (total >= limit) break;
        walk(next);
      }
    };
    for (const next of el.childNodes) {
      if (total >= limit) break;
      walk(next);
    }
    return trunc(parts.join(' '), limit);
  };
  const labelledBy = (el) => {
    const refs = el.getAttribute('aria-labelledby');
    if (!refs) return '';
    const pieces = [];
    for (const id of refs.split(/\s+/)) {
      if (!id) continue;
      const target = document.getElementById(id);
      if (target && styleAllowsText(target)) {
        const text = visibleText(target, 120);
        if (text) pieces.push(text);
      }
    }
    return trunc(pieces.join(' '), 200);
  };
  const inputType = (el) => {
    if (!el || el.tagName !== 'INPUT') return '';
    return (el.getAttribute('type') || 'text').trim().toLowerCase();
  };
  const roleOf = (el) => {
    const explicitAttr = el.getAttribute('role');
    if (explicitAttr) {
      for (const token of explicitAttr.trim().toLowerCase().split(/\s+/)) {
        if (SAFE_ROLES.has(token)) return token;
        if (token === 'presentation' || token === 'none') return '';
      }
    }
    const tag = el.tagName;
    if (tag === 'BUTTON') return 'button';
    if (tag === 'A' && el.hasAttribute('href')) return 'link';
    if (tag === 'TEXTAREA') return 'textbox';
    if (tag === 'SELECT') return (el.multiple || el.size > 1) ? 'listbox' : 'combobox';
    if (tag === 'INPUT') {
      const type = inputType(el);
      if (type === 'hidden' || type === 'password' || type === 'file') return '';
      if (type === 'button' || type === 'submit' || type === 'reset' || type === 'image') return 'button';
      if (type === 'checkbox') return 'checkbox';
      if (type === 'radio') return 'radio';
      if (type === 'range') return 'slider';
      if (type === 'number') return 'spinbutton';
      if (type === 'search') return 'searchbox';
      return 'textbox';
    }
    if (el.isContentEditable || (el.getAttribute('contenteditable') || '').toLowerCase() === 'true') {
      return 'textbox';
    }
    return '';
  };
  const controlType = (el, role) => {
    const tag = el.tagName.toLowerCase();
    if (tag === 'input') {
      const type = inputType(el) || 'text';
      return 'input.' + type;
    }
    if (tag === 'textarea' || tag === 'select' || tag === 'button' || tag === 'a') return tag;
    if (el.isContentEditable || (el.getAttribute('contenteditable') || '').toLowerCase() === 'true') {
      return 'contenteditable';
    }
    return 'role.' + role;
  };
  const nameOf = (el, role) => {
    const aria = el.getAttribute('aria-label');
    if (aria && aria.trim()) return trunc(aria, 200);
    const by = labelledBy(el);
    if (by) return by;
    if (el.labels && el.labels.length) {
      const pieces = [];
      for (const label of el.labels) {
        if (styleAllowsText(label)) {
          const text = visibleText(label, 120);
          if (text) pieces.push(text);
        }
      }
      const joined = trunc(pieces.join(' '), 200);
      if (joined) return joined;
    }
    const tag = el.tagName;
    if (tag === 'INPUT') {
      const type = inputType(el);
      if (type === 'button' || type === 'submit' || type === 'reset') {
        const value = el.getAttribute('value');
        if (value && value.trim()) return trunc(value, 200);
      }
      if (type === 'image') {
        const alt = el.getAttribute('alt');
        if (alt && alt.trim()) return trunc(alt, 200);
      }
    }
    if (tag === 'BUTTON' || tag === 'A' || el.getAttribute('role')) {
      const text = visibleText(el, 200);
      if (text) return text;
    }
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') {
      const placeholder = el.getAttribute('placeholder');
      if (placeholder && placeholder.trim()) return trunc(placeholder, 200);
    }
    const title = el.getAttribute('title');
    if (title && title.trim()) return trunc(title, 200);
    if (tag === 'IMG') {
      const alt = el.getAttribute('alt');
      if (alt && alt.trim()) return trunc(alt, 200);
    }
    if (role === 'textbox' || role === 'searchbox' || role === 'combobox') {
      const text = visibleText(el, 200);
      if (text) return text;
    }
    return '';
  };
  const isVisible = (el) => {
    if (!(el instanceof Element)) return false;
    if (el.closest('[hidden], [aria-hidden="true"]')) return false;
    try {
      if (typeof el.checkVisibility === 'function') {
        const check = el.checkVisibility({ checkVisibilityCSS: true, visibilityProperty: true });
        if (!check) return false;
      }
    } catch (e) {}
    const rect = el.getBoundingClientRect();
    if (rect.width < 1 || rect.height < 1) return false;
    try {
      const style = getComputedStyle(el);
      if (style.display === 'none' || style.visibility === 'hidden' ||
          style.visibility === 'collapse' || parseFloat(style.opacity) === 0) return false;
    } catch (e) {}
    return true;
  };
  const isEnabled = (el) => {
    if (el.disabled === true) return false;
    if (el.getAttribute('aria-disabled') === 'true') return false;
    if (el.closest('[inert]')) return false;
    return true;
  };
  const ancestorLabelOf = (el) => {
    let node = el.parentElement;
    while (node && node !== document.documentElement) {
      if (node.tagName === 'FIELDSET') {
        for (const child of node.children) {
          if (child.tagName === 'LEGEND' && styleAllowsText(child)) {
            const text = visibleText(child, 160);
            if (text) return trunc(text);
          }
        }
      }
      const role = (node.getAttribute('role') || '').trim().toLowerCase();
      if (role === 'group' || role === 'region' || role === 'form' || role === 'dialog' ||
          role === 'alertdialog' || node.tagName === 'SECTION' || node.tagName === 'FORM' ||
          node.tagName === 'DIALOG') {
        const aria = node.getAttribute('aria-label');
        if (aria && aria.trim()) return trunc(aria, 160);
        const by = labelledBy(node);
        if (by) return by;
      }
      node = node.parentElement;
    }
    return '';
  };
  const ROW_ATTRS = [
    'data-row-key', 'data-rowkey', 'data-order-id', 'data-record-id',
    'data-id', 'data-key', 'data-item-id',
  ];
  const ROW_KEY_RE = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/;
  const rowInfo = (el) => {
    let node = el;
    while (node && node instanceof Element) {
      for (const attr of ROW_ATTRS) {
        if (node.hasAttribute(attr)) {
          const value = (node.getAttribute(attr) || '').trim();
          if (value && value.indexOf('..') === -1 && ROW_KEY_RE.test(value)) {
            return { row_key: value, row_attr: attr };
          }
        }
      }
      node = node.parentElement;
    }
    return { row_key: null, row_attr: null };
  };
  const isModalVisible = (el) => {
    if (!(el instanceof Element)) return false;
    if ((el.getAttribute('aria-modal') || '').toLowerCase() === 'false') return false;
    if (!isVisible(el)) return false;
    try {
      const style = getComputedStyle(el);
      if (style.display === 'none' || style.visibility === 'hidden') return false;
    } catch (e) {}
    return true;
  };
  const modalCandidates = Array.from(document.querySelectorAll(
    '[role="dialog"], [role="alertdialog"], dialog[open]'
  )).filter(isModalVisible);
  const modal = modalCandidates.length ? modalCandidates[modalCandidates.length - 1] : null;
  const root = modal || document;
  const selector = [
    'a[href]', 'button', 'input:not([type="hidden"]):not([type="password"]):not([type="file"])',
    'select', 'textarea', '[contenteditable="true"]', '[contenteditable=""]',
    '[role="button"]', '[role="link"]', '[role="textbox"]', '[role="searchbox"]',
    '[role="combobox"]', '[role="listbox"]', '[role="option"]', '[role="checkbox"]',
    '[role="radio"]', '[role="switch"]', '[role="tab"]', '[role="menuitem"]',
    '[role="menuitemcheckbox"]', '[role="menuitemradio"]', '[role="slider"]',
    '[role="spinbutton"]', '[role="treeitem"]',
  ].join(',');
  let nodes = [];
  try {
    nodes = Array.from(root.querySelectorAll(selector));
    if (root instanceof Element && root.matches && root.matches(selector)) nodes.unshift(root);
  } catch (e) {
    nodes = [];
  }
  const seen = new Set();
  const controls = [];
  let total = 0;
  for (const el of nodes) {
    if (seen.has(el)) continue;
    seen.add(el);
    if (!isVisible(el)) continue;
    const role = roleOf(el);
    if (!role) continue;
    total += 1;
    if (controls.length >= MAX) continue;
    const rect = el.getBoundingClientRect();
    const row = rowInfo(el);
    controls.push({
      token: tokenFor(el),
      role: role,
      name: nameOf(el, role),
      ancestor: ancestorLabelOf(el),
      row_key: row.row_key,
      row_attr: row.row_attr,
      control_type: controlType(el, role),
      enabled: isEnabled(el),
      bounds: [
        Math.round(rect.left), Math.round(rect.top),
        Math.max(0, Math.round(rect.width)), Math.max(0, Math.round(rect.height)),
      ],
    });
  }
  let title = '';
  try { title = document.title || ''; } catch (e) {}
  return {
    url: location.href,
    origin: location.origin,
    title: trunc(title, 200),
    history_length: history.length,
    ready_state: document.readyState,
    modal_open: !!modal,
    modal_token: modal ? tokenFor(modal) : '',
    controls: controls,
    total_controls: total,
    truncated: total > controls.length,
    mutations: state.mutations || 0,
  };
}"""


@dataclass(frozen=True)
class SurfaceIdentity:
    """Opaque surface components for one main tab state."""

    context_id: str
    tab_id: str
    frame_path: str
    document_generation: int
    origin: str

    def surface_id(self) -> str:
        return surface_seed(
            self.context_id,
            self.tab_id,
            self.frame_path,
            self.document_generation,
            self.origin,
        )

    def as_tuple(self) -> tuple[str, str, str, int, str]:
        return (
            self.context_id,
            self.tab_id,
            self.frame_path,
            self.document_generation,
            self.origin,
        )


@dataclass(frozen=True)
class ExtractedControl:
    token: str
    role: str
    name: str
    ancestor: str
    row_key: str | None
    row_attr: str | None
    control_type: str
    enabled: bool
    bounds: tuple[int, int, int, int]


@dataclass(frozen=True)
class FrameSnapshot:
    frame_path: str
    url: str
    origin: str
    title: str
    href: str
    history_length: int
    modal_open: bool
    modal_token: str
    controls: tuple[ExtractedControl, ...]
    total_controls: int
    truncated: bool
    document_generation: int


@dataclass(frozen=True)
class LocalRecipe:
    """Local RAM binding for one short observation ref."""

    ref: str
    frame: str
    role: str
    name: str
    ancestor: str
    row_key: str | None
    control_type: str
    revision: int
    enabled: bool = True
    row_attr: str | None = None
    element_token: str = ""
    origin: str = ""
    surface: str = ""
    observation_id: str = ""
    context_id: str = ""
    tab_id: str = ""
    document_generation: int = 0
    frame_document_generation: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "frame": self.frame,
            "role": self.role,
            "name": self.name,
            "ancestor": self.ancestor,
            "row_key": self.row_key,
            "row_attr": self.row_attr,
            "control_type": self.control_type,
            "revision": self.revision,
            "enabled": self.enabled,
            "element_token": self.element_token,
            "origin": self.origin,
            "surface": self.surface,
            "observation_id": self.observation_id,
            "context_id": self.context_id,
            "tab_id": self.tab_id,
            "document_generation": self.document_generation,
            "frame_document_generation": self.frame_document_generation,
        }


@dataclass(frozen=True)
class ObservationResult:
    observation: Observation
    recipes: Mapping[str, LocalRecipe]
    surface_identity: SurfaceIdentity
    snapshots: tuple[FrameSnapshot, ...]


@dataclass
class _FrameDocState:
    frame: object
    document_generation: int
    url: str
    href: str
    history_length: int


def _parse_extraction(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise BrowserBlockedError("DOM extraction returned an unexpected payload")
    return payload


def _parse_control(item: Any) -> ExtractedControl | None:
    if not isinstance(item, dict):
        return None
    role = item.get("role")
    token = item.get("token")
    name = item.get("name", "")
    ancestor = item.get("ancestor", "")
    control_type = item.get("control_type")
    if not isinstance(role, str) or role not in _SAFE_ROLES:
        return None
    if not isinstance(token, str) or not token or len(token) > 64:
        return None
    if not isinstance(name, str) or len(name.encode("utf-8")) > 4096:
        name = str(name)[:200]
    if not isinstance(ancestor, str):
        ancestor = ""
    if not isinstance(control_type, str) or not _CONTROL_TYPE_RE.fullmatch(control_type):
        return None
    row_key = item.get("row_key")
    row_attr = item.get("row_attr")
    if (
        not isinstance(row_key, str)
        or not _ROW_KEY_RE.fullmatch(row_key)
        or ".." in row_key
        or not isinstance(row_attr, str)
        or row_attr not in _ROW_KEY_ATTRS
    ):
        row_key = None
        row_attr = None
    bounds_raw = item.get("bounds")
    if (
        not isinstance(bounds_raw, list)
        or len(bounds_raw) != 4
        or any(type(value) is not int for value in bounds_raw)
    ):
        bounds = (0, 0, 0, 0)
    else:
        bounds = (
            int(bounds_raw[0]),
            int(bounds_raw[1]),
            max(0, int(bounds_raw[2])),
            max(0, int(bounds_raw[3])),
        )
    return ExtractedControl(
        token=token,
        role=role,
        name=name[:200],
        ancestor=ancestor[:160],
        row_key=row_key,
        row_attr=row_attr,
        control_type=control_type,
        enabled=bool(item.get("enabled") is True),
        bounds=bounds,
    )


def _parse_frame(payload: Any) -> dict[str, Any]:
    data = _parse_extraction(payload)
    controls = tuple(
        control
        for control in (_parse_control(item) for item in cast(list[Any], data.get("controls", [])))
        if control is not None
    )
    return {
        "url": str(data.get("url", "")),
        "origin": str(data.get("origin", "")),
        "title": str(data.get("title", "")),
        "history_length": int(data.get("history_length", 0) or 0),
        "modal_open": bool(data.get("modal_open") is True),
        "modal_token": str(data.get("modal_token", "")),
        "controls": controls,
        "total_controls": int(data.get("total_controls", len(controls)) or len(controls)),
        "truncated": bool(data.get("truncated") is True),
        "mutations": int(data.get("mutations", 0) or 0),
    }


class BrowserObserver:
    """Produces safe browser observations and local ref-to-recipe bindings."""

    def __init__(
        self,
        session: BrowserSession,
        profile: SiteProfile | None = None,
        *,
        run_id: str,
        clock_ns: Callable[[], int] | None = None,
    ) -> None:
        self.session = session
        self.profile = profile if profile is not None else session.config.site_profile
        self.run_id = run_id
        self._clock_ns = clock_ns if clock_ns is not None else time.monotonic_ns
        self._frame_docs: dict[str, _FrameDocState] = {}
        self._main_href: str | None = None
        self._main_history: int | None = None
        self._fingerprint: tuple[Any, ...] | None = None
        self._revision = 0
        self._obs_seq = 0
        self._recipes: dict[str, LocalRecipe] = {}
        self._current_obs_id: str | None = None
        self._last_identity: SurfaceIdentity | None = None
        self._last_snapshots: tuple[FrameSnapshot, ...] = ()
        self._blocked_frames_seen: set[str] = set()

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def recipes(self) -> Mapping[str, LocalRecipe]:
        return dict(self._recipes)

    @property
    def current_observation_id(self) -> str | None:
        return self._current_obs_id

    @property
    def last_identity(self) -> SurfaceIdentity | None:
        return self._last_identity

    @property
    def last_snapshots(self) -> tuple[FrameSnapshot, ...]:
        return self._last_snapshots

    def invalidate(self) -> None:
        self._current_obs_id = None

    def _remaining_ms(self, deadline_ns: int) -> int:
        return max(0, (deadline_ns - self._clock_ns()) // 1_000_000)

    async def _extract(
        self,
        frame: Any,
        deadline_ns: int,
    ) -> dict[str, Any]:
        remaining_ms = self._remaining_ms(deadline_ns)
        if remaining_ms <= 0:
            raise BrowserTimeout("observation deadline elapsed")
        timeout_s = max(0.05, min(remaining_ms, DEFAULT_FRAME_EVAL_TIMEOUT_MS) / 1000.0)
        try:
            payload = await asyncio.wait_for(
                frame.evaluate(DOM_EXTRACTION_SCRIPT), timeout=timeout_s
            )
        except TimeoutError as exc:
            raise BrowserTimeout("DOM extraction timed out") from exc
        return _parse_frame(payload)

    def _frame_entries(self) -> list[tuple[str, Any]]:
        page = self.session.page
        entries: list[tuple[str, Any]] = [("main", page.main_frame)]

        def walk(parent: Any, parent_path: str) -> None:
            try:
                children = list(parent.child_frames)
            except Exception:
                return
            for index, child in enumerate(children):
                path = f"{parent_path}/{index}"
                entries.append((path, child))

        walk(page.main_frame, "main")
        return entries

    def _record_blocked_frame(self, path: str, url: str) -> None:
        key = f"{path}|{url[:120]}"
        if key in self._blocked_frames_seen:
            return
        self._blocked_frames_seen.add(key)
        safe = url.split(":", 1)[0][:32] if url else ""
        self.session._record_event("blocked_frame", origin=safe, detail=path)

    async def observe(self, scope: Scope, deadline: int) -> ObservationResult:
        if type(deadline) is not int or deadline < 0:
            raise ValueError("deadline must be a non-negative integer")
        if self._remaining_ms(deadline) <= 0:
            raise BrowserTimeout("observation deadline elapsed")
        await self.session.ensure_page()
        page = self.session.page
        main_url = page.url
        from .session import origin_of

        main_origin = origin_of(main_url) if main_url else None
        if main_origin is not None and self.session.allowlist.allows_origin(main_origin):
            self.session._current_origin = main_origin
        else:
            self.session._record_event("blocked_navigation", origin=main_url.split(":", 1)[0][:32])
            await self.session.recover_to_allowed()
            raise BrowserBlockedError("main page is outside authorized origins")

        main_raw = await self._extract(page.main_frame, deadline)
        main_href = str(main_raw["url"])
        main_history = int(main_raw["history_length"])
        if self._main_href is not None and (
            main_href != self._main_href or main_history != self._main_history
        ):
            self.session.bump_document_generation()
            self._frame_docs.clear()
        self._main_href = main_href
        self._main_history = main_history
        identity = SurfaceIdentity(
            context_id=self.session.context_id,
            tab_id=self.session.tab_id,
            frame_path="main",
            document_generation=self.session.main_document_generation,
            origin=main_origin.normalized(),
        )
        surface_id = identity.surface_id()
        main_snapshot = self._build_snapshot(
            "main",
            main_origin.normalized(),
            main_raw,
            self.session.main_document_generation,
        )
        snapshots: list[FrameSnapshot] = [main_snapshot]
        for path, frame in self._frame_entries()[1:]:
            origin = self.session.frame_origin(frame)
            frame_url = ""
            with contextlib.suppress(Exception):
                frame_url = str(frame.url)
            if origin is None:
                self._record_blocked_frame(path, frame_url)
                continue
            try:
                raw = await self._extract(frame, deadline)
            except (BrowserTimeout, BrowserBlockedError):
                raise
            except Exception:
                self._record_blocked_frame(path, frame_url)
                continue
            href = str(raw["url"])
            history_length = int(raw["history_length"])
            previous = self._frame_docs.get(path)
            generation = 1
            if previous is not None:
                generation = previous.document_generation
                if (
                    previous.frame is not frame
                    or previous.url != str(raw["url"])
                    or previous.href != href
                    or previous.history_length != history_length
                ):
                    generation += 1
            self._frame_docs[path] = _FrameDocState(
                frame=frame,
                document_generation=generation,
                url=str(raw["origin"]),
                href=href,
                history_length=history_length,
            )
            snapshots.append(self._build_snapshot(path, origin.normalized(), raw, generation))
        present_paths = {snapshot.frame_path for snapshot in snapshots}
        for stale_path in [path for path in self._frame_docs if path not in present_paths]:
            self._frame_docs.pop(stale_path, None)

        modal_snapshots = [snapshot for snapshot in snapshots if snapshot.modal_open]
        if modal_snapshots:
            active_snapshot = modal_snapshots[0]
            active_controls: list[tuple[FrameSnapshot, ExtractedControl]] = [
                (active_snapshot, control) for control in active_snapshot.controls
            ]
        else:
            active_controls = []
            for snapshot in snapshots:
                for control in snapshot.controls:
                    active_controls.append((snapshot, control))
        active_controls = active_controls[:MAX_CONTROLS]

        fingerprint = self._fingerprint_for(identity, snapshots)
        if fingerprint != self._fingerprint:
            self._revision += 1
            self._fingerprint = fingerprint
            self._recipes = {}
        self._obs_seq += 1
        obs_id = f"o{self._obs_seq}"
        observed_ns = self._clock_ns()
        nodes: list[Node] = []
        recipes: dict[str, LocalRecipe] = {}
        for index, (snapshot, control) in enumerate(active_controls, start=1):
            ref = f"n{index}"
            recipe = LocalRecipe(
                ref=ref,
                frame=snapshot.frame_path,
                role=control.role,
                name=control.name,
                ancestor=control.ancestor,
                row_key=control.row_key,
                control_type=control.control_type,
                revision=self._revision,
                enabled=control.enabled,
                row_attr=control.row_attr,
                element_token=control.token,
                origin=snapshot.origin,
                surface=surface_id,
                observation_id=obs_id,
                context_id=identity.context_id,
                tab_id=identity.tab_id,
                document_generation=identity.document_generation,
                frame_document_generation=snapshot.document_generation,
            )
            recipes[ref] = recipe
            nodes.append(
                Node(
                    ref=ref,
                    role=control.role,
                    label=control.name,
                    enabled=control.enabled,
                    visible=True,
                    bounds=list(control.bounds),
                    actions=self._actions_for(recipe),
                )
            )
        title = mask_text(str(main_raw.get("title", "")))[:200]
        modal_open = bool(modal_snapshots)
        facts: dict[str, Any] = {
            "title": title,
            "modal_open": modal_open,
            "count": len(nodes),
            "state": "modal" if modal_open else "ready",
        }
        observation = Observation(
            v=1,
            id=obs_id,
            run_id=self.run_id,
            lane=Lane.BROWSER,
            scope_id=scope.id,
            surface=surface_id,
            revision=self._revision,
            observed_ns=observed_ns,
            nodes=nodes,
            facts=facts,
            frame_id=None,
        )
        self._recipes = recipes
        self._current_obs_id = obs_id
        self._last_identity = identity
        self._last_snapshots = tuple(snapshots)
        return ObservationResult(
            observation=observation,
            recipes=dict(recipes),
            surface_identity=identity,
            snapshots=tuple(snapshots),
        )

    def _build_snapshot(
        self,
        path: str,
        origin: str,
        raw: dict[str, Any],
        generation: int,
    ) -> FrameSnapshot:
        return FrameSnapshot(
            frame_path=path,
            url=str(raw.get("url", "")),
            origin=origin,
            title=str(raw.get("title", "")),
            href=str(raw.get("url", "")),
            history_length=int(raw.get("history_length", 0)),
            modal_open=bool(raw.get("modal_open") is True),
            modal_token=str(raw.get("modal_token", "")),
            controls=cast(tuple[ExtractedControl, ...], raw["controls"]),
            total_controls=int(raw.get("total_controls", 0)),
            truncated=bool(raw.get("truncated") is True),
            document_generation=generation,
        )

    def _fingerprint_for(
        self,
        identity: SurfaceIdentity,
        snapshots: list[FrameSnapshot],
    ) -> tuple[Any, ...]:
        frame_meta = tuple(
            sorted(
                (
                    snapshot.frame_path,
                    snapshot.origin,
                    snapshot.document_generation,
                    snapshot.href,
                    snapshot.history_length,
                    snapshot.modal_open,
                    snapshot.modal_token,
                )
                for snapshot in snapshots
            )
        )
        control_meta = tuple(
            sorted(
                (
                    snapshot.frame_path,
                    control.token,
                    control.role,
                    control.name,
                    control.ancestor,
                    control.row_key or "",
                    control.row_attr or "",
                    control.control_type,
                    control.enabled,
                )
                for snapshot in snapshots
                for control in snapshot.controls
            )
        )
        totals = tuple(
            sorted(
                (snapshot.frame_path, snapshot.total_controls, snapshot.truncated)
                for snapshot in snapshots
            )
        )
        return (identity.as_tuple(), frame_meta, control_meta, totals)

    def _actions_for(self, recipe: LocalRecipe) -> list[str]:
        if self.profile is None:
            return ["inspect"]
        spec = self.profile.trusted_target(recipe)
        if spec is None:
            return ["inspect"]
        actions: list[str] = []
        for action in spec.actions:
            if action in _SAFE_ACTIONS and action not in actions:
                actions.append(action)
        if "inspect" not in actions:
            actions.append("inspect")
        return actions

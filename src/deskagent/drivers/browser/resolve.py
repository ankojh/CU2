"""Strict Playwright locator resolution for issued browser recipes.

Every observation ref maps in local RAM to a recipe containing frame path,
role, exact accessible name, ancestor label, stable row key, control type and
revision.  Resolution uses only ``get_by_role(..., exact=True)`` scoped to that
frame and row, requires exactly one visible actionable match with unchanged
element identity, and maps missing, obscured or ambiguous targets to STALE or
AMBIGUOUS before any mutation.  No ``first``, ``nth`` or forced action is used.
"""

from __future__ import annotations

import contextlib
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from ...contracts.errors import DeskAgentError, ErrorCode
from .observe import LocalRecipe

if TYPE_CHECKING:
    from playwright.async_api import Frame, Locator

__all__ = [
    "HIT_TEST_SCRIPT",
    "IDENTITY_SCRIPT",
    "SCROLL_STEP_SCRIPT",
    "LocatedTarget",
    "ResolutionError",
    "TargetResolver",
    "map_grounding_outcome",
]

IDENTITY_SCRIPT = r"""(el) => {
  const state = globalThis.__deskagent_browser_v1__;
  if (!state || !(state.tokens instanceof WeakMap)) return '';
  const token = state.tokens.get(el);
  return typeof token === 'string' ? token : '';
}"""

HIT_TEST_SCRIPT = r"""(el) => {
  const rect = el.getBoundingClientRect();
  if (rect.width < 1 || rect.height < 1) return false;
  const x = rect.left + rect.width / 2;
  const y = rect.top + rect.height / 2;
  const top = document.elementFromPoint(x, y);
  if (!top) return false;
  return top === el || el.contains(top);
}"""

ROW_MEMBERSHIP_SCRIPT = r"""(el, arg) => {
  let node = el;
  while (node && node instanceof Element) {
    if (node.getAttribute(arg.attr) === arg.key) return true;
    node = node.parentElement;
  }
  return false;
}"""

SCROLL_STEP_SCRIPT = r"""() => {
  let moved = false;
  for (const el of document.querySelectorAll('*')) {
    try {
      const style = getComputedStyle(el);
      if (style.overflowY !== 'auto' && style.overflowY !== 'scroll') continue;
      if (el.scrollHeight <= el.clientHeight + 2) continue;
      const next = Math.min(el.scrollHeight, el.scrollTop + Math.max(40, el.clientHeight));
      if (next > el.scrollTop + 1) {
        el.scrollTop = next;
        moved = true;
      }
    } catch (e) {}
  }
  return moved;
}"""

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
_CLICKABLE_ROLES = frozenset(
    {
        "button",
        "link",
        "checkbox",
        "radio",
        "switch",
        "tab",
        "menuitem",
        "menuitemcheckbox",
        "menuitemradio",
        "option",
    }
)
_EDITABLE_ROLES = frozenset({"textbox", "searchbox", "combobox"})


class ResolutionError(DeskAgentError):
    """A local recipe no longer resolves to exactly one actionable control."""

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode = ErrorCode.STALE,
        candidate_count: int | None = None,
    ) -> None:
        super().__init__(message, code=code)
        self.candidate_count = candidate_count


def map_grounding_outcome(
    *,
    located: LocatedTarget | None = None,
    error: ResolutionError | None = None,
) -> dict[str, Any]:
    """Map a strict browser locator result to CU-11 grounding outcome names.

    Emits only opaque tokens, structural metadata and stable codes; never emits
    labels, values or page titles.
    """
    if located is not None and error is None:
        return {
            "outcome": "resolved",
            "code": "browser_locator_unique",
            "token": located.token,
            "role": located.role,
            "control_type": located.control_type,
            "tab_id": located.recipe.tab_id,
            "document_generation": located.recipe.document_generation,
        }
    if error is None:
        return {"outcome": "unavailable", "code": "browser_unavailable"}
    if error.code is ErrorCode.AMBIGUOUS:
        count = error.candidate_count if error.candidate_count is not None else 2
        return {
            "outcome": "ambiguous",
            "code": "browser_ambiguous",
            "candidate_count": max(2, count),
        }
    if error.code is ErrorCode.STALE:
        return {"outcome": "stale", "code": "browser_stale"}
    if error.code is ErrorCode.REFUSAL:
        return {"outcome": "unavailable", "code": "browser_refused"}
    return {"outcome": "unavailable", "code": "browser_unavailable"}


@dataclass
class LocatedTarget:
    recipe: LocalRecipe
    frame: Frame
    locator: Locator
    token: str

    @property
    def role(self) -> str:
        return self.recipe.role

    @property
    def control_type(self) -> str:
        return self.recipe.control_type


def _is_clickable_role(role: str) -> bool:
    return role in _CLICKABLE_ROLES


def _is_editable_role(role: str) -> bool:
    return role in _EDITABLE_ROLES


class TargetResolver:
    """Resolve local recipes to single strict Playwright locators."""

    def __init__(self, session: Any) -> None:
        self.session = session

    def frame_for_recipe(self, recipe: LocalRecipe) -> Frame:
        session = self.session
        if session.closed:
            raise ResolutionError("browser session is closed")
        if recipe.context_id != session.context_id:
            raise ResolutionError("control belongs to another browser context")
        if recipe.tab_id != session.tab_id:
            raise ResolutionError("control belongs to a stale tab")
        if recipe.document_generation != session.main_document_generation:
            raise ResolutionError("main document changed since the observation")
        frame = session.frame_for_path(recipe.frame)
        if frame is None:
            raise ResolutionError("frame is detached or missing")
        if recipe.frame == "main":
            current_origin = session.current_origin
            if current_origin is None or current_origin.normalized() != recipe.origin:
                raise ResolutionError("main frame origin changed since the observation")
        else:
            frame_origin = session.frame_origin(frame)
            if frame_origin is None or frame_origin.normalized() != recipe.origin:
                raise ResolutionError("frame is off-scope or changed origin")
        return cast("Frame", frame)

    def _row_locator(self, frame: Frame, recipe: LocalRecipe) -> Locator | None:
        if recipe.row_key is None:
            return None
        attr = recipe.row_attr
        if attr is None or attr not in _ROW_KEY_ATTRS:
            raise ResolutionError("row binding attribute is not recognized")
        if not _ROW_KEY_RE.fullmatch(recipe.row_key) or ".." in recipe.row_key:
            raise ResolutionError("row key is not a safe business key")
        return frame.locator(f'[{attr}="{recipe.row_key}"]')

    def _role_locator(self, scope: Any, recipe: LocalRecipe) -> Locator:
        try:
            return cast(
                "Locator",
                scope.get_by_role(
                    cast(Any, recipe.role),
                    name=recipe.name,
                    exact=True,
                ),
            )
        except Exception as exc:
            raise ResolutionError("role/name locator could not be built") from exc

    async def _locate_locator(
        self,
        frame: Frame,
        recipe: LocalRecipe,
        *,
        timeout_ms: int,
        refetch: bool,
    ) -> tuple[Locator, Locator | None]:
        row = self._row_locator(frame, recipe)
        if row is None:
            locator = self._role_locator(frame, recipe)
            count = await locator.count()
            if count == 0:
                raise ResolutionError("control is missing")
            if count > 1:
                raise ResolutionError(
                    "multiple controls match",
                    code=ErrorCode.AMBIGUOUS,
                    candidate_count=count,
                )
            return locator, None
        row_count = await row.count()
        if row_count == 0 and refetch and recipe.row_key is not None:
            await self._refetch_row(frame, row, recipe, timeout_ms)
            row_count = await row.count()
        if row_count == 0:
            raise ResolutionError("control row is missing")
        if row_count > 1:
            raise ResolutionError(
                "multiple rows match the business key",
                code=ErrorCode.AMBIGUOUS,
                candidate_count=row_count,
            )
        scoped = self._role_locator(row, recipe)
        scoped_count = await scoped.count()
        if scoped_count == 1:
            return scoped, row
        if scoped_count > 1:
            raise ResolutionError(
                "multiple controls match",
                code=ErrorCode.AMBIGUOUS,
                candidate_count=scoped_count,
            )
        # The row key may live on the control itself rather than an ancestor;
        # intersect the exact role/name query with the exact row element.
        frame_locator = self._role_locator(frame, recipe)
        try:
            candidate = frame_locator.and_(row)
            candidate_count = await candidate.count()
        except Exception as exc:
            raise ResolutionError("control row membership could not be verified") from exc
        if candidate_count == 0:
            raise ResolutionError("control is missing")
        if candidate_count > 1:
            raise ResolutionError(
                "multiple controls match",
                code=ErrorCode.AMBIGUOUS,
                candidate_count=candidate_count,
            )
        try:
            inside = await candidate.evaluate(
                ROW_MEMBERSHIP_SCRIPT,
                {"attr": recipe.row_attr, "key": recipe.row_key},
            )
        except Exception as exc:
            raise ResolutionError("control row membership could not be verified") from exc
        if inside is not True:
            raise ResolutionError("control does not belong to the bound row")
        return candidate, row

    async def token_now(self, locator: Locator) -> str:
        try:
            value = await locator.evaluate(IDENTITY_SCRIPT)
        except Exception as exc:
            raise ResolutionError("control could not be identified") from exc
        return value if isinstance(value, str) else ""

    async def locate(
        self,
        recipe: LocalRecipe,
        *,
        timeout_ms: int = 1500,
        refetch: bool = True,
    ) -> LocatedTarget:
        if type(timeout_ms) is not int or timeout_ms <= 0:
            raise ResolutionError("target wait budget elapsed")
        frame = self.frame_for_recipe(recipe)
        locator, _row = await self._locate_locator(
            frame,
            recipe,
            timeout_ms=timeout_ms,
            refetch=refetch,
        )
        if not recipe.enabled:
            raise ResolutionError("control was disabled in the observation")
        remaining = timeout_ms
        try:
            await locator.wait_for(state="visible", timeout=remaining)
        except Exception as exc:
            raise ResolutionError("control is not visible") from exc
        remaining = max(1, timeout_ms)
        try:
            from playwright.async_api import expect

            await expect(locator).to_be_enabled(timeout=remaining)
        except Exception as exc:
            raise ResolutionError("control is not enabled") from exc
        token = await self.token_now(locator)
        if not token or token != recipe.element_token:
            raise ResolutionError("control was replaced after the observation")
        visible = False
        enabled = False
        with contextlib.suppress(Exception):
            visible = await locator.is_visible()
            enabled = await locator.is_enabled()
        if not visible or not enabled:
            raise ResolutionError("control is not actionable")
        return LocatedTarget(recipe=recipe, frame=frame, locator=locator, token=token)

    async def locate_grounded(
        self,
        recipe: LocalRecipe,
        *,
        timeout_ms: int = 1500,
        refetch: bool = True,
    ) -> dict[str, Any]:
        """Run strict `locate` without loosening rules and return a CU-11 outcome."""
        try:
            located = await self.locate(recipe, timeout_ms=timeout_ms, refetch=refetch)
        except ResolutionError as exc:
            return map_grounding_outcome(error=exc)
        return map_grounding_outcome(located=located)

    async def _refetch_row(
        self,
        frame: Frame,
        row_locator: Locator,
        recipe: LocalRecipe,
        timeout_ms: int,
    ) -> None:
        if recipe.row_key is None:
            return
        deadline = time.monotonic() + timeout_ms / 1000.0
        steps = 0
        while steps < 10 and time.monotonic() < deadline:
            steps += 1
            try:
                moved = bool(await frame.evaluate(SCROLL_STEP_SCRIPT))
            except Exception:
                return
            if not moved:
                return
            remaining_ms = int(max(1, (deadline - time.monotonic()) * 1000))
            with contextlib.suppress(Exception):
                await row_locator.wait_for(state="attached", timeout=min(150, remaining_ms))
            if await row_locator.count() > 0:
                return

    async def ensure_click_actionable(self, target: LocatedTarget, timeout_ms: int) -> None:
        if not _is_clickable_role(target.role):
            raise ResolutionError("control role is not clickable", code=ErrorCode.REFUSAL)
        if type(timeout_ms) is not int or timeout_ms <= 0:
            raise ResolutionError("target wait budget elapsed")
        from playwright.async_api import Error as PlaywrightError

        locator = target.locator
        try:
            await locator.scroll_into_view_if_needed(timeout=timeout_ms)
        except Exception as exc:
            raise ResolutionError("control could not be scrolled into view") from exc
        try:
            hit = await locator.evaluate(HIT_TEST_SCRIPT)
        except Exception as exc:
            raise ResolutionError("control could not be hit-tested") from exc
        if hit is not True:
            raise ResolutionError("control is obscured")
        try:
            await locator.click(trial=True, timeout=timeout_ms)
        except PlaywrightError as exc:
            message = str(exc).lower()
            if "strict mode violation" in message:
                raise ResolutionError(
                    "multiple controls match",
                    code=ErrorCode.AMBIGUOUS,
                    candidate_count=2,
                ) from exc
            raise ResolutionError("control is not actionable") from exc
        except Exception as exc:
            raise ResolutionError("control is not actionable") from exc
        token = await self.token_now(locator)
        if token != target.token:
            raise ResolutionError("control changed during actionability checks")

    async def ensure_press_actionable(self, target: LocatedTarget, timeout_ms: int) -> None:
        if target.role not in _CLICKABLE_ROLES and target.role not in _EDITABLE_ROLES:
            raise ResolutionError("control is not focusable for key press", code=ErrorCode.REFUSAL)
        if type(timeout_ms) is not int or timeout_ms <= 0:
            raise ResolutionError("target wait budget elapsed")
        locator = target.locator
        try:
            await locator.scroll_into_view_if_needed(timeout=timeout_ms)
        except Exception as exc:
            raise ResolutionError("control could not be scrolled into view") from exc
        try:
            hit = await locator.evaluate(HIT_TEST_SCRIPT)
        except Exception as exc:
            raise ResolutionError("control could not be hit-tested") from exc
        if hit is not True:
            raise ResolutionError("control is obscured")
        token = await self.token_now(locator)
        if token != target.token:
            raise ResolutionError("control changed during actionability checks")

    async def ensure_fill_actionable(self, target: LocatedTarget, timeout_ms: int) -> None:
        if not _is_editable_role(target.role):
            raise ResolutionError("control is not an editable text field", code=ErrorCode.REFUSAL)
        if "password" in target.control_type or "file" in target.control_type:
            raise ResolutionError("secret/file field entry is forbidden", code=ErrorCode.REFUSAL)
        if type(timeout_ms) is not int or timeout_ms <= 0:
            raise ResolutionError("target wait budget elapsed")
        locator = target.locator
        try:
            await locator.scroll_into_view_if_needed(timeout=timeout_ms)
        except Exception as exc:
            raise ResolutionError("control could not be scrolled into view") from exc
        try:
            from playwright.async_api import expect

            await expect(locator).to_be_editable(timeout=timeout_ms)
        except Exception as exc:
            raise ResolutionError("control is not editable") from exc
        try:
            hit = await locator.evaluate(HIT_TEST_SCRIPT)
        except Exception as exc:
            raise ResolutionError("control could not be hit-tested") from exc
        if hit is not True:
            raise ResolutionError("control is obscured")
        token = await self.token_now(locator)
        if token != target.token:
            raise ResolutionError("control changed during actionability checks")

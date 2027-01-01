"""Focused unit tests for CU-11 browser grounding outcome mapping."""

from __future__ import annotations

import asyncio
from typing import Any

from deskagent.contracts.errors import ErrorCode
from deskagent.drivers.browser.observe import LocalRecipe
from deskagent.drivers.browser.resolve import (
    LocatedTarget,
    ResolutionError,
    TargetResolver,
    map_grounding_outcome,
)


def _recipe(
    *,
    role: str = "button",
    name: str = "Secret Label Text",
    ancestor: str = "Secret Panel Title",
    tab_id: str = "tab-target-42",
    document_generation: int = 3,
    context_id: str = "ctx-1",
    origin: str = "https://example.test",
) -> LocalRecipe:
    return LocalRecipe(
        ref="e7",
        frame="main",
        role=role,
        name=name,
        ancestor=ancestor,
        row_key=None,
        control_type="button",
        revision=1,
        enabled=True,
        element_token="tok-opaque-7",
        origin=origin,
        context_id=context_id,
        tab_id=tab_id,
        document_generation=document_generation,
    )


def test_map_grounding_outcome_resolved_is_content_free() -> None:
    recipe = _recipe()
    located = LocatedTarget(recipe=recipe, frame=None, locator=None, token="tok-opaque-7")  # type: ignore[arg-type]
    mapped = map_grounding_outcome(located=located)
    assert mapped == {
        "outcome": "resolved",
        "code": "browser_locator_unique",
        "token": "tok-opaque-7",
        "role": "button",
        "control_type": "button",
        "tab_id": "tab-target-42",
        "document_generation": 3,
    }
    serialized = str(mapped)
    assert "Secret Label Text" not in serialized
    assert "Secret Panel Title" not in serialized


def test_map_grounding_outcome_error_codes() -> None:
    assert map_grounding_outcome() == {
        "outcome": "unavailable",
        "code": "browser_unavailable",
    }
    assert map_grounding_outcome(
        error=ResolutionError(
            "multiple controls match", code=ErrorCode.AMBIGUOUS, candidate_count=3
        )
    ) == {
        "outcome": "ambiguous",
        "code": "browser_ambiguous",
        "candidate_count": 3,
    }
    # Lower-bound protection when candidate count is omitted.
    assert map_grounding_outcome(
        error=ResolutionError("multiple controls match", code=ErrorCode.AMBIGUOUS)
    ) == {
        "outcome": "ambiguous",
        "code": "browser_ambiguous",
        "candidate_count": 2,
    }
    assert map_grounding_outcome(error=ResolutionError("stale target", code=ErrorCode.STALE)) == {
        "outcome": "stale",
        "code": "browser_stale",
    }
    assert map_grounding_outcome(
        error=ResolutionError("refused target", code=ErrorCode.REFUSAL)
    ) == {
        "outcome": "unavailable",
        "code": "browser_refused",
    }


def test_locate_grounded_preserves_ambiguity_and_tab_identity() -> None:
    class _FakeOrigin:
        def normalized(self) -> str:
            return "https://example.test"

    class _FakeLocator:
        def __init__(self, n: int) -> None:
            self._n = n

        async def count(self) -> int:
            return self._n

    class _FakeFrame:
        def __init__(self, n: int) -> None:
            self._n = n

        def get_by_role(self, role: str, *, name: str, exact: bool) -> _FakeLocator:
            assert role == "button"
            assert exact is True
            assert name == "Save"
            return _FakeLocator(self._n)

    class _FakeSession:
        def __init__(self, *, tab_id: str, match_count: int) -> None:
            self.closed = False
            self.context_id = "ctx-1"
            self.tab_id = tab_id
            self.main_document_generation = 3
            self.current_origin = _FakeOrigin()
            self._frame = _FakeFrame(match_count)

        def frame_for_path(self, path: str) -> Any:
            return self._frame if path == "main" else None

    recipe = _recipe(name="Save", tab_id="tab-target-42")

    # Duplicate matches remain strictly ambiguous with candidate count.
    ambiguous = asyncio.run(
        TargetResolver(_FakeSession(tab_id="tab-target-42", match_count=2)).locate_grounded(recipe)
    )
    assert ambiguous == {
        "outcome": "ambiguous",
        "code": "browser_ambiguous",
        "candidate_count": 2,
    }

    # Renamed/swapped tab fails by target tab_id even when title/position match.
    stale = asyncio.run(
        TargetResolver(_FakeSession(tab_id="tab-other-99", match_count=1)).locate_grounded(recipe)
    )
    assert stale == {"outcome": "stale", "code": "browser_stale"}


def test_locate_grounded_maps_refusal_to_unavailable() -> None:
    class _RefusingResolver(TargetResolver):
        async def locate(
            self,
            recipe: LocalRecipe,
            *,
            timeout_ms: int = 1500,
            refetch: bool = True,
        ) -> LocatedTarget:
            raise ResolutionError("blocked", code=ErrorCode.REFUSAL)

    res = asyncio.run(_RefusingResolver(None).locate_grounded(_recipe()))
    assert res == {"outcome": "unavailable", "code": "browser_refused"}


def test_locate_grounded_returns_resolved_payload() -> None:
    recipe = _recipe()

    class _ResolvingResolver(TargetResolver):
        async def locate(
            self,
            recipe: LocalRecipe,
            *,
            timeout_ms: int = 1500,
            refetch: bool = True,
        ) -> LocatedTarget:
            return LocatedTarget(recipe=recipe, frame=None, locator=None, token="tok-opaque-7")  # type: ignore[arg-type]

    res = asyncio.run(_ResolvingResolver(None).locate_grounded(recipe))
    assert res["outcome"] == "resolved"
    assert res["code"] == "browser_locator_unique"
    assert res["token"] == "tok-opaque-7"
    assert res["tab_id"] == "tab-target-42"
    assert "Secret Label Text" not in str(res)

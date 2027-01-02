"""Bounded semantic cache and its profile-lookup integration."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from deskagent.improvement.cache import (
    BoundedSemanticCache,
    CacheEffectKind,
    CacheInvalidationReason,
    CacheKey,
)
from deskagent.learning import normalize


class Clock:
    now = 100.0

    def __call__(self) -> float:
        return self.now


class Loader:
    calls = 0

    def __call__(self) -> str:
        self.calls += 1
        return f"v{self.calls}"


def key(scope: str = "s", revision: str = "r1", item: str = "i") -> CacheKey:
    return CacheKey(scope=scope, revision=revision, namespace="n", item_id=item)


def test_repeated_read_only_lookup_skips_work() -> None:
    cache: BoundedSemanticCache[str] = BoundedSemanticCache()
    loader = Loader()
    assert cache.get_or_load(key(), loader, work_cost=3) == ("v1", False)
    assert cache.get_or_load(key(), loader, work_cost=3) == ("v1", True)
    assert loader.calls == 1
    assert (cache.stats().hits, cache.stats().work_avoided) == (1, 3)


def test_scope_revision_ttl_and_precondition_force_miss() -> None:
    clock = Clock()
    cache: BoundedSemanticCache[str] = BoundedSemanticCache(ttl_s=10, clock=clock)
    assert cache.put(key(), "v")
    assert not cache.get(key(scope="other")).hit
    assert not cache.get(key(revision="r2")).hit
    clock.now += 10
    assert cache.get(key()).hit
    clock.now += 0.1
    assert cache.get(key()).reason == "absent"
    cache.put(key(), "v")
    assert cache.get(key(), precondition=lambda: False).reason == "precondition_failed"
    assert cache.stats().size == 0


@pytest.mark.parametrize("reason", ["stop", "failure", "verification_failed", "drift"])
def test_invalidation_clears_and_blocks_in_flight_load(reason: CacheInvalidationReason) -> None:
    cache: BoundedSemanticCache[str] = BoundedSemanticCache()
    cache.put(key(), "v")
    assert cache.invalidate(reason) == 1
    assert not cache.get(key()).hit

    def load_during_invalidation() -> str:
        cache.invalidate(reason)
        return "stale"

    cache.get_or_load(key(), load_during_invalidation)
    assert not cache.get(key()).hit


def test_disable_clears_and_bypasses() -> None:
    cache: BoundedSemanticCache[str] = BoundedSemanticCache()
    cache.put(key(), "v")
    cache.set_enabled(False)
    loader = Loader()
    assert cache.get_or_load(key(), loader) == ("v1", False)
    assert cache.get_or_load(key(), loader) == ("v2", False)
    assert not cache.put(key(), "v")
    cache.set_enabled(True)
    assert not cache.get(key()).hit


@pytest.mark.parametrize("kind", ["write", "approval", "user_content", "executable", "verdict"])
def test_non_cacheable_effects_are_never_stored(kind: CacheEffectKind) -> None:
    cache: BoundedSemanticCache[str] = BoundedSemanticCache()
    loader = Loader()
    assert not cache.put(key(), "v", effect_kind=kind)
    cache.get_or_load(key(), loader, effect_kind=kind)
    cache.get_or_load(key(), loader, effect_kind=kind)
    assert loader.calls == 2
    assert cache.stats().size == 0
    assert cache.stats().rejected_non_cacheable == 3
    cache.put(key(), "read")
    assert not cache.get(key(), effect_kind=kind).hit


def test_lru_eviction_obeys_capacity() -> None:
    cache: BoundedSemanticCache[str] = BoundedSemanticCache(max_entries=2)
    cache.put(key(item="a"), "a")
    cache.put(key(item="b"), "b")
    cache.get(key(item="a"))
    cache.put(key(item="c"), "c")
    assert [cache.get(key(item=i)).hit for i in "abc"] == [True, False, True]
    assert (cache.stats().size, cache.stats().evictions) == (2, 1)


@pytest.fixture
def profiles(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Enabled, empty profile caches with a controllable revision token."""
    revision = ["rev-1"]
    monkeypatch.setattr(normalize, "_profiles_revision", lambda: revision[0])
    monkeypatch.setattr(normalize, "_LAST_PROFILES_REVISION", None)
    normalize.set_profile_cache_enabled(True)
    normalize.invalidate_profile_cache()
    normalize.reset_profile_cache_stats()
    yield revision
    normalize.invalidate_profile_cache()
    normalize.reset_profile_cache_stats()
    normalize.set_profile_cache_enabled(normalize._CFG_ENABLED)


def test_profile_lookup_hits_and_counts_work_avoided(profiles: list[str]) -> None:
    first = normalize.load_reviewed_profile("orders.search")
    cold = normalize.profile_cache_stats()
    assert (cold["hits"], cold["misses"]) == (0, 2)  # name and body
    assert normalize.load_reviewed_profile("orders.search") is first
    warm = normalize.profile_cache_stats()
    assert warm["misses"] == 2 and warm["hits"] == cold["hits"] + 2
    assert warm["work_avoided"] > cold["work_avoided"]


def test_profile_revision_drift_and_manual_invalidation(profiles: list[str]) -> None:
    normalize.profile_name_for_family("orders.search")
    normalize.profile_name_for_family("orders.search")
    assert normalize.profile_cache_stats()["hits"] == 1

    profiles[0] = "rev-2"
    normalize.profile_name_for_family("orders.search")
    drifted = normalize.profile_cache_stats()
    assert (drifted["hits"], drifted["misses"]) == (1, 2)
    assert drifted["invalidations"] >= 1

    assert normalize.invalidate_profile_cache("stop") >= 1
    normalize.profile_name_for_family("orders.search")
    assert normalize.profile_cache_stats()["misses"] == 3


def test_disabled_profile_cache_still_returns_profiles(profiles: list[str]) -> None:
    enabled = normalize.load_reviewed_profile("orders.search")
    normalize.set_profile_cache_enabled(False)
    normalize.reset_profile_cache_stats()
    assert normalize.load_reviewed_profile("orders.search") == enabled
    assert normalize.load_reviewed_profile("orders.search") == enabled
    stats = normalize.profile_cache_stats()
    assert (stats["hits"], stats["size"], stats["enabled"]) == (0, 0, False)

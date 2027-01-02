"""Bounded, scope- and revision-checked cache for read-only lookups.

Design goals (CU2 improvement ticket section 3):
- Semantic keys bound to scope, revision, namespace and lookup identifier.
- Strict fail-closed policy: only ``effect_kind="read_only"`` entries are
  eligible; approvals, user content, executable inputs, completed writes and
  previous success verdicts are never cached.
- Bounded capacity (LRU eviction), monotonic TTL, and optional fresh
  precondition check on every lookup.
- Immediate invalidation on drift, Stop, failure or scope change, plus a
  persistent/runtime disable switch that falls back cleanly.
- Content-free telemetry counters (hits, misses, invalidations, evictions,
  bypassed, rejected_non_cacheable, work_avoided) with no keys or values.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, TypeVar

__all__ = [
    "DEFAULT_CACHE_MAX_ENTRIES",
    "DEFAULT_CACHE_TTL_S",
    "BoundedSemanticCache",
    "CacheEffectKind",
    "CacheInvalidationReason",
    "CacheKey",
    "CacheLookupResult",
    "CacheStats",
]

T = TypeVar("T")

CacheEffectKind = Literal[
    "read_only",
    "write",
    "approval",
    "user_content",
    "executable",
    "verdict",
]
CacheInvalidationReason = Literal[
    "drift",
    "stop",
    "failure",
    "verification_failed",
    "scope_change",
    "expired",
    "precondition_failed",
    "disabled",
    "manual",
    "evicted",
]

DEFAULT_CACHE_MAX_ENTRIES = 64
DEFAULT_CACHE_TTL_S = 30.0
_ALLOWED_NON_CACHEABLE = frozenset({"write", "approval", "user_content", "executable", "verdict"})


@dataclass(frozen=True)
class CacheKey:
    """Semantic lookup key partitioned by scope, revision and namespace."""

    scope: str
    revision: str
    namespace: str
    item_id: str

    def is_valid(self) -> bool:
        return (
            bool(self.scope)
            and bool(self.revision)
            and bool(self.namespace)
            and bool(self.item_id)
            and "\x00" not in self.scope
            and "\x00" not in self.revision
            and "\x00" not in self.namespace
            and "\x00" not in self.item_id
        )


@dataclass(frozen=True)
class CacheLookupResult[T]:
    """Outcome of one cache lookup without exposing internal cache state."""

    value: T | None
    hit: bool
    reason: str


@dataclass(frozen=True)
class CacheStats:
    """Content-free cache performance counters."""

    hits: int
    misses: int
    stores: int
    invalidations: int
    evictions: int
    bypassed: int
    rejected_non_cacheable: int
    work_avoided: int
    size: int
    max_entries: int
    ttl_s: float
    enabled: bool
    epoch: int

    def to_dict(self) -> dict[str, int | float | bool]:
        total = self.hits + self.misses
        hit_rate = round(self.hits / total, 4) if total > 0 else 0.0
        return {
            "hits": self.hits,
            "misses": self.misses,
            "stores": self.stores,
            "invalidations": self.invalidations,
            "evictions": self.evictions,
            "bypassed": self.bypassed,
            "rejected_non_cacheable": self.rejected_non_cacheable,
            "work_avoided": self.work_avoided,
            "hit_rate": hit_rate,
            "size": self.size,
            "max_entries": self.max_entries,
            "ttl_s": self.ttl_s,
            "enabled": self.enabled,
            "epoch": self.epoch,
        }


@dataclass
class _Entry[T]:
    value: T
    created_at: float
    epoch: int
    work_cost: int


CacheEventCallback = Callable[[str, str, int], None]


class BoundedSemanticCache[T]:
    """Thread-safe LRU + TTL cache enforcing read-only eligibility and freshness."""

    def __init__(
        self,
        *,
        name: str = "default",
        max_entries: int = DEFAULT_CACHE_MAX_ENTRIES,
        ttl_s: float = DEFAULT_CACHE_TTL_S,
        clock: Callable[[], float] = time.monotonic,
        enabled: bool = True,
        on_event: CacheEventCallback | None = None,
    ) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be >= 1")
        if ttl_s <= 0:
            raise ValueError("ttl_s must be > 0")
        self._name = name
        self._max_entries = max_entries
        self._ttl_s = float(ttl_s)
        self._clock = clock
        self._enabled = enabled
        self._on_event = on_event
        self._lock = threading.RLock()
        self._entries: OrderedDict[CacheKey, _Entry[T]] = OrderedDict()
        self._epoch = 0
        self._hits = 0
        self._misses = 0
        self._stores = 0
        self._invalidations = 0
        self._evictions = 0
        self._bypassed = 0
        self._rejected_non_cacheable = 0
        self._work_avoided = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def epoch(self) -> int:
        with self._lock:
            return self._epoch

    def _emit(self, outcome: str, reason: str, work_avoided: int = 0) -> None:
        callback = self._on_event
        if callback is not None:
            callback(outcome, reason, work_avoided)

    def set_enabled(self, enabled: bool) -> None:
        """Enable or disable caching; disabling immediately clears cached entries."""
        with self._lock:
            if self._enabled == enabled:
                return
            self._enabled = enabled
            if not enabled:
                removed = len(self._entries)
                self._entries.clear()
                self._epoch += 1
                self._invalidations += removed
        if not enabled:
            self._emit("invalidation", "disabled", 0)

    def _prune_expired_locked(self, now: float) -> int:
        removed = 0
        stale_keys = [
            key
            for key, entry in self._entries.items()
            if (now - entry.created_at) < 0 or (now - entry.created_at) > self._ttl_s
        ]
        for key in stale_keys:
            self._entries.pop(key, None)
            removed += 1
        if removed:
            self._invalidations += removed
        return removed

    def _is_eligible(self, effect_kind: CacheEffectKind) -> bool:
        return effect_kind == "read_only" and effect_kind not in _ALLOWED_NON_CACHEABLE

    def get(
        self,
        key: CacheKey,
        *,
        effect_kind: CacheEffectKind = "read_only",
        precondition: Callable[[], bool] | None = None,
    ) -> CacheLookupResult[T]:
        """Look up *key* only when eligible, enabled, fresh and preconditions hold."""
        if not self._is_eligible(effect_kind):
            with self._lock:
                self._rejected_non_cacheable += 1
                self._misses += 1
            self._emit("miss", "non_cacheable", 0)
            return CacheLookupResult(value=None, hit=False, reason="non_cacheable")
        if not key.is_valid():
            with self._lock:
                self._misses += 1
            self._emit("miss", "invalid_key", 0)
            return CacheLookupResult(value=None, hit=False, reason="invalid_key")
        with self._lock:
            if not self._enabled:
                self._bypassed += 1
                self._misses += 1
                self._emit("miss", "disabled", 0)
                return CacheLookupResult(value=None, hit=False, reason="disabled")
            now = self._clock()
            self._prune_expired_locked(now)
            entry = self._entries.get(key)
            if entry is None:
                self._misses += 1
                self._emit("miss", "absent", 0)
                return CacheLookupResult(value=None, hit=False, reason="absent")
            if entry.epoch != self._epoch:
                self._entries.pop(key, None)
                self._invalidations += 1
                self._misses += 1
                self._emit("miss", "stale_epoch", 0)
                return CacheLookupResult(value=None, hit=False, reason="stale_epoch")
            if precondition is not None and not precondition():
                self._entries.pop(key, None)
                self._invalidations += 1
                self._misses += 1
                self._emit("invalidation", "precondition_failed", 0)
                return CacheLookupResult(value=None, hit=False, reason="precondition_failed")
            self._entries.move_to_end(key)
            self._hits += 1
            self._work_avoided += entry.work_cost
            value = entry.value
            work_cost = entry.work_cost
        self._emit("hit", "read_only_hit", work_cost)
        return CacheLookupResult(value=value, hit=True, reason="hit")

    def put(
        self,
        key: CacheKey,
        value: T,
        *,
        effect_kind: CacheEffectKind = "read_only",
        work_cost: int = 1,
        expected_epoch: int | None = None,
    ) -> bool:
        """Store *value* under *key* only when eligible, enabled and epoch matches."""
        if not self._is_eligible(effect_kind):
            with self._lock:
                self._rejected_non_cacheable += 1
            return False
        if not key.is_valid():
            return False
        cost = max(0, int(work_cost))
        with self._lock:
            if not self._enabled:
                return False
            if expected_epoch is not None and expected_epoch != self._epoch:
                return False
            now = self._clock()
            self._prune_expired_locked(now)
            if key in self._entries:
                self._entries.move_to_end(key)
            while len(self._entries) >= self._max_entries and key not in self._entries:
                self._entries.popitem(last=False)
                self._evictions += 1
            self._entries[key] = _Entry(
                value=value,
                created_at=now,
                epoch=self._epoch,
                work_cost=cost,
            )
            self._stores += 1
        return True

    def get_or_load(
        self,
        key: CacheKey,
        loader: Callable[[], T],
        *,
        effect_kind: CacheEffectKind = "read_only",
        work_cost: int = 1,
        precondition: Callable[[], bool] | None = None,
    ) -> tuple[T, bool]:
        """Return ``(value, cache_hit)``; on miss or error, fall back to *loader*."""
        if not self._is_eligible(effect_kind):
            with self._lock:
                self._rejected_non_cacheable += 1
                self._misses += 1
            return loader(), False
        start_epoch = self.epoch
        lookup = self.get(key, effect_kind=effect_kind, precondition=precondition)
        if lookup.hit and lookup.value is not None:
            return lookup.value, True
        value = loader()
        self.put(
            key,
            value,
            effect_kind=effect_kind,
            work_cost=work_cost,
            expected_epoch=start_epoch,
        )
        return value, False

    def invalidate(self, reason: CacheInvalidationReason = "manual") -> int:
        """Clear all entries and advance epoch so in-flight loads cannot repopulate."""
        with self._lock:
            removed = len(self._entries)
            self._entries.clear()
            self._epoch += 1
            self._invalidations += (
                max(1, removed)
                if reason in {"stop", "drift", "failure", "verification_failed"}
                else removed
            )
        self._emit("invalidation", reason, 0)
        return removed

    def invalidate_scope(self, scope: str, reason: CacheInvalidationReason = "scope_change") -> int:
        """Evict all entries belonging to *scope*."""
        with self._lock:
            keys = [k for k in self._entries if k.scope == scope]
            for key in keys:
                self._entries.pop(key, None)
            self._invalidations += len(keys)
        if keys:
            self._emit("invalidation", reason, 0)
        return len(keys)

    def invalidate_namespace(
        self, namespace: str, reason: CacheInvalidationReason = "drift"
    ) -> int:
        """Evict all entries in *namespace* and bump epoch."""
        with self._lock:
            keys = [k for k in self._entries if k.namespace == namespace]
            for key in keys:
                self._entries.pop(key, None)
            self._epoch += 1
            self._invalidations += len(keys)
        if keys:
            self._emit("invalidation", reason, 0)
        return len(keys)

    def stats(self) -> CacheStats:
        with self._lock:
            return CacheStats(
                hits=self._hits,
                misses=self._misses,
                stores=self._stores,
                invalidations=self._invalidations,
                evictions=self._evictions,
                bypassed=self._bypassed,
                rejected_non_cacheable=self._rejected_non_cacheable,
                work_avoided=self._work_avoided,
                size=len(self._entries),
                max_entries=self._max_entries,
                ttl_s=self._ttl_s,
                enabled=self._enabled,
                epoch=self._epoch,
            )

    def reset_stats(self) -> None:
        with self._lock:
            self._hits = 0
            self._misses = 0
            self._stores = 0
            self._invalidations = 0
            self._evictions = 0
            self._bypassed = 0
            self._rejected_non_cacheable = 0
            self._work_avoided = 0

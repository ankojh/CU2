"""Generic, weekly-rate-limited offline-safe research cache.

External research is strictly treated as untrusted evidence (``evidence_only=True``).
Topics are reduced to safe generic terms before lookup/caching so no run data,
identifiers, URLs or paths ever leave the mini.
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from .schema import utc_now_iso
from .store import ImprovementStore

__all__ = [
    "SEEDED_RESEARCH",
    "WEEKLY_INTERVAL_S",
    "fetch_arxiv_research",
    "lookup_research",
    "sanitize_generic_terms",
    "seed_baseline_research",
]

WEEKLY_INTERVAL_S = 7 * 86400
_SAFE_TERM_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")

# Research hypotheses cited in the CU2 improvement ticket (evidence only).
SEEDED_RESEARCH: tuple[dict[str, Any], ...] = (
    {
        "topic_key": "reuse_precondition_validation",
        "generic_terms": "action cache state validation provenance",
        "sources": [
            {
                "title": "EchoPath",
                "url": "https://arxiv.org/abs/2609.16635",
                "date": "2026-09",
                "note": "Check current UI state and validation provenance before reusing cached paths.",
            }
        ],
    },
    {
        "topic_key": "ui_drift_partial_reuse",
        "generic_terms": "ui drift partial reuse verification",
        "sources": [
            {
                "title": "Reuse, Rewrite, or Reject",
                "url": "https://arxiv.org/abs/2610.31712",
                "date": "2026-10",
                "note": "Retain only independently valid steps when the UI changes.",
            }
        ],
    },
    {
        "topic_key": "gui_vs_cli_comparison",
        "generic_terms": "gui cli benchmark verifier comparison",
        "sources": [
            {
                "title": "GUI vs. CLI",
                "url": "https://arxiv.org/abs/2606.24551",
                "date": "2026-06",
                "note": "Compare identical tasks and independent verifiers across execution paths.",
            }
        ],
    },
    {
        "topic_key": "telemetry_sensitive_data",
        "generic_terms": "opentelemetry sensitive data sanitization sender",
        "sources": [
            {
                "title": "OpenTelemetry Sensitive Data Guidance",
                "url": "https://opentelemetry.io/docs/security/handling-sensitive-data/",
                "date": "2026",
                "note": "Enforce allowlisting and redaction at the sender boundary.",
            }
        ],
    },
)


def sanitize_generic_terms(terms: str) -> str:
    """Keep only short lowercase generic words; drop numbers, paths, URLs, emails and tokens."""
    tokens = []
    for chunk in terms.lower().split():
        if any(
            marker in chunk for marker in ("/", "\\", "@", "://", ".com", ".org", ".net", ".io")
        ):
            continue
        for raw in re.split(r"[^A-Za-z0-9_-]+", chunk):
            if not raw or len(raw) < 2 or _SAFE_TERM_RE.fullmatch(raw) is None:
                continue
            if raw.startswith(("sk-", "ghp_", "http", "www", "r_", "w_", "s_", "fnd_")):
                continue
            tokens.append(raw)
            if len(tokens) >= 6:
                break
        if len(tokens) >= 6:
            break
    return " ".join(tokens) or "computer_use latency"


def seed_baseline_research(store: ImprovementStore) -> int:
    """Persist the ticket's baseline research references if not already cached."""
    now_iso = utc_now_iso()
    inserted = 0
    with store.transaction() as conn:
        for item in SEEDED_RESEARCH:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO research_cache(
                    topic_key, generic_terms, sources_json, fetched_at, evidence_only, offline
                ) VALUES (?,?,?,?,1,1)
                """,
                (
                    item["topic_key"],
                    item["generic_terms"],
                    json.dumps(item["sources"], sort_keys=True, separators=(",", ":")),
                    now_iso,
                ),
            )
            inserted += int(cur.rowcount or 0)
    return inserted


def lookup_research(
    store: ImprovementStore,
    raw_terms: str,
    *,
    fetcher: Callable[[str], list[dict[str, str]]] | None = None,
    now_utc: datetime | None = None,
    min_interval_s: int = WEEKLY_INTERVAL_S,
) -> dict[str, Any]:
    """Return cached generic research or query *fetcher* at most once per week per topic."""
    generic = sanitize_generic_terms(raw_terms)
    topic_key = "topic_" + hashlib.sha256(generic.encode("utf-8")).hexdigest()[:12]
    ref = now_utc or datetime.now(UTC)

    row = store.conn.execute(
        "SELECT * FROM research_cache WHERE topic_key = ?", (topic_key,)
    ).fetchone()
    if row is not None:
        try:
            fetched_dt = datetime.strptime(str(row["fetched_at"]), "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=UTC
            )
        except ValueError:
            fetched_dt = ref - timedelta(seconds=min_interval_s + 1)
        if (ref - fetched_dt).total_seconds() < min_interval_s:
            return {
                "topic_key": topic_key,
                "generic_terms": str(row["generic_terms"]),
                "sources": json.loads(str(row["sources_json"])),
                "fetched_at": str(row["fetched_at"]),
                "cached": True,
                "rate_limited": True,
                "evidence_only": True,
                "trusted": False,
                "offline": bool(row["offline"]),
            }

    if fetcher is None:
        if row is not None:
            return {
                "topic_key": topic_key,
                "generic_terms": str(row["generic_terms"]),
                "sources": json.loads(str(row["sources_json"])),
                "fetched_at": str(row["fetched_at"]),
                "cached": True,
                "rate_limited": False,
                "evidence_only": True,
                "trusted": False,
                "offline": True,
            }
        return {
            "topic_key": topic_key,
            "generic_terms": generic,
            "sources": [],
            "fetched_at": None,
            "cached": False,
            "rate_limited": False,
            "evidence_only": True,
            "trusted": False,
            "offline": True,
        }

    try:
        raw_sources = fetcher(generic)
        if not isinstance(raw_sources, list):
            raise ValueError("invalid research result")
    except Exception:
        # A failed request consumes this topic's weekly budget too.
        with store.transaction() as conn:
            conn.execute(
                """INSERT INTO research_cache(topic_key,generic_terms,sources_json,fetched_at,evidence_only,offline)
                   VALUES (?,?,'[]',?,1,1) ON CONFLICT(topic_key) DO UPDATE SET
                   fetched_at=excluded.fetched_at, offline=1""",
                (topic_key, generic, ref.strftime("%Y-%m-%dT%H:%M:%SZ")),
            )
        return {
            "topic_key": topic_key,
            "generic_terms": generic,
            "sources": json.loads(str(row["sources_json"])) if row is not None else [],
            "fetched_at": str(row["fetched_at"]) if row is not None else None,
            "cached": row is not None,
            "rate_limited": False,
            "evidence_only": True,
            "trusted": False,
            "offline": True,
        }

    safe_sources = [
        {
            "title": str(s.get("title", ""))[:120],
            "url": str(s.get("url", ""))[:240],
            "date": str(s.get("date", ""))[:20],
            "note": str(s.get("note", ""))[:240],
        }
        for s in raw_sources[:5]
        if isinstance(s, dict) and str(s.get("url", "")).startswith("https://")
    ]
    fetched_iso = ref.strftime("%Y-%m-%dT%H:%M:%SZ")
    with store.transaction() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO research_cache(
                topic_key, generic_terms, sources_json, fetched_at, evidence_only, offline
            ) VALUES (?,?,?,?,1,0)
            """,
            (
                topic_key,
                generic,
                json.dumps(safe_sources, sort_keys=True, separators=(",", ":")),
                fetched_iso,
            ),
        )
    return {
        "topic_key": topic_key,
        "generic_terms": generic,
        "sources": safe_sources,
        "fetched_at": fetched_iso,
        "cached": False,
        "rate_limited": False,
        "evidence_only": True,
        "trusted": False,
        "offline": False,
    }


def fetch_arxiv_research(
    generic_terms: str,
    *,
    timeout_s: float = 10.0,
    max_bytes: int = 128_000,
    max_results: int = 3,
) -> list[dict[str, str]]:
    """Query public arXiv Atom API using sanitized generic terms only.

    Enforces bounded timeout/payload size, forces HTTPS links, and sends no
    local paths, identifiers or run data.
    """
    safe_terms = sanitize_generic_terms(generic_terms)
    # Use research vocabulary instead of internal event names in public requests.
    if safe_terms.startswith("computer use "):
        if any(w in safe_terms for w in ("cache", "profile", "scene", "lookup")):
            safe_terms = '"GUI agents" AND all:memory'
        elif any(w in safe_terms for w in ("front", "window", "launch", "grounding")):
            safe_terms = '"GUI agents" AND all:grounding'
        else:
            safe_terms = '"computer use agents" AND all:latency'
    query = urllib.parse.quote_plus(safe_terms, safe=":")
    limit = max(1, min(5, int(max_results)))
    url = (
        f"https://export.arxiv.org/api/query?"
        f"search_query=all:{query}&sortBy=submittedDate&sortOrder=descending&max_results={limit}"
    )
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "deskagent-improvement/1.0 (generic-research-only)"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        data = resp.read(max(1024, int(max_bytes)))
    root = ET.fromstring(data)
    ns = {"atom": "http://www.w3.org/2005/Atom"}
    results: list[dict[str, str]] = []
    for entry in root.findall("atom:entry", ns)[:limit]:
        title = " ".join((entry.findtext("atom:title", "", ns) or "").split())
        raw_id = (entry.findtext("atom:id", "", ns) or "").strip()
        if raw_id.startswith("http://arxiv.org/"):
            raw_id = "https://" + raw_id[len("http://") :]
        if not raw_id.startswith("https://"):
            continue
        published = (entry.findtext("atom:published", "", ns) or "")[:10]
        summary = " ".join((entry.findtext("atom:summary", "", ns) or "").split())
        results.append(
            {
                "title": title[:120],
                "url": raw_id[:240],
                "date": published[:20],
                "note": summary[:240],
            }
        )
    return results

"""Single-worker stdio JSON-lines helper for a browser split child (CU-30).

Runs exactly one :class:`BrowserSearchWorker` under its own
:class:`StopController` and speaks a strict, closed JSON-lines protocol over
standard input and output:

1. Host -> helper: exactly one ``job`` message:
   ``{"version": 1, "type": "job", "goal_id": "a", "origin": "http://...",
      "query": "...", "facts": [{"name": "...", "type": "..."}]}``
2. Host -> helper: optional ``command`` messages:
   ``{"version": 1, "type": "command", "command": "pause"|"resume"|"stop",
      "goal_id": "a"}``
3. Helper -> host: event messages:
   ``{"version": 1, "type": "started", "goal_id": "a"}``
   ``{"version": 1, "type": "waiting", "goal_id": "a", "reason": "..."}``
   ``{"version": 1, "type": "paused", "goal_id": "a"}``
   ``{"version": 1, "type": "finished", "goal_id": "a", "status": "...",
      "error_code": "..."|null, "profile_clean": bool, "facts": [...]}``

Security invariants:
- The site profile, policy profile, reader factory, checks, and fact extractor
  come strictly from a trusted registry registered in code, keyed by exact
  normalized origin (never from request text or job fields).
- ``DEFAULT_BROWSER_CHILD_REGISTRY`` is empty in the product.  Unregistered
  origins are refused immediately without starting Chromium.
- Duplicate JSON keys, unknown versions, unknown or missing keys, second jobs,
  lines exceeding ``MAX_LINE_BYTES``, invalid UTF-8, NUL bytes, wrong types
  (including booleans where ints are expected), and mismatched ``goal_id``
  values end the helper as failed with a closed error code.
- EOF on stdin triggers stop.
- Every exit path emits exactly one ``finished`` event and cleans up the
  worker before returning.
- No page text, page title, or URL with query string is written to events or
  logs.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, BinaryIO, cast
from urllib.parse import urlsplit

from ..contracts.errors import DeskAgentError
from ..contracts.types import (
    Check,
    Scope,
    VerdictState,
    new_uuid4,
    strict_json_loads,
)
from ..drivers.browser import BrowserReader, SiteProfile
from ..safety import PolicyProfile, StopController, StopReason
from .browser_pair import (
    BrowserSearchResult,
    BrowserSearchSpec,
    BrowserSearchWorker,
)

__all__ = [
    "DEFAULT_BROWSER_CHILD_REGISTRY",
    "MAX_FACTS_PER_JOB",
    "MAX_LINE_BYTES",
    "MAX_QUERY_BYTES",
    "PROTOCOL_VERSION",
    "BrowserChildFact",
    "BrowserChildProfile",
    "BrowserChildProtocolError",
    "BrowserChildRegistry",
    "BrowserFactSpec",
    "BrowserJob",
    "normalize_origin",
    "parse_command",
    "parse_job",
    "run_browser_child",
    "run_stdio",
]

PROTOCOL_VERSION = 1
MAX_LINE_BYTES = 16_384
MAX_JSON_DEPTH = 8
MAX_QUERY_BYTES = 256
MAX_FACTS_PER_JOB = 8
MAX_FACT_VALUE_BYTES = 400
MAX_SOURCE_CHARS = 64
MAX_ERROR_CODE_CHARS = 64
DEFAULT_DEADLINE_MS = 15_000
DEFAULT_CLEANUP_TIMEOUT_S = 5.0

_VALID_GOAL_IDS = frozenset({"a", "b"})
_VALID_FACT_TYPES = frozenset({"short_text", "number", "date", "url"})
_VALID_COMMANDS = frozenset({"pause", "resume", "stop"})
_VALID_JOB_KEYS = frozenset({"version", "type", "goal_id", "origin", "query", "facts"})
_VALID_FACT_SPEC_KEYS = frozenset({"name", "type"})
_VALID_COMMAND_KEYS = frozenset({"version", "type", "command", "goal_id"})
_FACT_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_SAFE_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_SAFE_EVIDENCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_SAFE_NUMBER_RE = re.compile(r"^-?[0-9]+(\.[0-9]+)?$")
_SAFE_DATE_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})?)?$"
)


class BrowserChildProtocolError(ValueError):
    """Raised on any strict protocol violation with a closed error code."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = _safe_code(code, fallback="protocol_error")


def _safe_code(raw: str | None, *, fallback: str = "failed") -> str:
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if _SAFE_CODE_RE.fullmatch(lowered):
            return lowered
    return fallback


def _is_strict_int(value: Any) -> bool:
    return type(value) is int and not isinstance(value, bool)


def _has_control_chars(text: str) -> bool:
    for ch in text:
        v = ord(ch)
        if (
            v < 0x20
            or (0x7F <= v <= 0x9F)
            or (0x202A <= v <= 0x202E)
            or (0x2066 <= v <= 0x2069)
            or v in (0x200E, 0x200F)
        ):
            return True
    return False


def _sanitize_source(raw: str, *, fallback: str = "verified_check") -> str:
    cleaned = "".join(
        ch
        for ch in raw.strip()
        if not (
            ord(ch) < 0x20
            or (0x7F <= ord(ch) <= 0x9F)
            or (0x202A <= ord(ch) <= 0x202E)
            or (0x2066 <= ord(ch) <= 0x2069)
            or ord(ch) in (0x200E, 0x200F)
        )
    )
    if not cleaned:
        return fallback
    return cleaned[:MAX_SOURCE_CHARS]


def normalize_origin(raw: str) -> str | None:
    """Return canonical ``scheme://host[:port]`` for HTTP(S) origins, else ``None``."""
    if not isinstance(raw, str) or _has_control_chars(raw):
        return None
    trimmed = raw.strip()
    if not trimmed:
        return None
    parsed = urlsplit(trimmed)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    host = parsed.hostname
    if not host:
        return None
    host_lower = host.lower()
    # Reject credentials, path, query, or fragment in an origin target.
    if parsed.username is not None or parsed.password is not None:
        return None
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is not None:
        return f"{scheme}://{host_lower}:{port}"
    return f"{scheme}://{host_lower}"


def _json_depth(value: Any) -> int:
    if isinstance(value, dict):
        if not value:
            return 1
        return 1 + max(_json_depth(v) for v in value.values())
    if isinstance(value, list):
        if not value:
            return 1
        return 1 + max(_json_depth(v) for v in value)
    return 0


def _decode_strict_line(raw_line: bytes) -> dict[str, Any]:
    if len(raw_line) > MAX_LINE_BYTES:
        raise BrowserChildProtocolError("line_too_long", "message exceeds line byte limit")
    stripped = raw_line.rstrip(b"\r\n")
    if len(stripped) > MAX_LINE_BYTES:
        raise BrowserChildProtocolError("line_too_long", "message exceeds line byte limit")
    if not stripped:
        raise BrowserChildProtocolError("invalid_json", "empty line")
    if b"\x00" in stripped:
        raise BrowserChildProtocolError("invalid_json", "NUL byte in message")
    try:
        text = stripped.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BrowserChildProtocolError("invalid_json", "invalid UTF-8") from exc
    try:
        decoded = strict_json_loads(text)
    except (DeskAgentError, ValueError, TypeError) as exc:
        raise BrowserChildProtocolError("invalid_json", "invalid JSON") from exc
    if not isinstance(decoded, dict):
        raise BrowserChildProtocolError("invalid_json", "message must be a JSON object")
    if _json_depth(decoded) > MAX_JSON_DEPTH:
        raise BrowserChildProtocolError("invalid_json", "message nesting too deep")
    return decoded


@dataclass(frozen=True)
class BrowserFactSpec:
    name: str
    type: str


@dataclass(frozen=True)
class BrowserChildFact:
    name: str
    type: str
    value: str
    source: str
    check_id: str
    evidence_ref: str
    observed_ns: int

    def to_wire(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type,
            "value": self.value,
            "source": self.source,
            "check_id": self.check_id,
            "evidence_ref": self.evidence_ref,
            "observed_ns": self.observed_ns,
        }


@dataclass(frozen=True)
class BrowserJob:
    goal_id: str
    origin: str
    query: str
    facts: tuple[BrowserFactSpec, ...]


def parse_job(raw_line: bytes) -> BrowserJob:
    """Strictly parse the single opening ``job`` line."""
    obj = _decode_strict_line(raw_line)
    keys = set(obj.keys())
    unknown = keys - _VALID_JOB_KEYS
    if unknown:
        raise BrowserChildProtocolError("unknown_key", f"unknown key: {sorted(unknown)[0]}")
    missing = _VALID_JOB_KEYS - keys
    if missing:
        raise BrowserChildProtocolError("missing_key", f"missing key: {sorted(missing)[0]}")
    version = obj["version"]
    if not _is_strict_int(version) or version != PROTOCOL_VERSION:
        raise BrowserChildProtocolError("unknown_version", "unsupported protocol version")
    if obj["type"] != "job":
        raise BrowserChildProtocolError("invalid_field", "first message must be a job")
    goal_id = obj["goal_id"]
    if not isinstance(goal_id, str) or goal_id not in _VALID_GOAL_IDS:
        raise BrowserChildProtocolError("invalid_field", "invalid goal_id")
    raw_origin = obj["origin"]
    if not isinstance(raw_origin, str):
        raise BrowserChildProtocolError("invalid_field", "origin must be a string")
    origin = normalize_origin(raw_origin)
    if origin is None:
        raise BrowserChildProtocolError("invalid_origin", "origin must be http(s)://host[:port]")
    raw_query = obj["query"]
    if not isinstance(raw_query, str):
        raise BrowserChildProtocolError("invalid_field", "query must be a string")
    query = raw_query.strip()
    if not query or len(query.encode("utf-8")) > MAX_QUERY_BYTES or _has_control_chars(query):
        raise BrowserChildProtocolError("invalid_field", "query is empty, too long, or invalid")
    raw_facts = obj["facts"]
    if not isinstance(raw_facts, list) or len(raw_facts) > MAX_FACTS_PER_JOB:
        raise BrowserChildProtocolError("invalid_field", "facts must be a bounded list")
    facts: list[BrowserFactSpec] = []
    seen_names: set[str] = set()
    for item in raw_facts:
        if not isinstance(item, dict):
            raise BrowserChildProtocolError("invalid_field", "fact spec must be an object")
        fkeys = set(item.keys())
        if fkeys - _VALID_FACT_SPEC_KEYS:
            raise BrowserChildProtocolError("unknown_key", "unknown key in fact spec")
        if _VALID_FACT_SPEC_KEYS - fkeys:
            raise BrowserChildProtocolError("missing_key", "missing key in fact spec")
        name = item["name"]
        ftype = item["type"]
        if not isinstance(name, str) or not _FACT_NAME_RE.fullmatch(name):
            raise BrowserChildProtocolError("invalid_field", "invalid fact name")
        if not isinstance(ftype, str) or ftype not in _VALID_FACT_TYPES:
            raise BrowserChildProtocolError("invalid_field", "invalid fact type")
        if name in seen_names:
            raise BrowserChildProtocolError("invalid_field", "duplicate fact name")
        seen_names.add(name)
        facts.append(BrowserFactSpec(name=name, type=ftype))
    return BrowserJob(goal_id=goal_id, origin=origin, query=query, facts=tuple(facts))


def parse_command(raw_line: bytes, *, expected_goal_id: str) -> str:
    """Strictly parse a follow-up ``command`` line bound to *expected_goal_id*."""
    obj = _decode_strict_line(raw_line)
    keys = set(obj.keys())
    if obj.get("type") == "job":
        raise BrowserChildProtocolError("duplicate_job", "second job is not allowed")
    unknown = keys - _VALID_COMMAND_KEYS
    if unknown:
        raise BrowserChildProtocolError("unknown_key", f"unknown key: {sorted(unknown)[0]}")
    missing = _VALID_COMMAND_KEYS - keys
    if missing:
        raise BrowserChildProtocolError("missing_key", f"missing key: {sorted(missing)[0]}")
    version = obj["version"]
    if not _is_strict_int(version) or version != PROTOCOL_VERSION:
        raise BrowserChildProtocolError("unknown_version", "unsupported protocol version")
    if obj["type"] != "command":
        raise BrowserChildProtocolError("invalid_field", "expected command message")
    goal_id = obj["goal_id"]
    if not isinstance(goal_id, str) or goal_id != expected_goal_id:
        raise BrowserChildProtocolError("goal_id_mismatch", "command goal_id does not match job")
    command = obj["command"]
    if not isinstance(command, str) or command not in _VALID_COMMANDS:
        raise BrowserChildProtocolError("invalid_field", "unknown command")
    return command


FactExtractor = Callable[
    [Mapping[str, BrowserReader], BrowserSearchResult, Sequence[BrowserFactSpec], str],
    Sequence[BrowserChildFact],
]


@dataclass(frozen=True)
class BrowserChildProfile:
    """Trusted site profile + reader bundle registered in code for one origin."""

    profile_id: str
    site_profile: SiteProfile
    policy_profile: PolicyProfile
    checks: tuple[Check, ...]
    readers_factory: Callable[[], Mapping[str, BrowserReader]]
    extract_facts: FactExtractor
    query_role: str = "textbox"
    query_label: str = "Search catalog"
    search_role: str = "button"
    search_label: str = "Search"
    start_path: str = "/"
    headless: bool = True
    deadline_ms: int = DEFAULT_DEADLINE_MS


class BrowserChildRegistry:
    """Closed in-code registry mapping exact normalized origins to trusted profiles."""

    def __init__(self) -> None:
        self._by_origin: dict[str, BrowserChildProfile] = {}

    def register(self, origin: str, profile: BrowserChildProfile) -> None:
        norm = normalize_origin(origin)
        if norm is None:
            raise ValueError(f"invalid origin for registration: {origin!r}")
        if not isinstance(profile, BrowserChildProfile):
            raise TypeError("profile must be a BrowserChildProfile")
        self._by_origin[norm] = profile

    def lookup(self, origin: str) -> BrowserChildProfile | None:
        norm = normalize_origin(origin)
        if norm is None:
            return None
        return self._by_origin.get(norm)

    def origins(self) -> tuple[str, ...]:
        return tuple(sorted(self._by_origin.keys()))


# Product ships with NO registered test fixture origins.
# Tests construct their own BrowserChildRegistry and pass it to run_stdio/run_browser_child.
DEFAULT_BROWSER_CHILD_REGISTRY = BrowserChildRegistry()


def _validate_extracted_facts(
    raw_facts: Sequence[BrowserChildFact],
    wanted: Sequence[BrowserFactSpec],
) -> list[dict[str, Any]]:
    wanted_by_name = {spec.name: spec.type for spec in wanted}
    validated: list[dict[str, Any]] = []
    seen: set[str] = set()
    for fact in raw_facts:
        expected_type = wanted_by_name.get(fact.name)
        if expected_type is None or fact.type != expected_type or fact.name in seen:
            continue
        value = fact.value.strip()
        if not value or _has_control_chars(value):
            continue
        if fact.type == "short_text":
            if len(value) > 200 or len(value.encode("utf-8")) > MAX_FACT_VALUE_BYTES:
                continue
        elif fact.type == "number":
            if len(value) > 40 or not _SAFE_NUMBER_RE.fullmatch(value):
                continue
        elif fact.type == "date":
            if len(value) > 32 or not _SAFE_DATE_RE.fullmatch(value):
                continue
        elif fact.type == "url":
            if len(value) > 512 or (
                normalize_origin(value) is None
                and not (
                    value.startswith(("http://", "https://"))
                    and "?" not in value
                    and "#" not in value
                )
            ):
                continue
        else:
            continue
        if not isinstance(fact.check_id, str) or not fact.check_id.strip():
            continue
        if not isinstance(fact.evidence_ref, str) or not _SAFE_EVIDENCE_RE.fullmatch(
            fact.evidence_ref.strip()
        ):
            continue
        if not _is_strict_int(fact.observed_ns) or fact.observed_ns < 0:
            continue
        seen.add(fact.name)
        validated.append(
            {
                "name": fact.name,
                "type": fact.type,
                "value": value,
                "source": _sanitize_source(fact.source),
                "check_id": fact.check_id.strip(),
                "evidence_ref": fact.evidence_ref.strip(),
                "observed_ns": fact.observed_ns,
            }
        )
    return validated


class _ProtocolWriter:
    """Thread-safe JSON-lines emitter guaranteeing at most one ``finished`` event."""

    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream
        self._lock = threading.Lock()
        self._finished = False

    @property
    def finished(self) -> bool:
        with self._lock:
            return self._finished

    def emit(self, payload: Mapping[str, Any]) -> bool:
        with self._lock:
            if self._finished:
                return False
            is_finished = payload.get("type") == "finished"
            if is_finished:
                self._finished = True
            line = (
                json.dumps(payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
                + "\n"
            ).encode("utf-8")
            with contextlib.suppress(BrokenPipeError, OSError, ValueError):
                self._stream.write(line)
                self._stream.flush()
            return True

    def emit_finished(
        self,
        *,
        goal_id: str,
        status: str,
        error_code: str | None,
        profile_clean: bool,
        facts: list[dict[str, Any]],
    ) -> bool:
        if status not in ("verified", "failed", "cancelled", "blocked"):
            status = "failed"
        safe_facts = facts if status == "verified" else []
        return self.emit(
            {
                "version": PROTOCOL_VERSION,
                "type": "finished",
                "goal_id": goal_id,
                "status": status,
                "error_code": _safe_code(error_code) if error_code is not None else None,
                "profile_clean": bool(profile_clean),
                "facts": safe_facts,
            }
        )


def _read_bounded_line(stream: BinaryIO) -> bytes | None:
    """Read one line up to ``MAX_LINE_BYTES + 1`` bytes. Returns ``None`` on EOF."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = stream.readline(MAX_LINE_BYTES + 1 - total)
        if not chunk:
            if total == 0:
                return None
            return b"".join(chunks)
        chunks.append(chunk)
        total += len(chunk)
        if chunk.endswith(b"\n"):
            return b"".join(chunks)
        if total > MAX_LINE_BYTES:
            return b"".join(chunks)


def _make_scope(origin: str) -> Scope:
    return Scope.model_validate(
        {
            "v": 1,
            "id": new_uuid4(),
            "account": "browser-child",
            "roots": [],
            "origins": [origin],
            "windows": [],
            "policy_rev": 1,
        }
    )


WorkerFactory = Callable[
    [BrowserJob, BrowserChildProfile, StopController],
    BrowserSearchWorker,
]


def _default_worker_factory(
    job: BrowserJob,
    profile: BrowserChildProfile,
    parent_controller: StopController,
) -> BrowserSearchWorker:
    spec = BrowserSearchSpec(
        label=f"browser-{job.goal_id}",
        scope=_make_scope(job.origin),
        query=job.query,
        checks=profile.checks,
        start_path=profile.start_path,
        query_role=profile.query_role,
        query_label=profile.query_label,
        search_role=profile.search_role,
        search_label=profile.search_label,
        site_profile=profile.site_profile,
        policy_profile=profile.policy_profile,
        readers_factory=profile.readers_factory,
        headless=profile.headless,
        deadline_ms=profile.deadline_ms,
    )
    return BrowserSearchWorker(
        spec,
        parent_controller=parent_controller,
        cleanup_timeout_s=DEFAULT_CLEANUP_TIMEOUT_S,
    )


async def run_browser_child(
    *,
    stdin: BinaryIO,
    stdout: BinaryIO,
    registry: BrowserChildRegistry = DEFAULT_BROWSER_CHILD_REGISTRY,
    worker_factory: WorkerFactory = _default_worker_factory,
) -> int:
    """Run one complete browser-child session over binary *stdin*/*stdout*."""
    writer = _ProtocolWriter(stdout)
    first_line = await asyncio.to_thread(_read_bounded_line, stdin)
    if first_line is None:
        writer.emit_finished(
            goal_id="a",
            status="cancelled",
            error_code="eof",
            profile_clean=True,
            facts=[],
        )
        return 1

    try:
        job = parse_job(first_line)
    except BrowserChildProtocolError as exc:
        writer.emit_finished(
            goal_id="a",
            status="failed",
            error_code=exc.code,
            profile_clean=True,
            facts=[],
        )
        return 2

    profile = registry.lookup(job.origin)
    if profile is None:
        writer.emit_finished(
            goal_id=job.goal_id,
            status="failed",
            error_code="unregistered_origin",
            profile_clean=True,
            facts=[],
        )
        return 3

    parent_controller = StopController()
    worker: BrowserSearchWorker | None = None
    protocol_error_code: list[str | None] = [None]
    stop_event = threading.Event()
    cleanup_done = False
    profile_clean = True

    def command_reader() -> None:
        while not stop_event.is_set() and not writer.finished:
            raw = _read_bounded_line(stdin)
            if raw is None:
                # EOF on stdin means stop.
                if not parent_controller.stopped:
                    parent_controller.trip(StopReason.OPERATOR)
                return
            try:
                cmd = parse_command(raw, expected_goal_id=job.goal_id)
            except BrowserChildProtocolError as exc:
                protocol_error_code[0] = exc.code
                parent_controller.trip(StopReason.OPERATOR)
                return
            if cmd == "stop":
                parent_controller.trip(StopReason.OPERATOR)
                return
            if cmd == "pause":
                if worker is not None and worker.pause():
                    writer.emit(
                        {
                            "version": PROTOCOL_VERSION,
                            "type": "paused",
                            "goal_id": job.goal_id,
                        }
                    )
                else:
                    writer.emit(
                        {
                            "version": PROTOCOL_VERSION,
                            "type": "waiting",
                            "goal_id": job.goal_id,
                            "reason": "pause_unavailable",
                        }
                    )
            elif cmd == "resume" and worker is not None and worker.resume():
                writer.emit(
                    {
                        "version": PROTOCOL_VERSION,
                        "type": "started",
                        "goal_id": job.goal_id,
                    }
                )

    reader_thread = threading.Thread(
        target=command_reader,
        name=f"browser-child-stdin-{job.goal_id}",
        daemon=True,
    )

    try:
        worker = worker_factory(job, profile, parent_controller)
        reader_thread.start()
        writer.emit(
            {
                "version": PROTOCOL_VERSION,
                "type": "started",
                "goal_id": job.goal_id,
            }
        )
        result = await worker.run()
        profile_clean = bool(worker.profile_clean)
        cleanup_done = True

        if protocol_error_code[0] is not None:
            writer.emit_finished(
                goal_id=job.goal_id,
                status="failed",
                error_code=protocol_error_code[0],
                profile_clean=profile_clean,
                facts=[],
            )
            return 2

        if result.status == "CANCELLED":
            writer.emit_finished(
                goal_id=job.goal_id,
                status="cancelled",
                error_code=result.error_code or "cancelled",
                profile_clean=profile_clean,
                facts=[],
            )
            return 0

        if result.status == "BLOCKED":
            writer.emit_finished(
                goal_id=job.goal_id,
                status="blocked",
                error_code=result.error_code or "blocked",
                profile_clean=profile_clean,
                facts=[],
            )
            return 0

        if result.status != "VERIFIED":
            writer.emit_finished(
                goal_id=job.goal_id,
                status="failed",
                error_code=result.error_code or "failed",
                profile_clean=profile_clean,
                facts=[],
            )
            return 0

        # Require every verdict from the trusted reader to pass with evidence.
        if not result.verdicts or any(
            v.state != VerdictState.PASS or not v.check_id or not v.evidence_ref
            for v in result.verdicts
        ):
            writer.emit_finished(
                goal_id=job.goal_id,
                status="failed",
                error_code="missing_verdict",
                profile_clean=profile_clean,
                facts=[],
            )
            return 0

        extracted = profile.extract_facts(worker.readers, result, job.facts, job.origin)
        validated_facts = _validate_extracted_facts(extracted, job.facts)
        wanted_names = {spec.name for spec in job.facts}
        got_names = {f["name"] for f in validated_facts}
        if not wanted_names.issubset(got_names):
            writer.emit_finished(
                goal_id=job.goal_id,
                status="failed",
                error_code="missing_fact",
                profile_clean=profile_clean,
                facts=[],
            )
            return 0

        writer.emit_finished(
            goal_id=job.goal_id,
            status="verified",
            error_code=None,
            profile_clean=profile_clean,
            facts=validated_facts,
        )
        return 0
    except asyncio.CancelledError:
        if worker is not None and not cleanup_done:
            with contextlib.suppress(Exception):
                await worker.close()
                profile_clean = bool(worker.profile_clean)
        writer.emit_finished(
            goal_id=job.goal_id,
            status="cancelled",
            error_code="cancelled",
            profile_clean=profile_clean,
            facts=[],
        )
        return 0
    except Exception:
        if worker is not None and not cleanup_done:
            with contextlib.suppress(Exception):
                await worker.close()
                profile_clean = bool(worker.profile_clean)
        writer.emit_finished(
            goal_id=job.goal_id,
            status="failed",
            error_code="helper_error",
            profile_clean=profile_clean,
            facts=[],
        )
        return 1
    finally:
        stop_event.set()
        if worker is not None and not worker.closed:
            with contextlib.suppress(Exception):
                await worker.close()
                profile_clean = bool(worker.profile_clean)
        if not writer.finished:
            writer.emit_finished(
                goal_id=job.goal_id,
                status="failed",
                error_code="unexpected_end",
                profile_clean=profile_clean,
                facts=[],
            )


def run_stdio(
    *,
    registry: BrowserChildRegistry = DEFAULT_BROWSER_CHILD_REGISTRY,
    worker_factory: WorkerFactory = _default_worker_factory,
) -> int:
    """Entry point for running the helper over process stdin/stdout."""
    # Never let Python logging pollute the JSON-lines stdout channel.
    logging.disable(logging.CRITICAL)
    raw_out = os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0)
    # Unbuffered: the reader thread still waits for input when the process exits, and
    # Python aborts at exit when a thread holds the lock of a buffered stdin.
    raw_in = os.fdopen(os.dup(sys.stdin.fileno()), "rb", buffering=0)
    # Redirect stray writes to sys.stdout into devnull.
    devnull_fd = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(devnull_fd, sys.stdout.fileno())
    finally:
        os.close(devnull_fd)
    try:
        return asyncio.run(
            run_browser_child(
                stdin=cast(BinaryIO, raw_in),
                stdout=raw_out,
                registry=registry,
                worker_factory=worker_factory,
            )
        )
    finally:
        with contextlib.suppress(OSError, ValueError):
            raw_out.close()


def main() -> int:
    return run_stdio(registry=DEFAULT_BROWSER_CHILD_REGISTRY)


if __name__ == "__main__":
    raise SystemExit(main())

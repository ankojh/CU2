"""Resumable publish, CI-gate, fast-forward merge, release and revert pipeline.

State machine (persisted in SQLite ``candidates`` table):
    tested -> pushed -> merged -> released -> kept
Side exits:
    ci_failed, held
Regression path:
    released -> regressed -> reverting -> reverted

Safety guarantees:
- Runs under the caller's ``cycle.lock`` and never waits/sleeps for CI.
- Strictly fast-forward pushes only (no ``--force``, no ``+`` refspec anywhere).
- Merges to ``main`` only when the newest push run of ``.github/workflows/ci.yml``
  (latest attempt) for the exact repo and commit SHA has BOTH required jobs
  completed and successful; missing, pending, cancelled, skipped or unreadable
  is never success.
- Requires the candidate to be exactly one commit whose sole parent is the base
  and re-runs the merge gate on the real ``origin/main..sha`` diff just before
  merging (path allowlist/prohibited list, file/line limits, no renames,
  copies, delete+add pairs, case collisions, type changes, mode changes,
  symlinks, submodules or binary files).
- Reads GitHub Actions runs/jobs with ``gh api`` using an argument list, never a shell.
- Respects ``PAUSE_EDITS`` and ``DISABLED`` by stopping all pushes, merges,
  reverts and ``release`` branch moves.
"""

from __future__ import annotations

import ast
import contextlib
import ipaddress
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypeGuard

from .schema import ensure_private_dir, is_sensitive_string, utc_now_iso
from .store import ImprovementStore

__all__ = [
    "DEFAULT_CI_TIMEOUT_S",
    "DEFAULT_EVAL_MIN_SAMPLES",
    "DEFAULT_GH_BIN",
    "DEFAULT_MAX_REBASES",
    "DEFAULT_RELEASE_BRANCH",
    "DEFAULT_RELEASE_LOOKBACK",
    "IN_FLIGHT_STATES",
    "REQUIRED_CI_CHECKS",
    "REQUIRED_CI_WORKFLOW_PATH",
    "CiCheckResult",
    "CiReader",
    "CiRerunner",
    "PublishResult",
    "advance_release_branch",
    "check_merge_gate",
    "detect_installed_releases",
    "enqueue_candidate",
    "evaluate_check_runs",
    "evaluate_workflow_jobs",
    "has_in_flight_candidate",
    "make_gh_ci_reader",
    "make_gh_ci_rerunner",
    "pipeline_summary",
    "select_latest_ci_workflow_run",
    "step_publish_pipeline",
]

REQUIRED_CI_WORKFLOW_PATH = ".github/workflows/ci.yml"
REQUIRED_CI_CHECKS: tuple[str, ...] = (
    "Linux x86-64 CPU (X11 target)",
    "macOS 14+ arm64",
)
DEFAULT_CI_TIMEOUT_S = 3 * 3600.0
DEFAULT_MAX_REBASES = 5
DEFAULT_RELEASE_BRANCH = "release"
DEFAULT_RELEASE_LOOKBACK = 30
DEFAULT_EVAL_MIN_SAMPLES = 10
DEFAULT_GH_BIN = "gh"
DEFAULT_REMOTE_NAME = "origin"
DEFAULT_REMOTE_BRANCH = "main"

IN_FLIGHT_STATES: tuple[str, ...] = ("tested", "pushed", "regressed", "reverting")

_HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX_REV_RE = re.compile(r"^[0-9a-f]{7,40}$")
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,120}$")
_SAFE_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_GITHUB_URL_RE = re.compile(
    r"^(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)"
    r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)
_REBASE_SUFFIX_RE = re.compile(r"-r[0-9]+$")
_ALLOWED_MODES = frozenset({"100644", "100755"})
_SAFE_REASON_RE = re.compile(r"[^A-Za-z0-9_.:,/>=\- ]+")
_HUNK_HEADER_RE = re.compile(
    r"^@@ -(?P<old_start>\d+)(?:,(?P<old_count>\d+))? \+(?P<new_start>\d+)(?:,(?P<new_count>\d+))? @@(?P<ctx>.*)$"
)
_CAMEL_SPLIT_RE = re.compile(r"([a-z0-9])([A-Z])")
_SAFETY_CONTEXT_WINDOW = 10
# Applied after camelCase splitting and replacing '_' with ' '.
_SAFETY_DIFF_RE = re.compile(
    r"\b(?:"
    r"approv(?:e|ed|es|ing|al|als|er|ers)|"
    r"permit(?:s|ted|ting)?|"
    r"gate(?:d|s|keeper)?|"
    r"stop(?:ped|ping|s)?|"
    r"takeover|takeovers|"
    r"permission(?:s|ed)?|"
    r"lease(?:s|d)?|"
    r"keychain|keystore|credential(?:s)?|secret(?:s)?|"
    r"api key|auth token|bearer|"
    r"entitlement(?:s)?|codesign|signing key|"
    r"spend (?:cap|limit|ledger)|budget (?:cap|limit)|"
    r"updater|auto update|allow unverified|"
    r"bypass(?:ed|es|ing)?|"
    r"skip (?:check|gate|verify|auth|permission|approval)|"
    r"taint(?:ed)?|policy surface|deny by default|allow all|"
    r"document guard|input watch|hook deny|hook wait|hook allow|"
    r"owner takeover|fast path auth|fast path verify"
    r")\b",
    re.IGNORECASE,
)
_TEST_WEAKENING_RE = re.compile(
    r"(?:pytest\.mark\.(?:skip|skipif|xfail)|"
    r"pytest\.(?:skip|xfail)\s*\(|"
    r"unittest\.skip|"
    r"@skip\b|@skipif\b|"
    r"\.skipTest\s*\(|"
    r"\bXCTSkip\b|"
    r"\bpytestmark\b|"
    r"^\s*(?:async\s+)?def\s+pytest_)",
    re.MULTILINE,
)
_TEST_CONFIG_HOOK_RE = re.compile(
    r"(?:\bpytestmark\b|^\s*(?:async\s+)?def\s+pytest_)",
    re.MULTILINE,
)
_PY_SCOPE_HEADER_RE = re.compile(r"^\s*(?:async\s+)?(?:def|class)\s+")
_SWIFT_SCOPE_DECL_RE = re.compile(
    r"\b(?:func|init|subscript|class|struct|enum|extension|actor|protocol)\b"
)
_PY_TEST_DEF_RE = re.compile(
    r"^\s*(?:async\s+)?(?:def\s+(test_[A-Za-z0-9_]*)|class\s+(Test[A-Za-z0-9_]*))"
)
_SWIFT_TEST_DEF_RE = re.compile(r"^\s*(?:func\s+(test[A-Za-z0-9_]*))\b")
_ALLOWED_NEW_TEST_PATH_RE = re.compile(r"^tests/(?:[A-Za-z0-9_.-]+/)*test_[A-Za-z0-9_]*\.py$")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
_URL_HOST_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]*://(?:[^/@\s]+@)?([A-Za-z0-9.\[\]:-]+)")
_HOME_PATH_RE = re.compile(
    r"(?:(?:^|[\s'\"=:(])/(?:Users|home)/[A-Za-z0-9._-]+|[A-Za-z]:\\Users\\[A-Za-z0-9._-]+)",
    re.IGNORECASE,
)
_IPV4_RE = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.])")
_IPV6_CANDIDATE_RE = re.compile(r"(?<![A-Fa-f0-9:])([A-Fa-f0-9:]{3,39})(?![A-Fa-f0-9:])")
_PRIVATE_HOST_RE = re.compile(
    r"\b[A-Za-z0-9][A-Za-z0-9-]{0,62}(?:\.[A-Za-z0-9-]{1,63})*"
    r"\.(?:local|lan|home\.arpa|internal|ts\.net|corp|localdomain|home)\b",
    re.IGNORECASE,
)
_AUTHOR_FQDN_RE = re.compile(
    r"\b[A-Za-z0-9][A-Za-z0-9-]{0,62}(?:\.[A-Za-z0-9-]{1,63})*\.[A-Za-z]{2,}\b"
)
_KEY_SECRET_RE = re.compile(
    r"(?:\b(?:sk|pk|rk|ghp|gho|ghu|ghs|github_pat|xox[baprs])[-_][A-Za-z0-9_-]{4,}"
    r"|\bbearer\s+\S+"
    r"|\b(?:akia|asia)[0-9A-Z]{16}\b"
    r"|\bAIza[0-9A-Za-z_-]{20,}"
    r"|-----BEGIN\s+[A-Z0-9 ]*KEY-----)",
    re.IGNORECASE,
)
_CTRL_BIDI_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]"
)
_SYNTHETIC_DOMAINS = frozenset(
    {
        "example.com",
        "example.org",
        "example.net",
        "localhost",
        "noreply.github.com",
        "users.noreply.github.com",
    }
)
_SYNTHETIC_SUFFIXES = (
    ".example",
    ".invalid",
    ".test",
    ".example.com",
    ".example.org",
    ".example.net",
)
_SYNTHETIC_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("0.0.0.0/32"),
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("2001:db8::/32"),
)
_DISALLOWED_FIXTURE_SCOPES = frozenset({"session", "module", "package"})


def _normalize_for_safety_scan(text: str) -> str:
    spaced = _CAMEL_SPLIT_RE.sub(r"\1 \2", text).replace("_", " ")
    return spaced


def _safety_hit(text: str) -> str | None:
    match = _SAFETY_DIFF_RE.search(_normalize_for_safety_scan(text))
    return match.group(0).lower().replace(" ", "_") if match else None


def _strip_line_comment_swift(line: str) -> str:
    idx = line.find("//")
    if idx >= 0:
        return line[:idx]
    return line


def _read_blob_lines(repo: Path, rev: str, rel_path: str) -> list[str] | None:
    if not _HEX_SHA_RE.fullmatch(rev):
        return None
    try:
        proc = _git(repo, "show", f"{rev}:{rel_path}")
    except (subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.splitlines()


def _check_scope_and_window(
    lines: list[str],
    start_line_1based: int,
    count: int,
    rel_path: str,
) -> tuple[bool, str]:
    if not lines:
        return True, "ok"
    n = len(lines)
    idx_lo = max(0, min(n - 1, start_line_1based - 1))
    idx_hi = max(idx_lo, min(n - 1, start_line_1based - 1 + max(0, count - 1)))

    # Conservative surrounding line window.
    win_lo = max(0, idx_lo - _SAFETY_CONTEXT_WINDOW)
    win_hi = min(n - 1, idx_hi + _SAFETY_CONTEXT_WINDOW)
    for i in range(win_lo, win_hi + 1):
        hit = _safety_hit(lines[i])
        if hit:
            return False, _sanitize_reason(f"safety_context:{hit}:{rel_path}")

    # Enclosing function/method/class signature(s).
    lowered = rel_path.lower()
    if lowered.endswith(".py"):
        ast_checked = False
        try:
            tree = ast.parse("\n".join(lines))
        except SyntaxError:
            tree = None
        if tree is not None:
            ast_checked = True
            target_lo = idx_lo + 1
            target_hi = idx_hi + 1
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    end_lineno = getattr(node, "end_lineno", node.lineno) or node.lineno
                    if node.lineno <= target_hi and end_lineno >= target_lo:
                        hit = _safety_hit(node.name)
                        if hit:
                            return False, _sanitize_reason(f"safety_scope:{hit}:{rel_path}")
                        # Also scan the full signature header (for wrapped signatures).
                        sig_end = node.body[0].lineno - 1 if node.body else node.lineno
                        for sig_line_idx in range(
                            node.lineno - 1, min(n, max(node.lineno, sig_end))
                        ):
                            hit = _safety_hit(lines[sig_line_idx])
                            if hit:
                                return False, _sanitize_reason(f"safety_scope:{hit}:{rel_path}")
        if not ast_checked:
            cur_indent: int | None = None
            for i in range(idx_lo, -1, -1):
                raw = lines[i]
                stripped = raw.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                indent = len(raw) - len(raw.lstrip(" \t"))
                if _PY_SCOPE_HEADER_RE.match(raw):
                    if cur_indent is None or indent <= cur_indent:
                        cur_indent = indent
                        hit = _safety_hit(raw)
                        if hit:
                            return False, _sanitize_reason(f"safety_scope:{hit}:{rel_path}")
                        if indent == 0:
                            break
                elif cur_indent is None:
                    cur_indent = indent
    elif lowered.endswith(".swift"):
        depth = 0
        min_depth = 0
        for i in range(idx_lo, -1, -1):
            code = _strip_line_comment_swift(lines[i])
            opens = code.count("{")
            closes = code.count("}")
            depth += closes - opens
            if depth < min_depth:
                min_depth = depth
                # Walk back up to 20 lines to capture wrapped multi-line signatures.
                header_lines = [lines[i]]
                found_decl = bool(_SWIFT_SCOPE_DECL_RE.search(code))
                if not found_decl:
                    for j in range(i - 1, max(-1, i - 21), -1):
                        prev_code = _strip_line_comment_swift(lines[j])
                        header_lines.append(lines[j])
                        if _SWIFT_SCOPE_DECL_RE.search(prev_code):
                            break
                        if "}" in prev_code or ";" in prev_code:
                            break
                for hl in header_lines:
                    hit = _safety_hit(hl)
                    if hit:
                        return False, _sanitize_reason(f"safety_scope:{hit}:{rel_path}")
    return True, "ok"


def _is_synthetic_host(host: str) -> bool:
    h = host.strip().lower().strip("[]").rstrip(".")
    if not h:
        return False
    if h in _SYNTHETIC_DOMAINS or any(h.endswith(suf) for suf in _SYNTHETIC_SUFFIXES):
        return True
    try:
        addr = ipaddress.ip_address(h)
    except ValueError:
        return False
    return any(addr in net for net in _SYNTHETIC_NETS)


def _is_synthetic_ip(raw: str) -> bool:
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return True  # Not an IP address
    return any(addr in net for net in _SYNTHETIC_NETS)


def _privacy_hit(
    text: str, *, allow_synthetic: bool = True, check_fqdn: bool = False
) -> str | None:
    if _CTRL_BIDI_RE.search(text):
        return "control_or_bidi"
    if _KEY_SECRET_RE.search(text):
        return "secret_or_key"
    if _HOME_PATH_RE.search(text):
        return "home_path"
    for m in _EMAIL_RE.finditer(text):
        domain = m.group(1)
        if not (allow_synthetic and _is_synthetic_host(domain)):
            return "email"
    for m in _URL_HOST_RE.finditer(text):
        host = m.group(1)
        if ":" in host and not host.startswith("["):
            host = host.split(":", 1)[0]
        if not (allow_synthetic and _is_synthetic_host(host)):
            return "url"
    for m in _IPV4_RE.finditer(text):
        cand = m.group(1)
        try:
            addr = ipaddress.IPv4Address(cand)
        except ValueError:
            continue
        if not (allow_synthetic and any(addr in net for net in _SYNTHETIC_NETS)):
            return "ip_address"
    for m in _IPV6_CANDIDATE_RE.finditer(text):
        cand = m.group(1)
        if cand.count(":") < 2:
            continue
        try:
            addr6 = ipaddress.IPv6Address(cand)
        except ValueError:
            continue
        if not (allow_synthetic and any(addr6 in net for net in _SYNTHETIC_NETS)):
            return "ip_address"
    for m in _PRIVATE_HOST_RE.finditer(text):
        host = m.group(0)
        if not (allow_synthetic and _is_synthetic_host(host)):
            return "hostname"
    if check_fqdn:
        for m in _AUTHOR_FQDN_RE.finditer(text):
            token = m.group(0)
            if not (allow_synthetic and _is_synthetic_host(token)):
                return "hostname"
    return None


def _check_commit_messages_sanitized(
    repo: Path,
    base_sha: str,
    candidate_sha: str,
) -> tuple[bool, str]:
    try:
        proc = _git(repo, "log", "--format=%B%x00", f"{base_sha}..{candidate_sha}")
    except (subprocess.TimeoutExpired, OSError):
        return False, "commit_log_failed"
    if proc.returncode != 0:
        return False, "commit_log_failed"
    for msg in proc.stdout.split("\x00"):
        for line in msg.splitlines():
            if not line.strip():
                continue
            if is_sensitive_string(line) or _privacy_hit(line, allow_synthetic=False):
                return False, "sensitive_commit_message"

    # Also scan author and committer names/emails (synthetic emails allowed).
    try:
        meta_proc = _git(
            repo,
            "log",
            "--format=%an%x1f%ae%x1f%cn%x1f%ce%x00",
            f"{base_sha}..{candidate_sha}",
        )
    except (subprocess.TimeoutExpired, OSError):
        return False, "commit_meta_failed"
    if meta_proc.returncode != 0:
        return False, "commit_meta_failed"
    for rec in meta_proc.stdout.split("\x00"):
        if not rec.strip():
            continue
        fields = rec.split("\x1f")
        if len(fields) != 4:
            return False, "commit_meta_malformed"
        author_name, author_email, committer_name, committer_email = fields
        for name in (author_name, committer_name):
            if _privacy_hit(name, allow_synthetic=True, check_fqdn=True):
                return False, "sensitive_commit_author"
        for email in (author_email, committer_email):
            if _privacy_hit(email, allow_synthetic=True):
                return False, "sensitive_commit_author"
            em = _EMAIL_RE.search(email)
            if em and not _is_synthetic_host(em.group(1)):
                return False, "sensitive_commit_author"
    return True, "ok"


def _check_requested_file_privacy(
    repo: Path,
    base_sha: str,
    candidate_sha: str,
    rel_path: str,
) -> tuple[bool, str]:
    hit = _privacy_hit(rel_path, allow_synthetic=True)
    if hit:
        return False, _sanitize_reason(f"sensitive_file_path:{hit}:{rel_path}")
    try:
        diff_proc = _git(
            repo,
            "diff",
            "--no-renames",
            "--no-color",
            "-U0",
            base_sha,
            candidate_sha,
            "--",
            rel_path,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False, "privacy_diff_failed"
    if diff_proc.returncode != 0:
        return False, "privacy_diff_failed"
    for line in diff_proc.stdout.splitlines():
        if line.startswith(("+++ ", "--- ", "@@")):
            continue
        if line.startswith("+"):
            line_hit = _privacy_hit(line[1:], allow_synthetic=True)
            if line_hit:
                return False, _sanitize_reason(f"sensitive_added_line:{line_hit}:{rel_path}")
    return True, "ok"


def _collect_test_names(lines: list[str], rel_path: str) -> set[str]:
    names: set[str] = set()
    lowered = rel_path.lower()
    if lowered.endswith(".py"):
        for raw in lines:
            m = _PY_TEST_DEF_RE.match(raw)
            if m:
                names.add(m.group(1) or m.group(2))
    elif lowered.endswith(".swift"):
        for raw in lines:
            m = _SWIFT_TEST_DEF_RE.match(raw)
            if m:
                names.add(m.group(1))
    return names


def _is_literal_expr(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub, ast.Not)):
        return _is_literal_expr(node.operand)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(_is_literal_expr(elt) for elt in node.elts)
    if isinstance(node, ast.Dict):
        return all(
            k is not None and _is_literal_expr(k) and _is_literal_expr(v)
            for k, v in zip(node.keys, node.values, strict=True)
        )
    return False


def _is_docstring_stmt(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def _target_root_name(node: ast.expr) -> str | None:
    cur: ast.expr = node
    while isinstance(cur, (ast.Attribute, ast.Subscript)):
        cur = cur.value
    if isinstance(cur, ast.Name):
        return cur.id
    return None


def _iter_assignment_targets(node: ast.expr) -> list[ast.expr]:
    if isinstance(node, (ast.Tuple, ast.List)):
        out: list[ast.expr] = []
        for elt in node.elts:
            out.extend(_iter_assignment_targets(elt))
        return out
    if isinstance(node, ast.Starred):
        return _iter_assignment_targets(node.value)
    return [node]


def _check_fixture_decorator(dec: ast.expr, rel_path: str) -> tuple[bool, str]:
    target = dec.func if isinstance(dec, ast.Call) else dec
    is_fixture = (isinstance(target, ast.Name) and target.id == "fixture") or (
        isinstance(target, ast.Attribute) and target.attr == "fixture"
    )
    if not is_fixture:
        return True, "ok"
    if isinstance(dec, ast.Call):
        for kw in dec.keywords:
            if kw.arg == "autouse":
                if not (isinstance(kw.value, ast.Constant) and kw.value.value is False):
                    return False, _sanitize_reason(f"test_autouse_fixture:{rel_path}")
            elif kw.arg == "scope" and not (
                isinstance(kw.value, ast.Constant)
                and isinstance(kw.value.value, str)
                and kw.value.value not in _DISALLOWED_FIXTURE_SCOPES
            ):
                return False, _sanitize_reason(f"test_broad_fixture_scope:{rel_path}")
    return True, "ok"


def _is_real_test_body(body: list[ast.stmt]) -> bool:
    stmts = body[1:] if body and _is_docstring_stmt(body[0]) else body
    for stmt in stmts:
        if isinstance(stmt, ast.Pass):
            continue
        if (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and stmt.value.value is Ellipsis
        ):
            continue
        if isinstance(stmt, ast.Return) and stmt.value is None:
            continue
        return True
    return False


def _validate_new_test_ast(source: str, rel_path: str) -> tuple[bool, str]:
    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError:
        return False, _sanitize_reason(f"test_syntax_error:{rel_path}")

    imported_names: set[str] = set()
    has_real_test = False

    def _check_func(
        node: ast.FunctionDef | ast.AsyncFunctionDef, *, in_test_class: bool
    ) -> tuple[bool, str]:
        nonlocal has_real_test
        if node.name.startswith("pytest_"):
            return False, _sanitize_reason(f"test_config_hook:{rel_path}")
        for dec in node.decorator_list:
            ok, reason = _check_fixture_decorator(dec, rel_path)
            if not ok:
                return False, reason
        if (
            node.name.startswith("test_")
            and (in_test_class or node in tree.body)
            and _is_real_test_body(node.body)
        ):
            has_real_test = True
        return True, "ok"

    for idx, stmt in enumerate(tree.body):
        if idx == 0 and _is_docstring_stmt(stmt):
            continue
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                local = alias.asname or alias.name.split(".", 1)[0]
                imported_names.add(local)
            continue
        if isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                if alias.name == "*":
                    return False, _sanitize_reason(f"test_star_import:{rel_path}")
                imported_names.add(alias.asname or alias.name)
            continue
        if isinstance(stmt, ast.Assign):
            if len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name):
                return False, _sanitize_reason(f"test_disallowed_module_stmt:{rel_path}")
            name = stmt.targets[0].id
            if name == "pytestmark":
                return False, _sanitize_reason(f"test_config_hook:{rel_path}")
            if not _is_literal_expr(stmt.value):
                return False, _sanitize_reason(f"test_non_literal_constant:{rel_path}")
            continue
        if isinstance(stmt, ast.AnnAssign):
            if not isinstance(stmt.target, ast.Name) or stmt.value is None:
                return False, _sanitize_reason(f"test_disallowed_module_stmt:{rel_path}")
            if stmt.target.id == "pytestmark":
                return False, _sanitize_reason(f"test_config_hook:{rel_path}")
            if not _is_literal_expr(stmt.value):
                return False, _sanitize_reason(f"test_non_literal_constant:{rel_path}")
            continue
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            ok, reason = _check_func(stmt, in_test_class=False)
            if not ok:
                return False, reason
            continue
        if isinstance(stmt, ast.ClassDef):
            in_test_class = stmt.name.startswith("Test")
            for c_idx, c_stmt in enumerate(stmt.body):
                if c_idx == 0 and _is_docstring_stmt(c_stmt):
                    continue
                if isinstance(c_stmt, ast.Pass):
                    continue
                if isinstance(c_stmt, ast.Assign):
                    if (
                        len(c_stmt.targets) != 1
                        or not isinstance(c_stmt.targets[0], ast.Name)
                        or not _is_literal_expr(c_stmt.value)
                    ):
                        return False, _sanitize_reason(f"test_disallowed_class_stmt:{rel_path}")
                    continue
                if isinstance(c_stmt, ast.AnnAssign):
                    if (
                        not isinstance(c_stmt.target, ast.Name)
                        or c_stmt.value is None
                        or not _is_literal_expr(c_stmt.value)
                    ):
                        return False, _sanitize_reason(f"test_disallowed_class_stmt:{rel_path}")
                    continue
                if isinstance(c_stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    ok, reason = _check_func(c_stmt, in_test_class=in_test_class)
                    if not ok:
                        return False, reason
                    continue
                return False, _sanitize_reason(f"test_disallowed_class_stmt:{rel_path}")
            continue
        return False, _sanitize_reason(f"test_disallowed_module_stmt:{rel_path}")

    # Walk entire AST to block mutations of any imported module/name and nested fixtures/hooks.
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("pytest_"):
                return False, _sanitize_reason(f"test_config_hook:{rel_path}")
            for dec in node.decorator_list:
                ok, reason = _check_fixture_decorator(dec, rel_path)
                if not ok:
                    return False, reason
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                for sub in _iter_assignment_targets(tgt):
                    root = _target_root_name(sub)
                    if root is not None and root in imported_names:
                        return False, _sanitize_reason(f"test_mutates_import:{rel_path}")
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            root = _target_root_name(node.target)
            if root is not None and root in imported_names:
                return False, _sanitize_reason(f"test_mutates_import:{rel_path}")
        elif isinstance(node, ast.Delete):
            for tgt in node.targets:
                root = _target_root_name(tgt)
                if root is not None and root in imported_names:
                    return False, _sanitize_reason(f"test_mutates_import:{rel_path}")
        elif isinstance(node, ast.NamedExpr):
            root = _target_root_name(node.target)
            if root is not None and root in imported_names:
                return False, _sanitize_reason(f"test_mutates_import:{rel_path}")
        elif isinstance(node, ast.Call) and (
            isinstance(node.func, ast.Name) and node.func.id in ("setattr", "delattr") and node.args
        ):
            root = _target_root_name(node.args[0])
            if root is not None and root in imported_names:
                return False, _sanitize_reason(f"test_mutates_import:{rel_path}")

    if not has_real_test:
        return False, _sanitize_reason(f"test_missing_real_test:{rel_path}")
    return True, "ok"


def _check_test_diff_additions(
    repo: Path,
    base_sha: str,
    candidate_sha: str,
    rel_path: str,
    status: str,
) -> tuple[bool, str]:
    del base_sha  # Only brand-new test files are allowed for requested code.
    if status != "A":
        return False, _sanitize_reason(f"test_file_not_new:{status}:{rel_path}")
    if _ALLOWED_NEW_TEST_PATH_RE.fullmatch(rel_path) is None:
        return False, _sanitize_reason(f"test_file_invalid_path:{rel_path}")
    new_lines = _read_blob_lines(repo, candidate_sha, rel_path)
    if new_lines is None:
        return False, _sanitize_reason(f"test_blob_unreadable:{rel_path}")
    source = "\n".join(new_lines)
    if _TEST_CONFIG_HOOK_RE.search(source):
        return False, _sanitize_reason(f"test_config_hook:{rel_path}")
    return _validate_new_test_ast(source, rel_path)


def _check_requested_diff_safety(
    repo: Path,
    base_sha: str,
    candidate_sha: str,
    rel_path: str,
    status: str = "M",
) -> tuple[bool, str]:
    if status not in ("A", "M", "D"):
        return False, _sanitize_reason(f"safety_unsupported_status:{status}:{rel_path}")
    try:
        diff_proc = _git(
            repo,
            "diff",
            "--no-renames",
            "--no-color",
            "-U0",
            base_sha,
            candidate_sha,
            "--",
            rel_path,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False, "safety_diff_failed"
    if diff_proc.returncode != 0:
        return False, "safety_diff_failed"

    old_lines: list[str] | None = None
    new_lines: list[str] | None = None
    if status != "A":
        old_lines = _read_blob_lines(repo, base_sha, rel_path)
        if old_lines is None:
            return False, _sanitize_reason(f"safety_old_blob_unreadable:{rel_path}")
    if status != "D":
        new_lines = _read_blob_lines(repo, candidate_sha, rel_path)
        if new_lines is None:
            return False, _sanitize_reason(f"safety_new_blob_unreadable:{rel_path}")

    for line in diff_proc.stdout.splitlines():
        if line.startswith("+++ ") or line.startswith("--- "):
            continue
        if line.startswith("@@"):
            m = _HUNK_HEADER_RE.match(line)
            if not m:
                return False, _sanitize_reason(f"safety_hunk_unparseable:{rel_path}")
            ctx = m.group("ctx")
            if ctx:
                hit = _safety_hit(ctx)
                if hit:
                    return False, _sanitize_reason(f"safety_hunk:{hit}:{rel_path}")
            old_start = int(m.group("old_start"))
            old_count = int(m.group("old_count")) if m.group("old_count") is not None else 1
            new_start = int(m.group("new_start"))
            new_count = int(m.group("new_count")) if m.group("new_count") is not None else 1
            if old_lines is not None:
                ok, reason = _check_scope_and_window(old_lines, old_start, old_count, rel_path)
                if not ok:
                    return False, reason
            if new_lines is not None:
                ok, reason = _check_scope_and_window(new_lines, new_start, new_count, rel_path)
                if not ok:
                    return False, reason
            continue
        if line.startswith(("+", "-")):
            hit = _safety_hit(line[1:])
            if hit:
                return False, _sanitize_reason(f"safety_diff:{hit}:{rel_path}")
    return True, "ok"


@dataclass(frozen=True)
class CiCheckResult:
    """Normalized CI outcome for one exact commit SHA."""

    state: str  # "success" | "failed" | "pending" | "missing" | "unreadable"
    detail: str
    checks: dict[str, str] = field(default_factory=dict)
    run_id: int | None = None
    run_attempt: int | None = None
    conclusion: str | None = None


CiReader = Callable[[str], CiCheckResult]
CiRerunner = Callable[[str, int], bool]


@dataclass(frozen=True)
class PublishResult:
    """Summary of one non-blocking publish pipeline step."""

    status: str
    candidate_id: int | None = None
    candidate_state: str | None = None
    branch_name: str | None = None
    candidate_sha: str | None = None
    release_status: str = "skipped"
    release_sha: str | None = None
    detail: str | None = None


def _sanitize_reason(reason: str, *, limit: int = 200) -> str:
    cleaned = _SAFE_REASON_RE.sub("_", reason.replace("://", "_"))
    return cleaned.strip()[:limit] or "unknown"


def _is_safe_repo_slug(slug: str | None) -> TypeGuard[str]:
    if not slug or _SAFE_REPO_SLUG_RE.fullmatch(slug) is None:
        return False
    owner, repo = slug.split("/", 1)
    return owner not in (".", "..") and repo not in (".", "..")


def _is_safe_branch_name(name: str) -> bool:
    return (
        bool(name)
        and _SAFE_REF_RE.fullmatch(name) is not None
        and ".." not in name
        and not name.startswith("-")
        and not name.endswith(".lock")
        and not name.endswith("/")
        and "+" not in name
        and "//" not in name
    )


def _is_safe_flag(value: str | None) -> bool:
    return bool(
        value
        and "/" not in value
        and ":" not in value
        and " " not in value
        and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", value) is not None
    )


def _row_feature_flag(row: Any) -> str | None:
    keys = set(row.keys())
    if "feature_flag" in keys and row["feature_flag"]:
        flag = str(row["feature_flag"])
        if _is_safe_flag(flag):
            return flag
    notes = row["notes"] if "notes" in keys else None
    if notes is not None:
        raw = str(notes)
        if _is_safe_flag(raw):
            return raw
    return None


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _git_env(*, identity: bool = False) -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    if identity:
        env.setdefault("GIT_AUTHOR_NAME", "CU2 Improvement Loop")
        env.setdefault("GIT_AUTHOR_EMAIL", "improvement@local.invalid")
        env.setdefault("GIT_COMMITTER_NAME", "CU2 Improvement Loop")
        env.setdefault("GIT_COMMITTER_EMAIL", "improvement@local.invalid")
    return env


def _git(
    repo: Path,
    *args: str,
    timeout: float = 30.0,
    identity: bool = False,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        timeout=timeout,
        env=_git_env(identity=identity),
        check=False,
    )
    stdout = proc.stdout.decode("utf-8")
    stderr = proc.stderr.decode("utf-8", errors="replace")
    return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)


def _git_bytes(
    repo: Path,
    *args: str,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        timeout=timeout,
        env=_git_env(),
        check=False,
    )


def _halt_status(store: ImprovementStore, state_dir: Path | None) -> str | None:
    if store.is_disabled():
        return "disabled"
    if state_dir is not None and (state_dir / "PAUSE_EDITS").exists():
        return "paused"
    return None


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    if not _HEX_REV_RE.fullmatch(ancestor) or not _HEX_REV_RE.fullmatch(descendant):
        return False
    try:
        proc = _git(repo, "merge-base", "--is-ancestor", ancestor, descendant)
    except (subprocess.TimeoutExpired, OSError):
        return False
    return proc.returncode == 0


def _commit_exists(repo: Path, sha: str) -> bool:
    if not _HEX_REV_RE.fullmatch(sha):
        return False
    try:
        proc = _git(repo, "cat-file", "-e", f"{sha}^{{commit}}")
    except (subprocess.TimeoutExpired, OSError):
        return False
    return proc.returncode == 0


def _resolve_remote_ref(repo: Path, remote_name: str, branch: str) -> tuple[bool, str | None]:
    """Return ``(ok, sha_or_none)`` via ``git ls-remote`` without modifying refs."""
    if not _is_safe_branch_name(branch):
        return False, None
    try:
        proc = _git(repo, "ls-remote", "--heads", "--", remote_name, f"refs/heads/{branch}")
    except (subprocess.TimeoutExpired, OSError):
        return False, None
    if proc.returncode != 0:
        return False, None
    output = proc.stdout.strip()
    if not output:
        return True, None
    first_line = output.splitlines()[0]
    parts = first_line.split()
    if len(parts) < 2 or not _HEX_SHA_RE.fullmatch(parts[0]):
        return False, None
    return True, parts[0]


def _parse_push_porcelain_flag(stdout: str, sha: str, branch: str) -> str | None:
    """Return the single git-push ``--porcelain`` status flag for *sha* -> *branch*."""
    target = f"{sha}:refs/heads/{branch}"
    matched: str | None = None
    for raw_line in stdout.splitlines():
        line = raw_line.rstrip("\r\n")
        parts = line.split("\t", 2)
        if len(parts) < 2:
            continue
        flag, refspec = parts[0], parts[1]
        if refspec == target:
            if matched is not None:
                return None
            matched = flag
    return matched


def _push_fast_forward(
    repo: Path,
    remote_name: str,
    sha: str,
    branch: str,
) -> tuple[bool, str]:
    """Push exact *sha* to ``refs/heads/<branch>`` with no force flags ever.

    Uses ``--porcelain`` to distinguish a push that actually updated the remote
    ref (``"ok"``) from ``"up_to_date"``, ``"push_outcome_unknown"`` and
    ``"push_rejected"``.
    """
    if not _HEX_SHA_RE.fullmatch(sha):
        return False, "invalid_sha"
    if not _is_safe_branch_name(branch):
        return False, "invalid_branch"
    try:
        proc = _git(repo, "push", "--porcelain", "--", remote_name, f"{sha}:refs/heads/{branch}")
    except (subprocess.TimeoutExpired, OSError):
        return False, "push_error"
    flag = _parse_push_porcelain_flag(proc.stdout, sha, branch)
    if proc.returncode == 0:
        if flag in (" ", "*"):
            return True, "ok"
        if flag == "=":
            return True, "up_to_date"
        return True, "push_outcome_unknown"
    stderr = (proc.stderr or "").lower()
    if (
        flag == "!"
        or "non-fast-forward" in stderr
        or "fetch first" in stderr
        or "rejected" in stderr
    ):
        return False, "push_rejected"
    return False, "push_failed"


def _fetch_remote_branch(repo: Path, remote_name: str, branch: str) -> tuple[bool, str | None]:
    if not _is_safe_branch_name(branch):
        return False, None
    try:
        fetch = _git(repo, "fetch", "--no-tags", "--quiet", "--", remote_name, branch)
    except (subprocess.TimeoutExpired, OSError):
        return False, None
    if fetch.returncode != 0:
        return False, None
    rev = _git(repo, "rev-parse", f"{remote_name}/{branch}")
    if rev.returncode != 0:
        return False, None
    sha = rev.stdout.strip()
    return (_HEX_SHA_RE.fullmatch(sha) is not None), (sha if _HEX_SHA_RE.fullmatch(sha) else None)


def _infer_github_repo(repo_clone: Path | None) -> str | None:
    if repo_clone is None or not (repo_clone / ".git").exists():
        return None
    try:
        proc = _git(repo_clone, "remote", "get-url", DEFAULT_REMOTE_NAME)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None
    match = _GITHUB_URL_RE.fullmatch(proc.stdout.strip())
    if match is None:
        return None
    slug = match.group(1)
    return slug if _is_safe_repo_slug(slug) else None


def _extract_pages(payload: Any) -> list[dict[str, Any]] | None:
    if isinstance(payload, dict):
        return [payload]
    if isinstance(payload, list) and payload and all(isinstance(p, dict) for p in payload):
        return payload
    return None


def _is_pos_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _timestamp_sort_value(value: Any) -> float:
    if not isinstance(value, str):
        return -1.0
    parsed = _parse_iso_utc(value)
    return parsed.timestamp() if parsed is not None else -1.0


def select_latest_ci_workflow_run(
    payload: Any,
    sha: str,
    *,
    expected_repo: str,
    workflow_path: str = REQUIRED_CI_WORKFLOW_PATH,
) -> tuple[int | None, int | None, CiCheckResult | None]:
    """Select the newest push workflow run (latest attempt) for exact repo and SHA.

    Returns ``(run_id, run_attempt, None)`` only when the selected run is
    ``completed`` with conclusion ``success``; otherwise returns
    ``(None, None, CiCheckResult(...))``.
    """
    target_sha = sha.lower()
    if not _HEX_SHA_RE.fullmatch(target_sha):
        return None, None, CiCheckResult("unreadable", "invalid_sha")
    if not _is_safe_repo_slug(expected_repo):
        return None, None, CiCheckResult("unreadable", "missing_github_repo")
    pages = _extract_pages(payload)
    if pages is None:
        return None, None, CiCheckResult("unreadable", "malformed_workflow_runs")

    expected_slug = expected_repo.lower()
    matching: list[dict[str, Any]] = []
    saw_other = False
    for page in pages:
        runs = page.get("workflow_runs")
        if not isinstance(runs, list):
            return None, None, CiCheckResult("unreadable", "missing_workflow_runs_list")
        for run in runs:
            if not isinstance(run, dict):
                return None, None, CiCheckResult("unreadable", "malformed_workflow_run_entry")
            head_sha = run.get("head_sha")
            event = run.get("event")
            path = run.get("path")
            repo_obj = run.get("repository")
            repo_full = repo_obj.get("full_name") if isinstance(repo_obj, dict) else None
            if (
                not isinstance(head_sha, str)
                or head_sha.lower() != target_sha
                or event != "push"
                or path != workflow_path
                or not isinstance(repo_full, str)
                or repo_full.lower() != expected_slug
            ):
                saw_other = True
                continue
            matching.append(run)

    if not matching:
        detail = "wrong_sha_or_missing" if saw_other else "workflow_missing"
        return None, None, CiCheckResult("missing", detail)

    def _run_key(entry: dict[str, Any]) -> tuple[float, int, int, int]:
        created_ts = _timestamp_sort_value(entry.get("created_at"))
        raw_num = entry.get("run_number")
        run_num = raw_num if _is_pos_int(raw_num) else 0
        raw_id = entry.get("id")
        run_id = raw_id if _is_pos_int(raw_id) else 0
        raw_att = entry.get("run_attempt")
        run_att = raw_att if _is_pos_int(raw_att) else 0
        return (created_ts, run_num, run_id, run_att)

    best_key = max(_run_key(r) for r in matching)
    tied = [r for r in matching if _run_key(r) == best_key]
    if len(tied) > 1:
        outcomes = {(str(r.get("status") or ""), str(r.get("conclusion") or "")) for r in tied}
        if len(outcomes) > 1:
            return None, None, CiCheckResult("unreadable", "workflow_ambiguous")

    latest = tied[0]
    run_id = latest.get("id")
    run_attempt = latest.get("run_attempt")
    if not _is_pos_int(run_id) or not _is_pos_int(run_attempt):
        return None, None, CiCheckResult("unreadable", "workflow_missing_id_or_attempt")

    status = latest.get("status")
    conclusion = latest.get("conclusion")
    if status in ("queued", "in_progress", "waiting", "pending", "requested"):
        return None, None, CiCheckResult("pending", "workflow_pending")
    if status == "completed":
        if conclusion == "success":
            return int(run_id), int(run_attempt), None
        return (
            None,
            None,
            CiCheckResult(
                "failed",
                _sanitize_reason(f"workflow_failed:{conclusion or 'failed'}"),
                run_id=int(run_id),
                run_attempt=int(run_attempt),
                conclusion=str(conclusion or ""),
            ),
        )
    return None, None, CiCheckResult("unreadable", "workflow_unreadable")


def evaluate_workflow_jobs(
    payload: Any,
    sha: str,
    *,
    run_id: int,
    run_attempt: int,
    required_checks: Sequence[str] = REQUIRED_CI_CHECKS,
) -> CiCheckResult:
    """Verify both required jobs succeeded for exact SHA, workflow run_id and run_attempt."""
    target_sha = sha.lower()
    if not _HEX_SHA_RE.fullmatch(target_sha):
        return CiCheckResult("unreadable", "invalid_sha")
    if not _is_pos_int(run_id) or not _is_pos_int(run_attempt):
        return CiCheckResult("unreadable", "invalid_run_identity")
    pages = _extract_pages(payload)
    if pages is None:
        return CiCheckResult("unreadable", "malformed_workflow_jobs")

    by_name: dict[str, list[dict[str, Any]]] = {}
    saw_mismatch = False
    for page in pages:
        jobs = page.get("jobs")
        if not isinstance(jobs, list):
            return CiCheckResult("unreadable", "missing_workflow_jobs_list")
        for job in jobs:
            if not isinstance(job, dict):
                return CiCheckResult("unreadable", "malformed_workflow_job_entry")
            head_sha = job.get("head_sha")
            job_run_id = job.get("run_id")
            job_attempt = job.get("run_attempt")
            if (
                not isinstance(head_sha, str)
                or head_sha.lower() != target_sha
                or not _is_pos_int(job_run_id)
                or int(job_run_id) != run_id
                or not _is_pos_int(job_attempt)
                or int(job_attempt) != run_attempt
            ):
                saw_mismatch = True
                continue
            name = job.get("name")
            if not isinstance(name, str) or not name:
                continue
            by_name.setdefault(name, []).append(job)

    checks: dict[str, str] = {}
    failed: list[str] = []
    pending: list[str] = []
    missing: list[str] = []
    unreadable: list[str] = []

    for req_name in required_checks:
        entries = by_name.get(req_name, [])
        if not entries:
            checks[req_name] = "missing"
            missing.append(req_name)
            continue
        if len(entries) > 1:
            outcomes = {
                (str(e.get("status") or ""), str(e.get("conclusion") or "")) for e in entries
            }
            if len(outcomes) > 1:
                checks[req_name] = "unreadable"
                unreadable.append(req_name)
                continue
        entry = entries[0]
        status = entry.get("status")
        conclusion = entry.get("conclusion")
        if status in ("queued", "in_progress", "waiting", "pending", "requested"):
            checks[req_name] = "pending"
            pending.append(req_name)
        elif status == "completed":
            if conclusion == "success":
                checks[req_name] = "success"
            else:
                checks[req_name] = str(conclusion or "failed")
                failed.append(req_name)
        else:
            checks[req_name] = "unreadable"
            unreadable.append(req_name)

    if failed:
        return CiCheckResult("failed", _sanitize_reason(f"jobs_failed:{','.join(failed)}"), checks)
    if unreadable:
        return CiCheckResult(
            "unreadable", _sanitize_reason(f"jobs_unreadable:{','.join(unreadable)}"), checks
        )
    if pending:
        return CiCheckResult(
            "pending", _sanitize_reason(f"jobs_pending:{','.join(pending)}"), checks
        )
    if missing:
        prefix = "wrong_sha_or_missing" if saw_mismatch else "jobs_missing"
        return CiCheckResult("missing", _sanitize_reason(f"{prefix}:{','.join(missing)}"), checks)
    return CiCheckResult("success", "ok", checks)


def evaluate_check_runs(
    payload: Any,
    sha: str,
    *,
    required_checks: Sequence[str] = REQUIRED_CI_CHECKS,
) -> CiCheckResult:
    """Strictly evaluate raw GitHub check-runs JSON for exact commit *sha*.

    Note: check-runs payloads do not carry workflow path, event or repository;
    production gating uses ``make_gh_ci_reader`` with
    ``select_latest_ci_workflow_run`` and ``evaluate_workflow_jobs``.
    """
    target_sha = sha.lower()
    if not _HEX_SHA_RE.fullmatch(target_sha):
        return CiCheckResult("unreadable", "invalid_sha")

    pages = _extract_pages(payload)
    if pages is None:
        return CiCheckResult("unreadable", "malformed_check_runs")

    matching_by_name: dict[str, list[dict[str, Any]]] = {}
    saw_wrong_sha = False
    for page in pages:
        runs = page.get("check_runs")
        if not isinstance(runs, list):
            return CiCheckResult("unreadable", "missing_check_runs_list")
        for run in runs:
            if not isinstance(run, dict):
                return CiCheckResult("unreadable", "malformed_check_run_entry")
            head_sha = run.get("head_sha")
            if not isinstance(head_sha, str) or head_sha.lower() != target_sha:
                saw_wrong_sha = True
                continue
            name = run.get("name")
            if not isinstance(name, str) or not name:
                continue
            matching_by_name.setdefault(name, []).append(run)

    checks: dict[str, str] = {}
    failed: list[str] = []
    pending: list[str] = []
    missing: list[str] = []
    unreadable: list[str] = []

    for req_name in required_checks:
        candidates = matching_by_name.get(req_name, [])
        if not candidates:
            checks[req_name] = "missing"
            missing.append(req_name)
            continue

        def _sort_key(entry: dict[str, Any]) -> tuple[float, int]:
            # Rank by start time and id (never completed_at) so a newer
            # in-progress check is not shadowed by an older green run.
            started = _timestamp_sort_value(entry.get("started_at"))
            raw_id = entry.get("id")
            entry_id = raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else 0
            return (started, entry_id)

        if len(candidates) > 1:
            keys = {_sort_key(c) for c in candidates}
            if len(keys) == 1:
                outcomes = {
                    (str(c.get("status") or ""), str(c.get("conclusion") or "")) for c in candidates
                }
                if len(outcomes) > 1:
                    checks[req_name] = "unreadable"
                    unreadable.append(req_name)
                    continue

        latest = max(candidates, key=_sort_key)
        status = latest.get("status")
        conclusion = latest.get("conclusion")
        if status in ("queued", "in_progress", "waiting", "pending", "requested"):
            checks[req_name] = "pending"
            pending.append(req_name)
        elif status == "completed":
            if conclusion == "success":
                checks[req_name] = "success"
            else:
                checks[req_name] = str(conclusion or "failed")
                failed.append(req_name)
        else:
            checks[req_name] = "unreadable"
            unreadable.append(req_name)

    if failed:
        return CiCheckResult(
            "failed", _sanitize_reason(f"checks_failed:{','.join(failed)}"), checks
        )
    if unreadable:
        return CiCheckResult(
            "unreadable", _sanitize_reason(f"checks_unreadable:{','.join(unreadable)}"), checks
        )
    if pending:
        return CiCheckResult(
            "pending", _sanitize_reason(f"checks_pending:{','.join(pending)}"), checks
        )
    if missing:
        prefix = "wrong_sha_or_missing" if saw_wrong_sha else "checks_missing"
        return CiCheckResult("missing", _sanitize_reason(f"{prefix}:{','.join(missing)}"), checks)
    return CiCheckResult("success", "ok", checks)


def make_gh_ci_reader(
    *,
    gh_bin: str = DEFAULT_GH_BIN,
    github_repo: str | None = None,
    repo_clone: Path | None = None,
    required_checks: Sequence[str] = REQUIRED_CI_CHECKS,
    workflow_path: str = REQUIRED_CI_WORKFLOW_PATH,
    timeout_s: float = 30.0,
) -> CiReader:
    """Build a ``CiReader`` calling ``gh api`` as an argument list (no shell).

    Reads the newest push workflow run of ``workflow_path`` (latest attempt) for
    the exact repository and commit SHA, then verifies both required jobs
    completed with ``success`` for that exact run ID, attempt and SHA.
    """
    slug = github_repo or _infer_github_repo(repo_clone)

    def _gh_api_json(endpoint: str) -> tuple[Any | None, CiCheckResult | None]:
        cmd = [gh_bin, "api", "--paginate", "--slurp", endpoint]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None, CiCheckResult("unreadable", "gh_invocation_failed")
        if proc.returncode != 0 or not proc.stdout.strip():
            return None, CiCheckResult("unreadable", f"gh_exit_{proc.returncode}")
        try:
            return json.loads(proc.stdout), None
        except json.JSONDecodeError:
            return None, CiCheckResult("unreadable", "gh_invalid_json")

    def _read(sha: str) -> CiCheckResult:
        if not _is_safe_repo_slug(slug):
            return CiCheckResult("unreadable", "missing_github_repo")
        target_sha = sha.lower()
        if not _HEX_SHA_RE.fullmatch(target_sha):
            return CiCheckResult("unreadable", "invalid_sha")
        runs_payload, err = _gh_api_json(
            f"repos/{slug}/actions/runs?head_sha={target_sha}&event=push&per_page=100"
        )
        if err is not None:
            return err
        run_id, run_attempt, run_err = select_latest_ci_workflow_run(
            runs_payload,
            target_sha,
            expected_repo=slug,
            workflow_path=workflow_path,
        )
        if run_err is not None or run_id is None or run_attempt is None:
            return run_err or CiCheckResult("unreadable", "workflow_unreadable")
        jobs_payload, j_err = _gh_api_json(
            f"repos/{slug}/actions/runs/{run_id}/attempts/{run_attempt}/jobs?per_page=100"
        )
        if j_err is not None:
            return j_err
        return evaluate_workflow_jobs(
            jobs_payload,
            target_sha,
            run_id=run_id,
            run_attempt=run_attempt,
            required_checks=required_checks,
        )

    return _read


def _ci_rerun_flag_key(sha: str) -> str:
    return f"ci_rerun_{sha.lower()}"


def make_gh_ci_rerunner(
    *,
    gh_bin: str = DEFAULT_GH_BIN,
    github_repo: str | None = None,
    repo_clone: Path | None = None,
    timeout_s: float = 30.0,
) -> CiRerunner:
    """Build a ``CiRerunner`` calling ``gh api`` as an argument list (no shell).

    Requests one re-run of the failed jobs for *run_id* via GitHub Actions REST
    API ``POST repos/{owner}/{repo}/actions/runs/{run_id}/rerun-failed-jobs``.
    GitHub creates ``run_attempt + 1`` and copies the successful jobs into the
    new attempt's ``attempts/{n}/jobs`` listing alongside the re-run jobs.
    """
    slug = github_repo or _infer_github_repo(repo_clone)

    def _rerun(sha: str, run_id: int) -> bool:
        if not _is_safe_repo_slug(slug):
            return False
        if not _HEX_SHA_RE.fullmatch(sha.lower()) or not _is_pos_int(run_id):
            return False
        cmd = [
            gh_bin,
            "api",
            "--method",
            "POST",
            f"repos/{slug}/actions/runs/{run_id}/rerun-failed-jobs",
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return proc.returncode == 0

    return _rerun


def _maybe_rerun_failed_ci(
    store: ImprovementStore,
    *,
    sha: str,
    ci: CiCheckResult,
    state_dir: Path | None,
    ci_rerunner: CiRerunner | None,
) -> bool:
    """Request at most one failed-jobs re-run per SHA on a completed test failure.

    Records the per-SHA flag in ``control_flags`` before invoking
    ``ci_rerunner`` so crashes or repeated cycles cannot request twice.
    """
    if ci_rerunner is None or ci.state != "failed" or ci.conclusion != "failure":
        return False
    target_sha = sha.lower()
    if not _HEX_SHA_RE.fullmatch(target_sha) or not _is_pos_int(ci.run_id):
        return False
    if _halt_status(store, state_dir) is not None:
        return False
    key = _ci_rerun_flag_key(target_sha)
    now_iso = utc_now_iso()
    payload = json.dumps(
        {
            "sha": target_sha,
            "run_id": ci.run_id,
            "run_attempt": ci.run_attempt,
            "requested_at": now_iso,
        },
        separators=(",", ":"),
    )
    with store.transaction() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO control_flags(key, value_json, updated_at) VALUES (?, ?, ?)",
            (key, payload, now_iso),
        )
        if cur.rowcount != 1:
            return False
    try:
        return bool(ci_rerunner(target_sha, ci.run_id))
    except Exception:
        return False


def _effective_limits(
    row: Any,
    *,
    default_prefixes: Sequence[str],
    default_max_files: int,
    default_max_diff_lines: int,
) -> tuple[tuple[str, ...], int, int, bool]:
    keys = set(row.keys())
    prefixes = tuple(default_prefixes)
    if "allowed_prefixes_json" in keys and row["allowed_prefixes_json"]:
        try:
            parsed = json.loads(str(row["allowed_prefixes_json"]))
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list) and parsed and all(isinstance(p, str) and p for p in parsed):
            prefixes = tuple(parsed)
    max_files = default_max_files
    if "max_files" in keys and row["max_files"] is not None:
        max_files = int(row["max_files"])
    max_diff_lines = default_max_diff_lines
    if "max_diff_lines" in keys and row["max_diff_lines"] is not None:
        max_diff_lines = int(row["max_diff_lines"])
    requested_code = bool(row["requested_code"]) if "requested_code" in keys else False
    return prefixes, max_files, max_diff_lines, requested_code


def _is_revert_of_requested(store: ImprovementStore, row: Any) -> bool:
    if str(row["kind"] or "change") != "revert" or row["revert_of_id"] is None:
        return False
    orig = store.conn.execute(
        "SELECT requested_code FROM candidates WHERE id = ?",
        (int(row["revert_of_id"]),),
    ).fetchone()
    return bool(orig and orig["requested_code"])


def check_merge_gate(
    repo: Path,
    base_sha: str,
    candidate_sha: str,
    *,
    allowed_prefixes: Sequence[str] | None = None,
    max_files: int | None = None,
    max_diff_lines: int | None = None,
    requested_code: bool = False,
    allow_test_deletions: bool = False,
) -> tuple[bool, str]:
    try:
        return _check_merge_gate_impl(
            repo,
            base_sha,
            candidate_sha,
            allowed_prefixes=allowed_prefixes,
            max_files=max_files,
            max_diff_lines=max_diff_lines,
            requested_code=requested_code,
            allow_test_deletions=allow_test_deletions,
        )
    except UnicodeDecodeError:
        return False, "non_utf8_output"
    except Exception:
        return False, "unexpected_gate_error"


def _check_merge_gate_impl(
    repo: Path,
    base_sha: str,
    candidate_sha: str,
    *,
    allowed_prefixes: Sequence[str] | None = None,
    max_files: int | None = None,
    max_diff_lines: int | None = None,
    requested_code: bool = False,
    allow_test_deletions: bool = False,
) -> tuple[bool, str]:
    """Validate the real ``base_sha..candidate_sha`` diff before merging.

    Checks:
    - ``base_sha`` is an ancestor of ``candidate_sha`` and ``candidate_sha`` has
      exactly one parent (no merge commits).
    - Non-empty diff with no renames, copies, type changes, mode changes,
      symlinks, submodules or binary files.
    - Every path passes ``check_candidate_paths`` (prohibited paths are always
      blocked even when custom ``allowed_prefixes`` are supplied).
    - File count and total changed line count (added + deleted) stay within limits.
    """
    from .loop import (
        ALLOWED_EDIT_PREFIXES,
        DEFAULT_MAX_DIFF_LINES,
        DEFAULT_MAX_FILES,
        ProposalValidationError,
        check_candidate_paths,
    )

    prefixes = ALLOWED_EDIT_PREFIXES if allowed_prefixes is None else allowed_prefixes
    file_limit = DEFAULT_MAX_FILES if max_files is None else max_files
    line_limit = DEFAULT_MAX_DIFF_LINES if max_diff_lines is None else max_diff_lines

    if not _HEX_SHA_RE.fullmatch(base_sha) or not _HEX_SHA_RE.fullmatch(candidate_sha):
        return False, "invalid_sha"
    if not _commit_exists(repo, base_sha) or not _commit_exists(repo, candidate_sha):
        return False, "missing_commit"
    if not _is_ancestor(repo, base_sha, candidate_sha):
        return False, "not_fast_forward"

    try:
        parents_proc = _git(repo, "rev-list", "--parents", "-n", "1", candidate_sha)
    except (subprocess.TimeoutExpired, OSError):
        return False, "rev_list_failed"
    if parents_proc.returncode != 0:
        return False, "rev_list_failed"
    tokens = parents_proc.stdout.strip().split()
    if len(tokens) != 2 or tokens[0] != candidate_sha:
        return False, f"non_linear_commit:parents={max(0, len(tokens) - 1)}"
    if tokens[1] != base_sha:
        return False, "multiple_commits_from_base"

    try:
        raw_proc = _git_bytes(
            repo,
            "diff-tree",
            "-r",
            "--no-commit-id",
            "--raw",
            "--no-abbrev",
            "-M",
            "-C",
            "-z",
            base_sha,
            candidate_sha,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False, "diff_tree_failed"
    if raw_proc.returncode != 0:
        return False, "diff_tree_failed"

    parts = raw_proc.stdout.split(b"\x00")
    touched: list[str] = []
    file_statuses: dict[str, str] = {}
    idx = 0
    while idx < len(parts):
        entry = parts[idx]
        idx += 1
        if not entry:
            continue
        if not entry.startswith(b":"):
            return False, "malformed_diff_tree"
        header = entry[1:].decode("utf-8").split(" ")
        if len(header) != 5:
            return False, "malformed_diff_header"
        old_mode, new_mode, _old_oid, _new_oid, status = header
        if idx >= len(parts):
            return False, "truncated_diff_tree"
        rel_path = parts[idx].decode("utf-8")
        idx += 1
        if status.startswith(("R", "C")):
            if idx < len(parts):
                idx += 1
            return False, _sanitize_reason(f"rename_or_copy:{status}:{rel_path}")
        if status == "T":
            return False, _sanitize_reason(f"type_change:{rel_path}")
        if status not in ("A", "M", "D"):
            return False, _sanitize_reason(f"unsupported_status:{status}:{rel_path}")
        if "120000" in (old_mode, new_mode):
            return False, _sanitize_reason(f"symlink:{rel_path}")
        if "160000" in (old_mode, new_mode):
            return False, _sanitize_reason(f"submodule:{rel_path}")
        for mode in (old_mode, new_mode):
            if mode != "000000" and mode not in _ALLOWED_MODES:
                return False, _sanitize_reason(f"invalid_mode:{mode}:{rel_path}")
        if old_mode != "000000" and new_mode != "000000" and old_mode != new_mode:
            return False, _sanitize_reason(f"mode_change:{old_mode}->{new_mode}:{rel_path}")
        try:
            safe_path = check_candidate_paths(
                rel_path,
                allowed_prefixes=prefixes,
                allow_test_additions=requested_code or allow_test_deletions,
            )
        except ProposalValidationError as exc:
            return False, _sanitize_reason(f"disallowed_path:{exc}")
        file_statuses[safe_path] = status
        if safe_path not in touched:
            touched.append(safe_path)

    if not touched:
        return False, "empty_diff"
    if any(st == "D" for st in file_statuses.values()) and any(
        st == "A" for st in file_statuses.values()
    ):
        return False, "delete_and_add_pair"
    if len(touched) > file_limit:
        return False, f"too_many_files:{len(touched)}>{file_limit}"

    # Reject any touched path that collides case-insensitively with another path in the tree.
    try:
        tree_proc = _git_bytes(repo, "ls-tree", "-r", "--name-only", "-z", candidate_sha)
    except (subprocess.TimeoutExpired, OSError):
        return False, "ls_tree_failed"
    if tree_proc.returncode != 0:
        return False, "ls_tree_failed"
    seen_casefolded: dict[str, str] = {}
    touched_casefolded = {path.casefold() for path in touched}
    for raw_tree_path in tree_proc.stdout.split(b"\x00"):
        if not raw_tree_path:
            continue
        tree_path = raw_tree_path.decode("utf-8")
        key = tree_path.casefold()
        prior = seen_casefolded.get(key)
        if prior is not None and prior != tree_path:
            if key in touched_casefolded:
                return False, _sanitize_reason(f"case_collision:{tree_path}")
        else:
            seen_casefolded[key] = tree_path

    try:
        numstat_proc = _git_bytes(
            repo,
            "diff",
            "--numstat",
            "--no-renames",
            "-z",
            base_sha,
            candidate_sha,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False, "numstat_failed"
    if numstat_proc.returncode != 0:
        return False, "numstat_failed"

    total_lines = 0
    for item in numstat_proc.stdout.split(b"\x00"):
        if not item:
            continue
        cols = item.split(b"\t", 2)
        if len(cols) != 3:
            return False, "malformed_numstat"
        added_b, deleted_b, path_b = cols
        rel_path = path_b.decode("utf-8")
        if added_b == b"-" or deleted_b == b"-":
            return False, _sanitize_reason(f"binary_file:{rel_path}")
        try:
            total_lines += int(added_b) + int(deleted_b)
        except ValueError:
            return False, "malformed_numstat"

    if total_lines > line_limit:
        return False, f"too_many_lines:{total_lines}>{line_limit}"

    if requested_code:
        if tokens[1] != base_sha:
            return False, "not_single_commit_on_base"
        msg_ok, msg_reason = _check_commit_messages_sanitized(repo, base_sha, candidate_sha)
        if not msg_ok:
            return False, msg_reason
        for rel_path in touched:
            p_ok, p_reason = _check_requested_file_privacy(repo, base_sha, candidate_sha, rel_path)
            if not p_ok:
                return False, p_reason
            if rel_path.lower().startswith("tests/"):
                t_ok, t_reason = _check_test_diff_additions(
                    repo, base_sha, candidate_sha, rel_path, file_statuses[rel_path]
                )
                if not t_ok:
                    return False, t_reason
            else:
                s_ok, s_reason = _check_requested_diff_safety(
                    repo, base_sha, candidate_sha, rel_path, file_statuses[rel_path]
                )
                if not s_ok:
                    return False, s_reason

    return True, "ok"


def _next_branch_name(base_branch: str, rebase_num: int) -> str:
    stem = _REBASE_SUFFIX_RE.sub("", base_branch)
    if not stem.startswith("improvement/"):
        stem = f"improvement/{stem.lstrip('/')}"
    return f"{stem}-r{rebase_num}"


def _unique_local_branch(repo: Path, base_branch: str, start_num: int = 1) -> str:
    num = start_num
    while True:
        candidate = base_branch if num == 0 else _next_branch_name(base_branch, num)
        proc = _git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{candidate}")
        if proc.returncode != 0:
            return candidate
        num += 1


_TRANSIENT_WORKTREE_ERRORS: frozenset[str] = frozenset(
    {"worktree_failed", "rebase_error", "revert_error"}
)


def _clear_leftover_worktree(repo_clone: Path, wt: Path) -> bool:
    """Remove a leftover pipeline worktree directory or symlink and prune metadata."""
    if wt.is_symlink():
        try:
            wt.unlink()
        except OSError:
            return False
    elif wt.exists():
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            _git(repo_clone, "worktree", "remove", "--force", str(wt))
        if wt.exists():
            shutil.rmtree(wt, ignore_errors=True)
        if wt.exists():
            return False
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        _git(repo_clone, "worktree", "prune")
    return True


def _prepare_worktree(repo_clone: Path, wt: Path, ref: str) -> bool:
    """Clear any leftover pipeline worktree at *wt*, prune, and add a detached checkout."""
    if (wt.exists() or wt.is_symlink()) and not _clear_leftover_worktree(repo_clone, wt):
        return False
    try:
        _git(repo_clone, "worktree", "prune")
        add = _git(repo_clone, "worktree", "add", "--detach", str(wt), ref)
    except (subprocess.TimeoutExpired, OSError):
        return False
    return add.returncode == 0


def _rebase_onto_main(
    repo_clone: Path,
    worktrees_dir: Path,
    *,
    candidate_sha: str,
    main_sha: str,
    branch_name: str,
    next_rebase_num: int,
) -> tuple[bool, str | None, str | None, str]:
    """Rebase *candidate_sha* onto *main_sha* in a detached worktree."""
    wt_root = ensure_private_dir(worktrees_dir)
    wt = wt_root / f"wt-pub-{candidate_sha[:8]}-r{next_rebase_num}"
    if not _prepare_worktree(repo_clone, wt, candidate_sha):
        return False, None, None, "worktree_failed"
    try:
        rebase = _git(wt, "rebase", main_sha, timeout=60.0, identity=True)
        if rebase.returncode != 0:
            _git(wt, "rebase", "--abort")
            return False, None, None, "rebase_conflict"
        head = _git(wt, "rev-parse", "HEAD")
        new_sha = head.stdout.strip()
        if head.returncode != 0 or not _HEX_SHA_RE.fullmatch(new_sha):
            return False, None, None, "rebase_rev_parse_failed"
        if new_sha == main_sha:
            return False, None, None, "rebase_empty"
        if not _is_ancestor(repo_clone, main_sha, new_sha):
            return False, None, None, "rebase_not_descendant"
        rb_parents = _git(repo_clone, "rev-list", "--parents", "-n", "1", new_sha)
        p_tokens = rb_parents.stdout.strip().split()
        if rb_parents.returncode != 0 or len(p_tokens) != 2 or p_tokens[0] != new_sha:
            return False, None, None, "rebase_multiple_commits"
        if p_tokens[1] != main_sha:
            return False, None, None, "multiple_commits_from_base"
        new_branch = _unique_local_branch(repo_clone, branch_name, start_num=next_rebase_num)
        mk_br = _git(repo_clone, "branch", new_branch, new_sha)
        if mk_br.returncode != 0:
            return False, None, None, "rebase_branch_failed"
        return True, new_sha, new_branch, "ok"
    except UnicodeDecodeError:
        return False, None, None, "non_utf8_output"
    except (subprocess.TimeoutExpired, OSError):
        return False, None, None, "rebase_error"
    finally:
        _clear_leftover_worktree(repo_clone, wt)


def _create_revert_commit(
    repo_clone: Path,
    worktrees_dir: Path,
    *,
    main_sha: str,
    target_sha: str,
    short_id: str,
) -> tuple[bool, str | None, str | None, str]:
    """Create a public-safe revert commit of *target_sha* on top of *main_sha*."""
    wt_root = ensure_private_dir(worktrees_dir)
    wt = wt_root / f"wt-rev-{short_id}"
    if not _prepare_worktree(repo_clone, wt, main_sha):
        return False, None, None, "worktree_failed"
    try:
        rev = _git(wt, "revert", "--no-commit", target_sha, timeout=60.0, identity=True)
        if rev.returncode != 0:
            _git(wt, "revert", "--abort")
            return False, None, None, "revert_conflict"
        diff_q = _git(wt, "diff", "--cached", "--quiet")
        if diff_q.returncode == 0:
            return False, None, None, "revert_empty"
        commit = _git(
            wt,
            "commit",
            "-m",
            f"revert: {target_sha[:12]} after live regression",
            timeout=30.0,
            identity=True,
        )
        if commit.returncode != 0:
            return False, None, None, "revert_commit_failed"
        head = _git(wt, "rev-parse", "HEAD")
        revert_sha = head.stdout.strip()
        if head.returncode != 0 or not _HEX_SHA_RE.fullmatch(revert_sha):
            return False, None, None, "revert_rev_parse_failed"
        new_branch = _unique_local_branch(repo_clone, f"improvement/revert-{short_id}", start_num=0)
        mk_br = _git(repo_clone, "branch", new_branch, revert_sha)
        if mk_br.returncode != 0:
            return False, None, None, "revert_branch_failed"
        return True, revert_sha, new_branch, "ok"
    except UnicodeDecodeError:
        return False, None, None, "non_utf8_output"
    except (subprocess.TimeoutExpired, OSError):
        return False, None, None, "revert_error"
    finally:
        _clear_leftover_worktree(repo_clone, wt)


def _ensure_commit_present(
    repo_clone: Path,
    remote_name: str,
    branch_name: str | None,
    sha: str,
) -> bool:
    if _commit_exists(repo_clone, sha):
        return True
    if branch_name and _is_safe_branch_name(branch_name):
        _git(repo_clone, "fetch", "--no-tags", "--quiet", "--", remote_name, branch_name)
        if _commit_exists(repo_clone, sha):
            return True
    return False


def _update_candidate(store: ImprovementStore, candidate_id: int, **fields: Any) -> None:
    if not fields:
        return
    fields["updated_at"] = utc_now_iso()
    assignments = ", ".join(f"{col} = ?" for col in fields)
    values = [*fields.values(), candidate_id]
    with store.transaction() as conn:
        conn.execute(f"UPDATE candidates SET {assignments} WHERE id = ?", values)


def _apply_candidate_update(conn: Any, candidate_id: int, fields: dict[str, Any]) -> None:
    assignments = ", ".join(f"{col} = ?" for col in fields)
    values = [*fields.values(), candidate_id]
    conn.execute(f"UPDATE candidates SET {assignments} WHERE id = ?", values)


def _merge_intent_key(candidate_id: int) -> str:
    return f"merge_intent_{candidate_id}"


def _set_merge_intent(
    store: ImprovementStore,
    candidate_id: int,
    candidate_sha: str,
    main_sha: str,
    now_iso: str,
) -> None:
    store.set_flag(
        _merge_intent_key(candidate_id),
        {
            "candidate_id": candidate_id,
            "candidate_sha": candidate_sha,
            "main_sha": main_sha,
            "created_at": now_iso,
            "status": "pending",
        },
    )


def _mark_merge_intent_pushed(
    store: ImprovementStore,
    candidate_id: int,
    candidate_sha: str,
    main_sha: str,
    now_iso: str,
) -> None:
    """Persist durable confirmation that this loop's own push updated ``main``."""
    store.set_flag(
        _merge_intent_key(candidate_id),
        {
            "candidate_id": candidate_id,
            "candidate_sha": candidate_sha,
            "main_sha": main_sha,
            "created_at": now_iso,
            "status": "pushed_updated",
        },
    )


def _has_confirmed_merge_push(
    store: ImprovementStore, candidate_id: int, candidate_sha: str
) -> bool:
    raw = store.get_flag(_merge_intent_key(candidate_id), None)
    return (
        isinstance(raw, dict)
        and raw.get("candidate_id") == candidate_id
        and raw.get("candidate_sha") == candidate_sha
        and raw.get("status") == "pushed_updated"
    )


def _clear_merge_intent(store: ImprovementStore, candidate_id: int) -> None:
    with store.transaction() as conn:
        conn.execute("DELETE FROM control_flags WHERE key = ?", (_merge_intent_key(candidate_id),))


def _hold_candidate(
    store: ImprovementStore,
    row: Any,
    reason: str,
    *,
    state: str = "held",
    cooldown_until: str | None = None,
    ci_status: str | None = None,
) -> None:
    safe_reason = _sanitize_reason(reason)
    now_iso = utc_now_iso()
    updates: dict[str, Any] = {"state": state, "hold_reason": safe_reason, "updated_at": now_iso}
    if cooldown_until is not None and not row["cooldown_until"]:
        updates["cooldown_until"] = cooldown_until
    if ci_status is not None:
        updates["ci_status"] = ci_status
    is_revert = str(row["kind"] or "change") == "revert" and row["revert_of_id"] is not None
    with store.transaction() as conn:
        _apply_candidate_update(conn, int(row["id"]), updates)
        conn.execute(
            "DELETE FROM control_flags WHERE key = ?", (_merge_intent_key(int(row["id"])),)
        )
        if is_revert:
            _apply_candidate_update(
                conn,
                int(row["revert_of_id"]),
                {
                    "state": "held",
                    "hold_reason": _sanitize_reason(f"revert_{state}:{safe_reason}"),
                    "updated_at": now_iso,
                },
            )


def _mark_merged(store: ImprovementStore, row: Any, merged_sha: str, now_iso: str) -> None:
    stamp = utc_now_iso()
    is_revert = str(row["kind"] or "change") == "revert" and row["revert_of_id"] is not None
    with store.transaction() as conn:
        _apply_candidate_update(
            conn,
            int(row["id"]),
            {
                "state": "merged",
                "merged_sha": merged_sha,
                "merged_at": now_iso,
                "ci_status": "success",
                "hold_reason": None,
                "revert_cmd": f"git revert {merged_sha}",
                "updated_at": stamp,
            },
        )
        conn.execute(
            "DELETE FROM control_flags WHERE key = ?", (_merge_intent_key(int(row["id"])),)
        )
        if is_revert:
            _apply_candidate_update(
                conn,
                int(row["revert_of_id"]),
                {
                    "state": "reverted",
                    "hold_reason": None,
                    "revert_cmd": f"git revert {merged_sha}",
                    "updated_at": stamp,
                },
            )


def has_in_flight_candidate(store: ImprovementStore) -> bool:
    """Return True if any candidate is currently moving through the pipeline."""
    placeholders = ",".join("?" for _ in IN_FLIGHT_STATES)
    row = store.conn.execute(
        f"SELECT 1 FROM candidates WHERE state IN ({placeholders}) LIMIT 1",
        IN_FLIGHT_STATES,
    ).fetchone()
    return row is not None


def enqueue_candidate(
    store: ImprovementStore,
    *,
    finding_id: str,
    base_sha: str,
    candidate_sha: str,
    branch_name: str,
    feature_flag: str | None = None,
    allowed_prefixes: Sequence[str] | None = None,
    max_files: int | None = None,
    max_diff_lines: int | None = None,
    changed_files: Sequence[str] = (),
    baseline_host: str | None = None,
    baseline_stage: str | None = None,
    baseline_flow: str | None = None,
    baseline_warm_class: str | None = None,
    baseline_live_p50_ms: float | None = None,
    metric_name: str | None = None,
    baseline_value: float | None = None,
    candidate_value: float | None = None,
    delta_pct: float | None = None,
    sample_count: int = 0,
    notes: str | None = None,
    requested_code: bool = False,
) -> int:
    """Add an existing branch and commit SHA to the publish pipeline (for SI-4).

    Custom ``allowed_prefixes``, ``max_files`` and ``max_diff_lines`` are stored
    on the candidate row and enforced by the merge gate before merging.
    Prohibited paths remain unconditionally blocked by ``check_candidate_paths``.
    """
    import hashlib

    base = base_sha.strip().lower()
    cand = candidate_sha.strip().lower()
    if not _HEX_REV_RE.fullmatch(base):
        raise ValueError(f"invalid base_sha: {base_sha!r}")
    if not _HEX_SHA_RE.fullmatch(cand):
        raise ValueError(f"invalid candidate_sha (40-char hex required): {candidate_sha!r}")
    if not _is_safe_branch_name(branch_name) or not branch_name.startswith("improvement/"):
        raise ValueError(f"branch_name must be a safe 'improvement/*' ref: {branch_name!r}")
    if not finding_id or len(finding_id) > 120:
        raise ValueError("finding_id must be non-empty and <= 120 chars")
    if feature_flag is not None:
        if not _is_safe_flag(feature_flag):
            raise ValueError(f"invalid feature_flag: {feature_flag!r}")
        if feature_flag in store.get_flag("disabled_features", []):
            raise ValueError(f"feature flag is disabled: {feature_flag}")
    prefixes_json: str | None = None
    if allowed_prefixes is not None:
        cleaned = [p for p in allowed_prefixes if isinstance(p, str) and p.strip()]
        if not cleaned or len(cleaned) != len(allowed_prefixes):
            raise ValueError("allowed_prefixes must be a non-empty sequence of non-empty strings")
        prefixes_json = json.dumps(cleaned, separators=(",", ":"))
    if max_files is not None and max_files < 1:
        raise ValueError("max_files must be >= 1")
    if max_diff_lines is not None and max_diff_lines < 1:
        raise ValueError("max_diff_lines must be >= 1")

    existing = store.conn.execute(
        "SELECT id FROM candidates WHERE candidate_sha = ? AND kind = 'change' LIMIT 1",
        (cand,),
    ).fetchone()
    if existing is not None:
        return int(existing["id"])

    dedupe_key = hashlib.sha256(f"{finding_id}|{base}|{cand}".encode()).hexdigest()[:24]
    now_iso = utc_now_iso()
    with store.transaction() as conn:
        cur = conn.execute(
            """
            INSERT INTO candidates(
                dedupe_key, finding_id, state, base_sha, candidate_sha, branch_name,
                metric_name, baseline_value, candidate_value, delta_pct, sample_count,
                changed_files_json, revert_cmd, evidence_kind,
                baseline_host, baseline_stage, baseline_flow, baseline_warm_class,
                baseline_live_p50_ms, notes, feature_flag, kind,
                allowed_prefixes_json, max_files, max_diff_lines, requested_code,
                created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                dedupe_key,
                finding_id,
                "tested",
                base,
                cand,
                branch_name,
                metric_name,
                baseline_value,
                candidate_value,
                delta_pct,
                sample_count,
                json.dumps(list(changed_files), separators=(",", ":")),
                f"git branch -D {branch_name}  # or after merge: git revert {cand}",
                "branch_test",
                baseline_host,
                baseline_stage,
                baseline_flow,
                baseline_warm_class,
                baseline_live_p50_ms,
                notes or feature_flag,
                feature_flag,
                "change",
                prefixes_json,
                max_files,
                max_diff_lines,
                1 if requested_code else 0,
                now_iso,
                now_iso,
            ),
        )
        return int(cur.lastrowid or 0)


def _start_revert_if_needed(
    store: ImprovementStore,
    *,
    repo_clone: Path,
    worktrees_dir: Path,
    main_sha: str,
    state_dir: Path | None = None,
) -> tuple[Any | None, str | None]:
    """Ensure any ``regressed`` change candidate has a revert commit queued."""
    from .loop import (
        ALLOWED_EDIT_PREFIXES,
        DEFAULT_MAX_DIFF_LINES,
        DEFAULT_MAX_FILES,
        _write_disabled_features_file,
    )

    halt = _halt_status(store, state_dir)
    if halt is not None:
        return None, halt

    regressed = store.conn.execute(
        """
        SELECT * FROM candidates
        WHERE state IN ('regressed', 'reverting') AND kind = 'change'
        ORDER BY CASE WHEN state = 'reverting' THEN 0 ELSE 1 END, id ASC LIMIT 1
        """
    ).fetchone()
    if regressed is None:
        return None, None

    orig_id = int(regressed["id"])
    flag = _row_feature_flag(regressed)
    if flag:
        disabled = list(store.get_flag("disabled_features", []))
        if flag not in disabled:
            disabled.append(flag)
            sorted_flags = sorted(set(disabled))
            store.set_flag("disabled_features", sorted_flags)
            _write_disabled_features_file(store, sorted_flags)

    # Crash recovery: check if a revert row already exists for this candidate.
    existing_rev = store.conn.execute(
        "SELECT * FROM candidates WHERE revert_of_id = ? ORDER BY id DESC LIMIT 1",
        (orig_id,),
    ).fetchone()
    if existing_rev is not None:
        rev_state = str(existing_rev["state"])
        if rev_state == "merged":
            rev_sha = str(existing_rev["merged_sha"] or existing_rev["candidate_sha"] or "")
            updates: dict[str, Any] = {"state": "reverted", "hold_reason": None}
            if rev_sha:
                updates["revert_cmd"] = f"git revert {rev_sha}"
            _update_candidate(store, orig_id, **updates)
            return None, "revert_completed"
        if rev_state in ("ci_failed", "held"):
            _update_candidate(
                store,
                orig_id,
                state="held",
                hold_reason=_sanitize_reason(
                    f"revert_{rev_state}:{existing_rev['hold_reason'] or ''}"
                ),
            )
            return None, f"revert_{rev_state}"
        _update_candidate(store, orig_id, state="reverting")
        return existing_rev, "revert_resumed"

    target_sha = str(regressed["merged_sha"] or regressed["candidate_sha"] or "").strip().lower()
    if not _HEX_SHA_RE.fullmatch(target_sha) or not _commit_exists(repo_clone, target_sha):
        _update_candidate(store, orig_id, state="held", hold_reason="revert_target_missing")
        return None, "revert_target_missing"

    short_id = f"{orig_id}-{target_sha[:8]}"
    ok, revert_sha, revert_branch, reason = _create_revert_commit(
        repo_clone,
        worktrees_dir,
        main_sha=main_sha,
        target_sha=target_sha,
        short_id=short_id,
    )
    if not ok or revert_sha is None or revert_branch is None:
        if reason in _TRANSIENT_WORKTREE_ERRORS:
            return None, f"deferred_{reason}"
        _update_candidate(store, orig_id, state="held", hold_reason=_sanitize_reason(reason))
        return None, reason

    prefixes, max_files, max_diff_lines, orig_requested = _effective_limits(
        regressed,
        default_prefixes=ALLOWED_EDIT_PREFIXES,
        default_max_files=DEFAULT_MAX_FILES,
        default_max_diff_lines=DEFAULT_MAX_DIFF_LINES,
    )
    gate_ok, gate_reason = check_merge_gate(
        repo_clone,
        main_sha,
        revert_sha,
        allowed_prefixes=prefixes,
        max_files=max_files,
        max_diff_lines=max_diff_lines,
        requested_code=False,
        allow_test_deletions=orig_requested,
    )
    if not gate_ok:
        _update_candidate(
            store,
            orig_id,
            state="held",
            hold_reason=_sanitize_reason(f"revert_gate_failed:{gate_reason}"),
        )
        return None, "revert_gate_failed"

    halt = _halt_status(store, state_dir)
    if halt is not None:
        return None, halt

    now_iso = utc_now_iso()
    dedupe_key = f"revert-{orig_id}-{revert_sha[:12]}"
    with store.transaction() as conn:
        cur = conn.execute(
            """
            INSERT INTO candidates(
                dedupe_key, finding_id, state, base_sha, candidate_sha, branch_name,
                evidence_kind, notes, feature_flag, kind, revert_of_id,
                allowed_prefixes_json, max_files, max_diff_lines,
                created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                dedupe_key,
                str(regressed["finding_id"]),
                "tested",
                main_sha,
                revert_sha,
                revert_branch,
                "branch_test",
                flag or "revert",
                flag,
                "revert",
                orig_id,
                regressed["allowed_prefixes_json"],
                regressed["max_files"],
                regressed["max_diff_lines"],
                now_iso,
                now_iso,
            ),
        )
        revert_id = int(cur.lastrowid or 0)
        conn.execute(
            "UPDATE candidates SET state = 'reverting', updated_at = ? WHERE id = ?",
            (now_iso, orig_id),
        )
    rev_row = store.conn.execute("SELECT * FROM candidates WHERE id = ?", (revert_id,)).fetchone()
    return rev_row, "revert_created"


def _select_active_candidate(store: ImprovementStore) -> Any | None:
    """Select the single in-flight candidate to advance (reverts have priority)."""
    return store.conn.execute(
        """
        SELECT * FROM candidates
        WHERE state IN ('tested', 'pushed')
        ORDER BY
            CASE WHEN kind = 'revert' THEN 0 ELSE 1 END,
            CASE WHEN state = 'pushed' THEN 0 ELSE 1 END,
            id ASC
        LIMIT 1
        """
    ).fetchone()


def _advance_one(
    store: ImprovementStore,
    row: Any,
    *,
    repo_clone: Path,
    worktrees_dir: Path,
    state_dir: Path | None = None,
    remote_name: str,
    remote_branch: str,
    main_sha: str,
    ci_reader: CiReader,
    ci_rerunner: CiRerunner | None = None,
    ci_timeout_s: float,
    max_rebases: int,
    cooldown_hours: int,
    now_utc: datetime,
) -> PublishResult:
    from .loop import ALLOWED_EDIT_PREFIXES, DEFAULT_MAX_DIFF_LINES, DEFAULT_MAX_FILES

    cand_id = int(row["id"])
    state = str(row["state"])
    kind = str(row["kind"] or "change")
    branch_name = str(row["branch_name"] or "")
    cand_sha = str(row["candidate_sha"] or "").strip().lower()
    rebase_count = int(row["rebase_count"] or 0)
    now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    cooldown_iso = (now_utc + timedelta(hours=cooldown_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")

    prefixes, max_files, max_diff_lines, requested_code = _effective_limits(
        row,
        default_prefixes=ALLOWED_EDIT_PREFIXES,
        default_max_files=DEFAULT_MAX_FILES,
        default_max_diff_lines=DEFAULT_MAX_DIFF_LINES,
    )
    revert_of_requested = _is_revert_of_requested(store, row)
    effective_requested = requested_code and kind != "revert"

    if kind == "change":
        flag = _row_feature_flag(row)
        if flag and flag in store.get_flag("disabled_features", []):
            _hold_candidate(store, row, f"feature_disabled:{flag}")
            return PublishResult(
                "held", cand_id, "held", branch_name, cand_sha or None, detail="feature_disabled"
            )

    if not _HEX_SHA_RE.fullmatch(cand_sha) or not _is_safe_branch_name(branch_name):
        _hold_candidate(store, row, "invalid_candidate_ref")
        return PublishResult(
            "held",
            cand_id,
            "held",
            branch_name or None,
            cand_sha or None,
            detail="invalid_candidate_ref",
        )

    def _hold_on_error(exc: BaseException) -> PublishResult:
        code = (
            "non_utf8_output"
            if isinstance(exc, UnicodeDecodeError)
            else "unexpected_pipeline_error"
        )
        _hold_candidate(store, row, code)
        return PublishResult("held", cand_id, "held", branch_name, cand_sha, detail=code)

    try:
        present = _ensure_commit_present(repo_clone, remote_name, branch_name, cand_sha)
    except Exception as exc:
        return _hold_on_error(exc)
    if not present:
        _hold_candidate(store, row, "branch_or_commit_missing")
        return PublishResult(
            "held", cand_id, "held", branch_name, cand_sha, detail="branch_or_commit_missing"
        )

    # Crash recovery: credit as merged only when this loop durably confirmed
    # that its own push updated main for this exact SHA from state 'pushed'.
    try:
        in_main = _is_ancestor(repo_clone, cand_sha, main_sha)
    except Exception as exc:
        return _hold_on_error(exc)
    if in_main:
        if state == "pushed" and _has_confirmed_merge_push(store, cand_id, cand_sha):
            _mark_merged(store, row, cand_sha, now_iso)
            return PublishResult(
                "merged", cand_id, "merged", branch_name, cand_sha, detail="already_in_main"
            )
        _hold_candidate(store, row, "landed_outside_loop")
        return PublishResult(
            "held", cand_id, "held", branch_name, cand_sha, detail="landed_outside_loop"
        )

    def _rebase_and_push(current_main: str) -> PublishResult:
        nonlocal cand_sha, branch_name, rebase_count
        if rebase_count >= max_rebases:
            _hold_candidate(store, row, f"too_many_rebases:{rebase_count}")
            return PublishResult(
                "held", cand_id, "held", branch_name, cand_sha, detail="too_many_rebases"
            )
        next_num = rebase_count + 1
        try:
            ok_rb, new_sha, new_branch, rb_reason = _rebase_onto_main(
                repo_clone,
                worktrees_dir,
                candidate_sha=cand_sha,
                main_sha=current_main,
                branch_name=branch_name,
                next_rebase_num=next_num,
            )
        except Exception as exc:
            return _hold_on_error(exc)
        if not ok_rb or new_sha is None or new_branch is None:
            if rb_reason in _TRANSIENT_WORKTREE_ERRORS:
                return PublishResult(
                    f"deferred_{rb_reason}",
                    cand_id,
                    state,
                    branch_name,
                    cand_sha,
                    detail=rb_reason,
                )
            _hold_candidate(store, row, rb_reason)
            return PublishResult("held", cand_id, "held", branch_name, cand_sha, detail=rb_reason)
        gate_ok, gate_reason = check_merge_gate(
            repo_clone,
            current_main,
            new_sha,
            allowed_prefixes=prefixes,
            max_files=max_files,
            max_diff_lines=max_diff_lines,
            requested_code=effective_requested,
            allow_test_deletions=revert_of_requested,
        )
        if not gate_ok:
            _hold_candidate(store, row, f"merge_gate_failed:{gate_reason}")
            return PublishResult("held", cand_id, "held", new_branch, new_sha, detail=gate_reason)
        _update_candidate(
            store,
            cand_id,
            state="tested",
            base_sha=current_main,
            candidate_sha=new_sha,
            branch_name=new_branch,
            rebase_count=next_num,
            pushed_at=None,
            ci_status=None,
            hold_reason=None,
        )
        _clear_merge_intent(store, cand_id)
        cand_sha, branch_name, rebase_count = new_sha, new_branch, next_num
        halt = _halt_status(store, state_dir)
        if halt is not None:
            return PublishResult(halt, cand_id, "tested", branch_name, cand_sha, detail=halt)
        ok_push, push_reason = _push_fast_forward(repo_clone, remote_name, cand_sha, branch_name)
        if not ok_push:
            return PublishResult(
                "push_deferred", cand_id, "tested", branch_name, cand_sha, detail=push_reason
            )
        _update_candidate(
            store,
            cand_id,
            state="pushed",
            pushed_at=now_iso,
            ci_status="pending",
        )
        return PublishResult("rebased_and_pushed", cand_id, "pushed", branch_name, cand_sha)

    # Rebase if main moved ahead since the candidate was created or pushed.
    if not _is_ancestor(repo_clone, main_sha, cand_sha):
        return _rebase_and_push(main_sha)

    if state == "tested":
        gate_ok, gate_reason = check_merge_gate(
            repo_clone,
            main_sha,
            cand_sha,
            allowed_prefixes=prefixes,
            max_files=max_files,
            max_diff_lines=max_diff_lines,
            requested_code=effective_requested,
            allow_test_deletions=revert_of_requested,
        )
        if not gate_ok:
            _hold_candidate(store, row, f"merge_gate_failed:{gate_reason}")
            return PublishResult("held", cand_id, "held", branch_name, cand_sha, detail=gate_reason)
        ok_ls, remote_sha = _resolve_remote_ref(repo_clone, remote_name, branch_name)
        if ok_ls and remote_sha == cand_sha:
            _update_candidate(
                store, cand_id, state="pushed", pushed_at=now_iso, ci_status="pending"
            )
            return PublishResult(
                "pushed", cand_id, "pushed", branch_name, cand_sha, detail="already_pushed"
            )
        if ok_ls and remote_sha is not None and remote_sha != cand_sha:
            _hold_candidate(store, row, "push_rejected_non_ff")
            return PublishResult(
                "held", cand_id, "held", branch_name, cand_sha, detail="push_rejected_non_ff"
            )
        halt = _halt_status(store, state_dir)
        if halt is not None:
            return PublishResult(halt, cand_id, "tested", branch_name, cand_sha, detail=halt)
        ok_push, push_reason = _push_fast_forward(repo_clone, remote_name, cand_sha, branch_name)
        if not ok_push:
            if push_reason == "push_rejected":
                _hold_candidate(store, row, "push_rejected_non_ff")
                return PublishResult(
                    "held", cand_id, "held", branch_name, cand_sha, detail="push_rejected_non_ff"
                )
            return PublishResult(
                "push_deferred", cand_id, "tested", branch_name, cand_sha, detail=push_reason
            )
        _update_candidate(store, cand_id, state="pushed", pushed_at=now_iso, ci_status="pending")
        return PublishResult("pushed", cand_id, "pushed", branch_name, cand_sha)

    # state == "pushed": check CI without waiting.
    try:
        ci = ci_reader(cand_sha)
    except Exception as exc:
        return _hold_on_error(exc)
    if ci.state == "failed":
        if _maybe_rerun_failed_ci(
            store,
            sha=cand_sha,
            ci=ci,
            state_dir=state_dir,
            ci_rerunner=ci_rerunner,
        ):
            _update_candidate(store, cand_id, ci_status="pending")
            return PublishResult(
                "ci_waiting",
                cand_id,
                "pushed",
                branch_name,
                cand_sha,
                detail="ci_rerun_requested",
            )
        _hold_candidate(
            store,
            row,
            ci.detail,
            state="ci_failed",
            cooldown_until=cooldown_iso,
            ci_status="failure",
        )
        return PublishResult(
            "ci_failed", cand_id, "ci_failed", branch_name, cand_sha, detail=ci.detail
        )

    if ci.state != "success":
        pushed_at = _parse_iso_utc(str(row["pushed_at"] or "")) or now_utc
        elapsed_s = (now_utc - pushed_at).total_seconds()
        if elapsed_s >= ci_timeout_s:
            reason = f"ci_timeout:{ci.state}:{ci.detail}"
            _hold_candidate(
                store,
                row,
                reason,
                state="ci_failed",
                cooldown_until=cooldown_iso,
                ci_status="timeout",
            )
            return PublishResult(
                "ci_failed", cand_id, "ci_failed", branch_name, cand_sha, detail=reason
            )
        _update_candidate(store, cand_id, ci_status=ci.state)
        return PublishResult(
            "ci_waiting", cand_id, "pushed", branch_name, cand_sha, detail=ci.detail
        )

    # CI is green on the exact commit SHA: re-run merge gate right before merging.
    gate_ok, gate_reason = check_merge_gate(
        repo_clone,
        main_sha,
        cand_sha,
        allowed_prefixes=prefixes,
        max_files=max_files,
        max_diff_lines=max_diff_lines,
        requested_code=effective_requested,
        allow_test_deletions=revert_of_requested,
    )
    if not gate_ok:
        _hold_candidate(store, row, f"merge_gate_failed:{gate_reason}")
        return PublishResult("held", cand_id, "held", branch_name, cand_sha, detail=gate_reason)

    halt = _halt_status(store, state_dir)
    if halt is not None:
        return PublishResult(halt, cand_id, "pushed", branch_name, cand_sha, detail=halt)

    _set_merge_intent(store, cand_id, cand_sha, main_sha, now_iso)
    ok_merge, merge_reason = _push_fast_forward(repo_clone, remote_name, cand_sha, remote_branch)
    if ok_merge and merge_reason == "ok":
        _mark_merge_intent_pushed(store, cand_id, cand_sha, main_sha, now_iso)
        _mark_merged(store, row, cand_sha, now_iso)
        return PublishResult("merged", cand_id, "merged", branch_name, cand_sha, detail="ok")

    if ok_merge:
        _hold_candidate(store, row, "landed_outside_loop")
        return PublishResult(
            "held", cand_id, "held", branch_name, cand_sha, detail="landed_outside_loop"
        )

    if merge_reason == "push_rejected":
        ok_refetch, new_main_sha = _fetch_remote_branch(repo_clone, remote_name, remote_branch)
        if not ok_refetch or new_main_sha is None:
            return PublishResult(
                "merge_deferred", cand_id, "pushed", branch_name, cand_sha, detail="refetch_failed"
            )
        if _is_ancestor(repo_clone, cand_sha, new_main_sha):
            _hold_candidate(store, row, "landed_outside_loop")
            return PublishResult(
                "held", cand_id, "held", branch_name, cand_sha, detail="landed_outside_loop"
            )
        _clear_merge_intent(store, cand_id)
        halt = _halt_status(store, state_dir)
        if halt is not None:
            return PublishResult(halt, cand_id, "pushed", branch_name, cand_sha, detail=halt)
        return _rebase_and_push(new_main_sha)

    return PublishResult(
        "merge_deferred", cand_id, "pushed", branch_name, cand_sha, detail=merge_reason
    )


def advance_release_branch(
    store: ImprovementStore,
    *,
    repo_clone: Path,
    ci_reader: CiReader,
    ci_rerunner: CiRerunner | None = None,
    remote_name: str = DEFAULT_REMOTE_NAME,
    remote_branch: str = DEFAULT_REMOTE_BRANCH,
    release_branch: str = DEFAULT_RELEASE_BRANCH,
    lookback: int = DEFAULT_RELEASE_LOOKBACK,
    state_dir: Path | None = None,
) -> tuple[str, str | None]:
    """Advance ``release_branch`` fast-forward only to newest green ``origin/main`` commit."""
    halt = _halt_status(store, state_dir)
    if halt is not None:
        return halt, None
    if not _is_safe_branch_name(release_branch):
        return "invalid_release_branch", None

    ok_main, main_sha = _fetch_remote_branch(repo_clone, remote_name, remote_branch)
    if not ok_main or main_sha is None:
        return "fetch_failed", None

    ok_ls, current_release_sha = _resolve_remote_ref(repo_clone, remote_name, release_branch)
    if not ok_ls:
        return "release_check_failed", None

    if current_release_sha is not None:
        _fetch_remote_branch(repo_clone, remote_name, release_branch)
        if current_release_sha == main_sha:
            store.set_flag("release_scan_cursor", None)
            store.set_flag("release_branch_sha", current_release_sha)
            store.set_flag("last_release_status", "up_to_date")
            return "up_to_date", current_release_sha
        if not _commit_exists(repo_clone, current_release_sha):
            store.set_flag("last_release_status", "release_commit_missing")
            return "release_commit_missing", current_release_sha
        if not _is_ancestor(repo_clone, current_release_sha, main_sha):
            store.set_flag("last_release_status", "release_diverged")
            return "release_diverged", current_release_sha

    limit = max(1, lookback)
    start_sha = main_sha
    raw_cursor = store.get_flag("release_scan_cursor", None)
    if isinstance(raw_cursor, dict):
        c_main = raw_cursor.get("main_sha")
        c_rel = raw_cursor.get("release_sha")
        c_next = raw_cursor.get("next_sha")
        if (
            c_main == main_sha
            and c_rel == current_release_sha
            and isinstance(c_next, str)
            and _HEX_SHA_RE.fullmatch(c_next)
            and _commit_exists(repo_clone, c_next)
            and _is_ancestor(repo_clone, c_next, main_sha)
            and (
                current_release_sha is None
                or (
                    c_next != current_release_sha
                    and _is_ancestor(repo_clone, current_release_sha, c_next)
                )
            )
        ):
            start_sha = c_next

    rev_range = (
        f"{current_release_sha}..{start_sha}" if current_release_sha is not None else start_sha
    )
    try:
        log = _git(repo_clone, "rev-list", "--first-parent", f"-n{limit + 1}", rev_range)
    except (subprocess.TimeoutExpired, OSError):
        return "rev_list_failed", current_release_sha
    if log.returncode != 0:
        return "rev_list_failed", current_release_sha

    all_commits = [line.strip().lower() for line in log.stdout.splitlines() if line.strip()]
    commits = all_commits[:limit]
    next_cursor_sha = all_commits[limit] if len(all_commits) > limit else None

    for sha in commits:
        if not _HEX_SHA_RE.fullmatch(sha):
            continue
        halt = _halt_status(store, state_dir)
        if halt is not None:
            store.set_flag("last_release_status", halt)
            return halt, current_release_sha
        ci = ci_reader(sha)
        if ci.state == "failed" and _maybe_rerun_failed_ci(
            store,
            sha=sha,
            ci=ci,
            state_dir=state_dir,
            ci_rerunner=ci_rerunner,
        ):
            continue
        if ci.state == "success":
            halt = _halt_status(store, state_dir)
            if halt is not None:
                store.set_flag("last_release_status", halt)
                return halt, current_release_sha
            ok_push, push_reason = _push_fast_forward(repo_clone, remote_name, sha, release_branch)
            if ok_push:
                status = "created" if current_release_sha is None else "advanced"
                store.set_flag("release_scan_cursor", None)
                store.set_flag("release_branch_sha", sha)
                store.set_flag("last_release_status", status)
                return status, sha
            store.set_flag("last_release_status", push_reason)
            return push_reason, current_release_sha

    if next_cursor_sha is not None and _HEX_SHA_RE.fullmatch(next_cursor_sha):
        store.set_flag(
            "release_scan_cursor",
            {
                "main_sha": main_sha,
                "release_sha": current_release_sha,
                "next_sha": next_cursor_sha,
            },
        )
    else:
        store.set_flag("release_scan_cursor", None)

    status = "no_green_commit"
    if current_release_sha is not None:
        store.set_flag("release_branch_sha", current_release_sha)
    store.set_flag("last_release_status", status)
    return status, current_release_sha


def step_publish_pipeline(
    store: ImprovementStore,
    *,
    repo_clone: Path,
    worktrees_dir: Path,
    state_dir: Path,
    ci_reader: CiReader,
    ci_rerunner: CiRerunner | None = None,
    remote_name: str = DEFAULT_REMOTE_NAME,
    remote_branch: str = DEFAULT_REMOTE_BRANCH,
    release_branch: str = DEFAULT_RELEASE_BRANCH,
    ci_timeout_s: float = DEFAULT_CI_TIMEOUT_S,
    max_rebases: int = DEFAULT_MAX_REBASES,
    cooldown_hours: int = 24,
    advance_release: bool = True,
    now_utc: datetime | None = None,
) -> PublishResult:
    """Execute one non-blocking step of the persisted publish pipeline."""
    ref_utc = now_utc or datetime.now(UTC)
    halt = _halt_status(store, state_dir)
    if halt is not None:
        store.set_flag("last_publish_status", halt)
        return PublishResult(halt, release_status=halt)

    ok_main, main_sha = _fetch_remote_branch(repo_clone, remote_name, remote_branch)
    if not ok_main or main_sha is None:
        store.set_flag("last_publish_status", "deferred_fetch_failed")
        return PublishResult("deferred_fetch_failed", release_status="deferred_fetch_failed")

    halt = _halt_status(store, state_dir)
    if halt is not None:
        store.set_flag("last_publish_status", halt)
        return PublishResult(halt, release_status=halt)

    active = _select_active_candidate(store)
    if active is None:
        active, rev_note = _start_revert_if_needed(
            store,
            repo_clone=repo_clone,
            worktrees_dir=worktrees_dir,
            main_sha=main_sha,
            state_dir=state_dir,
        )
        if active is None:
            result = PublishResult(rev_note or "idle")
        else:
            result = _advance_one(
                store,
                active,
                repo_clone=repo_clone,
                worktrees_dir=worktrees_dir,
                state_dir=state_dir,
                remote_name=remote_name,
                remote_branch=remote_branch,
                main_sha=main_sha,
                ci_reader=ci_reader,
                ci_rerunner=ci_rerunner,
                ci_timeout_s=ci_timeout_s,
                max_rebases=max_rebases,
                cooldown_hours=cooldown_hours,
                now_utc=ref_utc,
            )
    else:
        result = _advance_one(
            store,
            active,
            repo_clone=repo_clone,
            worktrees_dir=worktrees_dir,
            state_dir=state_dir,
            remote_name=remote_name,
            remote_branch=remote_branch,
            main_sha=main_sha,
            ci_reader=ci_reader,
            ci_rerunner=ci_rerunner,
            ci_timeout_s=ci_timeout_s,
            max_rebases=max_rebases,
            cooldown_hours=cooldown_hours,
            now_utc=ref_utc,
        )

    rel_status = "skipped"
    rel_sha: str | None = None
    if advance_release:
        rel_status, rel_sha = advance_release_branch(
            store,
            repo_clone=repo_clone,
            ci_reader=ci_reader,
            ci_rerunner=ci_rerunner,
            remote_name=remote_name,
            remote_branch=remote_branch,
            release_branch=release_branch,
            state_dir=state_dir,
        )

    store.set_flag("last_publish_status", result.status)
    return PublishResult(
        status=result.status,
        candidate_id=result.candidate_id,
        candidate_state=result.candidate_state,
        branch_name=result.branch_name,
        candidate_sha=result.candidate_sha,
        release_status=rel_status,
        release_sha=rel_sha,
        detail=result.detail,
    )


def detect_installed_releases(
    store: ImprovementStore,
    *,
    repo_clone: Path | None,
) -> int:
    """Mark ``merged`` change candidates as ``released`` once a build containing them logs data."""
    if repo_clone is None or not (repo_clone / ".git").exists():
        return 0
    from .loop import mark_candidate_released

    merged_rows = store.conn.execute(
        """
        SELECT id, merged_sha, candidate_sha, baseline_host
        FROM candidates
        WHERE state = 'merged' AND kind = 'change'
        ORDER BY id ASC
        """
    ).fetchall()
    if not merged_rows:
        return 0

    revs_rows = store.conn.execute(
        """
        SELECT host, source_rev, MAX(updated_at) AS last_seen
        FROM time_buckets
        WHERE source_rev IS NOT NULL AND source_rev != 'unknown'
        GROUP BY host, source_rev
        ORDER BY last_seen DESC
        """
    ).fetchall()
    if not revs_rows:
        return 0

    marked = 0
    ancestor_cache: dict[tuple[str, str], bool] = {}
    for cand in merged_rows:
        target_sha = str(cand["merged_sha"] or cand["candidate_sha"] or "").strip().lower()
        if not _HEX_REV_RE.fullmatch(target_sha):
            continue
        base_host = str(cand["baseline_host"] or "").strip()
        for rev_row in revs_rows:
            row_host = str(rev_row["host"] or "").strip()
            if base_host and row_host != base_host:
                continue
            source_rev = str(rev_row["source_rev"] or "").strip().lower()
            if not _HEX_REV_RE.fullmatch(source_rev):
                continue
            key = (target_sha, source_rev)
            if key not in ancestor_cache:
                ancestor_cache[key] = _is_ancestor(repo_clone, target_sha, source_rev)
            if ancestor_cache[key]:
                if mark_candidate_released(
                    store,
                    candidate_id=int(cand["id"]),
                    release_rev=source_rev,
                ):
                    marked += 1
                break
    return marked


def pipeline_summary(
    store: ImprovementStore,
    *,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Return a sanitized summary of the publish pipeline for ``status`` and digest."""
    counts: dict[str, int] = {}
    for row in store.conn.execute(
        "SELECT state, COUNT(*) AS n FROM candidates GROUP BY state"
    ).fetchall():
        counts[str(row["state"])] = int(row["n"])

    active = store.conn.execute(
        """
        SELECT id, kind, state, branch_name, candidate_sha, merged_sha,
               ci_status, pushed_at, rebase_count, hold_reason
        FROM candidates
        WHERE state IN ('tested', 'pushed', 'regressed', 'reverting')
        ORDER BY CASE WHEN kind = 'revert' THEN 0 ELSE 1 END, id ASC
        LIMIT 1
        """
    ).fetchone()
    in_flight: dict[str, Any] | None = None
    if active is not None:
        in_flight = {
            "id": int(active["id"]),
            "kind": str(active["kind"] or "change"),
            "state": str(active["state"]),
            "branch_name": active["branch_name"],
            "candidate_sha": active["candidate_sha"],
            "merged_sha": active["merged_sha"],
            "ci_status": active["ci_status"],
            "pushed_at": active["pushed_at"],
            "rebase_count": int(active["rebase_count"] or 0),
            "hold_reason": active["hold_reason"],
        }

    paused = bool(state_dir is not None and (state_dir / "PAUSE_EDITS").exists())
    return {
        "disabled": store.is_disabled(),
        "paused": paused,
        "counts": counts,
        "in_flight": in_flight,
        "release_branch_sha": store.get_flag("release_branch_sha"),
        "last_release_status": store.get_flag("last_release_status"),
        "last_publish_status": store.get_flag("last_publish_status"),
    }

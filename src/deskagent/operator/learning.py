"""Trusted Linux learning operator wiring for ``deskagent learn ...`` (ticket 14).

This module turns the ticket-13 command registrations into usable real local
commands: lazy initialization (nothing opens a store, display, socket or
credential until a learn command runs), foreground-TTY consent and approval
with fresh one-time challenges, a real disposable loopback replay backend, and
operator-session capture runs that drive the real ticket-11 ``RuntimePorts``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import datetime
import getpass
import hashlib
import json
import os
import secrets
import select
import sys
import termios
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from ..contracts.types import Scope
from ..drivers.browser import parse_origin
from ..knowledge import (
    KnowledgeError,
    KnowledgeRegistry,
    local_operator,
    scope_hash,
)
from ..learning.capture import (
    CaptureConsent,
    CaptureSession,
    LearningError,
    LearningPermissionError,
    LearningStore,
    LearningValidationError,
)
from ..learning.commands import LearningOperator, MacHostLearningOperator
from ..learning.mine import mine_candidates
from ..learning.promote import (
    LearningApproval,
    PromotionReview,
    mint_promotion_approval,
)
from ..learning.rollback import (
    RollbackApproval,
    RollbackReview,
    disable_affected_bundles,
    mint_rollback_approval,
)
from ..safety.stop import StopController
from .config import (
    DEFAULT_ACCOUNT,
    EXIT_CANCELLED,
    OPERATOR_PROFILES,
    OperatorBlockedError,
    OperatorError,
    OperatorPaths,
    OperatorProfile,
    OperatorUsageError,
    ensure_operator_dirs,
    escape_terminal_text,
    open_trusted_terminal_output,
    read_private_json,
    resolve_operator_paths,
    resolve_profile,
    write_private_json,
    write_terminal_fd,
)
from .learning_replay import DisposableReplayBackend

__all__ = [
    "LearningContext",
    "LearningIntent",
    "LinuxLearningOperator",
    "TrustedTTY",
    "WorkerMacLearningOperator",
    "parse_learning_intent",
    "resolve_learning_context",
    "run_worker_learning_command",
    "startup_enforced_store",
]

_CONTEXT_FILENAME = "learning-context.json"
_TASK_PROFILE_TO_OPERATOR = {
    "orders.search": "orders",
    "workspace.draft": "workspace",
}
_OPERATOR_TO_TASK_PROFILE = {
    "orders": "orders.search",
    "workspace": "workspace.draft",
}


@dataclass(frozen=True)
class LearningContext:
    profile: str
    task_profile: str
    account: str
    workspace: str | None
    origin: str | None
    headless: bool = False


def _profile_for_name(raw: str) -> OperatorProfile:
    if raw in OPERATOR_PROFILES:
        return OPERATOR_PROFILES[raw]
    if raw in _TASK_PROFILE_TO_OPERATOR:
        return OPERATOR_PROFILES[_TASK_PROFILE_TO_OPERATOR[raw]]
    for spec in OPERATOR_PROFILES.values():
        if spec.task_profile == raw or spec.skill_name == raw:
            return spec
    return resolve_profile(raw)


def canonical_capture_profile(raw: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise OperatorUsageError("learning capture requires an allowlisted --profile")
    return _profile_for_name(raw).task_profile


def _validate_origin(raw: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise OperatorUsageError(
            "orders profile requires an explicit reviewed 127.0.0.1:<port> origin",
            remediation="use --origin http://127.0.0.1:<port> with no path/query/credentials",
        )
    text = raw.strip()
    try:
        parsed = parse_origin(text)
        split = urlsplit(text)
    except ValueError as exc:
        raise OperatorUsageError("origin is not a valid http origin") from exc
    if (
        parsed.scheme != "http"
        or parsed.host != "127.0.0.1"
        or split.hostname != "127.0.0.1"
        or split.port is None
        or split.username is not None
        or split.password is not None
        or split.path not in ("", "/")
        or split.query
        or split.fragment
    ):
        raise OperatorUsageError(
            "orders profile accepts only the reviewed 127.0.0.1:<port> loopback HTTP origin"
        )
    return parsed.normalized()


def _context_path(paths: OperatorPaths) -> Path:
    return paths.root / "learning" / _CONTEXT_FILENAME


def _load_saved_context(paths: OperatorPaths) -> LearningContext | None:
    path = _context_path(paths)
    if not os.path.lexists(path):
        return None
    try:
        raw = read_private_json(path)
    except OperatorError:
        return None
    if not isinstance(raw, Mapping) or raw.get("v") != 1:
        return None
    try:
        profile = str(raw.get("profile", ""))
        if profile not in OPERATOR_PROFILES:
            return None
        spec = OPERATOR_PROFILES[profile]
        account = raw.get("account", DEFAULT_ACCOUNT)
        if not isinstance(account, str) or not account or len(account.encode("utf-8")) > 128:
            return None
        workspace_raw = raw.get("workspace")
        origin_raw = raw.get("origin")
        workspace = workspace_raw if isinstance(workspace_raw, str) and workspace_raw else None
        origin = origin_raw if isinstance(origin_raw, str) and origin_raw else None
        headless = raw.get("headless", False)
        if type(headless) is not bool:
            return None
        return LearningContext(
            profile=spec.id,
            task_profile=spec.task_profile,
            account=account,
            workspace=workspace,
            origin=origin,
            headless=headless,
        )
    except Exception:
        return None


def _save_context(paths: OperatorPaths, context: LearningContext) -> None:
    payload = {
        "v": 1,
        "profile": context.profile,
        "account": context.account,
        "workspace": context.workspace,
        "origin": context.origin,
        "headless": context.headless,
    }
    write_private_json(_context_path(paths), payload)


def _validate_workspace_path(raw: str | None, paths: OperatorPaths) -> str:
    candidate = Path(raw) if raw is not None and raw != "" else paths.workspace_root
    if not candidate.is_absolute() or ".." in candidate.parts or "\x00" in str(candidate):
        raise OperatorUsageError(
            "workspace path must be an absolute path without parent traversal",
            remediation="pass --workspace /absolute/owner-only/directory",
        )
    if candidate.is_symlink():
        raise OperatorBlockedError(
            "workspace root must not be a symlink",
            remediation="choose a real owner-only workspace directory",
        )
    try:
        root = paths.root.resolve(strict=False)
        resolved = candidate.resolve(strict=False)
        if root == resolved or root in resolved.parents:
            raise OperatorUsageError(
                "workspace root must be outside the private state directory",
                remediation="choose a separate owner-only workspace directory",
            )
    except OSError:
        pass
    return str(candidate)


def resolve_learning_context(
    paths: OperatorPaths,
    *,
    profile: str | None = None,
    account: str | None = None,
    workspace: str | None = None,
    origin: str | None = None,
    headless: bool | None = None,
    default_profile: str = "workspace",
) -> LearningContext:
    saved = _load_saved_context(paths)
    selected = profile or (saved.profile if saved is not None else default_profile)
    spec = _profile_for_name(selected)
    same_profile = saved is not None and saved.profile == spec.id
    selected_account = (
        account
        if account is not None
        else (saved.account if same_profile and saved else DEFAULT_ACCOUNT)
    )
    if not isinstance(selected_account, str) or not selected_account.strip():
        raise OperatorUsageError("account must be non-empty text up to 128 bytes")
    if len(selected_account.encode("utf-8")) > 128 or any(ord(ch) < 32 for ch in selected_account):
        raise OperatorUsageError("account must be non-empty text up to 128 bytes without controls")
    selected_origin: str | None = None
    selected_workspace: str | None = None
    if spec.requires_origin:
        raw_origin = origin
        if raw_origin is None and same_profile and saved is not None:
            raw_origin = saved.origin
        if raw_origin is None:
            raise OperatorUsageError(
                "orders learning scope requires --origin http://127.0.0.1:<port>",
                remediation="pass the reviewed loopback origin used for capture",
            )
        selected_origin = _validate_origin(raw_origin)
    if spec.requires_workspace:
        raw_workspace = workspace
        if raw_workspace is None and same_profile and saved is not None:
            raw_workspace = saved.workspace
        selected_workspace = _validate_workspace_path(raw_workspace, paths)
    selected_headless = (
        bool(headless)
        if headless is not None
        else bool(saved.headless if same_profile and saved is not None else False)
    )
    return LearningContext(
        profile=spec.id,
        task_profile=spec.task_profile,
        account=selected_account,
        workspace=selected_workspace,
        origin=selected_origin,
        headless=selected_headless,
    )


def scope_for_context(paths: OperatorPaths, context: LearningContext) -> Scope:
    from .config import ScopeStore

    spec = OPERATOR_PROFILES[context.profile]
    roots = [context.workspace] if spec.requires_workspace and context.workspace else []
    origins = [context.origin] if spec.requires_origin and context.origin else []
    return ScopeStore(paths.scopes_file).load_or_create(
        profile=spec.id,
        account=context.account,
        roots=roots,
        origins=origins,
        windows=[],
        policy_rev=1,
    )


# ---------------------------------------------------------------------------
# Trusted foreground-TTY input and fresh-challenge confirmation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TTYDecision:
    approved: bool
    reason: str
    duration_ns: int


class TrustedTTY:
    """Foreground terminal input with raw challenge confirmation (no echo)."""

    def __init__(
        self,
        *,
        input_fd: int = 0,
        output: Any | None = None,
        require_foreground_tty: bool = True,
        timeout_s: float = 30.0,
    ) -> None:
        self.input_fd = int(input_fd)
        self.output: Any = sys.stderr if output is None else output
        self.require_foreground_tty = bool(require_foreground_tty)
        self.timeout_s = float(timeout_s)

    def _check_fd(self) -> None:
        if not os.isatty(self.input_fd):
            raise OperatorUsageError(
                "trusted learning commands require a foreground TTY",
                remediation="run interactively; consent and approvals are never read from pipes or files",
            )
        if self.require_foreground_tty:
            try:
                if os.tcgetpgrp(self.input_fd) != os.getpgrp():
                    raise OperatorUsageError(
                        "trusted learning commands must own the foreground terminal",
                        remediation="bring the terminal to the foreground and retry",
                    )
            except OSError as exc:
                raise OperatorUsageError("foreground terminal could not be verified") from exc

    def _output(self) -> tuple[int, bool]:
        self._check_fd()
        try:
            return open_trusted_terminal_output(self.input_fd, self.output)
        except OperatorBlockedError as exc:
            raise OperatorBlockedError(
                "trusted foreground terminal output is unavailable",
                remediation="run from one healthy foreground terminal",
            ) from exc

    def _write(self, fd: int, text: str) -> None:
        if not write_terminal_fd(fd, text):
            raise OperatorBlockedError("trusted terminal output could not be written")

    def write_line(self, text: str, *, output_fd: int | None = None, owned: bool = False) -> None:
        safe = escape_terminal_text(text, max_length=1000) + "\n"
        if output_fd is None:
            fd, owned_fd = self._output()
            try:
                self._write(fd, safe)
            finally:
                if owned_fd:
                    with contextlib.suppress(OSError):
                        os.close(fd)
        else:
            self._write(output_fd, safe)
        del owned

    def read_line(
        self,
        prompt: str,
        *,
        hidden: bool = True,
        max_bytes: int = 4096,
        flush_input: bool = False,
    ) -> str:
        self._check_fd()
        out_fd, owned_output = self._output()
        original = termios.tcgetattr(self.input_fd)
        attrs = termios.tcgetattr(self.input_fd)
        attrs[3] &= ~(termios.ECHO | termios.ICANON | termios.IEXTEN)
        attrs[6][termios.VMIN] = 1
        attrs[6][termios.VTIME] = 0
        buffer = bytearray()
        termios.tcsetattr(self.input_fd, termios.TCSANOW, attrs)
        if flush_input:
            with contextlib.suppress(termios.error, OSError):
                termios.tcflush(self.input_fd, termios.TCIFLUSH)
        try:
            self._write(out_fd, prompt)
            while True:
                chunk = os.read(self.input_fd, 1)
                if not chunk:
                    raise OperatorUsageError(
                        "trusted local input closed before a complete line was read",
                        remediation="run interactively in a foreground terminal",
                    )
                byte = chunk[0]
                if byte in (0x0A, 0x0D):
                    self._write(out_fd, "\n")
                    break
                if byte == 0x03:
                    self._write(out_fd, "\n")
                    raise KeyboardInterrupt
                if byte == 0x1B:
                    raise KeyboardInterrupt
                if byte in (0x7F, 0x08):
                    if buffer:
                        buffer.pop()
                        if not hidden:
                            self._write(out_fd, "\b \b")
                    continue
                if byte < 0x20 and byte != 0x09:
                    continue
                if len(buffer) >= max_bytes:
                    raise OperatorUsageError("trusted input line exceeds the byte limit")
                buffer.append(byte)
                if not hidden:
                    self._write(out_fd, chr(byte))
        finally:
            with contextlib.suppress(termios.error, OSError):
                termios.tcsetattr(self.input_fd, termios.TCSANOW, original)
            if owned_output:
                with contextlib.suppress(OSError):
                    os.close(out_fd)
        try:
            return bytes(buffer).decode("utf-8", "strict")
        except UnicodeDecodeError as exc:
            raise OperatorUsageError("trusted input was not valid UTF-8") from exc

    def confirm(
        self,
        *,
        title: str,
        lines: Sequence[str],
        accept_word: str,
    ) -> TTYDecision:
        started = time.monotonic_ns()
        try:
            self._check_fd()
            out_fd, owned_output = self._output()
        except OperatorError:
            return TTYDecision(False, "no_foreground_tty", time.monotonic_ns() - started)
        nonce = secrets.token_hex(16)
        challenge = hashlib.sha256(nonce.encode("utf-8")).hexdigest()[:6].upper()
        required = f"{accept_word} {challenge}"
        original = termios.tcgetattr(self.input_fd)
        attrs = termios.tcgetattr(self.input_fd)
        attrs[0] &= ~(termios.ICRNL | termios.INLCR | termios.IGNCR | termios.IXON)
        attrs[3] &= ~(termios.ECHO | termios.ICANON | termios.IEXTEN | termios.ISIG)
        attrs[6][termios.VMIN] = 1
        attrs[6][termios.VTIME] = 0
        with contextlib.suppress(termios.error):
            termios.tcflush(self.input_fd, termios.TCIFLUSH)
        termios.tcsetattr(self.input_fd, termios.TCSANOW, attrs)
        deadline = time.monotonic() + self.timeout_s
        try:
            rendered = [f"=== {escape_terminal_text(title, max_length=120)} ==="]
            rendered.extend(escape_terminal_text(line, max_length=1000) for line in lines)
            rendered.append(f"Type exactly: {required}")
            rendered.append(
                "Or type: deny   (Enter alone never confirms; Escape/Ctrl+C denies; expires in 30s)"
            )
            self._write(out_fd, "\n".join(rendered) + "\n> ")
            buffer = bytearray()
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._write(out_fd, "\n[confirmation closed: expired]\n")
                    return TTYDecision(False, "expired", time.monotonic_ns() - started)
                try:
                    ready, _, _ = select.select([self.input_fd], [], [], min(0.25, remaining))
                except (OSError, ValueError):
                    return TTYDecision(False, "tty_error", time.monotonic_ns() - started)
                if not ready:
                    continue
                try:
                    chunk = os.read(self.input_fd, 64)
                except OSError:
                    return TTYDecision(False, "tty_error", time.monotonic_ns() - started)
                if not chunk:
                    return TTYDecision(False, "tty_closed", time.monotonic_ns() - started)
                finish = False
                for byte in chunk:
                    if byte == 0x03:
                        self._write(out_fd, "\n[confirmation closed: stopped]\n")
                        return TTYDecision(False, "ctrl_c", time.monotonic_ns() - started)
                    if byte == 0x1B:
                        self._write(out_fd, "\n[confirmation closed: denied]\n")
                        return TTYDecision(False, "escape", time.monotonic_ns() - started)
                    if byte in (0x0A, 0x0D):
                        finish = True
                        break
                    if byte in (0x7F, 0x08):
                        if buffer:
                            buffer.pop()
                        continue
                    if byte < 0x20 and byte != 0x09:
                        continue
                    if len(buffer) < 256:
                        buffer.append(byte)
                if not finish:
                    continue
                try:
                    entered = bytes(buffer).decode("utf-8", "strict").strip()
                except UnicodeDecodeError:
                    entered = ""
                buffer.clear()
                self._write(out_fd, "\n")
                if not entered:
                    self._write(
                        out_fd,
                        "Enter alone does not approve. Type the exact challenge.\n> ",
                    )
                    continue
                lowered = " ".join(entered.lower().split())
                if lowered == required.lower():
                    self._write(out_fd, "[confirmation recorded: approved locally]\n")
                    return TTYDecision(True, "approved", time.monotonic_ns() - started)
                if lowered == "deny" or lowered.startswith("deny "):
                    self._write(out_fd, "[confirmation recorded: denied locally]\n")
                    return TTYDecision(False, "denied", time.monotonic_ns() - started)
                self._write(
                    out_fd,
                    "Challenge did not match. Type the exact phrase or Escape to stop.\n> ",
                )
        finally:
            with contextlib.suppress(termios.error, OSError):
                termios.tcsetattr(self.input_fd, termios.TCSANOW, original)
            if owned_output:
                with contextlib.suppress(OSError):
                    os.close(out_fd)


# ---------------------------------------------------------------------------
# Startup enforcement and contract registry helpers
# ---------------------------------------------------------------------------


def startup_enforced_store(
    paths: OperatorPaths,
    knowledge: KnowledgeRegistry,
    scope: Scope,
) -> tuple[LearningStore | None, list[Any]]:
    """Open the private learning store only if it already exists and enforce."""
    from ..learning.rollback import enforce_on_restart

    root = paths.learning_root
    if not os.path.lexists(root):
        # Fail closed if a learned bundle is active without learning provenance.
        try:
            active = knowledge.active_bundles(scope)
        except Exception:
            active = []
        guard = knowledge.new_runtime_guard(scope)
        for bundle in active:
            if str(bundle.review_ref).startswith("learning:"):
                with contextlib.suppress(KnowledgeError):
                    knowledge.disable(
                        bundle.digest,
                        scope=scope,
                        reason="incomplete_learned_registration",
                        capability=guard,
                    )
        return None, []
    store = LearningStore(root)
    try:
        actions = enforce_on_restart(store, knowledge, scope)
    except BaseException:
        store.close()
        raise
    return store, list(actions)


def _contract_registry_for(profile: OperatorProfile, context: LearningContext) -> Any:
    if profile.id == "orders":
        if not context.origin:
            raise OperatorUsageError("orders scope requires a loopback origin")
        from ..drivers.browser import BrowserDriver

        driver = BrowserDriver.for_orders(headless=True, start_url=context.origin + "/")
        return driver.registry
    if profile.id == "workspace":
        from ..drivers.tools import ToolRegistry, load_tools_profile

        tool_profile = load_tools_profile()
        return ToolRegistry(tool_profile.operations, tool_profile.readers)
    raise OperatorUsageError("profile has no learning contract registry")


# ---------------------------------------------------------------------------
# Linux learning operator
# ---------------------------------------------------------------------------


class LinuxLearningOperator(LearningOperator):
    """Usable Linux TTY operator for the ticket-13 learn commands."""

    def __init__(
        self,
        *,
        paths: OperatorPaths | None = None,
        input_fd: int = 0,
        output: Any | None = None,
        require_foreground_tty: bool = True,
        clock: Callable[[], datetime.datetime] | None = None,
        now_ns: Callable[[], int] | None = None,
        tty_timeout_s: float = 30.0,
        profile: str | None = None,
        account: str | None = None,
        origin: str | None = None,
        workspace: str | None = None,
        headless: bool | None = None,
    ) -> None:
        self._defaults = {
            "profile": profile,
            "account": account,
            "origin": origin,
            "workspace": workspace,
            "headless": headless,
        }
        self._lazy_paths = paths
        self._input_fd = input_fd
        self._output: Any = sys.stderr if output is None else output
        self._require_foreground_tty = bool(require_foreground_tty)
        self._clock = clock or (lambda: datetime.datetime.now(datetime.UTC))
        self._now_ns = now_ns or (lambda: time.monotonic_ns())
        self._tty_timeout_s = float(tty_timeout_s)
        self._ready = False
        self._invocation: argparse.Namespace | None = None
        self._lite_context: LearningContext | None = None
        self._lite_profile: str | None = None
        self._scope: Scope | None = None
        self._knowledge: KnowledgeRegistry | None = None
        self._store: LearningStore | None = None
        self._contract: Any | None = None
        self._replay: DisposableReplayBackend | None = None
        self._knowledge_operator: Any | None = None
        self.outputs: list[str] = []
        self._warned_init = False
        self._tty = TrustedTTY(
            input_fd=input_fd,
            output=self._output,
            require_foreground_tty=require_foreground_tty,
            timeout_s=tty_timeout_s,
        )

    # -- base class property surface -------------------------------------
    @property
    def paths(self) -> OperatorPaths:
        if self._lazy_paths is None:
            self._lazy_paths = resolve_operator_paths()
        return self._lazy_paths

    @property
    def store_root(self) -> Path:
        return self.paths.learning_root

    @store_root.setter
    def store_root(self, value: str | Path) -> None:
        del value

    @property
    def scope(self) -> Scope:
        self._ensure_ready()
        assert self._scope is not None
        return self._scope

    @scope.setter
    def scope(self, value: Scope) -> None:
        self._scope = value

    @property
    def knowledge(self) -> KnowledgeRegistry:
        self._ensure_ready()
        assert self._knowledge is not None
        return self._knowledge

    @knowledge.setter
    def knowledge(self, value: KnowledgeRegistry) -> None:
        self._knowledge = value

    @property
    def profile(self) -> str:
        self._ensure_ready()
        return self._lite_context.profile if self._lite_context is not None else "workspace"

    @profile.setter
    def profile(self, value: str) -> None:
        self._lite_profile = value

    # -- protocol hooks ---------------------------------------------------
    def set_invocation(self, args: argparse.Namespace) -> None:
        self._invocation = args

    def canonical_capture_profile(self, profile: str) -> str:
        return canonical_capture_profile(profile)

    def profile_scope(self, profile: str) -> Scope:
        del profile
        return self.scope

    def display(self, text: str) -> None:
        self.outputs.append(text)
        try:
            sys.stdout.write(text + "\n")
            sys.stdout.flush()
        except Exception:
            pass

    def indicator_changed(self, indicator: Any) -> None:
        text = indicator.text() if hasattr(indicator, "text") else str(indicator)
        self.display(text)

    def _args(self) -> argparse.Namespace | None:
        return self._invocation

    def _resolve_context_from_args(self) -> LearningContext:
        args = self._args()

        def _argument(name: str) -> Any:
            if args is not None:
                value = getattr(args, name, None)
                if value is not None:
                    return value
            return self._defaults.get(name)

        profile = _argument("profile")
        account = _argument("account")
        origin = _argument("origin")
        workspace = _argument("workspace")
        headless = _argument("headless")
        saved = _load_saved_context(self.paths)
        selected = profile or (saved.profile if saved is not None else "workspace")
        spec = _profile_for_name(str(selected))
        if spec.requires_origin and not origin:
            if saved is not None and saved.profile == spec.id and saved.origin:
                origin = saved.origin
            else:
                # Interactive fallback: ask on the trusted foreground TTY.
                try:
                    entered = self._tty.read_line(
                        "Loopback origin (http://127.0.0.1:<port>): ",
                        hidden=False,
                        max_bytes=256,
                        flush_input=True,
                    ).strip()
                except OperatorError:
                    entered = ""
                if entered:
                    origin = entered
        if (
            spec.requires_workspace
            and workspace is None
            and (saved is not None and saved.profile == spec.id)
        ):
            workspace = saved.workspace
        return resolve_learning_context(
            self.paths,
            profile=spec.id,
            account=account if account is not None else None,
            workspace=workspace,
            origin=origin,
            headless=headless,
            default_profile="workspace",
        )

    def _ensure_ready(self) -> None:
        if self._ready:
            return
        ensure_operator_dirs(self.paths)
        context = self._resolve_context_from_args()
        scope = scope_for_context(self.paths, context)
        knowledge = KnowledgeRegistry(knowledge_root=self.paths.knowledge_root)
        store = LearningStore(self.store_root)
        try:
            from ..learning.rollback import enforce_on_restart

            actions = enforce_on_restart(store, knowledge, scope)
        except BaseException:
            store.close()
            knowledge.close()
            raise
        self._lite_context = context
        self._scope = scope
        self._knowledge = knowledge
        self._store = store
        self._ready = True
        if actions:
            names = ", ".join(f"{item.name}:{item.reason}" for item in actions[:8])
            self.display(f"learning startup enforcement: {names}")
        # Ensure the reviewed builtin map/bundle exists for capture/mining.
        self._ensure_builtin_installed()

    def _ensure_builtin_installed(self) -> None:
        if self._lite_context is None or self._knowledge is None or self._scope is None:
            return
        profile = OPERATOR_PROFILES[self._lite_context.profile]
        try:
            active = self._knowledge.active(self._scope, profile.id, profile.skill_name)
        except KnowledgeError:
            raise
        if active is not None:
            return
        try:
            registry = self._contract_registry()
            self._knowledge.install_builtin(
                profile.skill_name,
                scope=self._scope,
                operator=local_operator(),
                activate=True,
                contract_registry=registry,
            )
        except Exception:
            # Builtin may already exist disabled/quarantined; let operations fail closed.
            pass

    def _contract_registry(self) -> Any:
        if self._contract is None:
            if self._lite_context is None:
                self._ensure_ready()
            assert self._lite_context is not None
            spec = OPERATOR_PROFILES[self._lite_context.profile]
            self._contract = _contract_registry_for(spec, self._lite_context)
        return self._contract

    def contract_registry(self) -> Any | None:
        return self._contract_registry()

    def replay_backend(self) -> DisposableReplayBackend | None:
        if self._replay is None:
            ready = self.scope
            assert self._lite_context is not None
            app = OPERATOR_PROFILES[self._lite_context.profile].id
            self._replay = DisposableReplayBackend(scope=ready, app=app)
        return self._replay

    def store(self) -> LearningStore:
        self._ensure_ready()
        assert self._store is not None
        if self._store.closed:
            self._store = LearningStore(self.store_root, clock=self._clock)
        return self._store

    def operator_capability(self) -> Any:
        if self._knowledge_operator is None:
            self._knowledge_operator = local_operator()
        return self._knowledge_operator

    # -- capture ----------------------------------------------------------
    def begin_capture(self, profile: str) -> CaptureConsent | None:
        if not self._ready:
            if self._invocation is None:
                self._invocation = argparse.Namespace(profile=profile)
            elif getattr(self._invocation, "profile", None) is None:
                self._invocation.profile = profile
        self._ensure_ready()
        assert self._lite_context is not None and self._scope is not None
        canonical = canonical_capture_profile(profile)
        if canonical != self._lite_context.task_profile:
            self.display("capture refused: profile differs from the resolved operator scope")
            return None
        lines = [
            "Capture is OFF by default. This grants value-free capture for ONE session only.",
            f"Profile: {self._lite_context.task_profile}",
            f"Account: {self._lite_context.account}",
            f"Scope: {scope_hash(self._scope)}",
        ]
        if self._lite_context.origin:
            lines.append(f"Loopback origin: {self._lite_context.origin}")
        if self._lite_context.workspace:
            lines.append(f"Workspace root: {self._lite_context.workspace}")
        lines.extend(
            [
                "Stored fields only: scope_hash, family, profile_rev, entry_signature, ordered_op_ids, "
                "semantic_anchor_ids, slot_names, slot_types, check_ids, transition_keys, trace_id.",
                "Never stored: values, screenshots, DOM copies, coordinate taps, typed text, goals or secrets.",
                "Private opt-in store: 0700/0600, 7-day expiry, immediate purge on consent withdrawal.",
                "Only verified local reviewed-skill completions are admitted; evaluation/holdout tags are rejected.",
            ]
        )
        decision = self._tty.confirm(
            title="DeskAgent learning capture consent",
            lines=lines,
            accept_word="capture",
        )
        if not decision.approved:
            self.display(f"capture consent declined: {decision.reason}")
            return None
        _save_context(self.paths, self._lite_context)
        try:
            return self.issue_capture_consent(canonical, channel="linux-foreground-tty")
        except LearningError:
            return None

    def run_capture(self, profile: str, session: CaptureSession) -> int:
        self._ensure_ready()
        assert self._lite_context is not None and self._scope is not None
        spec = OPERATOR_PROFILES[self._lite_context.profile]
        from .session import OperatorSession

        operator_session = OperatorSession(
            self.paths,
            skill_name=spec.skill_name,
            account=self._lite_context.account,
            workspace=self._lite_context.workspace,
            origin=self._lite_context.origin,
            headless=self._lite_context.headless,
            mode="tty",
            input_fd=self._input_fd,
            output=self._output,
            require_foreground_tty=self._require_foreground_tty,
            install_sigint=True,
            control_socket=True,
            capture=session,
            capture_tags=(),
        )
        try:
            goal = ""
            while not goal.strip():
                goal = self._tty.read_line(
                    "Goal (input hidden, not stored in shell history): ",
                    hidden=True,
                    max_bytes=8192,
                ).strip()
            slots: dict[str, str] = {}
            for slot_spec in spec.slots:
                value = ""
                while not value.strip():
                    value = self._tty.read_line(
                        slot_spec.prompt, hidden=slot_spec.hidden, max_bytes=8192
                    )
                slots[slot_spec.name] = value
            self._tty.write_line("")
            for line in operator_session.trust_summary_lines(slots=slots):
                self._tty.write_line(line)
            self._tty.write_line(
                "Learning capture: value-free trace only; indicator stays ON until this session ends."
            )
            answer = self._tty.read_line(
                "Type 'run' to start the captured session, or anything else to cancel: ",
                hidden=False,
                max_bytes=64,
                flush_input=True,
            ).strip()
            if answer.lower() != "run":
                self._tty.write_line("cancelled: operator did not confirm the captured run")
                return EXIT_CANCELLED
            outcome = asyncio.run(operator_session.run(goal=goal, slots=slots))
            self.display(
                f"capture run status={outcome.status} exit={outcome.exit_code} "
                f"reason={escape_terminal_text(outcome.reason, max_length=128)}"
            )
            if str(outcome.status) == "CANCELLED":
                self._withdraw_session(session)
            return int(outcome.exit_code)
        except KeyboardInterrupt:
            self.display("capture cancelled: withdrawing session consent and purging traces")
            self._withdraw_session(session)
            return EXIT_CANCELLED
        except OperatorError as exc:
            self.display(f"capture blocked: {escape_terminal_text(exc.reason, max_length=200)}")
            return int(exc.exit_code)
        except Exception as exc:
            self.display(f"capture failed: {type(exc).__name__}")
            return 5

    def _withdraw_session(self, session: CaptureSession) -> None:
        try:
            report = session.withdraw(registry=self._knowledge, operator=self.operator_capability())
            if report.affected_bundles and self._store is not None:
                disable_affected_bundles(
                    self._store,
                    self.knowledge,
                    self.scope,
                    list(report.affected_bundles),
                    operator=self.operator_capability(),
                )
        except Exception:
            pass

    # -- approvals --------------------------------------------------------
    def request_promotion(self, review: PromotionReview) -> LearningApproval | None:
        review_any: Any = review
        if not isinstance(review_any, PromotionReview):
            return None
        decision = self._tty.confirm(
            title="DeskAgent learned-skill promotion",
            lines=review.display_text.splitlines(),
            accept_word="approve",
        )
        if not decision.approved:
            self.display(f"promotion declined: {decision.reason}")
            return None
        try:
            return mint_promotion_approval(
                review,
                channel="linux-foreground-tty",
                review_cost_micro_usd=0,
                review_duration_ns=max(0, decision.duration_ns),
            )
        except LearningError:
            return None

    def request_rollback(self, review: RollbackReview) -> RollbackApproval | None:
        review_any: Any = review
        if not isinstance(review_any, RollbackReview):
            return None
        decision = self._tty.confirm(
            title="DeskAgent learned-skill rollback",
            lines=review.display_text.splitlines(),
            accept_word="approve",
        )
        if not decision.approved:
            self.display(f"rollback declined: {decision.reason}")
            return None
        try:
            return mint_rollback_approval(review, channel="linux-foreground-tty")
        except LearningError:
            return None

    def request_reconcile(self, record: Mapping[str, Any]) -> bool:
        try:
            revocation_id = int(record["id"])
            digest = str(record["digest"])
            scope_value = str(record["scope_hash"])
            app = str(record["app"])
            name = str(record["name"])
            reason = str(record["reason"])
        except Exception:
            return False
        decision = self._tty.confirm(
            title="DeskAgent revocation reconciliation",
            lines=[
                "Deliberate foreground-TTY confirmation with a fresh one-time challenge.",
                f"Revocation id: {revocation_id}",
                f"Scope hash: {scope_value}",
                f"Account: {self.scope.account}",
                f"App/name: {app}/{name}",
                f"Digest: {digest}",
                f"Reason: {reason}",
                "Effect: mark this exact pending revocation reviewed for this scope only.",
            ],
            accept_word="reconcile",
        )
        if not decision.approved:
            self.display(f"reconcile declined: {decision.reason}")
            return False
        return True

    def close(self) -> None:
        if self._store is not None:
            with contextlib.suppress(Exception):
                self._store.close()
            self._store = None
        if self._knowledge is not None:
            with contextlib.suppress(Exception):
                self._knowledge.close()
            self._knowledge = None
        self._ready = False
        self._scope = None
        self._lite_context = None


# ---------------------------------------------------------------------------
# Small helper for worker / tests: mine then list is handled in commands.py
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LearningIntent:
    """Strict host-supplied learning intent for the macOS worker control pipe."""

    purpose: str
    command: str
    profile: str
    account: str
    workspace: str | None
    origin: str | None
    headless: bool
    digest: str | None = None
    name: str | None = None
    to: str | None = None
    reason: str = "operator_disabled"
    revocation_id: str | None = None
    session: str | None = None
    goal: str | None = None
    slots: Mapping[str, str] | None = None


def parse_learning_intent(payload: bytes | str | Mapping[str, Any]) -> LearningIntent:
    """Parse bounded trusted learning intent from the signed host control pipe."""
    from ..contracts.types import strict_json_loads

    try:
        if isinstance(payload, (bytes, bytearray)):
            if len(payload) > 16384:
                raise ValueError("intent too large")
            raw_any: Any = strict_json_loads(bytes(payload))
        elif isinstance(payload, str):
            if len(payload.encode("utf-8")) > 16384:
                raise ValueError("intent too large")
            raw_any = strict_json_loads(payload.encode("utf-8"))
        else:
            raw_any = dict(payload)
    except Exception as exc:
        raise OperatorUsageError("trusted learning intent is malformed") from exc
    if not isinstance(raw_any, Mapping):
        raise OperatorUsageError("trusted learning intent must be an object")
    raw = cast(Mapping[str, Any], raw_any)
    allowed = {
        "v",
        "purpose",
        "command",
        "profile",
        "account",
        "workspace",
        "origin",
        "headless",
        "digest",
        "name",
        "to",
        "reason",
        "revocation_id",
        "session",
        "goal",
        "slots",
    }
    if set(raw) - allowed:
        raise OperatorUsageError("trusted learning intent contains unsupported fields")
    if raw.get("v") != 1 or type(raw.get("v")) is not int:
        raise OperatorUsageError("trusted learning intent version must be 1")
    purpose = raw.get("purpose")
    if purpose not in ("learn_capture", "learn"):
        raise OperatorUsageError("trusted learning intent purpose is invalid")
    command_raw = raw.get("command")
    if purpose == "learn_capture":
        command = "capture"
    else:
        if not isinstance(command_raw, str) or command_raw not in (
            "capture",
            "candidates",
            "test",
            "approve",
            "disable",
            "rollback",
            "reconcile",
            "withdraw",
        ):
            raise OperatorUsageError("trusted learning intent command is invalid")
        command = command_raw
    profile_raw = raw.get("profile")
    if not isinstance(profile_raw, str) or not profile_raw:
        raise OperatorUsageError("trusted learning intent profile is required")
    spec = _profile_for_name(profile_raw)
    account = raw.get("account", DEFAULT_ACCOUNT)
    if (
        not isinstance(account, str)
        or not account.strip()
        or len(account.encode("utf-8")) > 128
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in account)
    ):
        raise OperatorUsageError("trusted learning intent account is invalid")
    workspace_raw = raw.get("workspace")
    origin_raw = raw.get("origin")
    if workspace_raw is not None and not isinstance(workspace_raw, str):
        raise OperatorUsageError("trusted learning intent workspace must be text")
    if origin_raw is not None and not isinstance(origin_raw, str):
        raise OperatorUsageError("trusted learning intent origin must be text")
    headless = raw.get("headless", False)
    if type(headless) is not bool:
        raise OperatorUsageError("trusted learning intent headless must be boolean")
    # Validate scope requirements up front without touching disk.
    if spec.requires_workspace:
        if not isinstance(workspace_raw, str) or not workspace_raw:
            raise OperatorUsageError("trusted learning intent requires a workspace path")
        workspace_path = Path(workspace_raw)
        if (
            not workspace_path.is_absolute()
            or ".." in workspace_path.parts
            or "\x00" in workspace_raw
            or "\\" in workspace_raw
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in workspace_raw)
        ):
            raise OperatorUsageError(
                "trusted learning intent workspace must be an absolute path without traversal"
            )
    if spec.requires_origin:
        if not isinstance(origin_raw, str) or not origin_raw:
            raise OperatorUsageError("trusted learning intent requires an origin")
        _validate_origin(origin_raw)

    def _opt_text(key: str) -> str | None:
        value = raw.get(key)
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip() or len(value) > 512:
            raise OperatorUsageError(f"trusted learning intent {key} is invalid")
        return value

    digest = _opt_text("digest")
    name = _opt_text("name")
    to = _opt_text("to")
    revocation_id = _opt_text("revocation_id")
    session = _opt_text("session")
    reason = raw.get("reason", "operator_disabled")
    if not isinstance(reason, str) or not reason.strip():
        raise OperatorUsageError("trusted learning intent reason is invalid")
    goal_raw = raw.get("goal")
    slots_raw = raw.get("slots")
    goal: str | None = None
    slots: dict[str, str] | None = None
    if command == "capture":
        if not isinstance(goal_raw, str) or not goal_raw.strip() or len(goal_raw) > 4096:
            raise OperatorUsageError("trusted learning capture intent requires a goal")
        if not isinstance(slots_raw, Mapping):
            raise OperatorUsageError("trusted learning capture intent requires slots")
        slots = {}
        for key, value in slots_raw.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise OperatorUsageError("trusted learning capture slots must be text")
            slots[key] = value
        if set(slots) != {item.name for item in spec.slots}:
            raise OperatorUsageError("trusted learning capture slots do not match the profile")
        goal = goal_raw
    elif goal_raw is not None or slots_raw is not None:
        raise OperatorUsageError("goal/slots are only valid for capture")
    if command in ("test", "approve") and digest is None:
        raise OperatorUsageError("trusted learning intent requires a digest")
    if command in ("disable", "rollback") and name is None:
        raise OperatorUsageError("trusted learning intent requires a skill name")
    if command == "reconcile" and revocation_id is None:
        raise OperatorUsageError("trusted learning intent requires a revocation id")
    if command == "withdraw" and session is None:
        raise OperatorUsageError("trusted learning intent requires a session id")
    return LearningIntent(
        purpose=str(purpose),
        command=command,
        profile=spec.id,
        account=account,
        workspace=workspace_raw,
        origin=origin_raw,
        headless=headless,
        digest=digest,
        name=name,
        to=to,
        reason=reason,
        revocation_id=revocation_id,
        session=session,
        goal=goal,
        slots=slots,
    )


class WorkerMacLearningOperator(MacHostLearningOperator):
    """Signed-host learning operator used by the bundled macOS worker."""

    def __init__(
        self,
        *,
        paths: OperatorPaths,
        intent: LearningIntent,
        bridge: Any,
        notify: Callable[[str, Mapping[str, Any]], None] | None = None,
        clock: Callable[[], datetime.datetime] | None = None,
    ) -> None:
        ensure_operator_dirs(paths)
        context = LearningContext(
            profile=intent.profile,
            task_profile=OPERATOR_PROFILES[intent.profile].task_profile,
            account=intent.account,
            workspace=intent.workspace,
            origin=intent.origin,
            headless=intent.headless,
        )
        scope = scope_for_context(paths, context)
        knowledge = KnowledgeRegistry(knowledge_root=paths.knowledge_root)
        spec = OPERATOR_PROFILES[intent.profile]
        super().__init__(
            bridge=bridge,
            store_root=paths.learning_root,
            knowledge=knowledge,
            scope=scope,
            profile=spec.task_profile,
            replay_backend=DisposableReplayBackend(scope=scope, app=spec.id),
            knowledge_operator=local_operator(),
            clock=clock,
            now_ns=time.monotonic_ns,
            review_cost_micro_usd=0,
            review_duration_ns=0,
            channel="mac-native-host",
        )
        self.paths = paths
        self.context = context
        self.intent = intent
        self.spec = spec
        self._notify = notify
        self._active_session: Any = None
        self._stopped = False
        self.outputs = []
        self._contract: Any | None = None

    def canonical_capture_profile(self, profile: str) -> str:
        return canonical_capture_profile(profile)

    def display(self, text: str) -> None:
        self.outputs.append(text)
        if self._notify is not None:
            with contextlib.suppress(Exception):
                self._notify(
                    "event",
                    {
                        "type": "learn_output",
                        "command": self.intent.command,
                        "text": escape_terminal_text(text, max_length=900),
                    },
                )

    def contract_registry(self) -> Any | None:
        if self._contract is None:
            self._contract = _contract_registry_for(self.spec, self.context)
        return self._contract

    def stop(self, reason: str = "stop_command") -> None:
        self._stopped = True
        session = self._active_session
        if session is not None:
            with contextlib.suppress(Exception):
                session.stop(reason)

    def run_capture(self, profile: str, session: CaptureSession) -> int:
        del profile
        if self._stopped:
            return EXIT_CANCELLED
        from .session import OperatorSession

        if self.intent.goal is None or self.intent.slots is None:
            return 5
        operator_session = OperatorSession(
            self.paths,
            skill_name=self.spec.skill_name,
            account=self.context.account,
            workspace=self.context.workspace,
            origin=self.context.origin,
            headless=self.context.headless,
            mode="mac",
            bridge=self.bridge,
            notify_host=self._notify,
            require_foreground_tty=False,
            install_sigint=False,
            control_socket=True,
            capture=session,
            capture_tags=(),
        )
        try:
            self._active_session = operator_session
            if bool(getattr(self, "_stopped", False)):
                return EXIT_CANCELLED
            outcome = asyncio.run(
                operator_session.run(goal=self.intent.goal, slots=self.intent.slots)
            )
            self.display(
                f"capture run status={outcome.status} exit={outcome.exit_code} "
                f"reason={escape_terminal_text(outcome.reason, max_length=128)}"
            )
            if str(outcome.status) == "CANCELLED":
                with contextlib.suppress(Exception):
                    session.withdraw(registry=self.knowledge, operator=self.operator_capability())
            return int(outcome.exit_code)
        except KeyboardInterrupt:
            with contextlib.suppress(Exception):
                session.withdraw(registry=self.knowledge, operator=self.operator_capability())
            return EXIT_CANCELLED
        except OperatorError as exc:
            self.display(f"capture blocked: {escape_terminal_text(exc.reason, max_length=200)}")
            return int(exc.exit_code)
        except Exception as exc:
            self.display(f"capture failed: {type(exc).__name__}")
            return 5
        finally:
            self._active_session = None

    def close(self) -> None:
        if self._store is not None:
            with contextlib.suppress(Exception):
                self._store.close()
            self._store = None
        with contextlib.suppress(Exception):
            self.knowledge.close()


def run_worker_learning_command(operator: WorkerMacLearningOperator, intent: LearningIntent) -> int:
    """Execute one validated learning command through the shared handlers."""
    from ..learning import commands as learn_commands

    ns = argparse.Namespace(
        learn_command=intent.command,
        profile=intent.profile,
        digest=intent.digest,
        name=intent.name,
        to=intent.to,
        reason=intent.reason,
        revocation_id=intent.revocation_id,
        session=intent.session,
        origin=intent.origin,
        workspace=intent.workspace,
        account=intent.account,
        headless=intent.headless,
    )
    handlers: dict[str, Callable[[argparse.Namespace, LearningOperator], int]] = {
        "capture": learn_commands._handle_capture,
        "candidates": learn_commands._handle_candidates,
        "test": learn_commands._handle_test,
        "approve": learn_commands._handle_approve,
        "disable": learn_commands._handle_disable,
        "rollback": learn_commands._handle_rollback,
        "reconcile": learn_commands._handle_reconcile,
        "withdraw": learn_commands._handle_withdraw,
    }
    handler = handlers.get(intent.command)
    if handler is None:
        return 2
    try:
        return int(handler(ns, operator))
    except Exception as exc:
        operator.display(f"learning command failed: {type(exc).__name__}")
        return 5


def mine_and_list(operator: LearningOperator) -> list[Any]:
    store = operator.store()
    report = mine_candidates(
        store,
        scope=operator.scope,
        registry=operator.knowledge,
        now_utc=operator._clock(),
    )
    del report
    return list(store.list_proposals(scope_hash=scope_hash(operator.scope)))


_ = (getpass, json, LearningPermissionError, LearningValidationError, StopController, mine_and_list)

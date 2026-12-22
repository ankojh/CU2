"""Trusted local approval and confirmation surfaces.

Linux approvals run on the foreground TTY with a fresh one-time challenge
phrase: Enter never approves, queued typeahead is flushed, terminal echo is
disabled, and cancellation/stop restores terminal state immediately.  macOS
approvals are routed through the signed AppKit host's native approval sheet via
the strict private bridge; no web, file, model or piped-stdin surface exists.

Both providers are asynchronous and respond to ``asyncio.CancelledError`` by
closing/releasing the local prompt before re-raising it.  A late reply can
never revive dispatch because the ticket-03 ``PermitAuthority`` re-validates
the prompt/stop epoch on confirmation and the controller rechecks stop and
context after every await.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import sys
import termios
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from typing import Any

from ..contracts.actions import Intent
from ..contracts.errors import StopRequested
from ..drivers.desktop.macos import (
    ApprovalBridgeError,
    MacApprovalRequester,
    build_approval_body,
)
from ..safety.permit import (
    Approval,
    ApprovalDisplay,
    ApprovalPrompt,
    PermitAuthority,
    TrustedLocalDisplay,
    begin_approval,
)
from ..safety.scope import ApprovalError, Decision
from ..safety.stop import StopController, StopReason
from .config import (
    OperatorBlockedError,
    escape_terminal_text,
    mask_display_text,
    open_trusted_terminal_output,
    safe_identifier,
    write_terminal_fd,
)

__all__ = [
    "ApprovalSurfaceError",
    "OperatorApprovalSurface",
]


class ApprovalSurfaceError(Exception):
    """Trusted local approval surface could not be shown safely."""


def _format_value(value: Any, *, limit: int = 256) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, Mapping):
        parts = [
            f"{safe_identifier(str(key))}={mask_display_text(item, max_length=limit)}"
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        ]
        return escape_terminal_text(", ".join(parts), max_length=limit * 2)
    return mask_display_text(value, max_length=limit)


def _challenge_from_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "strict")).hexdigest()[:6].upper()


class OperatorApprovalSurface:
    """Async, cancellable local approval/confirmation surface for one run."""

    def __init__(
        self,
        controller: StopController,
        authority: PermitAuthority,
        *,
        mode: str = "tty",
        input_fd: int = 0,
        output: Any | None = None,
        bridge: Any | None = None,
        notify_host: Callable[[str, Mapping[str, Any]], None] | None = None,
        status_callback: Callable[[str], None] | None = None,
        require_foreground_tty: bool = True,
        bridge_timeout_s: float = 35.0,
    ) -> None:
        if controller is not authority.controller:
            raise ValueError("approval surface requires the shared StopController/PermitAuthority")
        if mode not in ("tty", "mac"):
            raise ValueError("approval mode must be tty or mac")
        if mode == "mac" and bridge is None:
            raise ValueError("mac approval mode requires the signed host bridge")
        self.controller = controller
        self.authority = authority
        self.mode = mode
        self.input_fd = input_fd
        self.output: Any = output if output is not None else sys.stderr
        self.bridge = bridge
        self.notify_host = notify_host
        self.status_callback = status_callback
        self.require_foreground_tty = bool(require_foreground_tty)
        self.bridge_timeout_s = float(bridge_timeout_s)
        self.ack_latency_samples_ns: list[int] = []
        self.present_latency_samples_ns: list[int] = []
        self._last_prompt_id: str | None = None
        self._active_prompt = False

    # -- metrics ---------------------------------------------------------
    def _sample(self, bucket: list[int], value: int) -> None:
        if value < 0:
            return
        bucket.append(int(value))
        if len(bucket) > 1000:
            del bucket[: len(bucket) - 1000]

    def ack_p95_ns(self) -> int | None:
        return _p95(self.ack_latency_samples_ns)

    def present_p95_ns(self) -> int | None:
        return _p95(self.present_latency_samples_ns)

    def metrics(self) -> dict[str, Any]:
        return {
            "ack_samples": len(self.ack_latency_samples_ns),
            "ack_p95_ns": self.ack_p95_ns(),
            "present_samples": len(self.present_latency_samples_ns),
            "present_p95_ns": self.present_p95_ns(),
        }

    # -- output ----------------------------------------------------------
    def _write(self, text: str) -> None:
        try:
            output = self.output
            if isinstance(output, int):
                os.write(output, text.encode("utf-8", "replace"))
            else:
                output.write(text)
                flush = getattr(output, "flush", None)
                if callable(flush):
                    flush()
        except (OSError, ValueError):
            pass

    def _write_fd(self, fd: int, text: str) -> bool:
        return write_terminal_fd(fd, text)

    def _resolve_tty_output(self, input_fd: int) -> tuple[int, bool]:
        try:
            return open_trusted_terminal_output(input_fd, self.output)
        except OperatorBlockedError as exc:
            raise ApprovalSurfaceError(exc.reason) from exc

    def _headline(self, title: str, display: ApprovalDisplay | Mapping[str, Any]) -> list[str]:
        values = display.as_dict() if isinstance(display, ApprovalDisplay) else dict(display)
        lines = [
            f"=== {title} ===",
            "Operation: " + _format_value(values.get("operation")),
            "Account: " + _format_value(values.get("account")),
            "Recipient: " + _format_value(values.get("recipient")),
            "Target: " + _format_value(values.get("target")),
            "Diff: " + _format_value(values.get("diff")),
            "Amount: " + _format_value(values.get("amount")),
            "Resolved values: " + _format_value(values.get("resolved_values")),
            "Resource version: " + escape_terminal_text(values.get("resource_version", "—")),
            "Policy revision: " + escape_terminal_text(values.get("policy_revision", "—")),
            "Task: " + escape_terminal_text(values.get("task_id", "—")),
            "Epoch: " + escape_terminal_text(values.get("epoch", "—")),
        ]
        return lines

    # -- TTY prompt ------------------------------------------------------
    def _check_tty(self) -> int:
        fd = self.input_fd
        if not os.isatty(fd):
            raise ApprovalSurfaceError("foreground TTY is unavailable for local approval")
        if self.require_foreground_tty:
            try:
                if os.tcgetpgrp(fd) != os.getpgrp():
                    raise ApprovalSurfaceError(
                        "local approval surface must own the foreground terminal"
                    )
            except OSError as exc:
                raise ApprovalSurfaceError("foreground TTY could not be verified") from exc
        return fd

    def _enter_raw(self, fd: int) -> list[Any]:
        original = termios.tcgetattr(fd)
        attrs = termios.tcgetattr(fd)
        attrs[0] &= ~(termios.ICRNL | termios.INLCR | termios.IGNCR | termios.IXON)
        attrs[3] &= ~(termios.ECHO | termios.ICANON | termios.IEXTEN | termios.ISIG)
        attrs[3] |= termios.ECHOE | termios.ECHOK
        attrs[6][termios.VMIN] = 1
        attrs[6][termios.VTIME] = 0
        with contextlib.suppress(termios.error):
            termios.tcflush(fd, termios.TCIFLUSH)
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        return original

    def _restore(self, fd: int, original: list[Any]) -> None:
        with contextlib.suppress(termios.error, OSError):
            termios.tcsetattr(fd, termios.TCSANOW, original)

    async def _await_tty_line(
        self,
        *,
        fd: int,
        deadline_monotonic: float,
        prompt: ApprovalPrompt | None,
        kind: str,
        on_cancel: Callable[[], None] | None = None,
    ) -> tuple[str | None, str | None]:
        """Await one deliberately typed line without blocking the event loop."""
        loop = asyncio.get_running_loop()
        future: asyncio.Future[tuple[str | None, str | None]] = loop.create_future()
        buffer = bytearray()

        def finish(value: tuple[str | None, str | None]) -> None:
            if not future.done():
                future.set_result(value)

        def on_readable() -> None:
            if future.done():
                return
            try:
                chunk = os.read(fd, 64)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                finish((None, "tty_error"))
                return
            if not chunk:
                finish((None, "tty_closed"))
                return
            for byte in chunk:
                if byte == 0x03:  # Ctrl+C is always a stop even in raw mode
                    finish((None, "ctrl_c"))
                    return
                if byte == 0x1B:
                    finish((None, "escape"))
                    return
                if byte in (0x0A, 0x0D):
                    try:
                        text = bytes(buffer).decode("utf-8", "strict")
                    except UnicodeDecodeError:
                        text = ""
                    finish((text, None))
                    return
                if byte in (0x7F, 0x08):
                    if buffer:
                        buffer.pop()
                    continue
                if byte < 0x20 and byte != 0x09:
                    continue
                if len(buffer) < 512:
                    buffer.append(byte)

        timer_handle: asyncio.TimerHandle | None = None

        def on_timeout() -> None:
            finish((None, "expired"))

        loop.add_reader(fd, on_readable)
        remaining = max(0.0, deadline_monotonic - loop.time())
        timer_handle = loop.call_later(remaining, on_timeout)
        try:
            result = await future
            return result
        except asyncio.CancelledError:
            if on_cancel is not None:
                on_cancel()
            raise
        finally:
            with contextlib.suppress(Exception):
                loop.remove_reader(fd)
            if timer_handle is not None:
                timer_handle.cancel()

    async def _tty_decision(
        self,
        *,
        title: str,
        display: ApprovalDisplay | Mapping[str, Any],
        challenge: str,
        accept_word: str,
        deny_phrase: str,
        deadline_monotonic: float,
        prompt: ApprovalPrompt | None,
        on_cancel: Callable[[], None] | None = None,
    ) -> tuple[str | None, str | None, int]:
        """Return (decision approved/denied/None, close reason, ack latency ns)."""
        fd = self._check_tty()
        out_fd, owned_output = self._resolve_tty_output(fd)

        def write(text: str) -> None:
            self._write_fd(out_fd, text)

        original = self._enter_raw(fd)
        self._active_prompt = True
        started = time.monotonic_ns()
        try:
            lines = self._headline(title, display)
            required = f"{accept_word} {challenge}"
            lines.append(f"Type exactly: {required}")
            lines.append(
                f"Or type: {deny_phrase}   (Enter alone never confirms; Escape/Ctrl+C stops)"
            )
            if not self._write_fd(out_fd, "\n".join(lines) + "\n> "):
                raise ApprovalSurfaceError("trusted approval details could not be displayed")
            self._sample(self.present_latency_samples_ns, time.monotonic_ns() - started)
            while True:
                if time.monotonic() >= deadline_monotonic:
                    write("\n[approval closed: expired]\n")
                    return None, "expired", 0
                line, error = await self._await_tty_line(
                    fd=fd,
                    deadline_monotonic=deadline_monotonic,
                    prompt=prompt,
                    kind="approval",
                    on_cancel=on_cancel,
                )
                if error is not None:
                    if error == "ctrl_c":
                        self.controller.trip(StopReason.CTRL_C)
                    elif error == "escape":
                        self.controller.trip(StopReason.USER_ESCAPE)
                    reason = "stopped" if error in ("ctrl_c", "escape") else error
                    message = (
                        "[approval closed: stopped]\n"
                        if reason == "stopped"
                        else (
                            "[approval closed: expired]\n"
                            if error == "expired"
                            else "[approval closed]\n"
                        )
                    )
                    write("\n" + message)
                    return None, reason, time.monotonic_ns() - started
                if line is None:
                    return None, "cancelled", time.monotonic_ns() - started
                entered = line.strip()
                ack_started = time.monotonic_ns()
                if not entered:
                    write("\nEnter alone does not approve. Type the exact challenge.\n> ")
                    continue
                lowered = " ".join(entered.lower().split())
                if lowered == required.lower():
                    latency = time.monotonic_ns() - ack_started
                    self._sample(self.ack_latency_samples_ns, latency)
                    write("\n[approval recorded: approved locally]\n")
                    return "approved", None, latency
                if lowered == deny_phrase.lower() or lowered.startswith(deny_phrase.lower() + " "):
                    latency = time.monotonic_ns() - ack_started
                    self._sample(self.ack_latency_samples_ns, latency)
                    write("\n[approval recorded: denied locally]\n")
                    return "denied", None, latency
                write("\nChallenge did not match. Type the exact phrase or Escape to stop.\n> ")
        except asyncio.CancelledError:
            if self._active_prompt:
                write("\n[approval closed: cancelled]\n")
            raise
        finally:
            self._active_prompt = False
            self._restore(fd, original)
            if owned_output:
                with contextlib.suppress(OSError):
                    os.close(out_fd)

    # -- native macOS bridge --------------------------------------------
    def _notify_host_cancel(self, prompt_id: str) -> None:
        bridge = self.bridge
        if bridge is None:
            return
        body = {"type": "approval_cancel", "prompt_id": prompt_id}
        try:
            if self.notify_host is not None:
                self.notify_host("event", body)
            else:
                notifier = getattr(bridge, "notify", None)
                if callable(notifier):
                    notifier("event", body)
        except Exception:
            pass

    async def _call_host_approval(
        self, body: Mapping[str, Any], *, deadline_monotonic: float
    ) -> Mapping[str, Any] | None:
        bridge = self.bridge
        if bridge is None:
            raise ApprovalSurfaceError("native macOS approval bridge is unavailable")
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        timeout_s = max(0.1, min(self.bridge_timeout_s, deadline_monotonic - loop.time() + 2.0))

        def worker() -> None:
            try:
                answer = bridge.call("approve", dict(body), timeout_s=timeout_s)
            except Exception as exc:
                if not loop.is_closed():
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(_set_exception, future, exc)
                return
            if not loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(_set_result, future, answer)

        thread = threading.Thread(target=worker, name="deskagent-host-approval", daemon=True)
        thread.start()
        remaining = max(0.0, deadline_monotonic - loop.time())
        try:
            return await asyncio.wait_for(future, timeout=remaining)
        except TimeoutError:
            return None

    async def _mac_approval(self, prompt: ApprovalPrompt) -> Approval | None:
        try:
            body = MacApprovalRequester._prompt_body(prompt)
        except ApprovalBridgeError:
            with contextlib.suppress(Exception):
                self.authority.confirm_approval(prompt, approved=False)
            return None
        loop = asyncio.get_running_loop()
        remaining_ns = max(0, prompt.expires_ns - self.authority.now_ns())
        deadline = loop.time() + remaining_ns / 1_000_000_000.0
        started = time.monotonic_ns()
        self._write(
            f"[native approval sheet requested: {safe_identifier(prompt.display.operation)}]\n"
        )
        self._sample(self.present_latency_samples_ns, time.monotonic_ns() - started)
        ack_started = 0
        try:
            answer = await self._call_host_approval(body, deadline_monotonic=deadline)
        except asyncio.CancelledError:
            self._notify_host_cancel(prompt.prompt_id)
            raise
        except Exception as exc:
            self._notify_host_cancel(prompt.prompt_id)
            raise ApprovalSurfaceError("native approval sheet failed") from exc
        if answer is None:
            self._notify_host_cancel(prompt.prompt_id)
            return None
        ack_started = time.monotonic_ns()
        try:
            approved = self._validate_mac_approval_answer(answer, prompt, body)
        except ApprovalBridgeError:
            return None
        finally:
            self._sample(self.ack_latency_samples_ns, time.monotonic_ns() - ack_started)
        if not approved:
            with contextlib.suppress(Exception):
                self.authority.confirm_approval(prompt, approved=False)
            return None
        try:
            return TrustedLocalDisplay(self.authority).confirm(prompt, approved=True)
        except (ApprovalError, StopRequested):
            return None

    @staticmethod
    def _validate_mac_approval_answer(
        answer: Mapping[str, Any], prompt: ApprovalPrompt, body: Mapping[str, Any]
    ) -> bool:
        if answer.get("ok") is not True:
            raise ApprovalBridgeError("native approval sheet failed")
        if answer.get("nonce_sha256") != body["nonce_sha256"]:
            raise ApprovalBridgeError("approval response nonce mismatch")
        if answer.get("prompt_id") != prompt.prompt_id:
            raise ApprovalBridgeError("approval response prompt mismatch")
        if answer.get("display_sha256") != body["display_sha256"]:
            raise ApprovalBridgeError("approval response display mismatch")
        epoch = answer.get("epoch")
        if type(epoch) is not int or epoch != prompt.display.epoch:
            raise ApprovalBridgeError("approval response epoch mismatch")
        if "expired" in answer and type(answer["expired"]) is not bool:
            raise ApprovalBridgeError("approval response expiry is malformed")
        if "invalidated" in answer and type(answer["invalidated"]) is not bool:
            raise ApprovalBridgeError("approval response invalidation is malformed")
        if answer.get("expired") is True or answer.get("invalidated") is True:
            return False
        approved = answer.get("approved")
        if type(approved) is not bool:
            raise ApprovalBridgeError("approval response is malformed")
        return approved

    # -- public providers ------------------------------------------------
    async def request_approval(self, intent: Intent, decision: Decision) -> Approval | None:
        """Executor/skill approval provider returning a RAM-only Approval or None."""
        self._last_prompt_id = None
        if self.status_callback is not None:
            with contextlib.suppress(Exception):
                self.status_callback("waiting_for_confirmation")
        prompt = begin_approval(intent, decision=decision, authority=self.authority)
        self._last_prompt_id = prompt.prompt_id
        if self.mode == "mac":
            return await self._mac_approval(prompt)
        loop = asyncio.get_running_loop()
        remaining_ns = max(0, prompt.expires_ns - self.authority.now_ns())
        deadline = loop.time() + remaining_ns / 1_000_000_000.0
        challenge = _challenge_from_text(prompt.nonce)

        def on_cancel() -> None:
            with contextlib.suppress(Exception):
                self.authority.confirm_approval(prompt, approved=False)

        try:
            decision_word, reason, _latency = await self._tty_decision(
                title="DeskAgent trusted local confirmation",
                display=prompt.display,
                challenge=challenge,
                accept_word="approve",
                deny_phrase="deny",
                deadline_monotonic=deadline,
                prompt=prompt,
                on_cancel=on_cancel,
            )
        except ApprovalSurfaceError:
            on_cancel()
            return None
        except asyncio.CancelledError:
            on_cancel()
            raise
        if decision_word != "approved":
            if reason not in ("stopped", "expired") or not self.controller.stopped:
                with contextlib.suppress(Exception):
                    self.authority.confirm_approval(prompt, approved=False)
            return None
        try:
            return TrustedLocalDisplay(self.authority).confirm(prompt, approved=True)
        except (ApprovalError, StopRequested):
            return None

    async def request_confirmation(
        self, intent: Intent, decision: Decision, rule_eval: Any
    ) -> bool:
        """Rule-required local confirmation provider (fresh deliberate action)."""
        del rule_eval
        if self.status_callback is not None:
            with contextlib.suppress(Exception):
                self.status_callback("waiting_for_confirmation")
        display = {
            "operation": f"{intent.op.value}:{intent.target}",
            "account": decision.display.get("account") or "",
            "recipient": decision.display.get("recipient"),
            "target": str(decision.display.get("target") or intent.target),
            "diff": decision.display.get("diff"),
            "amount": decision.display.get("amount"),
            "resolved_values": dict(decision.resolved_values),
            "resource_version": decision.resource_version,
            "policy_revision": decision.policy_revision,
            "task_id": decision.task_id,
            "epoch": decision.epoch,
        }
        if self.mode == "mac":
            return await self._mac_confirmation(display, decision, intent)
        loop = asyncio.get_running_loop()
        token = uuid.uuid4().hex
        challenge = _challenge_from_text(token)
        deadline = loop.time() + 30.0
        try:
            decision_word, _reason, _latency = await self._tty_decision(
                title="DeskAgent rule confirmation",
                display=display,
                challenge=challenge,
                accept_word="confirm",
                deny_phrase="deny",
                deadline_monotonic=deadline,
                prompt=None,
            )
        except ApprovalSurfaceError:
            return False
        return decision_word == "approved"

    async def _mac_confirmation(
        self,
        display: Mapping[str, Any],
        decision: Decision,
        intent: Intent,
    ) -> bool:
        del decision, intent
        prompt_id = str(uuid.uuid4())
        nonce = uuid.uuid4().hex
        try:
            body = build_approval_body(
                display,
                prompt_id=prompt_id,
                nonce_sha256=hashlib.sha256(nonce.encode("utf-8")).hexdigest(),
                expires_ns=int(self.authority.now_ns() + 30_000_000_000),
                operation_digest=uuid.uuid4().hex,
                intent_digest=uuid.uuid4().hex,
            )
        except ApprovalBridgeError:
            return False
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 30.0
        try:
            answer = await self._call_host_approval(body, deadline_monotonic=deadline)
        except asyncio.CancelledError:
            self._notify_host_cancel(prompt_id)
            raise
        if answer is None:
            self._notify_host_cancel(prompt_id)
            return False
        if answer.get("ok") is not True:
            return False
        if answer.get("nonce_sha256") != body["nonce_sha256"]:
            return False
        if answer.get("prompt_id") != prompt_id:
            return False
        if answer.get("display_sha256") != body["display_sha256"]:
            return False
        expected_epoch = display.get("epoch")
        if type(answer.get("epoch")) is not int or answer.get("epoch") != expected_epoch:
            return False
        if "expired" in answer and type(answer["expired"]) is not bool:
            return False
        if "invalidated" in answer and type(answer["invalidated"]) is not bool:
            return False
        if answer.get("expired") is True or answer.get("invalidated") is True:
            return False
        return answer.get("approved") is True


def _set_result(future: asyncio.Future[Any], value: Any) -> None:
    if not future.done():
        future.set_result(value)


def _set_exception(future: asyncio.Future[Any], exc: BaseException) -> None:
    if not future.done():
        future.set_exception(exc)


def _p95(values: list[int]) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int((len(ordered) - 1) * 0.95 + 0.9999) - 1))
    # Nearest-rank p95: ceil(0.95 * n)th sample (1-based).
    rank = max(1, min(len(ordered), int(0.95 * len(ordered) + 0.999999)))
    del index
    return ordered[rank - 1]

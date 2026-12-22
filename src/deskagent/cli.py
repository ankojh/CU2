"""Command-line entry point for DeskAgent's trusted operator surface.

Commands: doctor, run --profile NAME, skill run NAME, status, stop,
review RUN_ID and purge --scope ID. ``--json`` emits one stable, sanitized
machine-readable diagnostics document on stdout; interactive prompts and
approval surfaces always use the foreground TTY (Linux) or the signed native
AppKit host (macOS), never piped stdin, files or web surfaces.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import platform
import sys
import termios
from collections.abc import Mapping, Sequence
from typing import Any, NoReturn

from .operator.config import (
    DEFAULT_ACCOUNT,
    EXIT_BLOCKED,
    EXIT_CANCELLED,
    EXIT_FAILURE,
    PROFILE_NAMES,
    OperatorBlockedError,
    OperatorError,
    OperatorUsageError,
    escape_terminal_text,
    open_trusted_terminal_output,
    resolve_operator_paths,
    sanitize_json_value,
    write_terminal_fd,
)
from .operator.session import (
    LocalControlClient,
    LocalControlError,
    OperatorSession,
    SessionOutcome,
)
from .operator.status import (
    assert_foreground_tty,
    purge_scope,
    read_last_status,
    render_report_lines,
    render_status_lines,
    review_run,
    run_doctor,
)

__all__ = ["main"]


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise OperatorUsageError("invalid invocation", remediation=message)


def _write_err(text: str) -> None:
    with contextlib.suppress(Exception):
        sys.stderr.write(text + "\n")
        sys.stderr.flush()


def _is_macos_platform() -> bool:
    return sys.platform == "darwin" or platform.system() == "Darwin"


def _macos_cli_rejection(command: str) -> OperatorError:
    return OperatorError(
        f"command '{escape_terminal_text(command)}' is not supported by the macOS CLI",
        remediation=(
            "launch tasks and approvals only through the signed DeskAgent.app host; "
            "the macOS CLI permits only 'deskagent status' and 'deskagent stop' for an active run"
        ),
        exit_code=EXIT_BLOCKED,
        code="macos_cli_restricted",
    )


class _TTYLineReader:
    """Trusted local TTY line input without shell history or echo leakage."""

    def __init__(self, *, fd: int = 0, output_fd: int) -> None:
        self.fd = fd
        self.output_fd = output_fd

    def _write(self, text: str) -> None:
        if not write_terminal_fd(self.output_fd, text):
            raise OperatorBlockedError(
                "trusted foreground terminal output could not be written",
                remediation="run from a healthy foreground terminal; redirected output is never used",
            )

    def write_line(self, text: str) -> None:
        self._write(escape_terminal_text(text, max_length=1000) + "\n")

    def read_line(
        self,
        prompt: str,
        *,
        hidden: bool = True,
        max_bytes: int = 8192,
        flush_input: bool = False,
    ) -> str:
        assert_foreground_tty(self.fd)
        original = termios.tcgetattr(self.fd)
        attrs = termios.tcgetattr(self.fd)
        attrs[3] &= ~(termios.ECHO | termios.ICANON | termios.IEXTEN)
        attrs[6][termios.VMIN] = 1
        attrs[6][termios.VTIME] = 0
        buffer = bytearray()
        termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
        if flush_input:
            with contextlib.suppress(termios.error, OSError):
                termios.tcflush(self.fd, termios.TCIFLUSH)
        try:
            self._write(prompt)
            while True:
                chunk = os.read(self.fd, 1)
                if not chunk:
                    raise OperatorUsageError(
                        "trusted local input closed before a complete line was read",
                        remediation="run interactively in a foreground terminal",
                    )
                byte = chunk[0]
                if byte in (0x0A, 0x0D):
                    self._write("\n")
                    break
                if byte == 0x03:
                    self._write("\n")
                    raise KeyboardInterrupt
                if byte in (0x7F, 0x08):
                    if buffer:
                        buffer.pop()
                        if not hidden:
                            self._write("\b \b")
                    continue
                if byte < 0x20 and byte != 0x09:
                    continue
                if len(buffer) >= max_bytes:
                    raise OperatorUsageError("trusted input line exceeds the byte limit")
                buffer.append(byte)
                if not hidden:
                    self._write(chr(byte))
        finally:
            termios.tcsetattr(self.fd, termios.TCSANOW, original)
        try:
            return bytes(buffer).decode("utf-8", "strict")
        except UnicodeDecodeError as exc:
            raise OperatorUsageError("trusted input was not valid UTF-8") from exc


def _collect_run_inputs(
    session: OperatorSession,
    *,
    json_mode: bool,
) -> tuple[str, dict[str, str]] | int:
    del json_mode
    assert_foreground_tty(session.input_fd)
    output_fd, owned_output = open_trusted_terminal_output(session.input_fd, session.output)
    reader = _TTYLineReader(fd=session.input_fd, output_fd=output_fd)
    try:
        try:
            goal = ""
            while not goal.strip():
                goal = reader.read_line(
                    "Goal (input hidden, not stored in shell history): ",
                    hidden=True,
                    max_bytes=8192,
                ).strip()
            slots: dict[str, str] = {}
            for spec in session.profile.slots:
                value = ""
                while not value.strip():
                    value = reader.read_line(spec.prompt, hidden=spec.hidden, max_bytes=8192)
                slots[spec.name] = value
            reader.write_line("")
            for line in session.trust_summary_lines(slots=slots):
                reader.write_line(line)
            if session.profile.requires_workspace and session.workspace is not None:
                reader.write_line(
                    "Workspace will be created/verified owner-only (0700): "
                    + escape_terminal_text(session.workspace, max_length=512)
                )
            answer = reader.read_line(
                "Type 'run' to start, or anything else to cancel: ",
                hidden=False,
                max_bytes=64,
                flush_input=True,
            ).strip()
            if answer.lower() != "run":
                reader.write_line("cancelled: operator did not confirm the trusted scope")
                return EXIT_CANCELLED
            return goal, slots
        except KeyboardInterrupt:
            reader.write_line("cancelled: interrupted before dispatch")
            return EXIT_CANCELLED
    finally:
        if owned_output:
            with contextlib.suppress(OSError):
                os.close(output_fd)


def _emit_payload(payload: Mapping[str, Any], *, json_mode: bool) -> None:
    if json_mode:
        sys.stdout.write(
            json.dumps(
                sanitize_json_value(dict(payload)),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
            )
            + "\n"
        )
        sys.stdout.flush()


def _emit_error(error: OperatorError, *, json_mode: bool) -> None:
    payload = error.to_dict()
    payload["v"] = 1
    payload["status"] = "BLOCKED" if error.exit_code == EXIT_BLOCKED else "FAILED"
    if error.exit_code == EXIT_CANCELLED:
        payload["status"] = "CANCELLED"
    payload["exit_code"] = error.exit_code
    if json_mode:
        _emit_payload(payload, json_mode=True)
    else:
        _write_err("error: " + escape_terminal_text(error.reason))
        if error.remediation:
            _write_err("remediation: " + escape_terminal_text(error.remediation))
        _write_err(f"exit code: {error.exit_code}")


def _render_outcome(outcome: SessionOutcome, *, json_mode: bool) -> None:
    if json_mode:
        _emit_payload(outcome.payload, json_mode=True)
        return
    lines = render_report_lines(
        outcome.payload,
        profile=outcome.profile,
        scope_id=outcome.scope_id,
        issues=list(outcome.issues) or None,
    )
    for line in lines:
        sys.stdout.write(line + "\n")
    sys.stdout.flush()


def _cmd_doctor(args: argparse.Namespace, *, json_mode: bool) -> int:
    paths = resolve_operator_paths()
    report = run_doctor(paths, workspace=args.workspace, live=bool(args.live))
    if json_mode:
        _emit_payload(report.payload, json_mode=True)
    else:
        for line in report.lines():
            sys.stdout.write(line + "\n")
        sys.stdout.flush()
    return report.exit_code


def _cmd_run(args: argparse.Namespace, *, json_mode: bool) -> int:
    paths = resolve_operator_paths()
    session = OperatorSession(
        paths,
        profile_name=args.profile,
        account=args.account,
        workspace=args.workspace,
        origin=args.origin,
        headless=bool(args.headless),
        mode="tty",
        input_fd=0,
        output=sys.stderr,
        require_foreground_tty=True,
        install_sigint=True,
        control_socket=True,
    )
    collected = _collect_run_inputs(session, json_mode=json_mode)
    if isinstance(collected, int):
        payload = {
            "v": 1,
            "ok": False,
            "status": "CANCELLED",
            "state": "stopped",
            "reason": "operator_cancelled",
            "exit_code": EXIT_CANCELLED,
            "profile": session.profile.id,
            "scope_id": "",
            "run_id": "",
        }
        _emit_payload(payload, json_mode=json_mode)
        return EXIT_CANCELLED
    goal, slots = collected
    try:
        outcome = asyncio.run(session.run(goal=goal, slots=slots))
    except KeyboardInterrupt:
        _write_err("cancelled: interrupted")
        payload = {
            "v": 1,
            "ok": False,
            "status": "CANCELLED",
            "state": "stopped",
            "reason": "ctrl_c",
            "exit_code": EXIT_CANCELLED,
            "profile": session.profile.id,
            "scope_id": "",
            "run_id": "",
        }
        _emit_payload(payload, json_mode=json_mode)
        return EXIT_CANCELLED
    _render_outcome(outcome, json_mode=json_mode)
    return outcome.exit_code


def _cmd_skill_run(args: argparse.Namespace, *, json_mode: bool) -> int:
    paths = resolve_operator_paths()
    session = OperatorSession(
        paths,
        skill_name=args.name,
        account=args.account,
        workspace=args.workspace,
        origin=args.origin,
        headless=bool(args.headless),
        mode="tty",
        input_fd=0,
        output=sys.stderr,
        require_foreground_tty=True,
        install_sigint=True,
        control_socket=True,
    )
    collected = _collect_run_inputs(session, json_mode=json_mode)
    if isinstance(collected, int):
        payload = {
            "v": 1,
            "ok": False,
            "status": "CANCELLED",
            "state": "stopped",
            "reason": "operator_cancelled",
            "exit_code": EXIT_CANCELLED,
            "profile": session.profile.id,
            "scope_id": "",
            "run_id": "",
        }
        _emit_payload(payload, json_mode=json_mode)
        return EXIT_CANCELLED
    goal, slots = collected
    try:
        outcome = asyncio.run(session.run(goal=goal, slots=slots))
    except KeyboardInterrupt:
        _write_err("cancelled: interrupted")
        payload = {
            "v": 1,
            "ok": False,
            "status": "CANCELLED",
            "state": "stopped",
            "reason": "ctrl_c",
            "exit_code": EXIT_CANCELLED,
            "profile": session.profile.id,
            "scope_id": "",
            "run_id": "",
        }
        _emit_payload(payload, json_mode=json_mode)
        return EXIT_CANCELLED
    _render_outcome(outcome, json_mode=json_mode)
    return outcome.exit_code


def _cmd_status(_args: argparse.Namespace, *, json_mode: bool) -> int:
    paths = resolve_operator_paths()
    try:
        response = LocalControlClient(paths).request("status")
    except LocalControlError:
        last = read_last_status(paths)
        if last is None:
            payload: dict[str, Any] = {
                "v": 1,
                "ok": True,
                "active": False,
                "state": "idle",
                "status": "IDLE",
                "exit_code": 0,
                "reason": "no_active_run",
            }
            if json_mode:
                _emit_payload(payload, json_mode=True)
            else:
                print("status: idle (no active or recorded run)")
            return 0
        payload = dict(last)
        payload["v"] = 1
        payload["ok"] = True
        payload["active"] = False
        if json_mode:
            _emit_payload(payload, json_mode=True)
        else:
            for line in render_status_lines(payload):
                sys.stdout.write(line + "\n")
            sys.stdout.flush()
        return 0
    if response.get("ok") is not True:
        raise LocalControlError(
            "local status request was refused",
            remediation="check ownership/permissions of the private control socket",
        )
    status = response.get("status", {})
    payload = dict(status) if isinstance(status, Mapping) else {}
    payload.update({"v": 1, "ok": True, "active": True})
    if json_mode:
        _emit_payload(payload, json_mode=True)
    else:
        state = escape_terminal_text(payload.get("state", "unknown"))
        profile = escape_terminal_text(payload.get("profile", ""))
        run_id = escape_terminal_text(payload.get("run_id", ""))
        print(f"status: active ({state}) profile={profile} run={run_id}")
    return 0


def _cmd_stop(_args: argparse.Namespace, *, json_mode: bool) -> int:
    paths = resolve_operator_paths()
    try:
        response = LocalControlClient(paths).request("stop")
    except LocalControlError as exc:
        raise OperatorError(
            exc.reason,
            remediation=exc.remediation
            or "start a run in a foreground terminal, then stop it from another terminal",
            exit_code=EXIT_BLOCKED,
            code="no_active_run",
        ) from exc
    if response.get("ok") is not True:
        raise OperatorError(
            "local stop request was refused",
            remediation="check the control socket peer ownership and permissions",
            exit_code=EXIT_BLOCKED,
            code="stop_refused",
        )
    payload = dict(response)
    payload["v"] = 1
    payload["ok"] = True
    payload["exit_code"] = 0
    if json_mode:
        _emit_payload(payload, json_mode=True)
    else:
        print(
            "stopped: stop fence asserted "
            f"(epoch {payload.get('epoch')}, fence_ns {payload.get('fence_ns')})"
        )
    return 0


def _cmd_review(args: argparse.Namespace, *, json_mode: bool) -> int:
    paths = resolve_operator_paths()
    report = review_run(paths, args.run_id)
    if json_mode:
        _emit_payload(report.payload, json_mode=True)
    else:
        for line in report.lines():
            sys.stdout.write(line + "\n")
        sys.stdout.flush()
    return report.exit_code


def _cmd_purge(args: argparse.Namespace, *, json_mode: bool) -> int:
    paths = resolve_operator_paths()
    payload, exit_code = purge_scope(
        paths,
        args.scope,
        review_unresolved=bool(args.review_unresolved),
    )
    if json_mode:
        _emit_payload(payload, json_mode=True)
    else:
        if payload.get("ok"):
            print(
                "purged: "
                f"receipts={payload.get('receipts_deleted', 0)} "
                f"events={payload.get('events_deleted', 0)} "
                f"runs={payload.get('runs_deleted', 0)} "
                f"unresolved_preserved={payload.get('unresolved_preserved', 0)}"
            )
            if payload.get("remediation"):
                print(escape_terminal_text(payload["remediation"]))
        else:
            _write_err("error: " + escape_terminal_text(payload.get("reason", "purge refused")))
            if payload.get("receipt_ids"):
                _write_err("unresolved receipts: " + ", ".join(payload["receipt_ids"]))
            if payload.get("remediation"):
                _write_err("remediation: " + escape_terminal_text(payload["remediation"]))
            _write_err(f"exit code: {exit_code}")
    return exit_code


def _build_parser() -> _Parser:
    parser = _Parser(
        prog="deskagent",
        description="DeskAgent trusted operator CLI (foreground TTY or signed macOS host)",
    )
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)

    doctor = sub.add_parser("doctor", help="check runtime, SDK, lanes, storage and receipts")
    doctor.add_argument(
        "--live", action="store_true", help="allow explicit local live smoke checks"
    )
    doctor.add_argument("--workspace", default=None, help="workspace root to validate")
    doctor.set_defaults(handler=_cmd_doctor)

    run = sub.add_parser("run", help="run a natural-language task with one named profile")
    run.add_argument("--profile", required=True, choices=PROFILE_NAMES)
    run.add_argument("--account", default=DEFAULT_ACCOUNT)
    run.add_argument("--workspace", default=None)
    run.add_argument("--origin", default=None)
    run.add_argument("--headless", action="store_true")
    run.set_defaults(handler=_cmd_run)

    skill = sub.add_parser("skill", help="run a reviewed local skill")
    skill_sub = skill.add_subparsers(dest="skill_command", required=True, parser_class=_Parser)
    skill_run = skill_sub.add_parser("run", help="run one reviewed skill explicitly")
    skill_run.add_argument("name")
    skill_run.add_argument("--account", default=DEFAULT_ACCOUNT)
    skill_run.add_argument("--workspace", default=None)
    skill_run.add_argument("--origin", default=None)
    skill_run.add_argument("--headless", action="store_true")
    skill_run.set_defaults(handler=_cmd_skill_run)

    status = sub.add_parser("status", help="show active or last terminal status")
    status.set_defaults(handler=_cmd_status)

    stop = sub.add_parser("stop", help="request stop for the active operator run")
    stop.set_defaults(handler=_cmd_stop)

    review = sub.add_parser("review", help="review a journaled run and pending effects")
    review.add_argument("run_id")
    review.set_defaults(handler=_cmd_review)

    purge = sub.add_parser("purge", help="apply journal retention for a scope")
    purge.add_argument("--scope", required=True)
    purge.add_argument("--review-unresolved", action="store_true")
    purge.set_defaults(handler=_cmd_purge)

    # Ticket 14: register ticketed ``learn ...`` commands on the same parser.
    # The operator is lazy: nothing opens storage, a TTY, display or credential
    # until a learn handler actually runs.  On macOS main() still rejects every
    # learn command before its handler (CLI remains stop/status only).
    from .learning.commands import register_commands
    from .operator.learning import LinuxLearningOperator

    register_commands(parser, LinuxLearningOperator())
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    json_mode = "--json" in raw_args
    filtered = [arg for arg in raw_args if arg != "--json"]
    parser = _build_parser()
    try:
        args = parser.parse_args(filtered)
        if _is_macos_platform() and getattr(args, "command", "") not in {"status", "stop"}:
            raise _macos_cli_rejection(str(getattr(args, "command", "")))
        handler = args.handler
        return int(handler(args, json_mode=json_mode))
    except KeyboardInterrupt:
        payload = {
            "v": 1,
            "ok": False,
            "status": "CANCELLED",
            "state": "stopped",
            "reason": "ctrl_c",
            "exit_code": EXIT_CANCELLED,
        }
        if json_mode:
            _emit_payload(payload, json_mode=True)
        else:
            _write_err("cancelled")
            _write_err(f"exit code: {EXIT_CANCELLED}")
        return EXIT_CANCELLED
    except OperatorError as exc:
        _emit_error(exc, json_mode=json_mode)
        return exc.exit_code
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 0
        return code
    except Exception as exc:
        error = OperatorError(
            f"unexpected_failure:{type(exc).__name__}",
            remediation="run deskagent doctor and inspect the private log-free diagnostics",
            exit_code=EXIT_FAILURE,
            code="operator_failure",
        )
        _emit_error(error, json_mode=json_mode)
        return EXIT_FAILURE


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Bundled arm64 worker for the DeskAgent macOS AppKit host.

The host launches this strict bootstrap with anonymous stdio pipes and the
private control descriptor on fd 2.  The nonce handshake is mandatory and the
idle/selftest task path remains exactly compatible with ticket 09.  Ticket 12
extends the worker with the trusted operator runtime:

* trusted intent arrives only as an ``I`` frame on the private control pipe
  (never argv, environment, files, web or piped stdin);
* provider credentials are requested from the signed host KeyStore and read
  from the private ``C`` frame;
* approvals go through the host's native AppKit sheet (never a TTY fallback on
  macOS);
* the host ``S`` priority-stop frame latches a fence synchronously, rejects
  unpublished launches and trips any published session before acknowledgement/
  UI, then lets the controller return a clean CANCELLED/UNCERTAIN outcome;
* stable journal/knowledge/scope/lease paths resolve from passwd, not from the
  per-launch ``HOME`` directory supplied by the host.
"""

from __future__ import annotations

import contextlib
import os
import select
import sys
import threading
import time
from typing import Any

from deskagent.drivers.desktop.macos import (
    HostMessage,
    MacHostBridge,
    MacOSProbe,
)


def _prepare_control_stdio() -> None:
    """Move fd2 control pipe aside so Python stderr remains writable/safe."""
    if os.environ.get("DESKAGENT_CONTROL_FD") != "2":
        return
    with contextlib.suppress(Exception):
        control_dup = os.dup(2)
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, 2)
        os.close(devnull)
        os.environ["DESKAGENT_CONTROL_FD"] = str(control_dup)


class _RunCoordinator:
    """Single-lock publication/fence state for intent runs and host stop.

    ``fence`` latches the stop under the same lock used by ``publish`` and
    ``clear``.  Either publication happens first (and the fence trips that
    exact session), or the fence happens first (and publication is rejected),
    so a stop during worker setup can never let a task run while the host
    awaits priority-stop acknowledgement.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._session: Any = None
        self._thread: threading.Thread | None = None
        self._fenced = False
        self._reason: str | None = None
        self._closed = False

    @property
    def fenced(self) -> bool:
        with self._lock:
            return self._fenced or self._closed

    @property
    def reason(self) -> str | None:
        with self._lock:
            return self._reason

    def launch(
        self,
        payload: bytes,
        bridge: MacHostBridge,
        probe: MacOSProbe,
        notify: Any,
        stop_event: threading.Event,
    ) -> str:
        """Reserve the run slot and start the intent thread, or return fenced/busy."""
        with self._lock:
            if self._fenced or self._closed or stop_event.is_set():
                return "fenced"
            existing = self._thread
            if existing is not None and existing.is_alive():
                return "busy"
            thread = threading.Thread(
                target=_run_intent_thread,
                args=(payload, bridge, probe, self, notify, stop_event),
                name="deskagent-operator-run",
                daemon=True,
            )
            self._thread = thread
        thread.start()
        return "started"

    def publish(self, session: Any) -> bool:
        """Publish a setup session; false means stop fenced before launch."""
        with self._lock:
            if self._fenced or self._closed or self._reason is not None:
                return False
            if self._thread is not threading.current_thread():
                return False
            self._session = session
            return True

    def clear(self, session: Any = None) -> None:
        with self._lock:
            if session is None or self._session is session:
                self._session = None
            if self._thread is threading.current_thread():
                self._thread = None

    def fence(self, reason: str) -> Any:
        """Latch stop synchronously and trip the published session, if any."""
        with self._lock:
            self._fenced = True
            if self._reason is None:
                self._reason = reason
            session = self._session
        if session is not None:
            with contextlib.suppress(Exception):
                session.stop(reason)
        return session

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._fenced = True

    def thread(self) -> threading.Thread | None:
        with self._lock:
            return self._thread


def main() -> int:
    _prepare_control_stdio()
    try:
        bridge = MacHostBridge.from_inherited()
        probe = MacOSProbe(bridge=bridge)
    except Exception as exc:
        with contextlib.suppress(Exception):
            sys.stderr.write(f"worker handshake failed: {type(exc).__name__}\n")
        return 2
    state: dict[str, Any] = {
        "operation": "idle",
        "task": None,
        "stopped": False,
        "last_heartbeat": time.monotonic(),
    }
    stop_event = threading.Event()
    stop_lock = threading.Lock()
    coordinator = _RunCoordinator()

    def mark_stopped() -> None:
        with stop_lock:
            state["stopped"] = True
            state["operation"] = "stopped"
        stop_event.set()

    def notify(kind: str, body: dict[str, Any]) -> None:
        with contextlib.suppress(Exception):
            bridge.notify(kind, body)

    def start_intent(payload: bytes) -> None:
        result = coordinator.launch(payload, bridge, probe, notify, stop_event)
        if result == "busy":
            notify(
                "event",
                {
                    "type": "session_status",
                    "state": "blocked",
                    "status": "BLOCKED",
                    "reason": "run_already_active",
                },
            )

    def request_host_stop(reason: str) -> None:
        # Latch and trip any published session synchronously before ACKs/UI.
        coordinator.fence(reason)

    def on_task(message: HostMessage) -> None:
        args = dict(message.body)
        action = str(args.get("action", ""))
        if action == "verify_cua_window_state":
            threading.Thread(
                target=_verify_cua_window_state, args=(bridge, probe), daemon=True
            ).start()
            return
        if action == "run_operator":
            notify(
                "event",
                {
                    "type": "session_status",
                    "state": "blocked",
                    "status": "BLOCKED",
                    "reason": "trusted_intent_control_channel_required",
                },
            )
            return
        state["task"] = args
        state["operation"] = "session_ready"
        notify(
            "event",
            {"status": "session_ready", "active_operation": "session_ready"},
        )

    def on_heartbeat(message: HostMessage) -> None:
        del message
        state["last_heartbeat"] = time.monotonic()

    def on_stop(message: HostMessage) -> None:
        del message
        request_host_stop("host_stop")
        mark_stopped()

    # Register handlers BEFORE the handshake so a coalesced hello+task pipe read
    # can never drop the task callback or emit a spurious ACK.
    bridge.on_notification("task", on_task)
    bridge.on_notification("heartbeat", on_heartbeat)
    bridge.on_notification("cancel", on_stop)
    bridge.on_notification("shutdown", on_stop)
    bridge.on_notification("stopped", on_stop)
    try:
        bridge.start()
    except Exception as exc:
        with contextlib.suppress(Exception):
            sys.stderr.write(f"worker handshake failed: {type(exc).__name__}\n")
        return 2
    state["last_heartbeat"] = time.monotonic()

    priority_fd = getattr(bridge, "priority_fd", None)
    control_mode = getattr(bridge, "control_fd", None) is not None

    def announce_priority_stop(reason: str) -> None:
        notify("event", {"type": "priority_stop_ack", "reason": reason})

    def finish_host_stop(reason: str) -> None:
        # Fence the shared controller and latch launch rejection before any
        # acknowledgement notification (which may itself block).
        request_host_stop(reason)
        announce_priority_stop(reason)
        mark_stopped()

    def priority_loop() -> None:
        if control_mode:
            while not stop_event.is_set():
                reason = bridge.wait_priority_stop(0.05)
                if reason is not None:
                    finish_host_stop(reason)
                    return
                payload = bridge.read_control_intent(0.0)
                if payload is not None:
                    start_intent(payload)
            # The worker can also stop by itself, for example when it was stalled
            # and missed heartbeats. Still confirm a host stop that came meanwhile.
            reason = bridge.wait_priority_stop(0.1)
            if reason is not None:
                finish_host_stop(reason)
            return
        if not isinstance(priority_fd, int) or priority_fd < 0:
            return
        while not stop_event.is_set():
            try:
                ready, _, _ = select.select([priority_fd], [], [], 0.1)
            except (OSError, ValueError):
                finish_host_stop("ipc_disconnect")
                return
            if not ready:
                continue
            try:
                data = os.read(priority_fd, 64)
            except OSError:
                finish_host_stop("ipc_disconnect")
                return
            reason = data.decode("ascii", errors="ignore").strip() or "stop_command"
            finish_host_stop(reason)
            return

    priority_thread = threading.Thread(
        target=priority_loop, daemon=True, name="worker-priority-stop"
    )
    priority_thread.start()

    # Two missed 250 ms host heartbeats revoke and make the stale worker exit.
    while bridge.alive and not stop_event.is_set():
        if time.monotonic() - float(state["last_heartbeat"]) > 0.5:
            request_host_stop("watchdog_timeout")
            mark_stopped()
            break
        stop_event.wait(0.05)
    coordinator.close()
    priority_thread.join(timeout=0.3)
    thread = coordinator.thread()
    if isinstance(thread, threading.Thread) and thread.is_alive():
        thread.join(timeout=0.6)
    with contextlib.suppress(Exception):
        probe.close()
    bridge.close()
    return 0


def _safe_run_event(outcome: Any) -> dict[str, Any]:
    payload = getattr(outcome, "payload", {})
    status = str(getattr(outcome, "status", "FAILED"))
    exit_code = int(getattr(outcome, "exit_code", 5))
    reason = str(getattr(outcome, "reason", "operator_failure"))
    verdicts = payload.get("verdicts", []) if isinstance(payload, dict) else []
    completed: list[str] = []
    if isinstance(verdicts, list):
        for verdict in verdicts:
            if isinstance(verdict, dict) and str(verdict.get("state", "")).lower() in (
                "pass",
                "passes",
            ):
                completed.append(str(verdict.get("check_id", ""))[:64])
    outstanding = payload.get("outstanding_actions", []) if isinstance(payload, dict) else []
    event: dict[str, Any] = {
        "type": "run_complete",
        "status": status,
        "state": payload.get("state", "failed") if isinstance(payload, dict) else "failed",
        "reason": reason[:128],
        "run_id": str(getattr(outcome, "run_id", ""))[:128],
        "profile": str(getattr(outcome, "profile", ""))[:64],
        "scope_id": str(getattr(outcome, "scope_id", ""))[:128],
        "exit_code": exit_code,
        "completed_checks": completed,
        "outstanding_actions": [str(item)[:64] for item in outstanding if isinstance(item, str)]
        if isinstance(outstanding, list)
        else [],
        "estimated_cost_micro_usd": payload.get("estimated_cost_micro_usd", 0)
        if isinstance(payload, dict)
        else 0,
        "confirmed_cost_micro_usd": payload.get("confirmed_cost_micro_usd", 0)
        if isinstance(payload, dict)
        else 0,
    }
    raw_remaining = payload.get("remaining_goal") if isinstance(payload, dict) else None
    if raw_remaining is not None:
        try:
            from deskagent.knowledge.compile import RemainingGoal

            event["remaining_goal"] = RemainingGoal.from_dict(raw_remaining).to_dict()
        except Exception:
            pass
    return event


def _is_learning_intent(payload: bytes) -> bool:
    try:
        from deskagent.contracts.types import strict_json_loads

        raw = strict_json_loads(payload)
    except Exception:
        return False
    return (
        isinstance(raw, dict)
        and isinstance(raw.get("purpose"), str)
        and raw.get("purpose") in ("learn", "learn_capture")
    )


def _is_live_eval_intent(payload: bytes) -> bool:
    try:
        from deskagent.contracts.types import strict_json_loads

        raw = strict_json_loads(payload)
    except Exception:
        return False
    return (
        isinstance(raw, dict)
        and raw.get("purpose") == "live_eval"
        and set(raw) == {"v", "purpose", "action", "platform", "spend_cap_usd"}
    )


def _run_live_eval_thread(
    payload: bytes,
    bridge: MacHostBridge,
    paths: Any,
    coordinator: _RunCoordinator,
    notify: Any,
    stop_event: threading.Event,
) -> None:
    try:
        from deskagent.operator.config import OperatorError
        from deskagent.operator.live_eval import parse_live_eval_intent, run_worker_live_eval

        try:
            intent = parse_live_eval_intent(payload)
        except OperatorError as exc:
            notify(
                "event",
                {
                    "type": "live_eval_result",
                    "ok": False,
                    "status": "BLOCKED",
                    "reason": exc.reason[:128],
                },
            )
            return
        if coordinator.fenced or stop_event.is_set():
            return

        def host_notify(kind: str, body: Any) -> None:
            bridge.notify(kind, dict(body))

        run_worker_live_eval(
            intent=intent,
            bridge=bridge,
            paths=paths,
            notify=host_notify,
            stop_event=stop_event,
            publish=coordinator.publish,
            clear=coordinator.clear,
        )
    except Exception as exc:
        notify(
            "event",
            {
                "type": "live_eval_result",
                "ok": False,
                "status": "BLOCKED",
                "reason": f"worker_live_eval_failed:{type(exc).__name__}"[:128],
            },
        )


def _run_learning_thread(
    payload: bytes,
    bridge: MacHostBridge,
    probe: MacOSProbe,
    coordinator: _RunCoordinator,
    notify: Any,
    stop_event: threading.Event,
) -> None:
    del probe
    operator: Any = None
    try:
        from deskagent.operator.config import OperatorError, resolve_operator_paths
        from deskagent.operator.learning import (
            WorkerMacLearningOperator,
            parse_learning_intent,
            run_worker_learning_command,
        )

        paths = resolve_operator_paths()
        try:
            intent = parse_learning_intent(payload)
        except OperatorError as exc:
            notify(
                "event",
                {
                    "type": "learn_result",
                    "ok": False,
                    "exit_code": 3,
                    "command": "",
                    "reason": exc.reason[:128],
                },
            )
            return
        if coordinator.fenced or stop_event.is_set():
            return

        def host_notify(kind: str, body: Any) -> None:
            bridge.notify(kind, dict(body))

        operator = WorkerMacLearningOperator(
            paths=paths,
            intent=intent,
            bridge=bridge,
            notify=host_notify,
        )
        if not coordinator.publish(operator):
            return
        code = run_worker_learning_command(operator, intent)
        notify(
            "event",
            {
                "type": "learn_result",
                "ok": code == 0,
                "exit_code": int(code),
                "command": intent.command,
                "outputs": [str(item)[:256] for item in operator.outputs[-20:]],
            },
        )
    except Exception as exc:
        notify(
            "event",
            {
                "type": "learn_result",
                "ok": False,
                "exit_code": 5,
                "command": "",
                "reason": f"worker_learning_failed:{type(exc).__name__}"[:128],
            },
        )
    finally:
        coordinator.clear(operator)
        if operator is not None:
            with contextlib.suppress(Exception):
                operator.close()


def _run_intent_thread(
    payload: bytes,
    bridge: MacHostBridge,
    probe: MacOSProbe,
    coordinator: _RunCoordinator,
    notify: Any,
    stop_event: threading.Event,
) -> None:
    session: Any = None
    try:
        from deskagent.operator.config import (
            OperatorError,
            OperatorPaths,
            parse_worker_intent,
            resolve_operator_paths,
        )
        from deskagent.operator.session import OperatorSession

        paths: OperatorPaths = resolve_operator_paths()
        if _is_learning_intent(payload):
            _run_learning_thread(payload, bridge, probe, coordinator, notify, stop_event)
            return
        if _is_live_eval_intent(payload):
            _run_live_eval_thread(payload, bridge, paths, coordinator, notify, stop_event)
            return
        try:
            intent = parse_worker_intent(payload, default_workspace=paths.workspace_root)
        except OperatorError as exc:
            notify(
                "event",
                {
                    "type": "run_complete",
                    "status": "BLOCKED",
                    "state": "blocked",
                    "reason": exc.reason,
                    "exit_code": 3,
                    "run_id": "",
                    "profile": "",
                    "scope_id": "",
                },
            )
            return
        if coordinator.fenced or stop_event.is_set():
            return

        def host_notify(kind: str, body: Any) -> None:
            bridge.notify(kind, dict(body))

        session = OperatorSession(
            paths,
            skill_name=intent.explicit_skill,
            profile_name=None if intent.explicit_skill is not None else intent.profile,
            account=intent.account,
            workspace=intent.workspace,
            origin=intent.origin,
            headless=intent.headless,
            mode="mac",
            bridge=bridge,
            probe=probe,
            notify_host=host_notify,
            require_foreground_tty=False,
            install_sigint=False,
            control_socket=True,
        )
        # Atomic publish under the coordinator lock: a stop before this point
        # rejects the launch; a stop after it trips this exact session.
        if not coordinator.publish(session):
            return
        import asyncio

        outcome = asyncio.run(session.run(goal=intent.goal, slots=intent.slots))
        notify("event", _safe_run_event(outcome))
    except Exception as exc:
        notify(
            "event",
            {
                "type": "run_complete",
                "status": "FAILED",
                "state": "failed",
                "reason": f"worker_run_failed:{type(exc).__name__}",
                "exit_code": 5,
                "run_id": "",
                "profile": "",
                "scope_id": "",
            },
        )
    finally:
        coordinator.clear(session)


def _verify_cua_window_state(bridge: MacHostBridge, probe: MacOSProbe) -> None:
    """Run a real Cua get_window_state read; an AX/CG read is not a substitute."""
    try:
        caps = probe.capabilities()
        if not caps.available:
            bridge.notify(
                "event",
                {
                    "type": "cua_window_state",
                    "ok": False,
                    "error": "desktop_unavailable",
                    "detail": caps.reason or "blocked",
                },
            )
            return
        front = probe.front_window()
        if front is None:
            bridge.notify(
                "event",
                {"type": "cua_window_state", "ok": False, "error": "no_verified_window"},
            )
            return
        from deskagent.drivers.desktop import CuaClient, load_desktop_profile

        profile = load_desktop_profile()
        client = CuaClient(profile.manifest)
        try:
            client.start()
            result = client.get_window_state(
                pid=front.pid,
                window_id=front.window_id,
                tree_format="elements",
                include_screenshot=True,
                max_image_dimension=0,
                timeout_s=10.0,
            )
            snapshot = result.structured.get("snapshot_id")
            ok = bool(result.ok and isinstance(snapshot, str) and snapshot)
            bridge.notify(
                "event",
                {
                    "type": "cua_window_state",
                    "ok": ok,
                    "snapshot_id": snapshot if isinstance(snapshot, str) else "",
                    "error": None if ok else "get_window_state_failed",
                },
            )
        finally:
            client.close()
    except Exception as exc:
        with contextlib.suppress(Exception):
            bridge.notify(
                "event",
                {"type": "cua_window_state", "ok": False, "error": type(exc).__name__},
            )


if __name__ == "__main__":
    raise SystemExit(main())

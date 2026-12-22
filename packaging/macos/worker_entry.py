#!/usr/bin/env python3
"""Bundled arm64 worker bootstrap for the DeskAgent macOS AppKit host.

Ticket 12 wires the operator/session layer on top of this trusted bootstrap.
It performs only the strict inherited-descriptor nonce handshake, validates
the native host, and holds the process-private session until stop/shutdown.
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

    def mark_stopped() -> None:
        with stop_lock:
            state["stopped"] = True
            state["operation"] = "stopped"
        stop_event.set()

    def on_task(message: HostMessage) -> None:
        args = dict(message.body)
        action = str(args.get("action", ""))
        if action == "verify_cua_window_state":
            threading.Thread(
                target=_verify_cua_window_state, args=(bridge, probe), daemon=True
            ).start()
            return
        state["task"] = args
        state["operation"] = "session_ready"
        with contextlib.suppress(Exception):
            bridge.notify(
                "event",
                {"status": "session_ready", "active_operation": "session_ready"},
            )

    def on_heartbeat(message: HostMessage) -> None:
        del message
        state["last_heartbeat"] = time.monotonic()

    def on_stop(message: HostMessage) -> None:
        del message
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
        with contextlib.suppress(Exception):
            bridge.notify("event", {"type": "priority_stop_ack", "reason": reason})

    def priority_loop() -> None:
        if control_mode:
            while not stop_event.is_set():
                reason = bridge.wait_priority_stop(0.05)
                if reason is not None:
                    announce_priority_stop(reason)
                    mark_stopped()
                    return
        if not isinstance(priority_fd, int) or priority_fd < 0:
            return
        while not stop_event.is_set():
            try:
                ready, _, _ = select.select([priority_fd], [], [], 0.1)
            except (OSError, ValueError):
                announce_priority_stop("ipc_disconnect")
                mark_stopped()
                return
            if not ready:
                continue
            try:
                data = os.read(priority_fd, 64)
            except OSError:
                announce_priority_stop("ipc_disconnect")
                mark_stopped()
                return
            reason = data.decode("ascii", errors="ignore").strip() or "stop_command"
            announce_priority_stop(reason)
            mark_stopped()
            return

    threading.Thread(target=priority_loop, daemon=True, name="worker-priority-stop").start()

    # Two missed 250 ms host heartbeats revoke and make the stale worker exit.
    while bridge.alive and not stop_event.is_set():
        if time.monotonic() - float(state["last_heartbeat"]) > 0.5:
            mark_stopped()
            break
        stop_event.wait(0.05)
    with contextlib.suppress(Exception):
        probe.close()
    bridge.close()
    return 0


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

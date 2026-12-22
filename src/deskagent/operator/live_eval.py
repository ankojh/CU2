"""Signed-host live qualification bridge for the bundled macOS worker.

This is not a standalone CLI entrypoint.  The only caller is the signed
DeskAgent host worker after an explicit local AppKit menu action sends a
bounded private ``I``-frame intent.  Provider credentials and native approval
sheets flow over the existing private host bridge; no secret is accepted in
argv, environment, intent fields, files, or network listeners.
"""

from __future__ import annotations

import math
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, cast

from ..contracts.types import strict_json_loads
from .config import OperatorError, OperatorPaths, ensure_operator_dirs, ensure_private_dir

__all__ = [
    "LiveEvalIntent",
    "LiveEvaluationStop",
    "parse_live_eval_intent",
    "run_worker_live_eval",
]

_MAX_SPEND_CAP_USD = 100.0
_ALLOWED_FIELDS = {"v", "purpose", "action", "platform", "spend_cap_usd"}


@dataclass(frozen=True)
class LiveEvalIntent:
    purpose: str
    action: str
    platform: str
    spend_cap_usd: float


def parse_live_eval_intent(payload: bytes | str | Mapping[str, Any]) -> LiveEvalIntent:
    """Parse the exact bounded live-eval intent accepted from the signed host."""
    try:
        if isinstance(payload, (bytes, bytearray)):
            if len(payload) > 8192:
                raise ValueError("intent too large")
            raw_any: Any = strict_json_loads(bytes(payload))
        elif isinstance(payload, str):
            encoded = payload.encode("utf-8")
            if len(encoded) > 8192:
                raise ValueError("intent too large")
            raw_any = strict_json_loads(encoded)
        else:
            raw_any = dict(payload)
    except Exception as exc:
        raise OperatorError("live evaluation intent is malformed") from exc
    if not isinstance(raw_any, Mapping):
        raise OperatorError("live evaluation intent must be an object")
    raw = cast(Mapping[str, Any], raw_any)
    if set(raw) != _ALLOWED_FIELDS:
        raise OperatorError("live evaluation intent fields are not exact")
    if type(raw.get("v")) is not int or raw.get("v") != 1:
        raise OperatorError("live evaluation intent version must be 1")
    if raw.get("purpose") != "live_eval":
        raise OperatorError("live evaluation intent purpose is invalid")
    if raw.get("action") != "run":
        raise OperatorError("live evaluation intent action is invalid")
    if raw.get("platform") != "macos":
        raise OperatorError("live evaluation intent platform must be macos")
    spend = raw.get("spend_cap_usd")
    if (
        isinstance(spend, bool)
        or not isinstance(spend, (int, float))
        or not math.isfinite(float(spend))
        or not (0.0 < float(spend) <= _MAX_SPEND_CAP_USD)
    ):
        raise OperatorError("live evaluation spend cap must be between 0 and 100 USD")
    return LiveEvalIntent(
        purpose="live_eval",
        action="run",
        platform="macos",
        spend_cap_usd=float(spend),
    )


class LiveEvaluationStop:
    """Thread-safe stop latch shared by worker stop and every active phase.

    ``stop`` records the reason once and immediately trips every bound
    ``StopController``.  Controllers bound after a stop are tripped in
    ``bind_controller`` (returning False) so stop-before-bind and stop-between
    binds can never launch new work.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._stopped = False
        self._reason: str | None = None
        self._controllers: set[Any] = set()
        self._tripped: set[int] = set()

    @property
    def stopped(self) -> bool:
        with self._lock:
            return self._stopped

    @property
    def reason(self) -> str | None:
        with self._lock:
            return self._reason

    def stop(self, reason: str = "stop_command") -> None:
        raw = str(reason).strip() or "stop_command"
        safe_reason = raw[:64]
        with self._lock:
            if not self._stopped:
                self._stopped = True
                self._reason = safe_reason
            effective = self._reason or safe_reason
            controllers = [
                controller
                for controller in self._controllers
                if id(controller) not in self._tripped
            ]
            for controller in controllers:
                self._tripped.add(id(controller))
        for controller in controllers:
            controller.trip(effective)

    def bind_controller(self, controller: Any) -> bool:
        """Bind a phase controller, tripping it immediately if already stopped."""
        with self._lock:
            self._controllers.add(controller)
            if not self._stopped:
                return True
            reason = self._reason or "stop_command"
            trip = id(controller) not in self._tripped
            if trip:
                self._tripped.add(id(controller))
        if trip:
            controller.trip(reason)
        return False

    def unbind_controller(self, controller: Any) -> None:
        with self._lock:
            self._controllers.discard(controller)


class _WorkerLiveEvalSession:
    """Cooperative session handle published to the worker stop coordinator."""

    def __init__(self) -> None:
        self.stop_latch = LiveEvaluationStop()

    @property
    def stop_reason(self) -> str | None:
        return self.stop_latch.reason

    def stop(self, reason: str = "stop_command") -> None:
        self.stop_latch.stop(reason)


def run_worker_live_eval(
    *,
    intent: LiveEvalIntent,
    bridge: Any,
    paths: OperatorPaths,
    notify: Callable[[str, Mapping[str, Any]], None] | None = None,
    stop_event: Any = None,
    publish: Callable[[Any], bool] | None = None,
    clear: Callable[[Any], None] | None = None,
    run_live_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run the guarded evaluation entrypoint using only the signed host bridge."""
    if not callable(getattr(bridge, "call", None)) or not callable(
        getattr(bridge, "read_control_credential", None)
    ):
        raise OperatorError("signed native host bridge is required for live evaluation")
    if intent.platform != "macos" or intent.action != "run" or intent.purpose != "live_eval":
        raise OperatorError("live evaluation intent is not valid")
    session = _WorkerLiveEvalSession()
    if publish is not None and not publish(session):
        return {"ok": False, "status": "BLOCKED", "reason": "worker_fenced"}
    if session.stop_latch.stopped or (
        stop_event is not None and getattr(stop_event, "is_set", lambda: False)()
    ):
        session.stop("worker_stopped")
        if clear is not None:
            clear(session)
        result = {"ok": False, "status": "CANCELLED", "reason": "worker_stopped"}
        if notify is not None:
            notify("event", {"type": "live_eval_result", **result})
        return result
    try:
        ensure_operator_dirs(paths)
        live_root = paths.root / "live-eval"
        ensure_private_dir(live_root, label="live evaluation root")
        out_root = live_root / "reports"
        state_root = live_root / "state"
        ensure_private_dir(out_root, label="live evaluation reports")
        ensure_private_dir(state_root, label="live evaluation state")

        from .session import HostBridgeKeychain

        if run_live_fn is None:
            from bench.evaluate import run_live as run_live_entrypoint

            run_live_fn = run_live_entrypoint
        from bench.evaluate import LiveAttemptDependencies

        dependencies = LiveAttemptDependencies(
            platform_name="macos",
            bridge=bridge,
            credential_store=HostBridgeKeychain(bridge),
            desktop_fixture_opt_in=True,
            stop_latch=session.stop_latch,
        )
        result = run_live_fn(
            platform_name="macos",
            live=True,
            spend_cap_usd=intent.spend_cap_usd,
            out_root=out_root,
            state_root=state_root,
            dependencies=dependencies,
        )
        safe_result: dict[str, Any] = {}
        if isinstance(result, Mapping):
            for key in (
                "ok",
                "status",
                "reason",
                "attempts",
                "matrix_attempts",
                "explicit_attempts",
                "incomplete",
                "overall_status",
                "preserved_platforms",
                "cancelled",
            ):
                if key in result:
                    value = result[key]
                    if isinstance(value, (bool, int, float, str, list)) or value is None:
                        safe_result[key] = value[:50] if isinstance(value, list) else value
        safe_result.setdefault("ok", False)
        safe_result.setdefault("status", "BLOCKED")
        if session.stop_reason is not None or safe_result.get("status") == "CANCELLED":
            safe_result["ok"] = False
            safe_result["status"] = "CANCELLED"
            safe_result["reason"] = "worker_stopped"
            safe_result["cancelled"] = True
        if notify is not None:
            notify("event", {"type": "live_eval_result", **safe_result})
        return safe_result
    except Exception as exc:
        safe_result = {
            "ok": False,
            "status": "BLOCKED",
            "reason": f"live_eval_failed:{type(exc).__name__}"[:128],
        }
        if notify is not None:
            notify("event", {"type": "live_eval_result", **safe_result})
        return safe_result
    finally:
        if clear is not None:
            clear(session)

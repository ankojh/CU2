"""Provider-free contract tests for the signed-host live evaluation bridge."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from bench.evaluate import LiveAttemptDependencies

from deskagent.operator.config import OperatorError, resolve_operator_paths
from deskagent.operator.live_eval import (
    LiveEvaluationStop,
    parse_live_eval_intent,
    run_worker_live_eval,
)
from deskagent.operator.session import HostBridgeKeychain


class _FakeHostBridge:
    def call(self, kind: str, body: Any, *, timeout_s: float | None = None) -> Any:
        del kind, body, timeout_s
        return {"ok": True}

    def read_control_credential(self, timeout_s: float = 0.0) -> bytes | None:
        del timeout_s
        return None


def test_live_eval_intent_is_exact_and_rejects_commands_paths_or_secrets() -> None:
    valid = parse_live_eval_intent(
        b'{"v":1,"purpose":"live_eval","action":"run","platform":"macos","spend_cap_usd":15}'
    )
    assert valid.spend_cap_usd == 15.0
    assert valid.platform == "macos"
    bad_payloads = [
        b'{"v":1,"purpose":"live_eval","action":"run","platform":"macos","spend_cap_usd":15,"script":"/bin/sh"}',
        b'{"v":1,"purpose":"live_eval","action":"run","platform":"macos","spend_cap_usd":15,"command":"eval"}',
        b'{"v":1,"purpose":"live_eval","action":"run","platform":"macos","spend_cap_usd":15,"api_key":"sk-secret"}',
        b'{"v":1,"purpose":"live_eval","action":"run","platform":"linux","spend_cap_usd":15}',
        b'{"v":1,"purpose":"live_eval","action":"run","platform":"macos","spend_cap_usd":0}',
        b'{"v":1,"purpose":"live_eval","action":"run","platform":"macos","spend_cap_usd":101}',
    ]
    for payload in bad_payloads:
        with pytest.raises(OperatorError):
            parse_live_eval_intent(payload)


def test_worker_live_eval_requires_bridge_and_uses_bridge_credential_store(
    tmp_path: Path,
) -> None:
    paths = resolve_operator_paths(state_root=tmp_path / "state")
    intent = parse_live_eval_intent(
        {
            "v": 1,
            "purpose": "live_eval",
            "action": "run",
            "platform": "macos",
            "spend_cap_usd": 2.5,
        }
    )
    with pytest.raises(OperatorError):
        run_worker_live_eval(intent=intent, bridge=object(), paths=paths)

    captured: dict[str, Any] = {}
    events: list[tuple[str, dict[str, Any]]] = []

    def fake_run_live(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        deps = kwargs["dependencies"]
        assert isinstance(deps, LiveAttemptDependencies)
        assert deps.platform_name == "macos"
        assert deps.bridge is bridge
        assert isinstance(deps.credential_store, HostBridgeKeychain)
        assert deps.desktop_fixture_opt_in is True
        assert isinstance(deps.stop_latch, LiveEvaluationStop)
        assert (
            Path(kwargs["out_root"]).resolve() == (paths.root / "live-eval" / "reports").resolve()
        )
        assert (
            Path(kwargs["state_root"]).resolve() == (paths.root / "live-eval" / "state").resolve()
        )
        assert kwargs["spend_cap_usd"] == 2.5
        return {
            "ok": True,
            "status": "BLOCKED",
            "reason": "host gates incomplete",
            "attempts": 1,
            "overall_status": "BLOCKED",
        }

    bridge = _FakeHostBridge()
    result = run_worker_live_eval(
        intent=intent,
        bridge=bridge,
        paths=paths,
        notify=lambda kind, body: events.append((kind, dict(body))),
        run_live_fn=fake_run_live,
    )
    assert result["ok"] is True
    assert result["status"] == "BLOCKED"
    assert captured["platform_name"] == "macos"
    assert captured["live"] is True
    assert events and events[-1][0] == "event"
    assert events[-1][1]["type"] == "live_eval_result"
    assert (paths.root.stat().st_mode & 0o777) == 0o700

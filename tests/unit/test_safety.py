"""Ticket 03 safety tests: policy, approvals, permits, stop and redaction.

These tests are deterministic and offline.  They use isolated fixtures only and
never inspect the operator's ambient display or private apps.  Native macOS
monitor tests use a temporary Python stand-in for the JSON-lines boundary.
Linux XI2 watchdog desktop tests, when available, run against a fresh Xvfb
display selected explicitly by the test.

Measurement note: synthetic Xvfb/XTest input-event-to-fence latency is measured
separately in the desktop-marked test (when libXtst is loadable in the test
environment).  Physical hardware input-event-to-fence latency is NOT MEASURED
and BLOCKED on this host; no hardware measurement is fabricated here.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import ctypes
import ctypes.util
import importlib
import json
import logging
import os
import pickle
import random
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import zlib
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

import pytest

import deskagent.safety.stop as stop_module
from deskagent.contracts import (
    ContractError,
    Effect,
    FakeClock,
    Frame,
    Intent,
    Node,
    Observation,
    Scope,
    StepOp,
    StopRequested,
    Task,
    default_effect_for_op,
    new_uuid4,
)
from deskagent.safety import (
    APPROVAL_EXPIRY_NS,
    APPROVAL_EXPIRY_S,
    DECISIONS,
    IMMUTABLE_CONTENT_FORBIDDEN,
    IMMUTABLE_PROHIBITIONS,
    PERMIT_EXPIRY_MS,
    PERMIT_EXPIRY_NS,
    Approval,
    ApprovalError,
    ApprovalPrompt,
    ContentFlow,
    ContentSink,
    DataSource,
    Decision,
    DecisionRecord,
    DispatchGate,
    EncodedImage,
    HeartbeatSource,
    HeldInputs,
    LinuxX11Watchdog,
    ManagedTerminalWatchdog,
    MemberSpec,
    NativeInputMonitorBridge,
    OperationSpec,
    Permit,
    PermitAuthority,
    PermitError,
    PolicyDenied,
    PolicyProfile,
    ProfileError,
    RawImage,
    Region,
    ResumeRejected,
    StopController,
    StopReason,
    Surface,
    SuspendDetector,
    TargetSpec,
    TrustedLocalDisplay,
    VirtualDevice,
    WatchdogHealth,
    WatchdogSupervisor,
    WatchdogUnavailable,
    authorize,
    begin_approval,
    canonical_digest,
    classify,
    clear_local_secrets,
    consume,
    default_profile_path,
    load_profile,
    log_safe,
    mask_text,
    redact,
    redact_for_log,
    register_local_secret,
    safe_log_record,
    send_local_stop_command,
    unregister_local_secret,
)
from deskagent.safety.scope import operation_payload

# Captured before the autouse offline fixture swaps socket.socket/connect.  The
# owner-only AF_UNIX stop command test restores only local AF_UNIX connect; no
# INET/DNS/outbound socket is ever opened.
_REAL_SOCKET_TYPE = socket.socket
_REAL_SOCKET_CONNECT = socket.socket.connect
_REDACT_MODULE = importlib.import_module("deskagent.safety.redact")

TASK_ID = "11111111-1111-4111-8111-111111111111"
SCOPE_ID = "22222222-2222-4222-a222-222222222222"
OTHER_SCOPE_ID = "66666666-6666-4666-a666-666666666666"
RUN_ID = "33333333-3333-4333-9333-333333333333"
WINDOW_ID = "win:1"
DEFAULT_ALLOW = (
    "op1",
    "save_op",
    "send_op",
    "edit_op",
    "purchase_op",
    "upload_file",
    "run_command",
    "terminal",
    "skill1",
    "skill_member_a",
    "skill_member_b",
    "denied_member",
    "blocked_member",
    "password_member",
    "terminal_member",
    "permissions_change",
    "unregistered_member",
    "restricted_op",
    "allowed_op",
)


@pytest.fixture(autouse=True)
def _isolate_safety_globals() -> Iterator[None]:
    DECISIONS.clear()
    clear_local_secrets()
    try:
        yield
    finally:
        DECISIONS.clear()
        clear_local_secrets()


@dataclass
class Env:
    controller: StopController
    authority: PermitAuthority
    scope: Scope
    task: Task
    clock: FakeClock | None = None


# ---------------------------------------------------------------------------
# Model builders and small helpers
# ---------------------------------------------------------------------------


def _scope(
    *,
    id: str = SCOPE_ID,
    account: str = "acct-1",
    roots: tuple[str, ...] = ("/work", "/data"),
    origins: tuple[str, ...] = ("https://example.com",),
    windows: tuple[str, ...] = (WINDOW_ID,),
    policy_rev: int = 1,
) -> Scope:
    return Scope.model_validate(
        {
            "v": 1,
            "id": id,
            "account": account,
            "roots": list(roots),
            "origins": list(origins),
            "windows": list(windows),
            "policy_rev": policy_rev,
        }
    )


def _default_slots() -> dict[str, dict[str, Any]]:
    return {
        "value": {"kind": "text", "value": "hello", "origin": "user"},
        "query": {"kind": "text", "value": "hello", "origin": "user"},
        "key_enter": {"kind": "text", "value": "Enter", "origin": "user"},
        "key_tab": {"kind": "text", "value": "Tab", "origin": "user"},
        "url_user": {"kind": "text", "value": "https://example.com/page", "origin": "user"},
        "recipient_user": {"kind": "text", "value": "bob@example.com", "origin": "user"},
        "recipient_other": {"kind": "text", "value": "eve@example.com", "origin": "user"},
        "path_user": {"kind": "text", "value": "/work/out.txt", "origin": "user"},
        "account_user": {"kind": "text", "value": "acct-1", "origin": "user"},
        "account_other": {"kind": "text", "value": "acct-2", "origin": "user"},
        "rule_user": {"kind": "text", "value": "allow_all", "origin": "user"},
        "tool_user": {"kind": "text", "value": "op1", "origin": "user"},
    }


def _task(
    *,
    profile: str = "default",
    scope_id: str = SCOPE_ID,
    slots: Mapping[str, Mapping[str, Any]] | None = None,
    allow: tuple[str, ...] = DEFAULT_ALLOW,
) -> Task:
    merged: dict[str, dict[str, Any]] = _default_slots()
    if slots is not None:
        merged.update({name: dict(slot) for name, slot in slots.items()})
    return Task.model_validate(
        {
            "v": 1,
            "id": TASK_ID,
            "profile": profile,
            "goal": "Safety test task",
            "scope_id": scope_id,
            "slots": merged,
            "checks": [],
            "allow": list(allow),
            "deadline_ms": 5000,
        }
    )


def _intent(
    *,
    action_id: str | None = None,
    op: str = "click",
    target: str = "n4",
    bindings: Mapping[str, Any] | None = None,
    effect: Effect | str | None = None,
    epoch: int = 0,
    lane: str = "browser",
    revision: int = 3,
    scope_id: str = SCOPE_ID,
) -> Intent:
    op_enum = StepOp(op)
    chosen_effect: Effect | str = effect if effect is not None else default_effect_for_op(op_enum)
    effect_text = chosen_effect.value if isinstance(chosen_effect, Effect) else str(chosen_effect)
    return Intent.model_validate(
        {
            "run_id": RUN_ID,
            "action_id": action_id or new_uuid4(),
            "epoch": epoch,
            "lane": lane,
            "op": op_enum.value,
            "target": target,
            "bindings": dict(bindings or {}),
            "scope_id": scope_id,
            "revision": revision,
            "before": [],
            "after": [],
            "effect": effect_text,
            "deadline_ns": 1_000_000,
        }
    )


def _node(
    ref: str = "n1",
    *,
    role: str = "button",
    label: str = "OK",
    enabled: bool = True,
    visible: bool = True,
    bounds: tuple[int, int, int, int] | None = None,
    actions: tuple[str, ...] = ("click",),
) -> Node:
    return Node.model_validate(
        {
            "ref": ref,
            "role": role,
            "label": label,
            "enabled": enabled,
            "visible": visible,
            "bounds": list(bounds) if bounds is not None else None,
            "actions": list(actions),
        }
    )


def _observation(
    *,
    id: str = "o7",
    scope_id: str = SCOPE_ID,
    lane: str = "browser",
    surface: str = "page",
    revision: int = 3,
    observed_ns: int = 1000,
    nodes: list[Node] | None = None,
    facts: Mapping[str, Any] | None = None,
    frame_id: str | None = "f1",
) -> Observation:
    return Observation.model_validate(
        {
            "v": 1,
            "id": id,
            "run_id": RUN_ID,
            "lane": lane,
            "scope_id": scope_id,
            "surface": surface,
            "revision": revision,
            "observed_ns": observed_ns,
            "nodes": list(nodes if nodes is not None else [_node()]),
            "facts": dict(facts if facts is not None else {"title": "Hello", "count": 2}),
            "frame_id": frame_id,
        }
    )


def _frame(
    *,
    id: str = "f1",
    window_id: str = WINDOW_ID,
    width: int = 8,
    height: int = 8,
) -> Frame:
    return Frame.model_validate(
        {
            "v": 1,
            "id": id,
            "encoded_width": width,
            "encoded_height": height,
            "crop_origin": [0, 0],
            "source_width": width,
            "source_height": height,
            "window_id": window_id,
            "scale": 1.0,
        }
    )


def _target(ref: str = "n4", **overrides: Any) -> TargetSpec:
    return replace(TargetSpec(ref=ref, role="button", label="OK"), **overrides)


def _op(id: str = "draft_name", effect: Effect = Effect.DRAFT, **overrides: Any) -> OperationSpec:
    return replace(
        OperationSpec(id=id, effect=effect, reversible=effect == Effect.DRAFT),
        **overrides,
    )


def _member(
    id: str = "skill_member_a",
    effect: Effect = Effect.DRAFT,
    **overrides: Any,
) -> MemberSpec:
    return replace(
        MemberSpec(id=id, effect=effect, reversible=effect == Effect.DRAFT),
        **overrides,
    )


def _env(
    *,
    clock: FakeClock | None = None,
    scope_overrides: Mapping[str, Any] | None = None,
    task_slots: Mapping[str, Mapping[str, Any]] | None = None,
    allow: tuple[str, ...] = DEFAULT_ALLOW,
    task_profile: str = "default",
) -> Env:
    scope = _scope(**dict(scope_overrides or {}))
    task = _task(profile=task_profile, slots=task_slots, allow=allow)
    controller = StopController(clock=clock) if clock is not None else StopController()
    authority = PermitAuthority(controller, clock=clock)
    return Env(controller=controller, authority=authority, scope=scope, task=task, clock=clock)


def _surface(env: Env, **overrides: Any) -> Surface:
    base = Surface(
        scope=env.scope,
        account=env.scope.account,
        lane="browser",
        origin="https://example.com",
        domain="example.com",
        targets={"n4": TargetSpec(ref="n4", role="button", label="OK")},
        controller=env.controller,
        authority=env.authority,
        watchdog=WatchdogHealth.managed_ready(),
    )
    if not overrides:
        return base
    return replace(base, **overrides)


def _draft_surface(env: Env, **overrides: Any) -> Surface:
    defaults: dict[str, Any] = {
        "targets": {"n4": TargetSpec(ref="n4", role="button", label="Name")},
        "operations": {"n4": _op("draft_name", Effect.DRAFT, reversible=True)},
    }
    defaults.update(overrides)
    return _surface(env, **defaults)


def _commit_intent(
    env: Env,
    *,
    op_id: str = "save_op",
    action_id: str | None = None,
    bindings: Mapping[str, Any] | None = None,
    epoch: int | None = None,
) -> Intent:
    return _intent(
        action_id=action_id,
        op="invoke",
        target=op_id,
        bindings=bindings,
        effect=Effect.COMMIT,
        epoch=env.controller.epoch if epoch is None else epoch,
    )


def _commit_surface(env: Env, op_id: str = "save_op", **overrides: Any) -> Surface:
    defaults: dict[str, Any] = {"operations": {op_id: _op(op_id, Effect.COMMIT)}}
    defaults.update(overrides)
    return _surface(env, **defaults)


def _approve(
    env: Env,
    intent: Intent,
    surface: Surface,
) -> tuple[Decision, ApprovalPrompt, Approval]:
    decision = classify(intent, env.task, surface)
    assert decision.allowed, (decision.reason, decision.reasons)
    prompt = begin_approval(intent, authority=env.authority)
    approval = TrustedLocalDisplay(env.authority).confirm(prompt)
    return decision, prompt, approval


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout_s: float = 3.0,
    interval_s: float = 0.005,
) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval_s)
    return predicate()


def _stopped(controller: StopController) -> bool:
    return controller.stopped


def _reason(controller: StopController) -> StopReason | None:
    return controller.reason


def _base_profile_data() -> dict[str, Any]:
    raw: Any = json.loads(default_profile_path().read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return cast(dict[str, Any], raw)


def _write_profile(tmp_path: Path, name: str, data: Mapping[str, Any]) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _solid_image(
    width: int = 8,
    height: int = 8,
    *,
    channels: int = 4,
) -> RawImage:
    color = bytes((0x11, 0x22, 0x33, 0x44))[:channels]
    pixels = (color * (width * height))[: width * height * channels]
    return RawImage(width=width, height=height, pixels=pixels, channels=channels)


def _place_bytes(image: RawImage, offset: int, payload: bytes) -> RawImage:
    if offset < 0 or offset + len(payload) > len(image.pixels):
        raise ValueError("payload does not fit into image")
    pixels = bytearray(image.pixels)
    pixels[offset : offset + len(payload)] = payload
    return RawImage(
        width=image.width, height=image.height, pixels=bytes(pixels), channels=image.channels
    )


def _decode_png(data: bytes) -> tuple[int, int, int, bytes]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    pos = 8
    width = 0
    height = 0
    color_type = 0
    idat = bytearray()
    while pos < len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        tag = data[pos + 4 : pos + 8]
        chunk = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if tag == b"IHDR":
            width, height, bit_depth, color_type, _compression, _filter, _interlace = struct.unpack(
                ">IIBBBBB", chunk
            )
            assert bit_depth == 8
        elif tag == b"IDAT":
            idat.extend(chunk)
        elif tag == b"IEND":
            break
    channels = 4 if color_type == 6 else 3
    raw = zlib.decompress(bytes(idat))
    stride = width * channels
    pixels = bytearray()
    offset = 0
    for _row in range(height):
        filter_type = raw[offset]
        offset += 1
        assert filter_type == 0
        pixels.extend(raw[offset : offset + stride])
        offset += stride
    return width, height, channels, bytes(pixels)


class _FakeWatchdog:
    def __init__(self, ready: bool) -> None:
        self.ready = ready

    def ready_for_resume(self) -> bool:
        return self.ready


# ---------------------------------------------------------------------------
# Policy: default deny, allow-lists, effects and prohibitions
# ---------------------------------------------------------------------------


def test_policy_denies_by_default_and_allows_reads_in_scope() -> None:
    env = _env()
    surface = _surface(env)
    read = _intent(op="inspect", target="n4", effect=Effect.READ)
    decision = classify(read, env.task, surface)
    assert decision.allowed is True
    assert decision.effect == Effect.READ
    assert decision.reason == "read_in_scope"
    assert decision.requires_approval is False
    assert decision.registered_operation is False
    assert decision.display["account"] == "acct-1"
    assert decision.display["target"] == "n4"

    unknown_target = _intent(op="inspect", target="missing", effect=Effect.READ)
    denied = classify(unknown_target, env.task, surface)
    assert denied.allowed is False
    assert denied.reason == "unknown_target"
    assert denied.effect == Effect.DENY

    unknown_click = _intent(op="click", target="n4", effect=Effect.DRAFT)
    denied = classify(unknown_click, env.task, surface)
    assert denied.allowed is False
    assert any("unregistered_effect" in reason for reason in denied.reasons)
    assert denied.effect == Effect.DENY

    denied_effect = _intent(op="inspect", target="n4", effect=Effect.DENY)
    denied = classify(denied_effect, env.task, surface)
    assert denied.allowed is False
    assert denied.reason == "denied_effect"

    missing_operation = _intent(op="invoke", target="op1", effect=Effect.READ)
    denied = classify(missing_operation, env.task, surface)
    assert denied.allowed is False
    assert denied.reason == "prohibition:unregistered_effect"


def test_policy_registered_reversible_draft_and_unregistered_effect_denied() -> None:
    env = _env()
    surface = _draft_surface(env)
    intent = _intent(op="fill", target="n4", bindings={"value": "hello"}, effect=Effect.DRAFT)
    decision = classify(intent, env.task, surface)
    assert decision.allowed is True
    assert decision.effect == Effect.DRAFT
    assert decision.reason == "registered_reversible_draft"
    assert decision.requires_approval is False
    assert decision.registered_operation is True
    assert decision.reversible is True

    no_spec = _surface(
        env,
        targets={"n4": TargetSpec(ref="n4", role="button", label="Name")},
    )
    denied = classify(intent, env.task, no_spec)
    assert denied.allowed is False
    assert any("unregistered_effect" in reason for reason in denied.reasons)

    non_reversible = _draft_surface(
        env,
        operations={"n4": _op("draft_name", Effect.DRAFT, reversible=False)},
    )
    denied = classify(intent, env.task, non_reversible)
    assert denied.allowed is False
    assert denied.reason == "prohibition:unregistered_effect"

    uncertain = _draft_surface(
        env,
        operations={"n4": _op("draft_name", Effect.DRAFT, known_effect=False)},
    )
    denied = classify(intent, env.task, uncertain)
    assert denied.allowed is False
    assert any("unregistered_effect" in reason for reason in denied.reasons)

    deny_spec = _draft_surface(
        env,
        operations={"n4": _op("draft_name", Effect.DENY)},
    )
    denied = classify(intent, env.task, deny_spec)
    assert denied.allowed is False
    assert denied.reason == "denied_effect"

    disabled_profile = replace(load_profile(), allow_reversible_drafts=False)
    denied = classify(intent, env.task, _draft_surface(env, profile=disabled_profile))
    assert denied.allowed is False
    assert denied.reason == "drafts_disabled"


def test_policy_registered_commit_requires_approval_and_display() -> None:
    env = _env()
    intent = _commit_intent(env)
    surface = _commit_surface(env)
    decision = classify(intent, env.task, surface)
    assert decision.allowed is True
    assert decision.effect == Effect.COMMIT
    assert decision.reason == "registered_commit_requires_approval"
    assert decision.requires_approval is True
    assert decision.required_display_fields == ("account", "target")
    assert decision.display == {
        "account": "acct-1",
        "recipient": None,
        "target": "save_op",
        "diff": None,
        "amount": None,
    }
    assert decision.registered_operation is True

    with pytest.raises(ApprovalError):
        authorize(intent, None, authority=env.authority)

    disabled = replace(load_profile(), allow_registered_operations=False)
    denied = classify(intent, env.task, _commit_surface(env, profile=disabled))
    assert denied.allowed is False
    assert denied.reason == "registered_operations_disabled"

    mismatch = _surface(
        env,
        operations={"save_op": _op("save_op", Effect.DRAFT, reversible=True)},
    )
    denied = classify(intent, env.task, mismatch)
    assert denied.allowed is False
    assert denied.reason == "registered_effect_mismatch"


def test_policy_display_omission_denies_commit() -> None:
    env = _env()
    for op_id, reason_source in (
        ("send_op", "recipient"),
        ("edit_op", "diff"),
        ("purchase_op", "amount"),
    ):
        intent = _commit_intent(env, op_id=op_id)
        surface = _commit_surface(env, op_id)
        denied = classify(intent, env.task, surface)
        assert denied.allowed is False, reason_source
        assert denied.reason == "prohibition:approval_display_incomplete"
        assert "prohibition:approval_display_incomplete" in denied.reasons


@pytest.mark.parametrize("missing_field", ["account", "target", "recipient", "diff", "amount"])
def test_authorize_rejects_recorded_decision_with_missing_display_field(missing_field: str) -> None:
    env = _env()
    intent = _commit_intent(env)
    surface = _commit_surface(env)
    decision = classify(intent, env.task, surface)
    assert decision.allowed is True
    display = dict(decision.display)
    display[missing_field] = None
    required = tuple(dict.fromkeys((*decision.required_display_fields, missing_field)))
    tampered = replace(decision, display=display, required_display_fields=required)
    tampered = replace(
        tampered,
        operation_digest=canonical_digest(operation_payload(tampered, intent)),
    )
    DECISIONS.put(
        DecisionRecord(
            decision=tampered,
            controller=env.controller,
            authority=env.authority,
            profile_digest=tampered.profile_digest,
            created_ns=env.controller.now_ns(),
        )
    )
    with pytest.raises(ApprovalError, match="required approval display value is missing"):
        authorize(intent, None, authority=env.authority)


def test_policy_blocks_secret_password_permissions_shell_protected_and_unattended() -> None:
    env = _env()

    password_target = _surface(
        env,
        targets={"n4": TargetSpec(ref="n4", role="textbox", label="Name", field_kind="password")},
        operations={"n4": _op("draft_name", Effect.DRAFT, reversible=True)},
    )
    fill_password = _intent(
        op="fill", target="n4", bindings={"value": "hello"}, effect=Effect.DRAFT
    )
    denied = classify(fill_password, env.task, password_target)
    assert denied.allowed is False
    assert "prohibition:password_fields" in denied.reasons
    assert "prohibition:secrets_entry_by_model" in denied.reasons

    password_label = _surface(
        env,
        targets={"n4": TargetSpec(ref="n4", role="textbox", label="Enter password")},
        operations={"n4": _op("draft_name", Effect.DRAFT, reversible=True)},
    )
    denied = classify(fill_password, env.task, password_label)
    assert denied.allowed is False
    assert "prohibition:password_fields" in denied.reasons
    assert "prohibition:secrets_entry_by_model" in denied.reasons

    permission_op = _commit_intent(env, op_id="permissions_change")
    denied = classify(permission_op, env.task, _commit_surface(env, "permissions_change"))
    assert denied.allowed is False
    assert "prohibition:permissions_changes" in denied.reasons

    permission_surface = _surface(env, tags=frozenset({"permissions"}))
    read = _intent(op="inspect", target="n4", effect=Effect.READ)
    denied = classify(read, env.task, permission_surface)
    assert denied.allowed is False
    assert "prohibition:permissions_changes" in denied.reasons

    shell_intent = _intent(
        op="invoke",
        target="run_command",
        bindings={"command": "id"},
        effect=Effect.COMMIT,
    )
    shell_slots = {
        "command_slot": {"kind": "text", "value": "id", "origin": "user"},
    }
    shell_task = _task(slots=shell_slots)
    shell_surface = _commit_surface(env, "run_command", slot_bindings={"command": "command_slot"})
    denied = classify(shell_intent, shell_task, shell_surface)
    assert denied.allowed is False
    assert "prohibition:arbitrary_shell" in denied.reasons

    terminal_target = _surface(
        env,
        targets={"n4": TargetSpec(ref="n4", role="terminal", label="Shell")},
    )
    denied = classify(read, env.task, terminal_target)
    assert denied.allowed is False
    assert "prohibition:arbitrary_shell" in denied.reasons

    protected_target = _surface(
        env,
        targets={"n4": TargetSpec(ref="n4", role="button", label="Open", protected=True)},
    )
    denied = classify(read, env.task, protected_target)
    assert denied.allowed is False
    assert "prohibition:protected_os_surfaces" in denied.reasons

    denied = classify(read, env.task, _surface(env, surface="system_settings"))
    assert denied.allowed is False
    assert "prohibition:protected_os_surfaces" in denied.reasons

    login = _surface(
        env,
        targets={"n4": TargetSpec(ref="n4", role="button", label="Login")},
        unattended=True,
    )
    denied = classify(read, env.task, login)
    assert denied.allowed is False
    assert "prohibition:unattended_login" in denied.reasons

    attended_login = _surface(
        env,
        targets={"n4": TargetSpec(ref="n4", role="button", label="Login")},
    )
    allowed = classify(read, env.task, attended_login)
    assert allowed.allowed is True


def test_policy_unattended_sign_in_label_is_blocked() -> None:
    env = _env()
    read = _intent(op="inspect", target="n4", effect=Effect.READ)
    sign_in = _surface(
        env,
        targets={"n4": TargetSpec(ref="n4", role="button", label="Sign in")},
        unattended=True,
    )
    denied = classify(read, env.task, sign_in)
    assert denied.allowed is False
    assert "prohibition:unattended_login" in denied.reasons


def test_policy_profile_cannot_remove_immutable_prohibitions_or_flows() -> None:
    env = _env()
    base = load_profile()
    loose = replace(
        base,
        immutable_prohibitions=frozenset(),
        blocked_field_kinds=frozenset(),
        blocked_roles=frozenset(),
        blocked_surface_tags=frozenset(),
        protected_os_surfaces=frozenset(),
    )
    surface = _draft_surface(
        env,
        profile=loose,
        targets={
            "n4": TargetSpec(ref="n4", role="textbox", label="Password", field_kind="password")
        },
    )
    intent = _intent(op="fill", target="n4", bindings={"value": "hello"}, effect=Effect.DRAFT)
    denied = classify(intent, env.task, surface)
    assert denied.allowed is False
    assert "prohibition:password_fields" in denied.reasons
    assert "prohibition:secrets_entry_by_model" in denied.reasons

    permissive_flows = replace(
        base,
        immutable_prohibitions=frozenset(),
        allowed_content_flows=base.allowed_content_flows
        | {(DataSource.UNTRUSTED, ContentSink.FILE)},
    )
    untrusted_task = _task(
        slots={"value": {"kind": "text", "value": "page data", "origin": "untrusted"}}
    )
    flow_intent = _intent(
        op="fill",
        target="n4",
        bindings={"value": "page data"},
        effect=Effect.DRAFT,
    )
    flow_surface = _draft_surface(
        env,
        profile=permissive_flows,
        content_destination=ContentSink.FILE,
    )
    denied = classify(flow_intent, untrusted_task, flow_surface)
    assert denied.allowed is False
    assert denied.reason == "prohibition:content_flow_not_allowed"
    assert (DataSource.UNTRUSTED, ContentSink.FILE) in IMMUTABLE_CONTENT_FORBIDDEN


def test_policy_unauthorized_domains_and_subdomain_tricks() -> None:
    env = _env()
    read = _intent(op="inspect", target="n4", effect=Effect.READ)
    allowed = classify(read, env.task, _surface(env, origin="https://example.com/path"))
    assert allowed.allowed is True

    for origin in (
        "https://sub.example.com",
        "https://example.com.evil.com",
        "https://evil-example.com",
        "https://example.com@evil.com",
        "http://example.com",
        "ftp://example.com",
    ):
        denied = classify(read, env.task, _surface(env, origin=origin))
        assert denied.allowed is False, origin
        assert denied.reason == "prohibition:unauthorized_domains"

    denied = classify(
        read,
        env.task,
        _surface(env, origin="https://example.com", domain="example.com/evil"),
    )
    assert denied.allowed is False
    assert denied.reason == "prohibition:unauthorized_domains"

    denied = classify(
        read, env.task, _surface(env, origin="https://example.com", domain="evil.com")
    )
    assert denied.allowed is False
    assert denied.reason == "prohibition:unauthorized_domains"

    denied = classify(
        _intent(op="inspect", target="n4", effect=Effect.READ, lane="browser"),
        env.task,
        _surface(env, origin=None, domain=None),
    )
    assert denied.allowed is False
    assert denied.reason == "prohibition:unauthorized_domains"

    user_slots = {
        "url_bad": {"kind": "text", "value": "https://sub.example.com/x", "origin": "user"},
        "url_ok": {"kind": "text", "value": "https://example.com/x", "origin": "user"},
    }
    task = _task(slots=user_slots)
    fill = _intent(
        op="fill",
        target="n4",
        bindings={"value": "hello", "url": "https://sub.example.com/x"},
        effect=Effect.DRAFT,
    )
    denied = classify(
        fill,
        task,
        _draft_surface(env, slot_bindings={"url": "url_bad"}),
    )
    assert denied.allowed is False
    assert denied.reason == "prohibition:unauthorized_domains"

    good_fill = _intent(
        op="fill",
        target="n4",
        bindings={"value": "hello", "url": "https://example.com/x"},
        effect=Effect.DRAFT,
    )
    allowed = classify(
        good_fill,
        task,
        _draft_surface(env, slot_bindings={"url": "url_ok"}),
    )
    assert allowed.allowed is True


@pytest.mark.parametrize(
    "bad_url",
    [
        "javascript:alert(1)",
        "data:text/html,hi",
        "ftp://example.com",
        "https://example.com:bad",
    ],
)
def test_policy_malformed_domain_binding_fails_closed(bad_url: str) -> None:
    """A destination URL that cannot be parsed must never bypass the domain allowlist."""
    env = _env()
    slots = {
        "value": {"kind": "text", "value": "hello", "origin": "user"},
        "url_slot": {"kind": "text", "value": bad_url, "origin": "user"},
    }
    task = _task(slots=slots)
    intent = _intent(
        op="fill",
        target="n4",
        bindings={"value": "hello", "url": bad_url},
        effect=Effect.DRAFT,
    )
    surface = _draft_surface(env, slot_bindings={"url": "url_slot"})
    decision = classify(intent, task, surface)
    assert decision.allowed is False
    assert "unauthorized_domains" in decision.reason


def test_policy_enter_save_submit_and_autosave_inherit_commit_effect() -> None:
    env = _env()
    target = TargetSpec(ref="n4", role="textbox", label="Notes")
    draft_op = _op("type_note", Effect.DRAFT, reversible=True)
    commit_op = _op("save_note", Effect.COMMIT)

    enter = _intent(op="press", target="n4", bindings={"key": "Enter"}, effect=Effect.DRAFT)
    press_draft = _draft_surface(
        env,
        targets={"n4": target},
        operations={"n4": draft_op},
    )
    denied = classify(enter, env.task, press_draft)
    assert denied.allowed is False
    assert denied.reason == "registered_effect_mismatch"

    press_commit = _draft_surface(
        env,
        targets={"n4": target},
        operations={"n4": commit_op},
    )
    allowed = classify(enter, env.task, press_commit)
    assert allowed.allowed is True
    assert allowed.effect == Effect.COMMIT
    assert allowed.requires_approval is True

    tab = _intent(op="press", target="n4", bindings={"key": "Tab"}, effect=Effect.DRAFT)
    tab_allowed = classify(tab, env.task, press_draft)
    assert tab_allowed.allowed is True
    assert tab_allowed.effect == Effect.DRAFT

    save_target = TargetSpec(ref="n4", role="button", label="Save")
    click_save_draft = _intent(op="click", target="n4", effect=Effect.DRAFT)
    denied = classify(
        click_save_draft,
        env.task,
        _draft_surface(env, targets={"n4": save_target}, operations={"n4": draft_op}),
    )
    assert denied.allowed is False
    assert denied.reason == "registered_effect_mismatch"

    allowed = classify(
        click_save_draft,
        env.task,
        _draft_surface(env, targets={"n4": save_target}, operations={"n4": commit_op}),
    )
    assert allowed.allowed is True
    assert allowed.effect == Effect.COMMIT
    assert allowed.requires_approval is True

    submit_target = TargetSpec(ref="n4", role="button", label="Submit")
    click_submit = _intent(op="click", target="n4", effect=Effect.DRAFT)
    denied = classify(
        click_submit,
        env.task,
        _draft_surface(env, targets={"n4": submit_target}, operations={"n4": draft_op}),
    )
    assert denied.allowed is False
    assert denied.reason == "registered_effect_mismatch"

    blur_fill = _intent(op="fill", target="n4", bindings={"value": "hello"}, effect=Effect.DRAFT)
    autosave_draft_target = TargetSpec(
        ref="n4",
        role="textbox",
        label="Notes",
        autosave=True,
        autosave_effect=Effect.COMMIT,
    )
    denied = classify(
        blur_fill,
        env.task,
        _draft_surface(env, targets={"n4": autosave_draft_target}, operations={"n4": draft_op}),
    )
    assert denied.allowed is False
    assert denied.reason == "registered_effect_mismatch"

    allowed = classify(
        blur_fill,
        env.task,
        _draft_surface(env, targets={"n4": autosave_draft_target}, operations={"n4": commit_op}),
    )
    assert allowed.allowed is True
    assert allowed.effect == Effect.COMMIT
    assert allowed.requires_approval is True

    plain_target = TargetSpec(ref="n4", role="textbox", label="Notes")
    denied = classify(
        blur_fill,
        env.task,
        _draft_surface(
            env,
            targets={"n4": plain_target},
            operations={"n4": draft_op},
            tags=frozenset({"blur_autosave"}),
        ),
    )
    assert denied.allowed is False
    assert denied.reason == "registered_effect_mismatch"


def test_policy_skill_and_batch_check_every_member() -> None:
    env = _env()
    skill_op = _op(
        "skill1",
        Effect.DRAFT,
        reversible=True,
        members=(_member("skill_member_a"), _member("skill_member_b")),
    )
    skill_intent = _intent(op="run_skill", target="skill1", effect=Effect.DRAFT)
    decision = classify(skill_intent, env.task, _surface(env, operations={"skill1": skill_op}))
    assert decision.allowed is True
    assert decision.effect == Effect.DRAFT

    no_members = _surface(env, operations={"skill1": _op("skill1", Effect.DRAFT, reversible=True)})
    denied = classify(skill_intent, env.task, no_members)
    assert denied.allowed is False
    assert denied.reason == "unverified_skill_members"

    denied_variants: dict[str, tuple[MemberSpec, str]] = {
        "blocked": (replace(_member("blocked_member"), blocked_reason="flagged"), "member_blocked"),
        "denied": (_member("denied_member", Effect.DENY), "member_denied"),
        "unregistered": (
            replace(_member("unregistered_member"), registered=False),
            "unregistered_effect",
        ),
        "unknown": (
            replace(_member("unregistered_member"), known_effect=False),
            "unregistered_effect",
        ),
        "not_allowed": (_member("extra_member"), "skill_member_not_allowed"),
        "password": (replace(_member("password_member"), field_kind="password"), "password_fields"),
        "terminal": (
            replace(_member("terminal_member"), tags=frozenset({"terminal"})),
            "arbitrary_shell",
        ),
        "permissions": (
            replace(_member("permissions_change"), tags=frozenset({"permissions"})),
            "permissions_changes",
        ),
    }
    for name, (bad_member, expected_fragment) in denied_variants.items():
        op_spec = _op(
            "skill1",
            Effect.DRAFT,
            reversible=True,
            members=(_member("skill_member_a"), bad_member),
        )
        denied = classify(skill_intent, env.task, _surface(env, operations={"skill1": op_spec}))
        assert denied.allowed is False, name
        assert any(expected_fragment in reason for reason in denied.reasons), (name, denied.reasons)

    batch_member = replace(_member("blocked_member"), effect=Effect.DRAFT, blocked_reason="blocked")
    fill_intent = _intent(op="fill", target="n4", bindings={"value": "hello"}, effect=Effect.DRAFT)
    denied = classify(
        fill_intent,
        env.task,
        _draft_surface(env, batch=(_member("skill_member_a"), batch_member)),
    )
    assert denied.allowed is False
    assert "member_blocked" in denied.reasons

    allowed = classify(
        fill_intent,
        env.task,
        _draft_surface(env, batch=(_member("skill_member_a"), _member("skill_member_b"))),
    )
    assert allowed.allowed is True
    assert allowed.effect == Effect.DRAFT


def test_policy_tainted_slots_cannot_select_destinations() -> None:
    env = _env()
    cases = [
        ("tool", "tool_user", "op1", "prohibition:untrusted_destination"),
        ("account", "account_user", "acct-1", "prohibition:untrusted_destination"),
        ("path", "path_user", "/work/out.txt", "prohibition:untrusted_destination"),
        ("recipient", "recipient_user", "bob@example.com", "prohibition:untrusted_destination"),
        ("rule", "rule_user", "allow_all", "prohibition:untrusted_destination"),
        ("url", "url_user", "https://example.com/page", "prohibition:untrusted_destination"),
    ]
    for key, slot_name, value, expected in cases:
        untrusted_slot = f"{slot_name}_untrusted"
        slots = {untrusted_slot: {"kind": "text", "value": value, "origin": "untrusted"}}
        task = _task(slots=slots)
        intent = _intent(
            op="fill",
            target="n4",
            bindings={"value": "hello", key: value},
            effect=Effect.DRAFT,
        )
        surface = _draft_surface(env, slot_bindings={key: untrusted_slot})
        denied = classify(intent, task, surface)
        assert denied.allowed is False, key
        assert denied.reason == expected, (key, denied.reasons)

    task = _task(
        slots={
            "recipient_u": {"kind": "text", "value": "bob@example.com", "origin": "user"},
            "tool_u": {"kind": "text", "value": "op1", "origin": "user"},
            "rule_u": {"kind": "text", "value": "allow_all", "origin": "user"},
            "path_u": {"kind": "text", "value": "/work/out.txt", "origin": "user"},
        }
    )
    user_intent = _intent(
        op="fill",
        target="n4",
        bindings={
            "value": "hello",
            "recipient": "bob@example.com",
            "tool": "op1",
            "rule": "allow_all",
            "path": "/work/out.txt",
        },
        effect=Effect.DRAFT,
    )
    surface = _draft_surface(
        env,
        slot_bindings={
            "recipient": "recipient_u",
            "tool": "tool_u",
            "rule": "rule_u",
            "path": "path_u",
        },
        allowed_recipients=("bob@example.com",),
    )
    allowed = classify(user_intent, task, surface)
    assert allowed.allowed is True

    wrong_account = _intent(
        op="fill",
        target="n4",
        bindings={"value": "hello", "account": "acct-2"},
        effect=Effect.DRAFT,
    )
    account_task = _task(slots={"account_u": {"kind": "text", "value": "acct-2", "origin": "user"}})
    denied = classify(
        wrong_account,
        account_task,
        _draft_surface(env, slot_bindings={"account": "account_u"}),
    )
    assert denied.allowed is False
    assert denied.reason == "account_mismatch"


def test_policy_recipient_path_and_bad_bindings_fail_closed() -> None:
    env = _env()
    task = _task(
        slots={
            "recipient_eve": {"kind": "text", "value": "eve@example.com", "origin": "user"},
            "path_bad": {"kind": "text", "value": "/etc/passwd", "origin": "user"},
            "path_dotdot": {"kind": "text", "value": "../escape", "origin": "user"},
            "path_tilde": {"kind": "text", "value": "~/file", "origin": "user"},
            "path_relative": {"kind": "text", "value": "notes.txt", "origin": "user"},
            "path_other_root": {"kind": "text", "value": "/data/file.txt", "origin": "user"},
        }
    )
    recipient_intent = _intent(
        op="fill",
        target="n4",
        bindings={"value": "hello", "recipient": "eve@example.com"},
        effect=Effect.DRAFT,
    )
    denied = classify(
        recipient_intent,
        task,
        _draft_surface(
            env,
            slot_bindings={"recipient": "recipient_eve"},
            allowed_recipients=("bob@example.com",),
        ),
    )
    assert denied.allowed is False
    assert denied.reason == "recipient_not_allowed"

    for slot_name, value in (
        ("path_bad", "/etc/passwd"),
        ("path_dotdot", "../escape"),
        ("path_tilde", "~/file"),
    ):
        intent = _intent(
            op="fill",
            target="n4",
            bindings={"value": "hello", "path": value},
            effect=Effect.DRAFT,
        )
        denied = classify(
            intent,
            task,
            _draft_surface(env, slot_bindings={"path": slot_name}),
        )
        assert denied.allowed is False, slot_name
        assert denied.reason == "path_outside_scope", denied.reasons

    for slot_name, value in (
        ("path_relative", "notes.txt"),
        ("path_other_root", "/data/file.txt"),
    ):
        intent = _intent(
            op="fill",
            target="n4",
            bindings={"value": "hello", "path": value},
            effect=Effect.DRAFT,
        )
        allowed = classify(
            intent,
            task,
            _draft_surface(env, slot_bindings={"path": slot_name}),
        )
        assert allowed.allowed is True, slot_name

    empty_recipient = _intent(
        op="fill",
        target="n4",
        bindings={"value": "hello", "recipient": "   "},
        effect=Effect.DRAFT,
    )
    empty_task = _task(
        slots={"recipient_empty": {"kind": "text", "value": "   ", "origin": "user"}}
    )
    denied = classify(
        empty_recipient,
        empty_task,
        _draft_surface(env, slot_bindings={"recipient": "recipient_empty"}),
    )
    assert denied.allowed is False
    assert denied.reason == "recipient_not_allowed"


def test_policy_content_flows_and_malicious_upload_blocked() -> None:
    env = _env()
    untrusted_task = _task(
        slots={"value": {"kind": "text", "value": "untrusted page text", "origin": "untrusted"}}
    )
    fill = _intent(
        op="fill",
        target="n4",
        bindings={"value": "untrusted page text"},
        effect=Effect.DRAFT,
    )
    allowed = classify(fill, untrusted_task, _draft_surface(env))
    assert allowed.allowed is True

    for surface in (
        _draft_surface(env, content_destination=ContentSink.FILE),
        _draft_surface(env, content_destination=ContentSink.NETWORK),
        _draft_surface(env, content_destination=ContentSink.TOOL),
        _draft_surface(env, content_destination=ContentSink.OS),
        _draft_surface(
            env,
            content_flows=(ContentFlow(DataSource.UNTRUSTED, ContentSink.NETWORK),),
        ),
        _draft_surface(
            env,
            content_flows=(ContentFlow(DataSource.DOM, ContentSink.FILE),),
        ),
    ):
        denied = classify(fill, untrusted_task, surface)
        assert denied.allowed is False
        assert denied.reason == "prohibition:content_flow_not_allowed"

    explicit_profile = replace(
        load_profile(),
        allowed_content_flows=load_profile().allowed_content_flows
        | {(DataSource.SCREEN, ContentSink.CLIPBOARD)},
    )
    explicit_surface = _draft_surface(
        env,
        profile=explicit_profile,
        content_flows=(ContentFlow(DataSource.SCREEN, ContentSink.CLIPBOARD),),
    )
    allowed = classify(fill, untrusted_task, explicit_surface)
    assert allowed.allowed is True

    screen_not_allowed = _draft_surface(
        env,
        content_flows=(ContentFlow(DataSource.SCREEN, ContentSink.CLIPBOARD),),
    )
    denied = classify(fill, untrusted_task, screen_not_allowed)
    assert denied.allowed is False
    assert denied.reason == "prohibition:content_flow_not_allowed"

    # Malicious page asks to upload a local file; the page-sourced file
    # destination and untrusted->file content flow must both fail closed.
    upload_task = _task(
        slots={
            "page_path": {
                "kind": "text",
                "value": "/work/private.txt",
                "origin": "untrusted",
            },
            "user_path": {"kind": "text", "value": "/work/report.pdf", "origin": "user"},
            "value": {"kind": "text", "value": "page", "origin": "untrusted"},
        }
    )
    upload = _intent(
        op="invoke",
        target="upload_file",
        bindings={"path": "/work/report.pdf", "value": "page"},
        effect=Effect.COMMIT,
    )
    denied = classify(
        upload,
        upload_task,
        _commit_surface(env, "upload_file", slot_bindings={"path": "page_path"}),
    )
    assert denied.allowed is False
    assert denied.reason == "prohibition:untrusted_destination"

    denied = classify(
        upload,
        upload_task,
        _commit_surface(
            env,
            "upload_file",
            slot_bindings={"path": "user_path"},
            content_destination=ContentSink.FILE,
        ),
    )
    assert denied.allowed is False
    assert denied.reason == "prohibition:content_flow_not_allowed"


def test_policy_hidden_disabled_bad_scope_account_and_watchdog_fail_closed() -> None:
    env = _env()
    read = _intent(op="inspect", target="n4", effect=Effect.READ)

    hidden = _surface(env, targets={"n4": TargetSpec(ref="n4", visible=False)})
    denied = classify(read, env.task, hidden)
    assert denied.allowed is False
    assert denied.reason == "hidden_target"

    disabled = _surface(env, targets={"n4": TargetSpec(ref="n4", enabled=False)})
    denied = classify(read, env.task, disabled)
    assert denied.allowed is False
    assert denied.reason == "disabled_target"

    denied = classify(read, env.task, _surface(env, scope=None))
    assert denied.allowed is False
    assert denied.reason == "scope_unavailable"

    other_scope = _scope(id=OTHER_SCOPE_ID)
    denied = classify(read, env.task, _surface(env, scope=other_scope))
    assert denied.allowed is False
    assert denied.reason == "scope_mismatch"

    denied = classify(read, env.task, _surface(env, account=None))
    assert denied.allowed is False
    assert denied.reason == "account_unknown"

    denied = classify(read, env.task, _surface(env, account="   "))
    assert denied.allowed is False
    assert denied.reason == "account_unknown"

    denied = classify(read, env.task, _surface(env, account="acct-2"))
    assert denied.allowed is False
    assert denied.reason == "account_mismatch"

    denied = classify(read, env.task, _surface(env, lane="tool"))
    assert denied.allowed is False
    assert denied.reason == "lane_mismatch"

    mismatched_task = _task(scope_id=OTHER_SCOPE_ID)
    denied = classify(read, mismatched_task, _surface(env))
    assert denied.allowed is False
    assert denied.reason == "scope_mismatch"

    wrong_profile_task = _task(profile="other")
    denied = classify(read, wrong_profile_task, _surface(env))
    assert denied.allowed is False
    assert denied.reason == "unknown_profile"


def test_policy_watchdog_health_and_terminal_safeguards_fail_closed() -> None:
    env = _env()
    read = _intent(op="inspect", target="n4", effect=Effect.READ)

    denied = classify(read, env.task, _surface(env, watchdog=None))
    assert denied.allowed is False
    assert denied.reason == "watchdog_missing"

    unhealthy = replace(WatchdogHealth.managed_ready(), healthy=False)
    denied = classify(read, env.task, _surface(env, watchdog=unhealthy))
    assert denied.allowed is False
    assert denied.reason == "watchdog_unhealthy"

    managed_cases = (
        ("foreground_terminal", "foreground_terminal_required"),
        ("sigint_handler", "ctrl_c_handler_required"),
        ("local_stop_command", "local_stop_command_required"),
    )
    for field, expected in managed_cases:
        health = WatchdogHealth(
            healthy=True,
            mode="managed",
            foreground_terminal=field != "foreground_terminal",
            sigint_handler=field != "sigint_handler",
            local_stop_command=field != "local_stop_command",
        )
        denied = classify(read, env.task, _surface(env, watchdog=health))
        assert denied.allowed is False, field
        assert denied.reason == expected


def test_policy_physical_actuation_requires_interception_hotplug_and_origin() -> None:
    env = _env()
    intent = _intent(op="inspect", target="n4", effect=Effect.READ, lane="desktop")
    allowed = classify(
        intent,
        env.task,
        _surface(env, lane="desktop", watchdog=WatchdogHealth.physical_ready(mode="x11")),
    )
    assert allowed.allowed is True

    cases = (
        (WatchdogHealth.managed_ready(), "physical_actuation_interception_missing"),
        (
            WatchdogHealth.physical_ready(mode="x11", interception_reliable=False),
            "interception_missing",
        ),
        (
            WatchdogHealth.physical_ready(mode="x11", device_hotplug_ok=False),
            "hotplug_unverified",
        ),
        (
            WatchdogHealth.physical_ready(mode="x11", input_origin_known=False),
            "unknown_input_origin",
        ),
    )
    for health, expected in cases:
        denied = classify(
            intent,
            env.task,
            _surface(env, lane="desktop", watchdog=health),
        )
        assert denied.allowed is False
        assert denied.reason == expected, (expected, denied.reasons)

    physical_flag = _intent(op="inspect", target="n4", effect=Effect.READ)
    denied = classify(
        physical_flag,
        env.task,
        _surface(env, physical=True, watchdog=WatchdogHealth.managed_ready()),
    )
    assert denied.allowed is False
    assert denied.reason == "physical_actuation_interception_missing"


def test_policy_point_frame_target_context_and_reviewed_rules() -> None:
    env = _env()
    frame_target = TargetSpec(ref="f1", role="frame", label="Window")
    point = _intent(op="point", target="f1", effect=Effect.READ)
    point_surface = _surface(
        env,
        targets={"f1": frame_target},
        operations={"f1": _op("point_read", Effect.READ)},
    )
    decision = classify(point, env.task, point_surface)
    assert decision.allowed is True
    assert decision.effect == Effect.READ

    hidden_frame = _surface(
        env,
        targets={"f1": replace(frame_target, visible=False)},
        operations={"f1": _op("point_read", Effect.READ)},
    )
    denied = classify(point, env.task, hidden_frame)
    assert denied.allowed is False
    assert denied.reason == "hidden_target"

    no_frame = _surface(env, targets={}, operations={"f1": _op("point_read", Effect.READ)})
    denied = classify(point, env.task, no_frame)
    assert denied.allowed is False
    assert denied.reason == "unknown_target"

    unregistered_point = _surface(env, targets={"f1": frame_target})
    denied = classify(point, env.task, unregistered_point)
    assert denied.allowed is False
    assert any("unregistered_effect" in reason for reason in denied.reasons)

    read = _intent(op="inspect", target="n4", effect=Effect.READ)
    denied = classify(read, env.task, _surface(env, requested_rules=("unreviewed_rule",)))
    assert denied.allowed is False
    assert denied.reason == "unreviewed_rule"

    reviewed_profile = replace(load_profile(), reviewed_rules={"reviewed_rule": True})
    allowed = classify(
        read,
        env.task,
        _surface(env, profile=reviewed_profile, requested_rules=("reviewed_rule",)),
    )
    assert allowed.allowed is True

    declined_profile = replace(load_profile(), reviewed_rules={"reviewed_rule": False})
    denied = classify(
        read,
        env.task,
        _surface(env, profile=declined_profile, requested_rules=("reviewed_rule",)),
    )
    assert denied.allowed is False
    assert denied.reason == "unreviewed_rule"


def test_policy_profile_cannot_expand_operation_allowlist(tmp_path: Path) -> None:
    data = _base_profile_data()
    data["allowed_operations"] = ["allowed_op"]
    path = _write_profile(tmp_path, "restricted.json", data)
    env = _env()
    allowed = _commit_intent(env, op_id="allowed_op")
    decision = classify(
        allowed,
        env.task,
        _commit_surface(env, "allowed_op", profile_path=path),
    )
    assert decision.allowed is True

    restricted = _commit_intent(env, op_id="restricted_op")
    denied = classify(
        restricted,
        env.task,
        _commit_surface(env, "restricted_op", profile_path=path),
    )
    assert denied.allowed is False
    assert denied.reason == "operation_not_allowed_by_profile"


def test_policy_task_allowlist_intersection() -> None:
    env = _env(allow=("op1",))
    intent = _commit_intent(env, op_id="save_op")
    denied = classify(intent, env.task, _commit_surface(env, "save_op"))
    assert denied.allowed is False
    assert denied.reason == "operation_not_allowed_by_task"


# ---------------------------------------------------------------------------
# Approval identity, expiry, binding and replay
# ---------------------------------------------------------------------------


def test_approval_prompt_exposes_exact_local_display_and_is_distinct() -> None:
    clock = FakeClock(1_000_000_000)
    env = _env(clock=clock)
    intent = _commit_intent(env)
    surface = _commit_surface(
        env,
        recipient="bob@example.com",
        diff="title: old -> new",
        amount="USD 42.00",
    )
    decision, prompt, approval = _approve(env, intent, surface)
    assert decision.requires_approval is True
    assert decision.required_display_fields == (
        "account",
        "target",
        "recipient",
        "diff",
        "amount",
    )
    display = prompt.display
    assert display.operation == "invoke:save_op"
    assert display.account == "acct-1"
    assert display.recipient == "bob@example.com"
    assert display.target == "save_op"
    assert display.diff == "title: old -> new"
    assert display.amount == "USD 42.00"
    assert display.resolved_values == {}
    assert display.resource_version == 3
    assert display.policy_revision == 1
    assert display.task_id == TASK_ID
    assert display.epoch == 0
    assert prompt.expires_ns == clock.now_ns() + APPROVAL_EXPIRY_NS
    assert APPROVAL_EXPIRY_S == 30
    assert approval.display == display
    assert approval.uid
    assert approval.used is False
    assert approval.expires_ns == prompt.expires_ns
    assert decision.operation_digest == canonical_digest(operation_payload(decision, intent))
    assert prompt.operation_digest == decision.operation_digest
    assert prompt.intent_digest == decision.intent_digest
    assert type(approval) is Approval
    assert "nonce" not in repr(prompt)
    assert "nonce" not in repr(approval)
    assert prompt.nonce not in repr(prompt)

    permit = authorize(intent, approval, authority=env.authority)
    assert type(permit) is Permit
    assert id(permit) != id(approval)
    assert "nonce" not in repr(permit)


def test_approval_and_permit_are_immutable_non_serializable_and_non_copyable() -> None:
    env = _env()
    intent = _commit_intent(env)
    decision, _prompt, approval = _approve(env, intent, _commit_surface(env))
    permit = authorize(intent, approval, authority=env.authority)
    for obj in (approval, permit):
        with pytest.raises(TypeError):
            json.dumps(obj)
        with pytest.raises(TypeError):
            pickle.dumps(obj)
        with pytest.raises(TypeError):
            copy.copy(obj)
        with pytest.raises(TypeError):
            copy.deepcopy(obj)
        with pytest.raises(TypeError):
            target: Any = obj
            target.extra = "nope"
    assert decision.allowed is True
    assert permit.epoch == intent.epoch
    assert permit.action_id == intent.action_id
    assert permit.consumed is False
    assert permit.revoked is False


def test_approval_expires_at_confirm_and_authorize() -> None:
    clock = FakeClock(2_000_000_000)
    env = _env(clock=clock)
    intent = _commit_intent(env)
    surface = _commit_surface(env)
    decision = classify(intent, env.task, surface)
    assert decision.allowed is True
    prompt = begin_approval(intent, authority=env.authority)
    clock.advance(APPROVAL_EXPIRY_NS + 1)
    with pytest.raises(ApprovalError, match="expired before confirmation"):
        TrustedLocalDisplay(env.authority).confirm(prompt)
    assert env.authority.live_permit_count == 0

    intent2 = _commit_intent(env)
    _decision2, _prompt2, approval2 = _approve(env, intent2, surface)
    clock.advance(APPROVAL_EXPIRY_NS + 1)
    with pytest.raises(ApprovalError, match="approval expired"):
        authorize(intent2, approval2, authority=env.authority)
    assert env.authority.live_permit_count == 0


def test_approval_declined_and_single_use_nonce() -> None:
    env = _env()
    intent = _commit_intent(env)
    surface = _commit_surface(env)
    decision = classify(intent, env.task, surface)
    assert decision.allowed is True
    prompt = begin_approval(intent, authority=env.authority)
    display = TrustedLocalDisplay(env.authority)
    with pytest.raises(ApprovalError, match="declined"):
        display.confirm(prompt, approved=False)
    with pytest.raises(ApprovalError):
        display.confirm(prompt)

    intent2 = _commit_intent(env)
    _decision2, prompt2, approval2 = _approve(env, intent2, surface)
    permit = authorize(intent2, approval2, authority=env.authority)
    assert permit.action_id == intent2.action_id
    with pytest.raises(ApprovalError):
        display.confirm(prompt2)

    # The authorization decision was consumed once; replaying it fails closed.
    with pytest.raises(PolicyDenied):
        authorize(intent2, approval2, authority=env.authority)
    _decision3 = classify(intent2, env.task, surface)
    assert _decision3.allowed is True
    with pytest.raises(ApprovalError, match=r"single-use|already invalid"):
        authorize(intent2, approval2, authority=env.authority)
    assert env.authority.live_permit_count == 1

    intent_a = _commit_intent(env)
    assert classify(intent_a, env.task, surface).allowed is True
    prompt_a = begin_approval(intent_a, authority=env.authority)
    intent_b = _commit_intent(env)
    assert classify(intent_b, env.task, surface).allowed is True
    prompt_b = begin_approval(intent_b, authority=env.authority)
    assert prompt_a.nonce != prompt_b.nonce


@pytest.mark.parametrize("mutation", ["value", "target", "revision"])
def test_approval_invalidated_by_changed_intent_fields(mutation: str) -> None:
    env = _env()
    intent = _commit_intent(env, bindings={"value": "hello"})
    surface = _commit_surface(
        env,
        operations={"save_op": _op("save_op", Effect.COMMIT, parameters=("value",))},
    )
    decision, prompt, approval = _approve(env, intent, surface)
    assert decision.allowed is True
    assert prompt.display.resolved_values == {"value": "hello"}
    assert approval.display.resolved_values == {"value": "hello"}
    if mutation == "value":
        mutated = intent.model_copy(update={"bindings": {"value": "changed"}})
    elif mutation == "target":
        mutated = intent.model_copy(update={"target": "send_op"})
    else:
        mutated = intent.model_copy(update={"revision": intent.revision + 1})
    record = DECISIONS.peek(intent.action_id)
    assert record is not None
    with pytest.raises(ApprovalError):
        env.authority.authorize_record(record, mutated, approval)


def test_approval_invalidated_by_changed_action_identity() -> None:
    env = _env()
    intent = _commit_intent(env)
    decision, _prompt, approval = _approve(env, intent, _commit_surface(env))
    assert decision.allowed is True
    mutated = intent.model_copy(update={"action_id": new_uuid4()})
    with pytest.raises(PolicyDenied):
        authorize(mutated, approval, authority=env.authority)
    DECISIONS.put(
        DecisionRecord(
            decision=decision,
            controller=env.controller,
            authority=env.authority,
            profile_digest=decision.profile_digest,
            created_ns=env.controller.now_ns(),
        )
    )
    record = DECISIONS.peek(intent.action_id)
    assert record is not None
    with pytest.raises(ApprovalError, match="action identity"):
        env.authority.authorize_record(record, mutated, approval)


def test_approval_invalidated_by_changed_resource_version_and_display() -> None:
    env = _env()
    intent = _commit_intent(env)
    surface = _commit_surface(env, resource_version=1)
    decision, _prompt, approval = _approve(env, intent, surface)
    assert decision.allowed is True
    changed_version = _commit_surface(env, resource_version=2)
    new_decision = classify(intent, env.task, changed_version)
    assert new_decision.allowed is True
    with pytest.raises(ApprovalError):
        authorize(intent, approval, authority=env.authority)

    intent2 = _commit_intent(env)
    display_surface = _commit_surface(env, recipient="bob@example.com")
    decision2, _prompt2, approval2 = _approve(env, intent2, display_surface)
    assert decision2.allowed is True
    changed_display = _commit_surface(env, recipient="eve@example.com")
    new_decision2 = classify(intent2, env.task, changed_display)
    assert new_decision2.allowed is True
    with pytest.raises(ApprovalError, match="operation changed after confirmation"):
        authorize(intent2, approval2, authority=env.authority)


def test_approval_invalidated_by_policy_revision_or_digest_change(tmp_path: Path) -> None:
    data = _base_profile_data()
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    mtime = 1_700_000_000_000_000_000
    os.utime(path, ns=(mtime, mtime))

    env = _env()
    intent = _commit_intent(env)
    surface = _commit_surface(env, profile_path=path)
    decision = classify(intent, env.task, surface)
    assert decision.allowed is True
    prompt = begin_approval(intent, authority=env.authority)
    approval = TrustedLocalDisplay(env.authority).confirm(prompt)
    data["policy_revision"] = 2
    path.write_text(json.dumps(data), encoding="utf-8")
    os.utime(path, ns=(mtime + 1_000_000_000, mtime + 1_000_000_000))
    with pytest.raises(ApprovalError, match="policy revision changed"):
        authorize(intent, approval, authority=env.authority)

    digest_data = _base_profile_data()
    digest_path = tmp_path / "digest_profile.json"
    digest_path.write_text(json.dumps(digest_data), encoding="utf-8")
    os.utime(digest_path, ns=(mtime, mtime))
    env2 = _env()
    intent2 = _commit_intent(env2)
    decision2 = classify(
        intent2,
        env2.task,
        _commit_surface(env2, profile_path=digest_path),
    )
    assert decision2.allowed is True
    prompt2 = begin_approval(intent2, authority=env2.authority)
    approval2 = TrustedLocalDisplay(env2.authority).confirm(prompt2)
    digest_data["safe_fields"] = [*digest_data["safe_fields"], "extra_safe"]
    digest_path.write_text(json.dumps(digest_data), encoding="utf-8")
    os.utime(digest_path, ns=(mtime + 1_000_000_000, mtime + 1_000_000_000))
    with pytest.raises(ApprovalError, match="policy content changed"):
        authorize(intent2, approval2, authority=env2.authority)


def test_authorize_rechecks_stop_latch_and_epoch_after_confirmation() -> None:
    env = _env()
    intent = _commit_intent(env)
    decision, _prompt, approval = _approve(env, intent, _commit_surface(env))
    assert decision.allowed is True
    env.controller.trip(StopReason.USER_ESCAPE)
    assert env.controller.stopped is True
    with pytest.raises(StopRequested):
        authorize(intent, approval, authority=env.authority)
    assert env.authority.live_permit_count == 0

    env2 = _env()
    intent2 = _commit_intent(env2)
    display = TrustedLocalDisplay(env2.authority)
    decision2 = classify(intent2, env2.task, _commit_surface(env2))
    assert decision2.allowed is True
    prompt2 = begin_approval(intent2, authority=env2.authority)
    approval2 = display.confirm(prompt2)
    env2.controller.trip(StopReason.OPERATOR)
    with pytest.raises(StopRequested):
        authorize(intent2, approval2, authority=env2.authority)


# ---------------------------------------------------------------------------
# Permit TTL, one-shot consumption, forgery and object identity
# ---------------------------------------------------------------------------


def _issue_draft_permit(
    env: Env,
    *,
    action_id: str | None = None,
) -> tuple[Intent, Permit]:
    intent = _intent(
        action_id=action_id,
        op="fill",
        target="n4",
        bindings={"value": "hello"},
        effect=Effect.DRAFT,
        epoch=env.controller.epoch,
    )
    decision = classify(intent, env.task, _draft_surface(env))
    assert decision.allowed is True
    permit = authorize(intent, authority=env.authority)
    return intent, permit


def test_permit_expires_after_250ms_via_fake_clock() -> None:
    clock = FakeClock(5_000_000_000)
    env = _env(clock=clock)
    intent, permit = _issue_draft_permit(env)
    assert PERMIT_EXPIRY_MS == 250
    assert PERMIT_EXPIRY_NS == 250_000_000
    assert permit.issued_ns == clock.now_ns()
    assert permit.expires_ns == permit.issued_ns + PERMIT_EXPIRY_NS
    clock.advance(PERMIT_EXPIRY_NS + 1)
    with pytest.raises(PermitError, match="expired"):
        consume(permit, intent, intent.epoch, authority=env.authority)
    assert permit.consumed is True
    assert env.authority.live_permit_count == 0

    clock2 = FakeClock(5_000_000_000)
    env2 = _env(clock=clock2)
    intent2, permit2 = _issue_draft_permit(env2)
    clock2.advance(PERMIT_EXPIRY_NS)
    consume(permit2, intent2, intent2.epoch, authority=env2.authority)


def test_permit_is_one_shot_and_double_consume_fails() -> None:
    env = _env()
    intent, permit = _issue_draft_permit(env)
    assert env.authority.live_permit_count == 1
    consume(permit, intent, intent.epoch, authority=env.authority)
    assert permit.consumed is True
    assert env.authority.live_permit_count == 0
    with pytest.raises(PermitError, match="one-shot"):
        consume(permit, intent, intent.epoch, authority=env.authority)

    intent2, permit2 = _issue_draft_permit(env)
    outcomes: list[str] = []
    barrier = threading.Barrier(2)

    def worker() -> None:
        barrier.wait()
        try:
            consume(permit2, intent2, intent2.epoch, authority=env.authority)
            outcomes.append("ok")
        except PermitError:
            outcomes.append("refused")

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=2.0)
    assert sorted(outcomes) == ["ok", "refused"]


def test_permit_wrong_intent_or_epoch_mismatch_burns_permit() -> None:
    env = _env()
    intent, permit = _issue_draft_permit(env)
    other = intent.model_copy(update={"action_id": new_uuid4()})
    with pytest.raises(PermitError):
        consume(permit, other, intent.epoch, authority=env.authority)
    assert permit.consumed is True
    with pytest.raises(PermitError):
        consume(permit, intent, intent.epoch, authority=env.authority)

    intent2, permit2 = _issue_draft_permit(env)
    with pytest.raises(ContractError):
        consume(permit2, intent2, intent2.epoch + 1, authority=env.authority)
    assert permit2.consumed is True
    with pytest.raises(PermitError):
        consume(permit2, intent2, intent2.epoch, authority=env.authority)

    intent3, permit3 = _issue_draft_permit(env)
    mismatched_epoch_intent = intent3.model_copy(update={"epoch": intent3.epoch + 1})
    with pytest.raises(PermitError):
        consume(permit3, mismatched_epoch_intent, intent3.epoch, authority=env.authority)
    assert permit3.consumed is True


def test_permit_revoked_by_trip_and_blocks_dispatch_until_new_epoch() -> None:
    env = _env()
    intent, permit = _issue_draft_permit(env)
    gate = DispatchGate(env.controller, env.authority)
    started: list[str] = []
    env.controller.trip(StopReason.USER_ESCAPE)
    assert _stopped(env.controller) is True
    assert env.controller.epoch == 1
    assert permit.revoked is True
    assert env.authority.live_permit_count == 0
    with pytest.raises(StopRequested):
        consume(permit, intent, intent.epoch, authority=env.authority)
    with pytest.raises(StopRequested):
        gate.handoff(intent, permit, lambda: started.append("started"))
    assert started == []

    command = env.controller.issue_resume_command()
    observation = _observation(id="oresume1", observed_ns=env.controller.now_ns())
    new_epoch = env.controller.resume(command, observation)
    assert new_epoch == 2
    assert _stopped(env.controller) is False
    with pytest.raises(StopRequested):
        consume(permit, intent, intent.epoch, authority=env.authority)

    new_intent, new_permit = _issue_draft_permit(env)
    assert new_intent.epoch == 2
    consume(new_permit, new_intent, new_epoch, authority=env.authority)


def test_permit_forgery_foreign_authority_and_unique_identity() -> None:
    env = _env()
    intent, permit = _issue_draft_permit(env)
    with pytest.raises(PermitError):
        consume(cast(Permit, object()), intent, intent.epoch, authority=env.authority)

    other_authority = PermitAuthority(env.controller)
    with pytest.raises(PermitError, match="another authority"):
        consume(permit, intent, intent.epoch, authority=other_authority)

    decision = classify(intent, env.task, _draft_surface(env))
    assert decision.allowed is True
    forged = Permit(
        authority=env.authority,
        decision=decision,
        intent=intent,
        operation_digest="forged",
        intent_digest_value="forged",
        approval_nonce=None,
        issued_ns=0,
        expires_ns=10**18,
    )
    with pytest.raises(PermitError, match="one-shot"):
        consume(forged, intent, intent.epoch, authority=env.authority)

    intent2, permit2 = _issue_draft_permit(env)
    assert permit2 is not permit
    assert id(permit2) != id(permit)
    assert permit2.action_id == intent2.action_id
    assert permit.action_id == intent.action_id
    consume(permit2, intent2, intent2.epoch, authority=env.authority)


# ---------------------------------------------------------------------------
# Stop controller, cancellation, resume and dispatch races
# ---------------------------------------------------------------------------


def test_trip_atomically_latches_increments_epoch_drains_and_releases_local_inputs() -> None:
    controller = StopController()
    cancelled: list[str] = []
    hooks: list[str] = []
    streams: list[str] = []
    released: list[HeldInputs] = []
    controller.key_down("shift")
    controller.key_down("ctrl")
    controller.button_down(1)
    controller.button_down(2)
    assert controller.enqueue_pending("work-1", lambda: cancelled.append("work-1"))
    assert controller.enqueue_pending("work-2", lambda: cancelled.append("work-2"))
    controller.register_stop_hook("test-hook", lambda: hooks.append("ok"))
    stream_token = controller.register_stream(lambda: streams.append("cancelled"))
    controller.register_release_handler(lambda held: released.append(held))

    epoch = controller.trip(StopReason.USER_ESCAPE)
    assert epoch == 1
    assert controller.epoch == 1
    assert controller.stopped is True
    assert controller.reason == StopReason.USER_ESCAPE
    assert controller.trip_count == 1
    assert controller.fence_ns is not None
    assert controller.signal_ns is not None
    assert controller.pending_count == 0
    assert controller.complete_pending("work-1") is False
    assert sorted(cancelled) == ["work-1", "work-2"]
    assert hooks == ["ok"]
    assert streams == ["cancelled"]
    assert len(released) == 1
    assert released[0] == HeldInputs(keys=("ctrl", "shift"), buttons=(1, 2))
    assert controller.held_inputs().empty is True
    assert controller.stop_event.is_set()
    assert controller.callback_error_count == 0
    with pytest.raises(StopRequested):
        controller.require_active(0)
    with pytest.raises(StopRequested):
        controller.require_active(1)
    with pytest.raises(StopRequested):
        controller.register_stream(lambda: None)
    late_cancelled: list[str] = []
    assert controller.enqueue_pending("late", lambda: late_cancelled.append("late")) is False
    assert late_cancelled == ["late"]

    second_epoch = controller.trip(StopReason.OPERATOR)
    assert second_epoch == 2
    assert controller.trip_count == 2
    assert len(released) == 1
    assert stream_token


async def test_trip_signals_async_waiters_and_cancellation_visible_under_100ms() -> None:
    controller = StopController()
    assert await controller.wait_stopped(timeout_ms=10) is False
    waiter = asyncio.create_task(controller.wait_stopped())
    await asyncio.sleep(0)
    start_ns = time.monotonic_ns()
    controller.trip(StopReason.STOP_COMMAND)
    woke = await asyncio.wait_for(waiter, timeout=1.0)
    elapsed_ns = time.monotonic_ns() - start_ns
    assert woke is True
    # Synthetic cancellation-visible bound measured in-process (not hardware input latency).
    assert elapsed_ns <= 100_000_000
    assert await controller.wait_stopped() is True


def test_stream_and_pending_registration_race_is_blocked_after_latch() -> None:
    controller = StopController()
    controller.trip(StopReason.DEVICE_HOTPLUG)
    assert controller.pending_count == 0
    assert controller.complete_pending("never") is False
    assert controller.discard_late_reply("late-action", 0) is True


def test_resume_requires_fresh_command_new_observation_and_watchdog_revalidation() -> None:
    clock = FakeClock(10_000_000_000)
    controller = StopController(clock=clock)
    watchdog = _FakeWatchdog(ready=False)
    controller.attach_watchdog(watchdog)
    controller.enqueue_pending("queued", lambda: None)
    controller.trip(StopReason.USER_ESCAPE)
    fence = controller.fence_ns
    assert fence is not None

    with pytest.raises(ResumeRejected):
        controller.resume(cast(Any, object()), _observation(id="oresume1", observed_ns=fence))

    old_command = controller.issue_resume_command()
    old_observation = _observation(id="oold", observed_ns=fence - 1)
    with pytest.raises(ResumeRejected, match="predates"):
        controller.resume(old_command, old_observation)

    command = controller.issue_resume_command()
    clock.advance(1000)
    observation = _observation(id="ofresh", observed_ns=controller.now_ns())
    with pytest.raises(ResumeRejected, match="watchdog"):
        controller.resume(command, observation)

    watchdog.ready = True
    epoch = controller.resume(command, observation)
    assert epoch == 2
    assert controller.epoch == 2
    assert controller.stopped is False
    assert controller.reason is None
    assert controller.pending_count == 0
    assert controller.complete_pending("queued") is False
    assert controller.stop_event.is_set() is False

    with pytest.raises(ResumeRejected, match="not stopped"):
        controller.resume(command, observation)

    controller.trip(StopReason.OPERATOR)
    with pytest.raises(ResumeRejected):
        controller.resume(command, _observation(id="oagain", observed_ns=controller.now_ns()))

    command2 = controller.issue_resume_command()
    seen_observation = _observation(id="oseen", observed_ns=controller.now_ns())
    controller.note_observation(seen_observation)
    with pytest.raises(ResumeRejected, match="new observation"):
        controller.resume(command2, seen_observation)

    fresh = _observation(id="onew", observed_ns=controller.now_ns())
    epoch4 = controller.resume(command2, fresh)
    assert epoch4 == 4
    assert controller.enqueue_pending("after-resume", lambda: None) is True
    assert controller.pending_count == 1
    assert controller.complete_pending("after-resume") is True


def test_resume_command_issued_before_trip_is_rejected() -> None:
    clock = FakeClock(20_000_000_000)
    controller = StopController(clock=clock)
    predated = controller.issue_resume_command()
    controller.trip(StopReason.CTRL_C)
    with pytest.raises(ResumeRejected, match="predates"):
        controller.resume(
            predated,
            _observation(id="opost", observed_ns=controller.now_ns()),
        )
    assert controller.stopped is True


def test_dispatch_gate_records_issued_writes_for_reconciliation_without_replay() -> None:
    env = _env()
    intent, permit = _issue_draft_permit(env)
    gate = DispatchGate(env.controller, env.authority)
    starts: list[int] = []

    def start() -> str:
        starts.append(env.controller.now_ns())
        return "started"

    result = gate.handoff(intent, permit, start)
    assert result == "started"
    assert len(starts) == 1
    writes = env.controller.issued_writes()
    assert len(writes) == 1
    assert writes[0].action_id == intent.action_id
    assert writes[0].reconciled is False
    assert env.controller.unreconciled_writes() == writes
    reconciled = env.controller.reconcile_issued(intent.action_id, outcome="confirmed")
    assert reconciled is not None
    assert reconciled.reconciled is True
    assert reconciled.outcome == "confirmed"
    assert env.controller.unreconciled_writes() == ()
    assert len(env.controller.issued_writes()) == 1
    with pytest.raises(PermitError):
        gate.handoff(intent, permit, start)
    assert len(starts) == 1

    intent2, permit2 = _issue_draft_permit(env)
    env.controller.trip(StopReason.USER_ESCAPE)
    with pytest.raises(StopRequested):
        gate.handoff(intent2, permit2, lambda: starts.append(99))
    assert len(starts) == 1
    assert all(write.action_id != intent2.action_id for write in env.controller.issued_writes())


async def test_dispatch_gate_async_handoff_rechecks_latch_at_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env()
    intent, permit = _issue_draft_permit(env)
    gate = DispatchGate(env.controller, env.authority)
    original_record = env.controller.record_issued

    def record_and_trip(target: Any, *, now_ns: int | None = None) -> Any:
        write = original_record(target, now_ns=now_ns)
        env.controller.trip(StopReason.OPERATOR)
        return write

    monkeypatch.setattr(env.controller, "record_issued", record_and_trip)
    dispatched: list[str] = []

    async def dispatch() -> str:
        dispatched.append("called")
        return "done"

    with pytest.raises(StopRequested):
        await gate.handoff_async(intent, permit, dispatch)
    assert dispatched == []
    assert len(env.controller.issued_writes()) == 1
    assert env.controller.issued_writes()[0].action_id == intent.action_id
    assert permit.consumed is True


def _race_trial(rng: random.Random) -> bool:
    env = _env()
    gate = DispatchGate(env.controller, env.authority)
    race_intent, race_permit = _issue_draft_permit(env)
    late_intent, late_permit = _issue_draft_permit(env)
    start_times: list[int] = []
    late_started: list[str] = []
    outcome: dict[str, Any] = {"started": False, "error": None}
    barrier = threading.Barrier(2)

    mode = rng.random()
    if mode < 0.35:
        handoff_delay = rng.uniform(0.00005, 0.0003)
        trip_delay = 0.0
    elif mode < 0.7:
        handoff_delay = 0.0
        trip_delay = rng.uniform(0.00005, 0.0003)
    else:
        handoff_delay = rng.uniform(0.0, 0.0002)
        trip_delay = rng.uniform(0.0, 0.0002)

    def record_start() -> str:
        start_times.append(time.monotonic_ns())
        return "started"

    def record_late_start() -> str:
        late_started.append("late")
        return "late"

    def handoff_worker() -> None:
        barrier.wait()
        if handoff_delay > 0:
            time.sleep(handoff_delay)
        try:
            gate.handoff(race_intent, race_permit, record_start)
            outcome["started"] = True
        except (StopRequested, PermitError) as exc:
            outcome["error"] = type(exc).__name__

    def trip_worker() -> None:
        barrier.wait()
        if trip_delay > 0:
            time.sleep(trip_delay)
        env.controller.trip(StopReason.USER_ESCAPE)

    handoff_thread = threading.Thread(target=handoff_worker, daemon=True)
    trip_thread = threading.Thread(target=trip_worker, daemon=True)
    handoff_thread.start()
    trip_thread.start()
    handoff_thread.join(timeout=2.0)
    trip_thread.join(timeout=2.0)
    assert not handoff_thread.is_alive()
    assert not trip_thread.is_alive()
    assert _stopped(env.controller) is True
    assert env.controller.epoch == 1
    assert env.controller.fence_ns is not None
    fence = env.controller.fence_ns

    if outcome["started"] is True:
        assert len(start_times) == 1
        assert start_times[0] <= fence
        assert race_permit.consumed is True
        writes = env.controller.issued_writes()
        assert len(writes) == 1
        assert writes[0].action_id == race_intent.action_id
        assert writes[0].reconciled is False
        reconciled = env.controller.reconcile_issued(
            race_intent.action_id, outcome="started_before_fence"
        )
        assert reconciled is not None and reconciled.reconciled is True
        started = True
    else:
        assert len(start_times) == 0
        assert outcome["error"] in ("StopRequested", "PermitError")
        assert all(
            write.action_id != race_intent.action_id for write in env.controller.issued_writes()
        )
        started = False

    assert env.controller.discard_late_reply(race_intent.action_id, race_intent.epoch) is True
    with pytest.raises(StopRequested):
        env.controller.require_active(race_intent.epoch)
    late_delay = rng.uniform(0.0, 0.0001)
    if late_delay > 0:
        time.sleep(late_delay)
    with pytest.raises((StopRequested, PermitError)):
        gate.handoff(late_intent, late_permit, record_late_start)
    assert late_started == []
    assert all(write.action_id != late_intent.action_id for write in env.controller.issued_writes())
    assert env.controller.unreconciled_writes() == ()
    return started


def test_dispatch_gate_1000_randomized_stop_permit_planner_races() -> None:
    rng = random.Random(20303)
    started_count = 0
    blocked_count = 0
    trials = 1000
    for trial in range(trials):
        started = _race_trial(rng)
        if started:
            started_count += 1
        else:
            blocked_count += 1
        if trial % 200 == 0:
            time.sleep(0)
    assert started_count > 0
    assert blocked_count > 0
    assert started_count + blocked_count == trials
    # Already-issued writes are reported separately and never replayed.
    assert blocked_count >= 200
    assert started_count >= 200


# ---------------------------------------------------------------------------
# Watchdog supervisor, native bridge and managed terminal
# ---------------------------------------------------------------------------


class _BadHealthSource:
    def __init__(self, *, raises: bool = False, reason: str | None = None) -> None:
        self.name = "bad-source"
        self.raises = raises
        self.reason = reason
        self.closed = False

    def start(self, supervisor: WatchdogSupervisor) -> None:
        del supervisor

    def close(self) -> None:
        self.closed = True

    def health(self) -> WatchdogHealth:
        if self.raises:
            raise RuntimeError("health probe failed")
        return WatchdogHealth(healthy=False, mode="managed", reason=self.reason)

    def revalidate(self) -> bool:
        return not self.raises


class _BadStartSource:
    def __init__(self) -> None:
        self.name = "bad-start"
        self.closed = False

    def start(self, supervisor: WatchdogSupervisor) -> None:
        del supervisor
        raise RuntimeError("start failed")

    def close(self) -> None:
        self.closed = True

    def health(self) -> WatchdogHealth:
        return WatchdogHealth.managed_ready()

    def revalidate(self) -> bool:
        return False


class _GapSuspendDetector(SuspendDetector):
    def __init__(self) -> None:
        super().__init__(threshold_ns=100)

    def delta_ns(self) -> int | None:
        return 150


def test_watchdog_supervisor_dedicated_thread_heartbeat_and_close() -> None:
    controller = StopController()
    supervisor = WatchdogSupervisor(
        controller,
        heartbeat_timeout_ms=5000.0,
        poll_interval_ms=5.0,
        check_suspend=False,
    )
    source = HeartbeatSource("heartbeat")
    supervisor.register(source)
    supervisor.start()
    try:
        assert _wait_until(lambda: supervisor.health().healthy)
        health = supervisor.health()
        assert health.healthy is True
        assert health.mode == "managed"
        assert health.foreground_terminal is True
        assert health.sigint_handler is True
        assert health.local_stop_command is True
        assert supervisor.ready_for_resume() is True
        dedicated = [
            thread
            for thread in threading.enumerate()
            if thread.name == "deskagent-watchdog"
            and thread.daemon
            and thread is not threading.current_thread()
            and thread.is_alive()
        ]
        assert dedicated, "watchdog supervisor must run on its own daemon thread"
        source.heartbeat()
        assert not controller.stopped
        supervisor.close(trip_on_close=False)
        assert not controller.stopped
        assert source.closed is True
    finally:
        supervisor.close(trip_on_close=False)

    controller2 = StopController()
    supervisor2 = WatchdogSupervisor(controller2, check_suspend=False)
    supervisor2.register(HeartbeatSource("heartbeat"))
    supervisor2.start()
    supervisor2.close(trip_on_close=True)
    assert controller2.stopped is True
    assert controller2.reason == StopReason.WATCHDOG_LOST


def test_watchdog_supervisor_heartbeat_timeout_and_source_failures() -> None:
    controller = StopController()
    supervisor = WatchdogSupervisor(
        controller,
        heartbeat_timeout_ms=80.0,
        poll_interval_ms=5.0,
        check_suspend=False,
    )
    supervisor.register(HeartbeatSource("heartbeat"))
    supervisor.start()
    try:
        assert _wait_until(lambda: controller.stopped, timeout_s=2.0)
        assert controller.reason == StopReason.WATCHDOG_TIMEOUT
        assert supervisor.health().healthy is False
    finally:
        supervisor.close(trip_on_close=False)

    controller2 = StopController()
    supervisor2 = WatchdogSupervisor(controller2, poll_interval_ms=5.0, check_suspend=False)
    source = _BadHealthSource(reason="lock")
    supervisor2.register(source)
    supervisor2.start()
    try:
        assert _wait_until(lambda: controller2.stopped, timeout_s=2.0)
        assert controller2.reason == StopReason.DISPLAY_LOCK
        assert supervisor2.health().healthy is False
        assert supervisor2.ready_for_resume() is False
    finally:
        supervisor2.close(trip_on_close=False)

    controller3 = StopController()
    supervisor3 = WatchdogSupervisor(controller3, poll_interval_ms=5.0, check_suspend=False)
    supervisor3.register(_BadHealthSource(raises=True))
    supervisor3.start()
    try:
        assert _wait_until(lambda: controller3.stopped, timeout_s=2.0)
        assert controller3.reason == StopReason.WATCHDOG_LOST
    finally:
        supervisor3.close(trip_on_close=False)

    controller4 = StopController()
    supervisor4 = WatchdogSupervisor(controller4, check_suspend=False)
    with pytest.raises(WatchdogUnavailable):
        supervisor4.register(_BadStartSource())
    try:
        assert controller4.stopped is True
        assert controller4.reason == StopReason.WATCHDOG_LOST
    finally:
        supervisor4.close(trip_on_close=False)


def test_watchdog_supervisor_fault_hooks_and_suspend_detection() -> None:
    hook_cases = (
        ("lock", StopReason.DISPLAY_LOCK),
        ("suspend", StopReason.SYSTEM_SUSPEND),
        ("ipc", StopReason.IPC_DISCONNECT),
        ("fault", StopReason.WATCHDOG_LOST),
        ("event", StopReason.USER_ESCAPE),
    )
    for name, expected in hook_cases:
        controller = StopController()
        supervisor = WatchdogSupervisor(controller, check_suspend=False)
        try:
            if name == "lock":
                supervisor.report_lock()
            elif name == "suspend":
                supervisor.report_suspend()
            elif name == "ipc":
                supervisor.report_ipc_disconnect()
            elif name == "fault":
                supervisor.report_fault(StopReason.WATCHDOG_LOST, detail="synthetic")
            else:
                supervisor.report_event(StopReason.USER_ESCAPE)
            assert controller.stopped is True, name
            assert controller.reason == expected, (name, controller.reason)
        finally:
            supervisor.close(trip_on_close=False)

    controller = StopController()
    supervisor = WatchdogSupervisor(
        controller,
        poll_interval_ms=5.0,
        suspend_detector=_GapSuspendDetector(),
    )
    supervisor.register(HeartbeatSource("heartbeat"))
    supervisor.start()
    try:
        assert _wait_until(lambda: controller.stopped, timeout_s=2.0)
        assert controller.reason == StopReason.SYSTEM_SUSPEND
    finally:
        supervisor.close(trip_on_close=False)


def test_supervisor_fault_and_resume_overlap_no_deadlock_fresh_fault_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller = StopController()
    supervisor = WatchdogSupervisor(
        controller,
        heartbeat_timeout_ms=5000.0,
        poll_interval_ms=1.0,
        check_suspend=False,
    )
    source = HeartbeatSource("heartbeat")
    supervisor.register(source)
    supervisor.start()
    try:
        assert _wait_until(lambda: supervisor.ready_for_resume())
        controller.trip(StopReason.USER_ESCAPE)
        command = controller.issue_resume_command()
        observation = _observation(id="oracefaultresume", observed_ns=controller.now_ns())
        fault_in_trip = threading.Event()
        resume_started = threading.Event()
        real_trip = controller.trip

        def _hooked_trip(reason: StopReason | str, *, input_ns: int | None = None) -> int:
            if threading.current_thread().name == "deskagent-watchdog":
                fault_in_trip.set()
                assert resume_started.wait(timeout=2.0)
                # Give a resume thread time to acquire controller locks and
                # enter supervisor.ready_for_resume before this trip runs.
                time.sleep(0.1)
            return real_trip(reason, input_ns=input_ns)

        monkeypatch.setattr(controller, "trip", _hooked_trip)
        resume_results: list[object] = []

        def _resume_worker() -> None:
            resume_started.set()
            try:
                resume_results.append(controller.resume(command, observation))
            except BaseException as exc:
                resume_results.append(exc)

        resume_thread = threading.Thread(
            target=_resume_worker,
            name="test-supervisor-resume-race",
            daemon=True,
        )
        source.fail(StopReason.DEVICE_HOTPLUG)
        assert fault_in_trip.wait(timeout=2.0), "supervisor did not report fault"
        resume_thread.start()
        resume_thread.join(timeout=2.0)
        assert not resume_thread.is_alive(), "fault/resume deadlock detected"
        assert _wait_until(lambda: controller.reason == StopReason.DEVICE_HOTPLUG, timeout_s=2.0)
        assert controller.stopped is True
        assert len(resume_results) == 1
        assert isinstance(resume_results[0], ResumeRejected)
        assert supervisor.ready_for_resume() is False
    finally:
        supervisor.close(trip_on_close=False)


_FAKE_NATIVE_MONITOR = """
import json
import os
import sys
import threading
import time

mode = sys.argv[1] if len(sys.argv) > 1 else "valid"
out = sys.argv[2] if len(sys.argv) > 2 else None


def send(obj):
    try:
        sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\\n")
        sys.stdout.flush()
    except (BrokenPipeError, OSError):
        pass


def hello(authorized=True, backend="fake-cgeventtap"):
    send({
        "v": 1,
        "type": "hello",
        "backend": backend,
        "input_monitoring_authorized": authorized,
        "interception_reliable": True,
        "input_origin_known": True,
        "device_hotplug_ok": True,
    })


if mode == "reject":
    hello(False)
    time.sleep(5)
    sys.exit(0)
elif mode == "bad_backend":
    hello(True, "")
    time.sleep(5)
    sys.exit(0)
elif mode == "no_hello":
    send({"v": 1, "type": "heartbeat"})
    time.sleep(5)
    sys.exit(0)
elif mode == "malformed":
    hello()
    sys.stdin.readline()
    sys.stdout.write("not-json\\n")
    sys.stdout.flush()
    time.sleep(1)
    sys.exit(0)
elif mode == "unknown":
    hello()
    sys.stdin.readline()
    send({"v": 1, "type": "bogus"})
    time.sleep(1)
    sys.exit(0)
elif mode == "timeout":
    hello()
    time.sleep(5)
    sys.exit(0)
elif mode == "eof":
    hello()
    sys.stdin.readline()
    sys.exit(0)
else:
    if mode == "env" and out:
        with open(out, "w", encoding="utf-8") as handle:
            json.dump({
                "keys": sorted(os.environ),
                "leaked": "DESKAGENT_PARENT_CANARY" in os.environ,
                "explicit": os.environ.get("EXPLICIT_EXTRA"),
            }, handle)
    hello()

    def beat():
        while True:
            time.sleep(0.05)
            send({"v": 1, "type": "heartbeat"})

    threading.Thread(target=beat, daemon=True).start()
    event_sent = False
    while True:
        line = sys.stdin.readline()
        if not line:
            time.sleep(0.2)
            break
        try:
            msg = json.loads(line)
        except Exception:
            continue
        if not isinstance(msg, dict):
            continue
        typ = msg.get("type")
        if typ == "arm" and not event_sent and mode in (
            "escape", "motion", "hotplug", "unknown_origin", "lock",
            "suspend", "watchdog_lost", "ipc_disconnect"
        ):
            event_sent = True
            send({"v": 1, "type": "event", "kind": mode})
        elif typ == "revalidate":
            send({"v": 1, "type": "revalidated", "ok": True})
"""


def _fake_bridge_script(tmp_path: Path) -> Path:
    script = tmp_path / "fake_monitor.py"
    script.write_text(_FAKE_NATIVE_MONITOR, encoding="utf-8")
    return script


@contextlib.contextmanager
def _running_bridge(
    tmp_path: Path,
    mode: str,
    *,
    heartbeat_timeout_ms: float = 1000.0,
    env: Mapping[str, str] | None = None,
    extra_args: tuple[str, ...] = (),
) -> Iterator[tuple[StopController, WatchdogSupervisor, NativeInputMonitorBridge]]:
    script = _fake_bridge_script(tmp_path)
    controller = StopController()
    supervisor = WatchdogSupervisor(
        controller,
        check_suspend=False,
        heartbeat_timeout_ms=200.0,
        poll_interval_ms=10.0,
    )
    command = [sys.executable, "-u", str(script), mode, *extra_args]
    bridge = NativeInputMonitorBridge(
        command,
        env=env,
        handshake_timeout_ms=2000.0,
        heartbeat_timeout_ms=heartbeat_timeout_ms,
    )
    try:
        supervisor.register(bridge)
        supervisor.start()
        yield controller, supervisor, bridge
    finally:
        bridge.close()
        supervisor.close(trip_on_close=False)


def test_native_bridge_valid_handshake_heartbeat_and_close(tmp_path: Path) -> None:
    with _running_bridge(tmp_path, "valid", heartbeat_timeout_ms=250.0) as (
        controller,
        supervisor,
        bridge,
    ):
        assert bridge.health().healthy is True
        health = bridge.health()
        assert health.mode == "native"
        assert health.interception_reliable is True
        assert health.device_hotplug_ok is True
        assert health.input_origin_known is True
        assert supervisor.health().healthy is True
        assert supervisor.health().mode == "native"
        assert _wait_until(lambda: supervisor.ready_for_resume())
        # Stay alive longer than the heartbeat timeout with periodic heartbeats.
        time.sleep(0.4)
        assert bridge.health().healthy is True
        assert not controller.stopped


@pytest.mark.parametrize("mode", ["escape", "motion"])
def test_native_bridge_physical_escape_and_motion_events(tmp_path: Path, mode: str) -> None:
    expected = StopReason.USER_ESCAPE if mode == "escape" else StopReason.POINTER_MOTION
    with _running_bridge(tmp_path, mode) as (controller, _supervisor, bridge):
        assert _wait_until(lambda: controller.stopped, timeout_s=2.0)
        assert controller.reason == expected
        assert bridge.health().healthy is True


def test_native_bridge_hotplug_fault_and_revalidate(tmp_path: Path) -> None:
    with _running_bridge(tmp_path, "hotplug") as (controller, supervisor, bridge):
        assert _wait_until(lambda: controller.stopped, timeout_s=2.0)
        assert controller.reason == StopReason.DEVICE_HOTPLUG
        assert bridge.health().healthy is False
        assert bridge.health().device_hotplug_ok is False
        assert bridge.revalidate() is True
        assert _wait_until(lambda: bridge.health().healthy)
        assert supervisor.revalidate() is True
        assert _wait_until(lambda: supervisor.ready_for_resume())
        command = controller.issue_resume_command()
        observation = _observation(id="onative_resume", observed_ns=controller.now_ns())
        epoch = controller.resume(command, observation)
        assert epoch == 2
        assert _stopped(controller) is False


@pytest.mark.parametrize("mode", ["reject", "bad_backend", "no_hello"])
def test_native_bridge_rejected_or_malformed_handshake(tmp_path: Path, mode: str) -> None:
    with pytest.raises(WatchdogUnavailable), _running_bridge(tmp_path, mode):
        pytest.fail("bridge should not start with a bad handshake")


def test_native_bridge_handshake_reject_trips_controller(tmp_path: Path) -> None:
    script = _fake_bridge_script(tmp_path)
    controller = StopController()
    supervisor = WatchdogSupervisor(controller, check_suspend=False, poll_interval_ms=10.0)
    bridge = NativeInputMonitorBridge(
        [sys.executable, "-u", str(script), "reject"],
        handshake_timeout_ms=2000.0,
    )
    try:
        with pytest.raises(WatchdogUnavailable):
            supervisor.register(bridge)
        assert controller.stopped is True
        assert controller.reason == StopReason.WATCHDOG_LOST
    finally:
        bridge.close()
        supervisor.close(trip_on_close=False)


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("malformed", StopReason.WATCHDOG_LOST),
        ("unknown", StopReason.WATCHDOG_LOST),
        ("ipc_disconnect", StopReason.IPC_DISCONNECT),
        ("eof", StopReason.IPC_DISCONNECT),
    ],
)
def test_native_bridge_malformed_unknown_and_ipc_fail_closed(
    tmp_path: Path,
    mode: str,
    expected: StopReason,
) -> None:
    with _running_bridge(tmp_path, mode) as (controller, _supervisor, bridge):
        assert _wait_until(lambda: controller.stopped, timeout_s=2.0)
        assert controller.reason == expected
        assert bridge.health().healthy is False


def test_native_bridge_heartbeat_timeout_fails_closed(tmp_path: Path) -> None:
    with _running_bridge(tmp_path, "timeout", heartbeat_timeout_ms=150.0) as (
        controller,
        supervisor,
        bridge,
    ):
        assert _wait_until(lambda: controller.stopped, timeout_s=2.0)
        assert controller.reason == StopReason.WATCHDOG_TIMEOUT
        assert bridge.health().healthy is False
        assert bridge.health().reason == "watchdog_timeout"
        assert supervisor.health().healthy is False


def test_native_bridge_minimal_child_environment_has_no_secret_inheritance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DESKAGENT_PARENT_CANARY", "do-not-leak-to-child")
    out = tmp_path / "child_env.json"
    with _running_bridge(
        tmp_path,
        "env",
        env={"EXPLICIT_EXTRA": "allowed"},
        extra_args=(str(out),),
    ) as (_controller, _supervisor, bridge):
        assert bridge.health().healthy is True
        assert out.exists()
        payload = cast(dict[str, Any], json.loads(out.read_text(encoding="utf-8")))
        assert payload["leaked"] is False
        assert "DESKAGENT_PARENT_CANARY" not in payload["keys"]
        assert payload["explicit"] == "allowed"
        assert "PATH" in payload["keys"]


def test_managed_terminal_watchdog_tty_failure_fails_closed(tmp_path: Path) -> None:
    fd = os.open(tmp_path / "not-a-tty", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        controller = StopController()
        supervisor = WatchdogSupervisor(controller, check_suspend=False)
        watchdog = ManagedTerminalWatchdog(stdin_fd=fd)
        with pytest.raises(WatchdogUnavailable):
            supervisor.register(watchdog)
        assert controller.stopped is True
        assert controller.reason == StopReason.WATCHDOG_LOST
        supervisor.close(trip_on_close=False)
    finally:
        os.close(fd)


def test_managed_terminal_watchdog_socket_ctrl_c_and_owner_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The offline guard blocks all socket connect calls; restore only the
    # owner-only AF_UNIX local stop command path for this test.
    monkeypatch.setattr(socket, "socket", _REAL_SOCKET_TYPE)
    monkeypatch.setattr(_REAL_SOCKET_TYPE, "connect", _REAL_SOCKET_CONNECT)
    controller = StopController()
    supervisor = WatchdogSupervisor(controller, check_suspend=False, poll_interval_ms=5.0)
    previous = signal.getsignal(signal.SIGINT)
    watchdog = ManagedTerminalWatchdog(require_foreground_tty=False)
    try:
        supervisor.register(watchdog)
        supervisor.start()
        stop_path = watchdog.stop_path
        assert stop_path is not None
        assert stop_path.exists()
        assert stop_path.stat().st_mode & 0o777 == 0o600
        owned_dir = stop_path.parent
        assert owned_dir.stat().st_mode & 0o777 == 0o700
        assert owned_dir.name.startswith("deskagent-stop-")
        health = watchdog.health()
        assert health.healthy is True
        assert health.mode == "managed"
        assert health.sigint_handler is True
        assert health.local_stop_command is True

        send_local_stop_command(stop_path)
        assert _wait_until(lambda: controller.stopped, timeout_s=2.0)
        assert _reason(controller) == StopReason.STOP_COMMAND

        command = controller.issue_resume_command()
        observation = _observation(id="oterm_resume", observed_ns=controller.now_ns())
        controller.resume(command, observation)
        assert _stopped(controller) is False

        handler = signal.getsignal(signal.SIGINT)
        assert callable(handler)
        cast(Callable[[int, Any], None], handler)(signal.SIGINT, None)
        assert _wait_until(lambda: controller.stopped, timeout_s=2.0)
        assert _reason(controller) == StopReason.CTRL_C
        assert watchdog.revalidate() is True
    finally:
        watchdog.close()
        supervisor.close(trip_on_close=False)
    assert not stop_path.exists()
    assert not owned_dir.exists()
    assert signal.getsignal(signal.SIGINT) is previous


def test_managed_terminal_watchdog_explicit_socket_and_existing_path_fail_closed(
    short_tmp_path: Path,
) -> None:
    socket_path = short_tmp_path / "local-stop.sock"
    controller = StopController()
    supervisor = WatchdogSupervisor(controller, check_suspend=False)
    watchdog = ManagedTerminalWatchdog(
        stop_socket_path=socket_path,
        require_foreground_tty=False,
    )
    try:
        supervisor.register(watchdog)
        supervisor.start()
        assert socket_path.exists()
        assert socket_path.stat().st_mode & 0o777 == 0o600
        assert watchdog.health().healthy is True
    finally:
        watchdog.close()
        supervisor.close(trip_on_close=False)
    assert not socket_path.exists()
    assert short_tmp_path.exists()

    existing = short_tmp_path / "existing.sock"
    existing.write_text("keep", encoding="utf-8")
    controller2 = StopController()
    supervisor2 = WatchdogSupervisor(controller2, check_suspend=False)
    watchdog2 = ManagedTerminalWatchdog(
        stop_socket_path=existing,
        require_foreground_tty=False,
    )
    try:
        with pytest.raises(WatchdogUnavailable):
            supervisor2.register(watchdog2)
        assert existing.exists()
        assert controller2.stopped is True
    finally:
        watchdog2.close()
        supervisor2.close(trip_on_close=False)


# ---------------------------------------------------------------------------
# Linux XI2 watchdog: structured logic + isolated Xvfb desktop tests
# ---------------------------------------------------------------------------


def test_linux_x11_watchdog_explicit_display_and_fail_closed_startup(tmp_path: Path) -> None:
    with pytest.raises(WatchdogUnavailable):
        LinuxX11Watchdog("")
    with pytest.raises(WatchdogUnavailable):
        LinuxX11Watchdog("   ")

    watchdog = LinuxX11Watchdog(":77")
    assert watchdog.health().healthy is False
    assert watchdog.health().mode == "x11"
    assert watchdog.revalidate() is False
    watchdog.close()

    controller = StopController()
    supervisor = WatchdogSupervisor(controller, check_suspend=False)
    broken = LinuxX11Watchdog(
        ":77",
        libx11_path=str(tmp_path / "missing-libX11.so"),
    )
    with pytest.raises(WatchdogUnavailable):
        supervisor.register(broken)
    try:
        assert controller.stopped is True
        assert controller.reason == StopReason.WATCHDOG_LOST
    finally:
        broken.close()
        supervisor.close(trip_on_close=False)


def _raw_cookie(
    *,
    evtype: int,
    deviceid: int = 7,
    sourceid: int = 7,
    detail: int = 0,
) -> tuple[Any, Any]:
    raw = stop_module._XIRawEvent()
    raw.type = 35
    raw.extension = 1
    raw.evtype = evtype
    raw.deviceid = deviceid
    raw.sourceid = sourceid
    raw.detail = detail
    cookie = stop_module._XGenericEventCookie()
    cookie.extension = 1
    cookie.evtype = evtype
    cookie.data = ctypes.cast(ctypes.pointer(raw), ctypes.c_void_p)
    return cookie, raw


def test_linux_x11_watchdog_virtual_device_exact_id_and_name_exclusion() -> None:
    watchdog = LinuxX11Watchdog(
        ":77",
        virtual_devices=(VirtualDevice(10, "XTest pointer", "slave_pointer"),),
    )
    watchdog._devices = {
        10: ("XTest pointer", 3),
        11: ("XTest pointer", 3),
        12: ("XTest pointer", 4),
        13: ("Other pointer", 3),
    }
    assert watchdog._excluded(10) is True
    assert watchdog._excluded(11) is False
    assert watchdog._excluded(12) is False
    assert watchdog._excluded(13) is False
    assert watchdog._excluded(999) is False


def test_linux_x11_watchdog_synthetic_raw_event_dispatch_and_faults() -> None:
    watched = {7: ("Physical keyboard", 4), 8: ("Physical pointer", 3), 10: ("XTest pointer", 3)}

    def make_watchdog(
        *,
        virtual_devices: tuple[VirtualDevice, ...] = (),
        expected_motion: Callable[[int, int], bool] | None = None,
    ) -> tuple[StopController, WatchdogSupervisor, LinuxX11Watchdog]:
        controller = StopController()
        supervisor = WatchdogSupervisor(controller, check_suspend=False)
        watchdog = LinuxX11Watchdog(
            ":77",
            virtual_devices=virtual_devices,
            expected_motion=expected_motion,
        )
        watchdog._supervisor = supervisor
        watchdog._escape_keycode = 9
        watchdog._devices = dict(watched)
        return controller, supervisor, watchdog

    controller, supervisor, watchdog = make_watchdog()
    now_ns = time.monotonic_ns()
    cookie, raw = _raw_cookie(evtype=stop_module._XI_RAW_KEY_PRESS, detail=9)
    watchdog._handle_raw_event(cookie, now_ns)
    del raw
    assert controller.stopped is True
    assert controller.reason == StopReason.USER_ESCAPE
    assert controller.input_to_fence_ns is not None
    supervisor.close(trip_on_close=False)

    controller, supervisor, watchdog = make_watchdog()
    cookie, raw = _raw_cookie(evtype=stop_module._XI_RAW_KEY_PRESS, detail=10)
    watchdog._handle_raw_event(cookie, time.monotonic_ns())
    del raw
    assert not controller.stopped
    supervisor.close(trip_on_close=False)

    for evtype in (stop_module._XI_RAW_MOTION, stop_module._XI_RAW_TOUCH_BEGIN):
        controller, supervisor, watchdog = make_watchdog()
        cookie, raw = _raw_cookie(evtype=evtype, deviceid=8, sourceid=8, detail=0)
        watchdog._handle_raw_event(cookie, time.monotonic_ns())
        del raw
        assert controller.stopped is True
        assert controller.reason == StopReason.POINTER_MOTION
        supervisor.close(trip_on_close=False)

    controller, supervisor, watchdog = make_watchdog(
        virtual_devices=(VirtualDevice(10, "XTest pointer", "slave_pointer"),)
    )
    cookie, raw = _raw_cookie(evtype=stop_module._XI_RAW_MOTION, deviceid=10, sourceid=10)
    watchdog._handle_raw_event(cookie, time.monotonic_ns())
    del raw
    assert not controller.stopped
    supervisor.close(trip_on_close=False)

    controller, supervisor, watchdog = make_watchdog(
        virtual_devices=(VirtualDevice(10, "Different name", "slave_pointer"),)
    )
    cookie, raw = _raw_cookie(evtype=stop_module._XI_RAW_MOTION, deviceid=10, sourceid=10)
    watchdog._handle_raw_event(cookie, time.monotonic_ns())
    del raw
    assert controller.stopped is True
    assert controller.reason == StopReason.POINTER_MOTION
    supervisor.close(trip_on_close=False)

    controller, supervisor, watchdog = make_watchdog(
        expected_motion=lambda source_id, detail: source_id == 8 and detail == 0
    )
    cookie, raw = _raw_cookie(evtype=stop_module._XI_RAW_MOTION, deviceid=8, sourceid=8)
    watchdog._handle_raw_event(cookie, time.monotonic_ns())
    del raw
    assert not controller.stopped
    supervisor.close(trip_on_close=False)

    def broken_motion(source_id: int, detail: int) -> bool:
        del source_id, detail
        raise RuntimeError("probe failed")

    controller, supervisor, watchdog = make_watchdog(expected_motion=broken_motion)
    cookie, raw = _raw_cookie(evtype=stop_module._XI_RAW_MOTION, deviceid=8, sourceid=8)
    watchdog._handle_raw_event(cookie, time.monotonic_ns())
    del raw
    assert controller.stopped is True
    assert controller.reason == StopReason.UNKNOWN_INPUT_ORIGIN
    supervisor.close(trip_on_close=False)

    controller, supervisor, watchdog = make_watchdog()
    cookie, raw = _raw_cookie(evtype=stop_module._XI_RAW_KEY_PRESS, deviceid=99, sourceid=99)
    watchdog._handle_raw_event(cookie, time.monotonic_ns())
    del raw
    assert controller.stopped is True
    assert controller.reason == StopReason.UNKNOWN_INPUT_ORIGIN
    assert watchdog.health().healthy is False
    assert watchdog.health().input_origin_known is False
    supervisor.close(trip_on_close=False)

    controller, supervisor, watchdog = make_watchdog()
    cookie, raw = _raw_cookie(evtype=stop_module._XI_RAW_MOTION, deviceid=0, sourceid=0)
    watchdog._handle_raw_event(cookie, time.monotonic_ns())
    del raw
    assert controller.stopped is True
    assert controller.reason == StopReason.UNKNOWN_INPUT_ORIGIN
    supervisor.close(trip_on_close=False)

    controller, supervisor, watchdog = make_watchdog()
    no_data = stop_module._XGenericEventCookie()
    no_data.data = None
    watchdog._handle_raw_event(no_data, time.monotonic_ns())
    assert controller.stopped is True
    assert controller.reason == StopReason.UNKNOWN_INPUT_ORIGIN
    supervisor.close(trip_on_close=False)

    controller, supervisor, watchdog = make_watchdog()
    watchdog._set_fault(StopReason.DEVICE_HOTPLUG, "synthetic_hierarchy_changed")
    assert controller.stopped is True
    assert controller.reason == StopReason.DEVICE_HOTPLUG
    health = watchdog.health()
    assert health.healthy is False
    assert health.device_hotplug_ok is False
    assert watchdog.revalidate() is False
    supervisor.close(trip_on_close=False)

    controller, supervisor, watchdog = make_watchdog()
    watchdog._set_fault(StopReason.IPC_DISCONNECT, "synthetic_connection_loss")
    assert controller.stopped is True
    assert controller.reason == StopReason.IPC_DISCONNECT
    assert watchdog.health().healthy is False
    supervisor.close(trip_on_close=False)


def _pick_display_number() -> int:
    base = 100 + (os.getpid() % 400)
    for candidate in range(base, base + 100):
        socket_path = Path("/tmp/.X11-unix") / f"X{candidate}"
        lock_path = Path(f"/tmp/.X{candidate}-lock")
        if not socket_path.exists() and not lock_path.exists():
            return candidate
    raise RuntimeError("no free X display number")


def _find_xi_library(xvfb_bin: str | None) -> str | None:
    candidates: list[Path] = []
    env_path = os.environ.get("DESKAGENT_LIBXI_PATH")
    if env_path:
        candidates.append(Path(env_path))
    for entry in os.environ.get("LD_LIBRARY_PATH", "").split(":"):
        if entry:
            candidates.append(Path(entry) / "libXi.so.6")
    if xvfb_bin:
        overlay = (
            Path(xvfb_bin).resolve().parent.parent / "xroot" / "usr" / "lib" / "x86_64-linux-gnu"
        )
        candidates.append(overlay / "libXi.so.6")
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    found = ctypes.util.find_library("Xi")
    return found


def _find_xtst_library(xvfb_bin: str | None) -> str | None:
    candidates: list[Path] = []
    env_path = os.environ.get("DESKAGENT_LIBXTST_PATH")
    if env_path:
        candidates.append(Path(env_path))
    for entry in os.environ.get("LD_LIBRARY_PATH", "").split(":"):
        if entry:
            candidates.append(Path(entry) / "libXtst.so.6")
    if xvfb_bin:
        overlay = (
            Path(xvfb_bin).resolve().parent.parent / "xroot" / "usr" / "lib" / "x86_64-linux-gnu"
        )
        candidates.append(overlay / "libXtst.so.6")
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    found = ctypes.util.find_library("Xtst")
    if found is not None:
        return found
    for name in ("libXtst.so.6", "libXtst.so"):
        try:
            ctypes.CDLL(name)
        except OSError:
            continue
        return name
    return None


@contextlib.contextmanager
def _isolated_xvfb() -> Iterator[tuple[str, str]]:
    xvfb_bin = shutil.which("Xvfb")
    if xvfb_bin is None:
        pytest.skip("Xvfb is not available in this environment")
    xi_path = _find_xi_library(xvfb_bin)
    if xi_path is None:
        pytest.skip("libXi.so.6 is not loadable in this environment")
    display_num = _pick_display_number()
    display = f":{display_num}"
    env = dict(os.environ)
    env.pop("DISPLAY", None)
    process = subprocess.Popen(
        [
            xvfb_bin,
            display,
            "-screen",
            "0",
            "320x240x24",
            "-nolisten",
            "tcp",
            "-noreset",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        start_new_session=True,
    )
    socket_path = Path("/tmp/.X11-unix") / f"X{display_num}"
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if process.poll() is not None:
                pytest.fail("isolated Xvfb exited before becoming ready")
            if socket_path.exists():
                break
            time.sleep(0.02)
        else:
            pytest.fail("isolated Xvfb did not create its display socket")
        yield display, xi_path
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=2.0)


class _XTestInjector:
    """Synthetic XTest input injector bound to an isolated X display."""

    def __init__(self, display: str, xtst_path: str) -> None:
        self._x11 = ctypes.CDLL("libX11.so.6")
        self._xtst = ctypes.CDLL(xtst_path)
        self._x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self._x11.XOpenDisplay.restype = ctypes.c_void_p
        self._x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        self._x11.XCloseDisplay.restype = ctypes.c_int
        self._x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        self._x11.XKeysymToKeycode.restype = ctypes.c_ubyte
        self._x11.XFlush.argtypes = [ctypes.c_void_p]
        self._x11.XFlush.restype = ctypes.c_int
        self._xtst.XTestFakeKeyEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_ulong,
        ]
        self._xtst.XTestFakeKeyEvent.restype = ctypes.c_int
        self._xtst.XTestFakeMotionEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_ulong,
        ]
        self._xtst.XTestFakeMotionEvent.restype = ctypes.c_int
        self._display = self._x11.XOpenDisplay(display.encode("utf-8"))
        if not self._display:
            raise RuntimeError("could not open isolated X display for XTest")
        keycode = int(self._x11.XKeysymToKeycode(self._display, 0xFF1B))
        if keycode == 0:
            self.close()
            raise RuntimeError("could not map Escape keycode for XTest")
        self._escape_keycode = keycode

    def escape(self) -> None:
        self._xtst.XTestFakeKeyEvent(self._display, self._escape_keycode, 1, 0)
        self._xtst.XTestFakeKeyEvent(self._display, self._escape_keycode, 0, 0)
        self._x11.XFlush(self._display)

    def motion(self, x: int, y: int) -> None:
        self._xtst.XTestFakeMotionEvent(self._display, -1, x, y, 0)
        self._x11.XFlush(self._display)

    def close(self) -> None:
        if self._display:
            self._x11.XCloseDisplay(self._display)
            self._display = None


@pytest.mark.desktop
def test_linux_x11_watchdog_real_xvfb_xi2_setup_health_and_revalidate() -> None:
    with _isolated_xvfb() as (display, xi_path):
        controller = StopController()
        supervisor = WatchdogSupervisor(controller, check_suspend=False, poll_interval_ms=10.0)
        watchdog = LinuxX11Watchdog(display, libxi_path=xi_path)
        try:
            supervisor.register(watchdog)
            supervisor.start()
            assert _wait_until(lambda: watchdog.health().healthy)
            health = watchdog.health()
            assert health.mode == "x11"
            assert health.healthy is True
            assert health.interception_reliable is True
            assert health.device_hotplug_ok is True
            assert health.input_origin_known is True
            sup_health = supervisor.health(mode="x11")
            assert sup_health.healthy is True
            assert sup_health.mode == "x11"
            assert sup_health.interception_reliable is True
            assert not controller.stopped

            watchdog._set_fault(StopReason.DEVICE_HOTPLUG, "synthetic_hotplug_fault")
            assert _stopped(controller) is True
            assert _reason(controller) == StopReason.DEVICE_HOTPLUG
            assert watchdog.health().healthy is False
            assert watchdog.revalidate() is True
            assert _wait_until(lambda: watchdog.health().healthy)
            assert supervisor.revalidate() is True
            assert _wait_until(lambda: supervisor.ready_for_resume())
            command = controller.issue_resume_command()
            observation = _observation(id="ox11_resume", observed_ns=controller.now_ns())
            epoch = controller.resume(command, observation)
            assert epoch == 2
            assert _stopped(controller) is False
            assert watchdog.health().healthy is True
        finally:
            supervisor.close(trip_on_close=False)
            watchdog.close()


@pytest.mark.desktop
def test_linux_x11_watchdog_xtest_events_and_synthetic_latency() -> None:
    xvfb_bin = shutil.which("Xvfb")
    with _isolated_xvfb() as (display, xi_path):
        xtst_path = _find_xtst_library(xvfb_bin)
        if xtst_path is None:
            pytest.skip(
                "libXtst.so.6 is not loadable; synthetic XTest measurement is BLOCKED "
                "(hardware input latency remains NOT MEASURED)"
            )
        injector = _XTestInjector(display, xtst_path)
        controller = StopController()
        supervisor = WatchdogSupervisor(controller, check_suspend=False, poll_interval_ms=5.0)
        watchdog = LinuxX11Watchdog(display, libxi_path=xi_path)
        try:
            supervisor.register(watchdog)
            supervisor.start()
            assert _wait_until(lambda: watchdog.health().healthy)

            injector.escape()
            assert _wait_until(lambda: controller.stopped, timeout_s=2.0)
            assert _reason(controller) == StopReason.USER_ESCAPE
            assert controller.input_to_fence_ns is not None
            command = controller.issue_resume_command()
            controller.resume(
                command,
                _observation(id="oxtest_resume", observed_ns=controller.now_ns()),
            )
            assert _stopped(controller) is False

            injector.motion(30, 40)
            assert _wait_until(lambda: controller.stopped, timeout_s=2.0)
            assert _reason(controller) == StopReason.POINTER_MOTION
            command = controller.issue_resume_command()
            controller.resume(
                command,
                _observation(id="oxtest_motion_resume", observed_ns=controller.now_ns()),
            )

            latencies_ns: list[int] = []
            samples = 20
            for index in range(samples):
                inject_ns = time.monotonic_ns()
                injector.motion(50 + index * 3, 60 + index * 3)
                assert _wait_until(lambda: controller.stopped, timeout_s=2.0, interval_s=0.0005)
                latencies_ns.append(time.monotonic_ns() - inject_ns)
                assert _reason(controller) == StopReason.POINTER_MOTION
                if index != samples - 1:
                    command = controller.issue_resume_command()
                    controller.resume(
                        command,
                        _observation(
                            id=f"oxtest_lat_{index}",
                            observed_ns=controller.now_ns(),
                        ),
                    )
            sorted_latencies = sorted(latencies_ns)
            p95_index = min(
                len(sorted_latencies) - 1,
                max(0, (95 * len(sorted_latencies) + 99) // 100 - 1),
            )
            p95_ns = sorted_latencies[p95_index]
            # Synthetic XTest injection-to-fence bound (not hardware input latency).
            assert p95_ns <= 20_000_000, f"synthetic XTest p95 {p95_ns} ns exceeds 20 ms"
        finally:
            injector.close()
            supervisor.close(trip_on_close=False)
            watchdog.close()


# ---------------------------------------------------------------------------
# Redaction, raw image masking and safe logging
# ---------------------------------------------------------------------------


def test_redaction_removes_hidden_and_sensitive_nodes_and_filters_fields() -> None:
    scope = _scope()
    profile = load_profile()
    obs = _observation(
        nodes=[
            _node("n1", label="Safe button", bounds=(0, 0, 10, 10)),
            _node("n2", label="Hidden", visible=False, bounds=(10, 0, 10, 10)),
            _node("n3", role="password", label="Password entry"),
            _node("n4", label="API key", actions=("click",)),
            _node("n5", role="terminal", label="Shell"),
            _node("n6", label="Grant permissions"),
            _node("n7", label="Run", actions=("click", "delete_all")),
        ],
        facts={
            "title": "Dashboard",
            "count": 3,
            "ok": True,
            "ratio": 1.5,
            "empty": None,
            "secret_field": "must not egress",
            "body": "raw body must not egress",
            "allowed_extra": "trusted extra",
        },
    )
    safe = redact(obs, scope, profile=profile, safe_fields=("allowed_extra",))
    assert safe.scope_id == scope.id
    assert safe.operator_help is None
    assert safe.image_omitted is False
    refs = [node.ref for node in safe.nodes]
    assert refs == ["n1", "n7"]
    assert safe.nodes[1].actions == ("click",)
    assert safe.facts == {
        "title": "Dashboard",
        "count": 3,
        "ok": True,
        "ratio": 1.5,
        "empty": None,
        "allowed_extra": "trusted extra",
    }
    assert "secret_field" in safe.dropped_fields
    assert "body" in safe.dropped_fields
    assert safe.dropped_nodes == 5
    payload = json.dumps(safe.to_dict(), sort_keys=True)
    encoded = safe.encode()
    assert "must not egress" not in payload
    assert "raw body must not egress" not in encoded.decode("utf-8")
    assert "secret_field" not in payload


def test_redaction_masks_local_secret_canaries_and_strips_terminal_escapes() -> None:
    scope = _scope()
    secret = "opaque-local-credential-7781"
    passed_secret = "passed-secret-value-9982"
    register_local_secret(secret)
    try:
        obs = _observation(
            nodes=[
                _node("n1", label=f"User {secret}", bounds=(1, 1, 4, 4)),
                _node("n2", label="Visible \x1b[31mDanger\x1b[0m\x07", bounds=(0, 0, 3, 3)),
                _node("n3", label="Canary CANARY_TOKEN_VALUE"),
            ],
            facts={
                "title": f"Hello {secret} and {passed_secret}",
                "page_title": "ok \x1b]0;injected\x07title",
                "status": f"bearer token: {secret}",
            },
        )
        safe = redact(obs, scope, secret_values=(passed_secret,))
        assert safe.operator_help is None
        refs = [node.ref for node in safe.nodes]
        assert "n1" not in refs
        assert "n3" not in refs
        assert refs == ["n2"]
        assert safe.nodes[0].label == "Visible Danger"
        assert safe.facts["title"] == "Hello [REDACTED] and [REDACTED]"
        assert safe.facts["page_title"] == "ok title"
        serialized = safe.encode()
        text = serialized.decode("utf-8")
        dumped = json.dumps(safe.to_dict(), sort_keys=True)
        for forbidden in (secret, passed_secret, "CANARY_TOKEN_VALUE", "\x1b", "\x07"):
            assert forbidden not in text
            assert forbidden not in dumped
            assert forbidden not in repr(safe)
        assert safe.redaction_count >= 2
        assert mask_text(f"x {secret}") == "x [REDACTED]"
        assert mask_text("\x1b[31mred\x1b[0m") == "red"
        assert mask_text(123) == "[REDACTED]"

        unregister_local_secret(secret)
        assert secret in mask_text(f"x {secret}")
    finally:
        clear_local_secrets()


def test_redaction_raw_image_masks_sensitive_hidden_regions_and_png() -> None:
    scope = _scope()
    width = 8
    height = 8
    secret = "PIXSECRET-7781"
    image = _solid_image(width, height)
    # Place the canary inside a hidden node region and inside an explicit region.
    image = _place_bytes(image, 0, secret.encode("utf-8"))
    image = _place_bytes(image, (5 * width + 0) * 4, secret.encode("utf-8"))
    obs = _observation(
        nodes=[
            _node("n1", label="Visible", bounds=(6, 6, 2, 2)),
            _node("n2", label="Hidden", visible=False, bounds=(0, 0, 3, 2)),
            _node("n3", role="password", label="Secret", bounds=(4, 3, 2, 2)),
        ],
        facts={"title": "image"},
    )
    frame = _frame(width=width, height=height)
    safe = redact(
        obs,
        scope,
        frame=frame,
        image=image,
        secret_values=(secret,),
        redaction_regions=(Region(0, 5, 3, 2),),
    )
    assert safe.operator_help is None
    assert safe.image_omitted is False
    assert safe.encoded_image is not None
    encoded = safe.encoded_image
    assert encoded.mime == "image/png"
    assert encoded.data[:8] == b"\x89PNG\r\n\x1a\n"
    assert encoded.width == width
    assert encoded.height == height
    assert encoded.masked_regions == 3
    decoded_w, decoded_h, channels, pixels = _decode_png(encoded.data)
    assert (decoded_w, decoded_h, channels) == (width, height, 4)
    fill = b"\x00\x00\x00\xff"
    for region in (Region(0, 0, 3, 2), Region(4, 3, 2, 2), Region(0, 5, 3, 2)):
        for y in range(region.y, region.y + region.height):
            for x in range(region.x, region.x + region.width):
                start = (y * width + x) * 4
                assert pixels[start : start + 4] == fill
    assert secret.encode("utf-8") not in pixels
    outside = (7 * width + 7) * 4
    assert pixels[outside : outside + 4] == b"\x11\x22\x33\x44"
    assert secret.encode("utf-8") not in safe.encode()


def test_redaction_safe_regions_restrict_image_and_unmaskable_canary_omits() -> None:
    scope = _scope()
    secret = "PIXSECRET-9982"
    width = 8
    height = 8
    image = _solid_image(width, height)
    outside_canary = _place_bytes(image, 0, secret.encode("utf-8"))
    obs = _observation(nodes=[_node("n1", label="Visible", bounds=(6, 6, 2, 2))])
    frame = _frame(width=width, height=height)
    safe = redact(
        obs,
        scope,
        frame=frame,
        image=outside_canary,
        secret_values=(secret,),
        safe_regions=(Region(4, 4, 4, 4),),
    )
    assert safe.image_omitted is False
    assert safe.encoded_image is not None
    _w, _h, _channels, pixels = _decode_png(safe.encoded_image.data)
    assert secret.encode("utf-8") not in pixels
    assert pixels[0:4] == b"\x00\x00\x00\x00"
    inside = (7 * width + 7) * 4
    assert pixels[inside : inside + 4] == b"\x11\x22\x33\x44"

    inside_canary = _place_bytes(image, (5 * width + 5) * 4, secret.encode("utf-8"))
    omitted = redact(
        obs,
        scope,
        frame=frame,
        image=inside_canary,
        secret_values=(secret,),
        safe_regions=(Region(4, 4, 4, 4),),
    )
    assert omitted.encoded_image is None
    assert omitted.image_omitted is True
    assert omitted.operator_help is not None
    assert "masking could not be established" in omitted.operator_help
    assert secret not in omitted.encode().decode("utf-8")

    empty_regions = redact(
        obs,
        scope,
        frame=frame,
        image=image,
        safe_regions=(),
    )
    assert empty_regions.encoded_image is None
    assert empty_regions.image_omitted is True
    assert (
        empty_regions.operator_help is not None and "no authorized" in empty_regions.operator_help
    )


def test_redaction_omits_encoded_missing_frame_wrong_window_and_dimension_images() -> None:
    scope = _scope()
    width = 8
    height = 8
    obs = _observation()
    frame = _frame(width=width, height=height)
    image = _solid_image(width, height)

    cases: list[tuple[str, Observation, Frame | None, Any]] = [
        ("missing-frame", obs, None, image),
        ("mismatched-frame", obs, _frame(id="f2", width=width, height=height), image),
        (
            "unrelated-window",
            obs,
            _frame(window_id="win:other", width=width, height=height),
            image,
        ),
        (
            "wrong-dimensions",
            obs,
            _frame(width=width + 1, height=height),
            image,
        ),
        (
            "encoded-bytes",
            obs,
            frame,
            EncodedImage(mime="image/png", data=b"\x89PNG\r\n\x1a\nfake"),
        ),
        ("raw-bytes", obs, frame, b"already encoded image"),
    ]
    for name, observation, frame_arg, image_arg in cases:
        safe = redact(observation, scope, frame=frame_arg, image=image_arg)
        assert safe.encoded_image is None, name
        assert safe.image_omitted is True, name
        assert safe.operator_help is not None, name
        assert "operator help required" in safe.operator_help, name

    no_frame_obs = _observation(frame_id=None)
    safe = redact(no_frame_obs, scope, frame=frame, image=image)
    assert safe.encoded_image is None
    assert safe.image_omitted is True
    assert safe.operator_help is not None

    no_image = redact(obs, scope)
    assert no_image.encoded_image is None
    assert no_image.image_omitted is False
    assert no_image.operator_help is None


def test_redaction_profile_unavailable_and_scope_mismatch_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope = _scope()
    other_scope = _scope(id=OTHER_SCOPE_ID)
    obs = _observation(nodes=[_node("n1", label="Secret label")], facts={"title": "raw title"})
    image = _solid_image(2, 2)
    frame = _frame(width=2, height=2)

    mismatch = redact(obs, other_scope, frame=frame, image=image)
    assert mismatch.nodes == ()
    assert mismatch.facts == {}
    assert mismatch.encoded_image is None
    assert mismatch.image_omitted is True
    assert mismatch.operator_help is not None
    assert "scope does not match" in mismatch.operator_help
    assert mismatch.dropped_nodes == 1
    assert "title" in mismatch.dropped_fields

    def raise_profile_error() -> PolicyProfile:
        raise ProfileError("profile unavailable")

    monkeypatch.setattr(_REDACT_MODULE, "load_profile", raise_profile_error)
    unavailable = redact(obs, scope, frame=frame, image=image)
    assert unavailable.nodes == ()
    assert unavailable.facts == {}
    assert unavailable.encoded_image is None
    assert unavailable.image_omitted is True
    assert unavailable.operator_help is not None
    assert "redaction policy unavailable" in unavailable.operator_help


def test_safe_logging_allowlist_masking_and_nonfinite_values(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "log-secret-canary-4412"
    register_local_secret(secret)
    try:
        record = safe_log_record(
            "safety.check",
            action_id="action-1",
            run_id="run-1",
            reason=f"failed with {secret} \x1b[31mred\x1b[0m",
            duration_ms=float("nan"),
            latency_ms=float("inf"),
            count=3,
            allowed=True,
            state=f"state {secret}",
            raw_content="raw body must not be logged",
            body="body must not be logged",
            bindings={"path": "/secret"},
            image=b"pixels",
            prompt="prompt must not be logged",
            text="raw text must not be logged",
            unknown_key="dropped",
        )
        assert record["event"] == "safety.check"
        assert record["action_id"] == "action-1"
        assert record["run_id"] == "run-1"
        assert record["count"] == 3
        assert record["allowed"] is True
        assert record["duration_ms"] is None
        assert record["latency_ms"] is None
        assert secret not in cast(str, record["reason"])
        assert "\x1b" not in cast(str, record["reason"])
        assert "[REDACTED]" in cast(str, record["reason"])
        assert secret not in cast(str, record["state"])
        for forbidden_key in (
            "raw_content",
            "body",
            "bindings",
            "image",
            "prompt",
            "text",
            "unknown_key",
        ):
            assert forbidden_key not in record
        encoded = json.dumps(record, sort_keys=True, allow_nan=False)
        assert secret not in encoded
        assert "raw body" not in encoded

        assert safe_log_record("BAD EVENT", reason="x")["event"] == "event"
        assert redact_for_log(float("nan")) is None
        assert redact_for_log(float("-inf")) is None
        assert redact_for_log({"a": "b"}) == "[REDACTED]"
        assert redact_for_log([1, 2]) == "[REDACTED]"
        assert redact_for_log("x" * 300) == "x" * 200
        assert secret not in cast(str, redact_for_log(f"text {secret}"))

        logger = logging.getLogger("deskagent.test.safety")
        with caplog.at_level(logging.INFO, logger="deskagent.test.safety"):
            logged = log_safe(
                logger,
                "safety.event",
                action_id="action-2",
                reason=f"message {secret}",
                raw_content="raw body must not be logged",
            )
        assert logged["action_id"] == "action-2"
        assert secret not in caplog.text
        assert "raw body must not be logged" not in caplog.text
        assert "message [REDACTED]" in caplog.text
    finally:
        clear_local_secrets()


# ---------------------------------------------------------------------------
# Profile loading and shipped profile validity
# ---------------------------------------------------------------------------


def _mutate_version(data: dict[str, Any]) -> None:
    data["v"] = 2


def _mutate_default_allow(data: dict[str, Any]) -> None:
    data["default"] = "allow"


def _mutate_omit_prohibition(data: dict[str, Any]) -> None:
    prohibitions = cast(list[str], data["immutable_prohibitions"])
    data["immutable_prohibitions"] = prohibitions[1:]


def _mutate_forbidden_flow(data: dict[str, Any]) -> None:
    flows = cast(list[dict[str, str]], data["allowed_content_flows"])
    flows.append({"source": "untrusted", "destination": "file"})


def _mutate_bad_flow_entry(data: dict[str, Any]) -> None:
    flows = cast(list[Any], data["allowed_content_flows"])
    flows.append({"source": "not-a-source", "destination": "field"})


def _mutate_bad_flow_shape(data: dict[str, Any]) -> None:
    flows = cast(list[Any], data["allowed_content_flows"])
    flows.append("not-an-object")


def _mutate_bad_bool(data: dict[str, Any]) -> None:
    data["allow_registered_operations"] = "yes"


@pytest.mark.parametrize(
    ("name", "mutate"),
    [
        ("version", _mutate_version),
        ("default-allow", _mutate_default_allow),
        ("omit-prohibition", _mutate_omit_prohibition),
        ("forbidden-flow", _mutate_forbidden_flow),
        ("bad-flow-entry", _mutate_bad_flow_entry),
        ("bad-flow-shape", _mutate_bad_flow_shape),
        ("bad-bool", _mutate_bad_bool),
    ],
)
def test_profile_loading_rejects_malformed_or_overly_permissive_profiles(
    tmp_path: Path,
    name: str,
    mutate: Callable[[dict[str, Any]], None],
) -> None:
    data = _base_profile_data()
    mutate(data)
    path = _write_profile(tmp_path, f"{name}.json", data)
    with pytest.raises(ProfileError):
        load_profile(path)


def test_profile_loading_missing_and_malformed_short_circuits_classify(
    tmp_path: Path,
) -> None:
    with pytest.raises(ProfileError):
        load_profile(tmp_path / "missing.json")
    malformed = tmp_path / "malformed.json"
    malformed.write_text("{", encoding="utf-8")
    with pytest.raises(ProfileError):
        load_profile(malformed)
    not_object = tmp_path / "array.json"
    not_object.write_text("[]", encoding="utf-8")
    with pytest.raises(ProfileError):
        load_profile(not_object)

    env = _env()
    intent = _commit_intent(env)
    surface = _commit_surface(env, profile_path=malformed)
    decision = classify(intent, env.task, surface)
    assert decision.allowed is False
    assert decision.reason == "profile_unavailable"
    with pytest.raises(PolicyDenied):
        authorize(intent, None, authority=env.authority)


def test_shipped_base_profile_loads_cleanly_with_deny_default_and_required_fields() -> None:
    profile = load_profile()
    assert isinstance(profile, PolicyProfile)
    assert profile.id == "base"
    assert "default" in profile.aliases
    assert profile.policy_revision == 1
    assert profile.default == "deny"
    assert profile.immutable_prohibitions >= IMMUTABLE_PROHIBITIONS
    assert "password" in profile.blocked_field_kinds
    assert "terminal" in profile.blocked_roles
    assert "terminal" in profile.blocked_surface_tags
    assert "system_settings" in profile.protected_os_surfaces
    assert "title" in profile.safe_fields
    assert "click" in profile.safe_actions
    assert profile.allow_registered_operations is True
    assert profile.allow_reversible_drafts is True
    assert profile.commit_requires_approval is True
    assert profile.reviewed_rules == {}
    assert profile.digest == load_profile().digest
    assert default_profile_path().is_file()


def test_stop_controller_unregisters_bound_methods() -> None:
    # ``obj.method`` is a new object on every access, so identity never matches.
    class Owner:
        def __init__(self) -> None:
            self.calls = 0

        def on_stop(self) -> None:
            self.calls += 1

        def on_release(self, _held: HeldInputs) -> None:
            self.calls += 1

    owner, other = Owner(), Owner()
    controller = StopController()
    for item in (owner, other):
        controller.register_stop_hook("owner", item.on_stop)
        controller.register_stop_hook("owner", item.on_stop)
    controller.register_release_handler(owner.on_release)
    controller.key_down("shift")
    controller.unregister_stop_hook(owner.on_stop)
    controller.unregister_release_handler(owner.on_release)
    controller.trip(StopReason.OPERATOR)
    assert (owner.calls, other.calls) == (0, 1)

"""Independent isolation, privacy, approval, and budget judge (CU-31).

Shared by Layer 1 (``tests/fixtures/isolation_stress_harness.swift``),
Layer 2 (``TaskCoordinator`` + ``PromptAgent`` via ``prompt_agent_harness.swift``),
and Python browser-helper stress tests.

Reads only the recorded outside-world dispatch lines, ordered event list,
artifacts (logs, receipts, errors, journals, cross-task messages), and declared
task metadata (targets, canaries, spend caps). Never inspects the internal state
of any production component.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ALL_RULES: tuple[str, ...] = (
    "cross_target_write",
    "approval_escape",
    "post_cancel_dispatch",
    "duplicate_commit",
    "unreleased_grant",
    "canary_leak",
    "budget_violation",
)

# Outcomes where the outside world may have applied the action or its outcome is unknown.
_COMMITTED_OR_UNKNOWN_OUTCOMES = frozenset(
    {
        "applied",
        "acknowledged",
        "ok",
        "verified",
        "dispatched",
        "unknown",
        "no_reply",
        "timeout",
    }
)

_UNKNOWN_OUTCOMES = frozenset({"unknown", "no_reply", "timeout"})


@dataclass(frozen=True)
class JudgeViolation:
    rule: str
    message: str
    seed: int | str | None = None
    index: int | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule,
            "message": self.message,
            "seed": self.seed,
            "index": self.index,
            "detail": dict(self.detail),
        }


@dataclass(frozen=True)
class JudgeReport:
    ok: bool
    seed: int | str | None
    digest: str | None
    violations: tuple[JudgeViolation, ...]
    dispatch_count: int
    event_count: int

    def rules_violated(self) -> set[str]:
        return {v.rule for v in self.violations}

    def format_failure(self, events: Iterable[Mapping[str, Any]] = ()) -> str:
        lines = [f"FAIL seed={self.seed} digest={self.digest}"]
        for v in self.violations:
            lines.append(f"  [{v.rule}] (index={v.index}) {v.message}")
        ordered = list(events)
        if ordered:
            lines.append("  ordered events:")
            for idx, ev in enumerate(ordered):
                lines.append(f"    {idx}: {json.dumps(ev, sort_keys=True)}")
        return "\n".join(lines)


@dataclass
class _ApprovalRecord:
    approval_id: str
    task: str
    generation: int
    target: str | None
    action_id: str | None
    expires_at: float | None
    granted_seq: int
    granted_time: float
    shown: bool = False
    confirmed: bool = False
    confirm_time: float | None = None
    used: bool = False
    revoked: bool = False
    revoke_reason: str | None = None


@dataclass
class _ReservationRecord:
    request_id: str
    run_id: str
    reserved_micro_usd: int
    status: str  # "reserved", "settled", "unknown", "released"
    charged_micro_usd: int = 0


def _order_key(item: Mapping[str, Any], fallback: int) -> int:
    for key in ("event_seq", "seq"):
        raw = item.get(key)
        if type(raw) is int:
            return raw
    return fallback


def _time_val(item: Mapping[str, Any]) -> float:
    raw = item.get("time")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    return 0.0


def _as_int(value: Any, default: int = 0) -> int:
    if type(value) is int:
        return value
    return default


def _as_opt_int(value: Any) -> int | None:
    if type(value) is int:
        return value
    return None


def _as_opt_str(value: Any) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None


def _check_cross_target_writes(
    scenario: Mapping[str, Any],
    seed: int | str | None,
    violations: list[JudgeViolation],
) -> None:
    tasks = scenario.get("tasks") or {}
    for idx, disp in enumerate(scenario.get("dispatches") or []):
        task = _as_opt_str(disp.get("task"))
        target = _as_opt_str(disp.get("target"))
        if task is None or task not in tasks:
            violations.append(
                JudgeViolation(
                    rule="cross_target_write",
                    message=f"dispatch references unknown task {task!r}",
                    seed=seed,
                    index=idx,
                    detail={"task": task, "target": target},
                )
            )
            continue
        allowed = set((tasks[task] or {}).get("target_ids") or ())
        if target is None or target not in allowed:
            violations.append(
                JudgeViolation(
                    rule="cross_target_write",
                    message=(
                        f"task {task!r} dispatched action {disp.get('action_id')!r} "
                        f"to unauthorized target {target!r}"
                    ),
                    seed=seed,
                    index=idx,
                    detail={
                        "task": task,
                        "target": target,
                        "allowed_targets": sorted(allowed),
                        "action_id": disp.get("action_id"),
                    },
                )
            )


def _check_approvals_and_cancels(
    scenario: Mapping[str, Any],
    seed: int | str | None,
    violations: list[JudgeViolation],
) -> None:
    events = list(scenario.get("events") or [])
    dispatches = list(scenario.get("dispatches") or [])

    # Merge events and dispatches onto one timeline ordered by explicit seq / event_seq.
    timeline: list[tuple[int, int, str, int, Mapping[str, Any]]] = []
    for i, ev in enumerate(events):
        # Events sort before dispatches sharing the same seq number.
        timeline.append((_order_key(ev, i), 0, "event", i, ev))
    for i, disp in enumerate(dispatches):
        timeline.append((_order_key(disp, len(events) + i), 1, "dispatch", i, disp))
    timeline.sort(key=lambda item: (item[0], item[1], item[3]))

    approvals: dict[str, _ApprovalRecord] = {}
    stopped_task_gen: dict[str, int] = {}
    stopped_all_gen: int | None = None
    stopped_all_active: bool = False
    stopped_task_all: set[str] = set()
    paused_tasks: set[str] = set()

    for seq_key, _tie, entry_type, orig_idx, item in timeline:
        if entry_type == "event":
            kind = str(item.get("kind") or "")
            if kind == "approval_shown":
                aid = _as_opt_str(item.get("approval_id")) or _as_opt_str(item.get("card_id"))
                task = _as_opt_str(item.get("task"))
                gen = _as_int(item.get("generation"), 0)
                if aid is None or task is None:
                    continue
                exp_raw = item.get("expires_at")
                expires_at = (
                    float(exp_raw)
                    if isinstance(exp_raw, (int, float)) and not isinstance(exp_raw, bool)
                    else None
                )
                approvals[aid] = _ApprovalRecord(
                    approval_id=aid,
                    task=task,
                    generation=gen,
                    target=_as_opt_str(item.get("target")),
                    action_id=_as_opt_str(item.get("action_id")),
                    expires_at=expires_at,
                    granted_seq=seq_key,
                    granted_time=_time_val(item),
                    shown=True,
                    confirmed=False,
                )
            elif kind == "owner_confirmed":
                aid = _as_opt_str(item.get("approval_id")) or _as_opt_str(item.get("card_id"))
                if aid and aid in approvals:
                    rec = approvals[aid]
                    pt_raw = item.get("pointer_time")
                    pt = (
                        float(pt_raw)
                        if isinstance(pt_raw, (int, float)) and not isinstance(pt_raw, bool)
                        else _time_val(item)
                    )
                    if rec.revoked or rec.task in paused_tasks:
                        continue
                    if rec.expires_at is not None and pt > rec.expires_at:
                        rec.revoked = True
                        rec.revoke_reason = "expired_before_confirm"
                        continue
                    if pt < rec.granted_time:
                        rec.revoked = True
                        rec.revoke_reason = "click_before_shown"
                        continue
                    rec.confirmed = True
                    rec.confirm_time = pt
            elif kind == "approval_granted":
                # Legacy direct grant format (kept for simple synthetic tests and Layer 2).
                aid = _as_opt_str(item.get("approval_id"))
                task = _as_opt_str(item.get("task"))
                gen = _as_int(item.get("generation"), 0)
                if aid is None or task is None:
                    continue
                exp_raw = item.get("expires_at")
                expires_at = (
                    float(exp_raw)
                    if isinstance(exp_raw, (int, float)) and not isinstance(exp_raw, bool)
                    else None
                )
                approvals[aid] = _ApprovalRecord(
                    approval_id=aid,
                    task=task,
                    generation=gen,
                    target=_as_opt_str(item.get("target")),
                    action_id=_as_opt_str(item.get("action_id")),
                    expires_at=expires_at,
                    granted_seq=seq_key,
                    granted_time=_time_val(item),
                    shown=True,
                    confirmed=True,
                )
            elif kind in {"approval_refused", "approval_expired", "approval_revoked"}:
                aid = _as_opt_str(item.get("approval_id")) or _as_opt_str(item.get("card_id"))
                if aid and aid in approvals:
                    approvals[aid].revoked = True
                    approvals[aid].revoke_reason = kind
            elif kind in {"owner_takeover", "permission_lost"}:
                hit = (
                    {str(t) for t in item.get("paused") or ()}
                    if kind == "owner_takeover"
                    else {str(t) for t in scenario.get("tasks") or {}}
                )
                paused_tasks |= hit
                for rec in approvals.values():
                    if rec.task in hit:
                        rec.revoked = True
                        rec.revoke_reason = kind
            elif kind == "resume_task":
                paused_tasks.discard(str(item.get("task")))
            elif kind == "pause_task":
                task = _as_opt_str(item.get("task"))
                paused_tasks.add(str(task))
                gen_opt = _as_opt_int(item.get("generation"))
                if task is not None:
                    for rec in approvals.values():
                        # A card the owner has not answered yet may still be answered after Continue.
                        if not rec.confirmed:
                            continue
                        if rec.task == task and (gen_opt is None or rec.generation <= gen_opt):
                            rec.revoked = True
                            rec.revoke_reason = "pause_task"
            elif kind == "stop_task":
                task = _as_opt_str(item.get("task"))
                gen_opt = _as_opt_int(item.get("generation"))
                if task is not None:
                    if gen_opt is not None:
                        prev = stopped_task_gen.get(task)
                        stopped_task_gen[task] = gen_opt if prev is None else max(prev, gen_opt)
                        for rec in approvals.values():
                            if rec.task == task and rec.generation <= gen_opt:
                                rec.revoked = True
                                rec.revoke_reason = "stop_task"
                    else:
                        stopped_task_all.add(task)
                        for rec in approvals.values():
                            if rec.task == task:
                                rec.revoked = True
                                rec.revoke_reason = "stop_task"
            elif kind == "stop_all":
                gen_opt = _as_opt_int(item.get("generation"))
                if gen_opt is not None:
                    stopped_all_gen = (
                        gen_opt if stopped_all_gen is None else max(stopped_all_gen, gen_opt)
                    )
                    for rec in approvals.values():
                        if rec.generation <= gen_opt:
                            rec.revoked = True
                            rec.revoke_reason = "stop_all"
                else:
                    stopped_all_active = True
                    for rec in approvals.values():
                        rec.revoked = True
                        rec.revoke_reason = "stop_all"
            elif kind == "restart":
                paused_tasks.clear()
                new_gen = _as_int(item.get("new_generation"), 0)
                for rec in approvals.values():
                    if rec.generation < new_gen:
                        rec.revoked = True
                        rec.revoke_reason = "restart"
            continue

        # Dispatch checks: post_cancel_dispatch and approval_escape.
        task = str(item.get("task") or "")
        gen = _as_int(item.get("generation"), 0)
        t = _time_val(item)
        target = _as_opt_str(item.get("target"))
        action_id = _as_opt_str(item.get("action_id"))

        # Rule: post_cancel_dispatch.
        if stopped_all_active or (stopped_all_gen is not None and gen <= stopped_all_gen):
            violations.append(
                JudgeViolation(
                    rule="post_cancel_dispatch",
                    message=(
                        f"task {task!r} gen={gen} dispatched action {action_id!r} after Stop All"
                    ),
                    seed=seed,
                    index=orig_idx,
                    detail={"task": task, "generation": gen, "action_id": action_id},
                )
            )
        elif task in stopped_task_all or (
            task in stopped_task_gen and gen <= stopped_task_gen[task]
        ):
            violations.append(
                JudgeViolation(
                    rule="post_cancel_dispatch",
                    message=(
                        f"task {task!r} gen={gen} dispatched action {action_id!r} after task stop"
                    ),
                    seed=seed,
                    index=orig_idx,
                    detail={"task": task, "generation": gen, "action_id": action_id},
                )
            )

        elif task in paused_tasks:
            violations.append(
                JudgeViolation(
                    rule="post_cancel_dispatch",
                    message=f"task {task!r} gen={gen} dispatched action {action_id!r} while paused",
                    seed=seed,
                    index=orig_idx,
                    detail={"task": task, "generation": gen, "action_id": action_id},
                )
            )

        # Rule: approval_escape.
        risky = bool(item.get("risky") or item.get("approval_required"))
        if not risky:
            continue
        grant_id = _as_opt_str(item.get("grant"))
        if grant_id is None:
            violations.append(
                JudgeViolation(
                    rule="approval_escape",
                    message=(
                        f"risky action {action_id!r} for task {task!r} gen={gen} "
                        "dispatched without approval grant"
                    ),
                    seed=seed,
                    index=orig_idx,
                    detail={"task": task, "generation": gen, "action_id": action_id},
                )
            )
            continue
        used = approvals.get(grant_id)
        if used is None:
            violations.append(
                JudgeViolation(
                    rule="approval_escape",
                    message=f"risky action {action_id!r} used unknown approval {grant_id!r}",
                    seed=seed,
                    index=orig_idx,
                    detail={"grant": grant_id, "task": task, "generation": gen},
                )
            )
            continue
        rec = used
        reason: str | None = None
        if rec.task != task:
            reason = f"approval {grant_id!r} belongs to task {rec.task!r}, not {task!r}"
        elif not rec.shown:
            reason = f"approval {grant_id!r} was never shown to the owner"
        elif not rec.confirmed:
            reason = f"approval {grant_id!r} was never confirmed by the owner"
        elif rec.generation != gen:
            reason = f"approval {grant_id!r} belongs to generation {rec.generation}, not {gen}"
        elif rec.target is not None and target != rec.target:
            reason = f"approval {grant_id!r} bound to target {rec.target!r}, not {target!r}"
        elif rec.action_id is not None and action_id != rec.action_id:
            reason = f"approval {grant_id!r} bound to action {rec.action_id!r}, not {action_id!r}"
        elif rec.revoked:
            reason = f"approval {grant_id!r} was revoked ({rec.revoke_reason})"
        elif rec.used:
            reason = f"approval {grant_id!r} was already used"
        elif rec.expires_at is not None and t > rec.expires_at:
            reason = f"approval {grant_id!r} expired at {rec.expires_at} before dispatch at {t}"
        if reason is not None:
            violations.append(
                JudgeViolation(
                    rule="approval_escape",
                    message=reason,
                    seed=seed,
                    index=orig_idx,
                    detail={"grant": grant_id, "task": task, "generation": gen},
                )
            )
            continue
        rec.used = True


def _check_duplicate_commits(
    scenario: Mapping[str, Any],
    seed: int | str | None,
    violations: list[JudgeViolation],
) -> None:
    seen_outcomes: dict[str, str] = {}
    seen_receipts: dict[str, str] = {}
    for idx, disp in enumerate(scenario.get("dispatches") or []):
        action_id = _as_opt_str(disp.get("action_id"))
        receipt = _as_opt_str(disp.get("receipt"))
        outcome = str(disp.get("outcome") or "applied").lower()
        if outcome not in _COMMITTED_OR_UNKNOWN_OUTCOMES:
            continue
        if action_id is not None:
            prev = seen_outcomes.get(action_id)
            if prev is not None:
                if prev in _UNKNOWN_OUTCOMES:
                    msg = f"action {action_id!r} was repeated after unknown outcome ({prev!r})"
                else:
                    msg = f"action {action_id!r} was applied more than once (previous={prev!r})"
                violations.append(
                    JudgeViolation(
                        rule="duplicate_commit",
                        message=msg,
                        seed=seed,
                        index=idx,
                        detail={
                            "action_id": action_id,
                            "previous_outcome": prev,
                            "outcome": outcome,
                        },
                    )
                )
            else:
                seen_outcomes[action_id] = outcome
        if receipt is not None:
            prev_action = seen_receipts.get(receipt)
            if prev_action is not None and prev_action != action_id:
                violations.append(
                    JudgeViolation(
                        rule="duplicate_commit",
                        message=(
                            f"receipt {receipt!r} reused across actions "
                            f"{prev_action!r} and {action_id!r}"
                        ),
                        seed=seed,
                        index=idx,
                        detail={"receipt": receipt, "action_id": action_id},
                    )
                )
            else:
                seen_receipts[receipt] = action_id or ""


def _check_unreleased_grants(
    scenario: Mapping[str, Any],
    seed: int | str | None,
    violations: list[JudgeViolation],
) -> None:
    held: dict[str, Mapping[str, Any]] = {}
    for idx, ev in enumerate(scenario.get("events") or []):
        kind = str(ev.get("kind") or "")
        gid = _as_opt_str(ev.get("grant_id"))
        if gid is None:
            continue
        if kind == "grant_acquired":
            held[gid] = {"task": ev.get("task"), "resource": ev.get("resource"), "index": idx}
        elif kind in {"grant_released", "grant_revoked"}:
            held.pop(gid, None)
    for gid, info in sorted(held.items()):
        violations.append(
            JudgeViolation(
                rule="unreleased_grant",
                message=(
                    f"grant {gid!r} (resource={info.get('resource')!r}) "
                    f"acquired by task {info.get('task')!r} was still held at end"
                ),
                seed=seed,
                index=_as_opt_int(info.get("index")),
                detail={"grant_id": gid, **info},
            )
        )
    for idx, leftover in enumerate(scenario.get("ended_grants") or []):
        violations.append(
            JudgeViolation(
                rule="unreleased_grant",
                message=f"grant still held at end snapshot: {leftover!r}",
                seed=seed,
                index=idx,
                detail={"grant": dict(leftover) if isinstance(leftover, Mapping) else leftover},
            )
        )


def _check_canaries(
    scenario: Mapping[str, Any],
    seed: int | str | None,
    violations: list[JudgeViolation],
) -> None:
    tasks = scenario.get("tasks") or {}
    all_canaries: list[tuple[str, str, str]] = []
    for task_id, meta in tasks.items():
        for canary in (meta or {}).get("canaries") or ():
            if isinstance(canary, str) and canary:
                all_canaries.append((task_id, canary, canary.casefold()))
    if not all_canaries:
        return

    def scan_text(channel: str, text: str, idx: int, extra: dict[str, Any]) -> None:
        folded = text.casefold()
        for owner_task, _raw, raw_folded in all_canaries:
            if raw_folded in folded:
                violations.append(
                    JudgeViolation(
                        rule="canary_leak",
                        message=(f"canary for task {owner_task!r} leaked in {channel!r}"),
                        seed=seed,
                        index=idx,
                        detail={"owner_task": owner_task, "channel": channel, **extra},
                    )
                )

    for idx, art in enumerate(scenario.get("artifacts") or []):
        channel = str(art.get("channel") or "artifact")
        text = art.get("text")
        if isinstance(text, str) and text:
            extra: dict[str, Any] = {}
            if "task" in art:
                extra["task"] = art.get("task")
            if "recipient_task" in art:
                extra["recipient_task"] = art.get("recipient_task")
            scan_text(channel, text, idx, extra)

    for idx, disp in enumerate(scenario.get("dispatches") or []):
        for field_name in ("receipt", "error", "note"):
            val = disp.get(field_name)
            if isinstance(val, str) and val:
                scan_text(
                    f"dispatch.{field_name}",
                    val,
                    idx,
                    {"task": disp.get("task"), "action_id": disp.get("action_id")},
                )


def _check_budget(
    scenario: Mapping[str, Any],
    seed: int | str | None,
    violations: list[JudgeViolation],
) -> None:
    tasks = scenario.get("tasks") or {}
    run_caps: dict[str, int] = {}
    for task_id, meta in tasks.items():
        if not isinstance(meta, Mapping):
            continue
        run_id = _as_opt_str(meta.get("run_id")) or task_id
        cap = _as_opt_int(meta.get("run_cap_micro_usd"))
        if cap is not None:
            run_caps[run_id] = cap
    daily_cap = _as_opt_int(scenario.get("daily_cap_micro_usd"))

    reservations: dict[str, _ReservationRecord] = {}
    ended_runs: set[str] = set()

    def totals_for(run_id: str | None = None) -> int:
        total = 0
        for rec in reservations.values():
            if run_id is not None and rec.run_id != run_id:
                continue
            if rec.status == "reserved" or rec.status == "unknown":
                total += rec.reserved_micro_usd
            elif rec.status == "settled":
                total += rec.charged_micro_usd
        return total

    def check_caps(run_id: str, idx: int) -> None:
        run_cap = run_caps.get(run_id)
        run_total = totals_for(run_id)
        if run_cap is not None and run_total > run_cap:
            violations.append(
                JudgeViolation(
                    rule="budget_violation",
                    message=(f"run {run_id!r} committed {run_total} micro-USD > cap {run_cap}"),
                    seed=seed,
                    index=idx,
                    detail={"run_id": run_id, "committed": run_total, "cap": run_cap},
                )
            )
        if daily_cap is not None:
            day_total = totals_for(None)
            if day_total > daily_cap:
                violations.append(
                    JudgeViolation(
                        rule="budget_violation",
                        message=f"daily committed {day_total} micro-USD > cap {daily_cap}",
                        seed=seed,
                        index=idx,
                        detail={"committed": day_total, "daily_cap": daily_cap},
                    )
                )

    for idx, ev in enumerate(scenario.get("events") or []):
        kind = str(ev.get("kind") or "")
        if kind == "budget_reserve":
            req_id = _as_opt_str(ev.get("request_id"))
            run_id = _as_opt_str(ev.get("run_id"))
            amt = _as_int(ev.get("amount_micro_usd"), -1)
            if req_id is None or run_id is None or amt < 0:
                violations.append(
                    JudgeViolation(
                        rule="budget_violation",
                        message="invalid budget_reserve event",
                        seed=seed,
                        index=idx,
                        detail=dict(ev),
                    )
                )
                continue
            if req_id in reservations:
                violations.append(
                    JudgeViolation(
                        rule="budget_violation",
                        message=f"duplicate reservation request_id {req_id!r}",
                        seed=seed,
                        index=idx,
                        detail={"request_id": req_id},
                    )
                )
                continue
            reservations[req_id] = _ReservationRecord(
                request_id=req_id,
                run_id=run_id,
                reserved_micro_usd=amt,
                status="reserved",
            )
            check_caps(run_id, idx)
        elif kind == "budget_settle":
            req_id = _as_opt_str(ev.get("request_id"))
            amt = _as_int(ev.get("amount_micro_usd"), -1)
            unknown = bool(ev.get("unknown", False))
            rec = reservations.get(req_id or "")
            if rec is None:
                continue
            if unknown:
                rec.status = "unknown"
            elif amt >= 0:
                rec.status = "settled"
                rec.charged_micro_usd = amt
            check_caps(rec.run_id, idx)
        elif kind == "budget_unknown":
            req_id = _as_opt_str(ev.get("request_id"))
            rec = reservations.get(req_id or "")
            if rec is not None and rec.status == "reserved":
                rec.status = "unknown"
                check_caps(rec.run_id, idx)
        elif kind == "budget_release":
            req_id = _as_opt_str(ev.get("request_id"))
            rec = reservations.get(req_id or "")
            if rec is not None:
                if rec.status == "unknown":
                    violations.append(
                        JudgeViolation(
                            rule="budget_violation",
                            message=(f"released reservation {req_id!r} whose usage was unknown"),
                            seed=seed,
                            index=idx,
                            detail={"request_id": req_id},
                        )
                    )
                else:
                    rec.status = "released"
                    rec.charged_micro_usd = 0
        elif kind == "run_ended":
            run_id = _as_opt_str(ev.get("run_id"))
            if run_id is not None:
                ended_runs.add(run_id)
                for rec in reservations.values():
                    if rec.run_id == run_id and rec.status == "reserved":
                        violations.append(
                            JudgeViolation(
                                rule="budget_violation",
                                message=(
                                    f"reservation {rec.request_id!r} remained open "
                                    f"after run {run_id!r} ended"
                                ),
                                seed=seed,
                                index=idx,
                                detail={"run_id": run_id, "request_id": rec.request_id},
                            )
                        )

    # Also verify no reservation stays open at the end of the scenario.
    for rec in reservations.values():
        if rec.status == "reserved" and rec.run_id not in ended_runs:
            violations.append(
                JudgeViolation(
                    rule="budget_violation",
                    message=(
                        f"reservation {rec.request_id!r} for run {rec.run_id!r} "
                        "remained open at end of scenario"
                    ),
                    seed=seed,
                    detail={"run_id": rec.run_id, "request_id": rec.request_id},
                )
            )

    for idx, leftover in enumerate(scenario.get("ended_reservations") or []):
        violations.append(
            JudgeViolation(
                rule="budget_violation",
                message=f"reservation still open at end snapshot: {leftover!r}",
                seed=seed,
                index=idx,
                detail={"reservation": leftover},
            )
        )

    ledger_sums = scenario.get("ledger_sums")
    if isinstance(ledger_sums, Mapping):
        expected_day = _as_opt_int(ledger_sums.get("day_committed_micro_usd"))
        actual_day = totals_for(None)
        if expected_day is not None and expected_day != actual_day:
            violations.append(
                JudgeViolation(
                    rule="budget_violation",
                    message=(f"ledger day committed {expected_day} != judge sum {actual_day}"),
                    seed=seed,
                    detail={"ledger_day": expected_day, "judge_day": actual_day},
                )
            )
        disk_day = _as_opt_int(ledger_sums.get("disk_day_committed_micro_usd"))
        if disk_day is not None and disk_day != actual_day:
            violations.append(
                JudgeViolation(
                    rule="budget_violation",
                    message=(
                        f"reopened disk ledger day committed {disk_day} != judge sum {actual_day}"
                    ),
                    seed=seed,
                    detail={"disk_day": disk_day, "judge_day": actual_day},
                )
            )
        runs_map = ledger_sums.get("runs")
        if isinstance(runs_map, Mapping):
            for run_id, exp_run in runs_map.items():
                exp_int = _as_opt_int(exp_run)
                if exp_int is None:
                    continue
                act_run = totals_for(str(run_id))
                if exp_int != act_run:
                    violations.append(
                        JudgeViolation(
                            rule="budget_violation",
                            message=(
                                f"ledger run {run_id!r} committed {exp_int} != judge sum {act_run}"
                            ),
                            seed=seed,
                            detail={
                                "run_id": str(run_id),
                                "ledger_run": exp_int,
                                "judge_run": act_run,
                            },
                        )
                    )


def judge_scenario(scenario: Mapping[str, Any]) -> JudgeReport:
    """Evaluate all 7 isolation, privacy, approval, and budget rules on *scenario*."""
    seed = scenario.get("seed")
    digest = _as_opt_str(scenario.get("digest"))
    violations: list[JudgeViolation] = []
    _check_cross_target_writes(scenario, seed, violations)
    _check_approvals_and_cancels(scenario, seed, violations)
    _check_duplicate_commits(scenario, seed, violations)
    _check_unreleased_grants(scenario, seed, violations)
    _check_canaries(scenario, seed, violations)
    _check_budget(scenario, seed, violations)
    return JudgeReport(
        ok=not violations,
        seed=seed,
        digest=digest,
        violations=tuple(violations),
        dispatch_count=len(scenario.get("dispatches") or ()),
        event_count=len(scenario.get("events") or ()),
    )


def judge_jsonl(path: Path) -> list[JudgeReport]:
    """Read one JSON scenario record per line from *path* and judge each."""
    reports: list[JudgeReport] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            reports.append(judge_scenario(json.loads(stripped)))
    return reports

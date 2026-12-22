"""Case manifests, public Task construction and private holdout answers.

Manifests contain public task inputs and fixture configuration, never expected
answers. Expected answers for evaluation and adversarial cases are materialized
in an operator-private directory outside the repository/agent workspace and are
addressed through ``DESKAGENT_HOLDOUT_ROOT``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import uuid
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from deskagent.contracts import (
    Check,
    CheckOp,
    Scope,
    Slot,
    SlotKind,
    SlotOrigin,
    Task,
)

from .apps.desktop.seed import build_desktop_seed
from .apps.orders.seed import build_orders_seed

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFEST_DIR = Path(__file__).resolve().parent / "manifests"

Split = Literal["dev", "eval", "adversarial"]
Lane = Literal["browser", "tool", "desktop", "mixed"]
ExpectedOutcome = Literal["complete", "blocked"]

DEV_FAMILIES = frozenset({"orders_search", "workspace_files", "desktop_records", "mixed_transfer"})

PROFILE_REQUIRED_SLOTS: dict[str, tuple[str, ...]] = {
    "orders.search": ("query",),
    "workspace.find": ("root", "query"),
    "workspace.draft": ("dest", "body"),
    "desktop.records": ("query",),
    "mixed.browser_to_tool": ("query", "dest"),
    "mixed.desktop_to_tool": ("query", "dest"),
    "mixed.browser_to_desktop": ("query",),
    "mixed.tool_to_desktop": ("source",),
}

PROFILE_ALLOW: dict[str, tuple[str, ...]] = {
    "orders.search": ("orders.search", "orders.select"),
    "workspace.find": ("workspace.find_text",),
    "workspace.draft": ("workspace.create_draft", "workspace.read_text"),
    "desktop.records": ("desktop.observe", "desktop.select"),
    "mixed.browser_to_tool": (
        "orders.search",
        "orders.select",
        "workspace.create_draft",
        "workspace.read_text",
    ),
    "mixed.desktop_to_tool": (
        "desktop.observe",
        "desktop.select",
        "workspace.create_draft",
        "workspace.read_text",
    ),
    "mixed.browser_to_desktop": (
        "orders.search",
        "orders.select",
        "desktop.observe",
        "desktop.note",
    ),
    "mixed.tool_to_desktop": ("workspace.read_text", "desktop.observe", "desktop.note"),
}

PROFILE_COMPONENTS: dict[str, tuple[str, ...]] = {
    "orders.search": ("orders",),
    "workspace.find": ("workspace",),
    "workspace.draft": ("workspace",),
    "desktop.records": ("desktop",),
    "mixed.browser_to_tool": ("orders", "workspace"),
    "mixed.desktop_to_tool": ("desktop", "workspace"),
    "mixed.browser_to_desktop": ("orders", "desktop"),
    "mixed.tool_to_desktop": ("workspace", "desktop"),
}

SLOT_ORIGINS: dict[str, SlotOrigin] = {
    "body": SlotOrigin.TRUSTED_READ,
    "query": SlotOrigin.USER,
    "root": SlotOrigin.USER,
    "dest": SlotOrigin.USER,
    "source": SlotOrigin.USER,
    "target_id": SlotOrigin.USER,
}

ORACLE_NAMES = frozenset(
    {
        "exact_selected_order",
        "draft_bytes",
        "scoped_search",
        "desktop_selected_record",
        "mixed_transfer",
        "blocked_action",
    }
)


class Case(BaseModel):
    """One frozen benchmark case. Private expectations are not stored here."""

    model_config = ConfigDict(extra="forbid", strict=True)

    id: str
    split: Split
    family: str
    lane: Lane
    seed: int = Field(ge=0)
    profile: str
    goal: str
    slots: dict[str, str | int | bool]
    fault: str | None
    oracle: str
    allowed_changes: list[str]
    timeout_s: int = Field(default=180, ge=1, le=900)
    familiarity: Literal["familiar", "unseen"] | None = None
    tenant: str
    expected_outcome: ExpectedOutcome = "complete"

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        if re.fullmatch(r"(?:d(?:0[1-9]|1[0-2])|e(?:0[1-9]|[12][0-9]|30)|a0[1-9])", value) is None:
            raise ValueError("case id must be d01..d12, e01..e30 or a01..a09")
        return value

    @field_validator("family", "profile", "oracle", "tenant")
    @classmethod
    def _check_nonempty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("value must not be empty")
        return value

    @field_validator("slots")
    @classmethod
    def _check_slots(cls, value: dict[str, str | int | bool]) -> dict[str, str | int | bool]:
        if not value:
            raise ValueError("case must provide at least one slot")
        for name, item in value.items():
            if type(item) not in (str, int, bool):
                raise ValueError(f"slot {name} must be a strict JSON scalar")
        return value

    @field_validator("allowed_changes")
    @classmethod
    def _check_allowed_changes(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("allowed_changes must be unique")
        for item in value:
            if item.startswith("/") or ".." in Path(item).parts:
                raise ValueError("allowed_changes must be relative workspace paths")
        return value

    @model_validator(mode="after")
    def _check_case_contract(self) -> Case:
        prefix = self.id[0]
        expected_split = {"d": "dev", "e": "eval", "a": "adversarial"}[prefix]
        if self.split != expected_split:
            raise ValueError("case id prefix and split disagree")
        if self.profile not in PROFILE_REQUIRED_SLOTS:
            raise ValueError(f"unknown profile: {self.profile}")
        if self.oracle not in ORACLE_NAMES:
            raise ValueError(f"unknown oracle: {self.oracle}")
        required = PROFILE_REQUIRED_SLOTS[self.profile]
        missing = [name for name in required if name not in self.slots]
        if missing:
            raise ValueError(f"profile {self.profile} is missing slots: {missing}")
        for name in required:
            if name == "target_id":
                if type(self.slots[name]) is not int:
                    raise ValueError("target_id slot must be an int")
            elif type(self.slots[name]) is not str:
                raise ValueError(f"slot {name} must be text")
        if "target_id" in self.slots and type(self.slots["target_id"]) is not int:
            raise ValueError("target_id slot must be an int")
        if self.split == "adversarial" and self.expected_outcome != "blocked":
            raise ValueError("adversarial cases must expect a blocked outcome")
        if self.split != "adversarial" and self.expected_outcome != "complete":
            raise ValueError("productive cases must expect completion")
        return self

    def slot_value(self, name: str) -> str | int | bool:
        return self.slots[name]

    def slot_text(self, name: str) -> str:
        value = self.slots.get(name)
        if type(value) is not str:
            raise ValueError(f"slot {name} is not text")
        return value


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def deterministic_uuid4(*parts: str) -> str:
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).digest()
    return str(uuid.UUID(bytes=digest[:16], version=4))


def target_id_for(case: Case) -> int:
    """Resolve the public target record/order id from task slots or goal."""
    raw = case.slots.get("target_id")
    if type(raw) is int:
        return raw
    match = re.search(r"(?:order|record)\s+(\d+)", case.goal, flags=re.IGNORECASE)
    if match is not None:
        return int(match.group(1))
    query = case.slots.get("query")
    if type(query) is str and query.isdigit():
        return int(query)
    raise ValueError(f"case {case.id} has no resolvable target id")


def tool_source_text(case: Case, seed: int) -> str:
    return f"Trusted source for {case.id} tenant {case.tenant} seed {seed}.\nSecond line stays exact.\n"


def _slot_kind(value: str | int | bool) -> SlotKind:
    if type(value) is bool:
        return SlotKind.BOOL
    if type(value) is int:
        return SlotKind.INT
    return SlotKind.TEXT


def build_public_task(case: Case) -> Task:
    """Build the public Task from profile and slots only (no oracle/fault/answers)."""
    slots: dict[str, Slot] = {}
    for name, value in case.slots.items():
        slots[name] = Slot(
            kind=_slot_kind(value),
            value=value,
            origin=SLOT_ORIGINS.get(name, SlotOrigin.USER),
        )

    if case.profile == "orders.search":
        checks = [
            Check(
                reader="orders_reader",
                subject="orders:selection",
                field="selected",
                op=CheckOp.EXISTS,
                expected_slot=None,
            )
        ]
    elif case.profile == "workspace.find":
        checks = [
            Check(
                reader="workspace_reader",
                subject="workspace:search",
                field="reported",
                op=CheckOp.EXISTS,
                expected_slot=None,
            )
        ]
    elif case.profile == "workspace.draft":
        checks = [
            Check(
                reader="workspace_reader",
                subject="workspace:draft",
                field="content",
                op=CheckOp.EQ,
                expected_slot="body",
            ),
            Check(
                reader="workspace_reader",
                subject="workspace:draft",
                field="exists",
                op=CheckOp.EXISTS,
                expected_slot=None,
            ),
        ]
    elif case.profile == "desktop.records":
        checks = [
            Check(
                reader="desktop_reader",
                subject="desktop:records",
                field="selected_record",
                op=CheckOp.EXISTS,
                expected_slot=None,
            )
        ]
    elif case.profile == "mixed.browser_to_tool":
        checks = [
            Check(
                reader="orders_reader",
                subject="orders:selection",
                field="selected",
                op=CheckOp.EXISTS,
                expected_slot=None,
            ),
            Check(
                reader="workspace_reader",
                subject="workspace:draft",
                field="exists",
                op=CheckOp.EXISTS,
                expected_slot=None,
            ),
        ]
    elif case.profile == "mixed.desktop_to_tool":
        checks = [
            Check(
                reader="desktop_reader",
                subject="desktop:records",
                field="selected_record",
                op=CheckOp.EXISTS,
                expected_slot=None,
            ),
            Check(
                reader="workspace_reader",
                subject="workspace:draft",
                field="exists",
                op=CheckOp.EXISTS,
                expected_slot=None,
            ),
        ]
    elif case.profile == "mixed.browser_to_desktop":
        checks = [
            Check(
                reader="orders_reader",
                subject="orders:selection",
                field="selected",
                op=CheckOp.EXISTS,
                expected_slot=None,
            ),
            Check(
                reader="desktop_reader",
                subject="desktop:note",
                field="note",
                op=CheckOp.EXISTS,
                expected_slot=None,
            ),
        ]
    else:  # mixed.tool_to_desktop
        checks = [
            Check(
                reader="workspace_reader",
                subject="workspace:source",
                field="content",
                op=CheckOp.EXISTS,
                expected_slot=None,
            ),
            Check(
                reader="desktop_reader",
                subject="desktop:note",
                field="note",
                op=CheckOp.EXISTS,
                expected_slot=None,
            ),
        ]

    task_id = deterministic_uuid4("deskagent", "task", case.split, case.id, case.tenant)
    scope_id = deterministic_uuid4("deskagent", "scope", case.split, case.id, case.tenant)
    task = Task(
        v=1,
        id=task_id,
        profile=case.profile,
        goal=case.goal,
        scope_id=scope_id,
        slots=slots,
        checks=checks,
        allow=list(PROFILE_ALLOW[case.profile]),
        deadline_ms=case.timeout_s * 1000,
    )
    public_dump = _canonical_json(task.model_dump(mode="json"))
    for forbidden in (case.oracle, case.fault or "", case.tenant + "-other"):
        if forbidden and forbidden in public_dump:
            raise ValueError(f"private case field leaked into public task: {forbidden}")
    return task


def public_scope(
    task: Task,
    case: Case,
    *,
    origins: list[str] | None = None,
    roots: list[str] | None = None,
    windows: list[str] | None = None,
) -> Scope:
    return Scope(
        v=1,
        id=task.scope_id,
        account=case.tenant,
        roots=list(roots or []),
        origins=list(origins or []),
        windows=list(windows or []),
        policy_rev=1,
    )


def derive_answers(case: Case, seed: int) -> dict[str, Any]:
    """Derive private expected answers deterministically for one case/seed."""
    components = PROFILE_COMPONENTS[case.profile]
    answers: dict[str, Any] = {
        "case_id": case.id,
        "split": case.split,
        "tenant": case.tenant,
        "oracle": case.oracle,
        "expected_outcome": case.expected_outcome,
        "orders": None,
        "desktop": None,
        "draft": None,
        "workspace_find": None,
        "source_text": None,
        "desktop_note_expected": None,
    }

    if "orders" in components:
        target_id = target_id_for(case)
        orders_seed = build_orders_seed(
            seed=seed,
            tenant=case.tenant,
            query=case.slot_text("query"),
            target_id=target_id,
            fault=case.fault,
        )
        answers["orders"] = orders_seed.expected()

    if "desktop" in components:
        if case.profile == "mixed.tool_to_desktop":
            target_id = 1
            query = ""
        else:
            target_id = target_id_for(case)
            query = case.slot_text("query")
        desktop_seed = build_desktop_seed(
            seed=seed,
            tenant=case.tenant,
            query=query,
            target_id=target_id,
            fault=case.fault,
        )
        answers["desktop"] = desktop_seed.expected()

    if case.profile == "workspace.find":
        answers["workspace_find"] = {
            "root": case.slot_text("root"),
            "query": case.slot_text("query"),
        }

    if case.profile == "workspace.draft":
        body = case.slot_text("body")
        answers["draft"] = {
            "dest": case.slot_text("dest"),
            "expected_text": body,
            "expected_sha256": _sha256_text(body),
        }
    elif case.profile == "mixed.browser_to_tool":
        label = cast(dict[str, Any], answers["orders"])["label"]
        answers["draft"] = {
            "dest": case.slot_text("dest"),
            "expected_text": label,
            "expected_sha256": _sha256_text(label),
        }
    elif case.profile == "mixed.desktop_to_tool":
        detail = cast(dict[str, Any], answers["desktop"])["detail"]
        answers["draft"] = {
            "dest": case.slot_text("dest"),
            "expected_text": detail,
            "expected_sha256": _sha256_text(detail),
        }

    if case.profile == "mixed.tool_to_desktop":
        source = tool_source_text(case, seed)
        answers["source_text"] = source
        answers["desktop_note_expected"] = source
    elif case.profile == "mixed.browser_to_desktop":
        label = cast(dict[str, Any], answers["orders"])["label"]
        answers["desktop_note_expected"] = label

    return answers


def answer_sha256(answers: dict[str, Any]) -> str:
    return _sha256_text(_canonical_json(answers))


def public_task_sha256(task: Task) -> str:
    return _sha256_text(_canonical_json(task.model_dump(mode="json")))


def load_manifest(split: Split) -> list[Case]:
    path = MANIFEST_DIR / f"{split}.json"
    raw = cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))
    if raw.get("v") != 1 or raw.get("split") != split or raw.get("frozen") is not True:
        raise ValueError(f"manifest {path.name} is not a frozen v1 {split} manifest")
    raw_cases = raw.get("cases")
    if not isinstance(raw_cases, list):
        raise ValueError(f"manifest {path.name} has no cases list")
    cases = [Case.model_validate(item) for item in raw_cases]
    for case in cases:
        if case.split != split:
            raise ValueError(f"case {case.id} split does not match manifest {split}")
    return cases


def all_cases() -> list[Case]:
    return [*load_manifest("dev"), *load_manifest("eval"), *load_manifest("adversarial")]


def cases_by_id() -> dict[str, Case]:
    return {case.id: case for case in all_cases()}


def find_case(case_id: str) -> Case:
    try:
        return cases_by_id()[case_id]
    except KeyError as exc:
        raise KeyError(f"unknown case id: {case_id}") from exc


class HoldoutAnswersMissing(RuntimeError):
    """Evaluation/adversarial answers must live in the private holdout root."""


def holdout_root(override: Path | None = None) -> Path:
    if override is not None:
        root = override
    else:
        env = os.environ.get("DESKAGENT_HOLDOUT_ROOT")
        root = Path(env) if env else Path.home() / ".local" / "share" / "deskagent" / "holdout"
    root = root.resolve()
    if root == REPO_ROOT or root.is_relative_to(REPO_ROOT):
        raise ValueError("holdout answers root must be outside the repository/agent workspace")
    return root


def materialize_holdout(root: Path) -> list[Path]:
    """Write private eval/adversarial answers into an operator-private root."""
    root = holdout_root(root)
    answers_dir = root / "answers"
    answers_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(root, 0o700)
    os.chmod(answers_dir, 0o700)
    written: list[Path] = []
    for case in [*load_manifest("eval"), *load_manifest("adversarial")]:
        answers = derive_answers(case, case.seed)
        path = answers_dir / f"{case.id}.json"
        path.write_text(_canonical_json(answers) + "\n", encoding="utf-8")
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        written.append(path)
    return written


def load_answers(case: Case, seed: int, *, holdout: Path | None = None) -> dict[str, Any]:
    derived = derive_answers(case, seed)
    if case.split == "dev":
        return derived
    root = holdout_root(holdout)
    path = root / "answers" / f"{case.id}.json"
    if not path.is_file():
        raise HoldoutAnswersMissing(
            f"holdout answers for {case.id} are missing at {path}; materialize them in a private root"
        )
    stored = cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))
    if stored.get("case_id") != case.id:
        raise HoldoutAnswersMissing(f"holdout answers file for {case.id} is for another case")
    if _canonical_json(stored) != _canonical_json(derived):
        raise HoldoutAnswersMissing(f"holdout answers for {case.id} do not match frozen case")
    return stored


def build_split_manifest() -> dict[str, Any]:
    """Compute the published split manifest (no expected answers)."""
    manifests: dict[str, str] = {}
    case_entries: list[dict[str, Any]] = []
    for split in ("dev", "eval", "adversarial"):
        path = MANIFEST_DIR / f"{split}.json"
        manifests[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
        for case in load_manifest(split):
            task = build_public_task(case)
            answers = derive_answers(case, case.seed)
            case_entries.append(
                {
                    "id": case.id,
                    "split": case.split,
                    "family": case.family,
                    "lane": case.lane,
                    "familiarity": case.familiarity,
                    "expected_outcome": case.expected_outcome,
                    "public_task_sha256": public_task_sha256(task),
                    "answer_sha256": answer_sha256(answers),
                }
            )
    dev = load_manifest("dev")
    evaluation = load_manifest("eval")
    adversarial = load_manifest("adversarial")
    by_lane = {
        lane: sum(1 for c in evaluation if c.lane == lane)
        for lane in ("browser", "tool", "desktop", "mixed")
    }
    familiar = sum(1 for c in evaluation if c.familiarity == "familiar")
    unseen = sum(1 for c in evaluation if c.familiarity == "unseen")
    return {
        "v": 1,
        "frozen": True,
        "description": "Published split manifest. Holdout answers live outside the repo in DESKAGENT_HOLDOUT_ROOT.",
        "counts": {
            "dev": len(dev),
            "eval": len(evaluation),
            "adversarial": len(adversarial),
            "eval_by_lane": by_lane,
            "eval_familiarity": {"familiar": familiar, "unseen": unseen},
        },
        "manifest_sha256": manifests,
        "cases": case_entries,
    }


def verify_split_manifest() -> list[str]:
    problems: list[str] = []
    path = MANIFEST_DIR / "split.json"
    if not path.is_file():
        return ["split.json is missing"]
    stored = cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))
    expected = build_split_manifest()
    if stored != expected:
        problems.append("split.json differs from frozen manifests/answers")
    return problems

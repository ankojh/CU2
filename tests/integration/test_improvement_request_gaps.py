"""SI-4 behaviour that looks wrong. Each test states what should happen."""

from __future__ import annotations

import pytest

from deskagent.improvement.loop import CycleResult

from .test_improvement_loop import World, clock, git, isolated_git, world
from .test_improvement_publish import FakeCi, main_sha, push_main, rows, step, write
from .test_improvement_requests import (
    FIX,
    REV,
    TEST_FILE,
    TEST_TEXT,
    Webhook,
    gate,
    no_fix_cycle,
    open_request,
    records,
    reject,
    seed,
    submit,
    webhook,
)

__all__ = ["clock", "isolated_git", "webhook", "world"]  # re-exported pytest fixtures


@pytest.mark.parametrize("which", ["request_base", "someone_elses_commit_on_main"])
def test_a_result_with_no_work_of_its_own_is_refused(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str], which: str
) -> None:
    """Accepted today: the pipeline then records the commit as merged and may revert it."""
    rid = open_request(world)
    sha = main_sha(world) if which == "request_base" else push_main(world, "person.txt")
    git(world.seed, "fetch", "-q", "origin")

    code, out = submit(world, capsys, rid, sha, repo=world.seed)
    if code == 0:
        step(world, FakeCi())
    assert code != 0, (out, [(r["state"], r["merged_sha"]) for r in rows(world)])


def _body() -> str:
    return "".join(f"        v{n} = {n}\n" for n in range(25))


@pytest.mark.parametrize(
    ("path", "before"),
    [
        (
            FIX,
            "class Runner:\n    def request_approval(\n        self,\n        action,\n"
            "    ) -> bool:\n" + _body() + "        return True\n",
        ),
        (
            "mac/DeskAgent/PromptAgent.swift",
            "struct Agent {\n    func requestApproval(\n        a: Int,\n        b: Int,\n"
            "        c: Int\n    ) -> Bool {\n" + _body().replace("v", "let v") + "    }\n}\n",
        ),
    ],
    ids=["python", "swift"],
)
def test_change_inside_a_safety_function_with_a_wrapped_signature_is_held(
    world: World, path: str, before: str
) -> None:
    """The scope walk stops at the ``) -> bool`` line and never reads the function name."""
    seed(world, {path: before})
    ok, reason = gate(
        world,
        write(path, before.replace("v20 = 20\n", "v20 = 0\n")),
        allowed_prefixes=("src/deskagent/learning/", "mac/DeskAgent/"),
    )
    assert not ok, reason


@pytest.mark.parametrize(
    "after",
    [
        TEST_TEXT.replace("def test_two():\n", "def test_two():\n    return\n"),
        TEST_TEXT + "\n\ndef test_two():\n    pass\n",
    ],
    ids=["early-return-inserted", "redefined-at-end"],
)
def test_additions_cannot_disable_an_existing_test(world: World, after: str) -> None:
    """No line is removed, yet ``test_two`` no longer checks anything."""
    seed(world, {TEST_FILE: TEST_TEXT})
    ok, reason = gate(world, write(TEST_FILE, after))
    assert not ok, reason


def test_a_closed_request_does_not_block_other_findings(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str]
) -> None:
    """The ID is hash(base, finding): newer evidence collides and ends the search."""
    from .test_improvement_requests import profile_lookup

    def evidence(rev: str) -> CycleResult:
        world.telemetry(source_rev=rev, duration_ms=500_000)
        world.telemetry(source_rev=rev, duration_ms=500_000)
        profile_lookup(world, source_rev=rev, duration_ms=5_000, runs_count=6, driver_warm=True)
        return no_fix_cycle(world)

    evidence(REV)
    assert [r["stage"] for r in records(world)] == ["profile_lookup"]
    assert reject(world, capsys, records(world)[0]["request_id"])[0] == 0

    result = evidence("1234567")  # same main, logs from another installed build
    assert "improvement_request_sent" in result.notes, [
        (r["stage"], r["status"]) for r in records(world)
    ]

import pytest
from bench.interactive import schedule, score, simulate


def test_paired_fixture_replay() -> None:
    jobs = list(schedule(3, 2, "warm"))
    assert jobs == list(schedule(3, 2, "warm"))
    assert len(jobs) == 36
    assert {job["arm"] for job in jobs[::2]} == {"baseline", "candidate"}
    for first, second in zip(jobs[::2], jobs[1::2], strict=True):
        assert first["arm"] != second["arm"]
        assert first["task"] == second["task"]
        assert first["task"]["windows"]["Atlas"] is not second["task"]["windows"]["Atlas"]

    rows = [simulate(job) for job in jobs]
    report = score(jobs, rows, simulation=True)
    assert report["status"] == "BLOCKED"
    groups = report["cohorts"]
    assert len(groups) == 18
    canvas = groups["canvas/candidate"]
    assert canvas["verified"] == canvas["timeouts"] == 1
    assert canvas["first_ms"]["p50"] == 200
    assert canvas["all_attempts_ms"]["p95"] == 30_000
    assert canvas["usd_per_success"] == 0.0002
    assert groups["correction/baseline"]["interventions"] == 1
    assert groups["speech/baseline"]["first_ms"]["p50"] == 300
    assert groups["speech/baseline"]["from_speech_start_ms"]["p50"] == 2200
    assert groups["two_windows/candidate"]["completion_ms"]["p95"] == 500

    with pytest.raises(ValueError, match="source"):
        score(jobs, rows)
    with pytest.raises(ValueError, match="expected 36"):
        score(jobs, rows[:-1], simulation=True)
    unconfirmed = dict(rows[0], verified_at=None, dispatch_at=10.02)
    with pytest.raises(ValueError, match="verification"):
        score(jobs, [unconfirmed, *rows[1:]], simulation=True)
    for row in rows:
        if row["run"].startswith("two_windows:"):
            del row["observed"]["Birch"]
    failed = score(jobs, rows, simulation=True)["cohorts"]["two_windows/candidate"]
    assert failed["verified"] == 0 and failed["usd_per_success"] is None
    rows[0]["reset_sha256"] = "bad"
    with pytest.raises(ValueError, match="order/reset"):
        score(jobs, rows, simulation=True)

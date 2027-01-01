# Mac interactive pilot v1

From the repository root with Python 3.12, run these offline commands.

```sh
python -m bench.interactive
python -m bench.interactive --simulate
python -m pytest -q tests/unit/test_interactive.py
```

The first command gives **BLOCKED** (exit 2, missing live Mac fixture receipts).
The second also exits 2. It exercises 36 in-memory attempts against seeded
desktop records, using fabricated state transitions, times and charges. At
the defaults each arm has one canvas timeout in two attempts, p95 of 30,000 ms
across both attempts and $0.0002 per verified success. No app or provider runs.

## Runner interface

```sh
python -m bench.interactive --seed 3 --pairs 2 --cache warm --plan > jobs.jsonl
# An external Mac runner consumes jobs.jsonl and produces receipts.jsonl.
python -m bench.interactive --seed 3 --pairs 2 --cache warm --evidence receipts.jsonl
```

Use a trusted runner with explicit opt-in, a spend cap, disposable targets
and approved hosted inference only. Supply two independently built app paths
keyed by `arm` (baseline at the full a79a022 SHA in
[interactive.json](manifests/interactive.json), candidate at one other commit).
Keep the checkout fixed. Run jobs sequentially in file order on the same Mac.
Use separate plans for cold and warm runs. Match the provider version per
hosted cohort. Treat deterministic routes separately.

1. Before **each arm**, start fresh [AppKit fixtures](../mac/Fixture/) from
   `task.windows`, one process with private state, ledger and session per tenant.
   Verify main records, sibling setup, blank fields, no selection and Atlas main
   in front. For exact open start with Calculator closed. Hash the task with
   actual reset values using `bench.interactive.digest`. Reject reset drift.
2. Give the app only the prompt or the same consented clip for that speech case.
   A runner-owned observer timestamps acceptance and independent state changes
   on system uptime for **both** builds. Bind CU-02 measurements to this attempt
   by actual run, generation and step before projecting fields. Since a79a022
   lacks those tags, use the same external acceptance probe and fixture reader
   for both arms. If acceptance cannot be observed equivalently, leave the
   comparison blocked. Never substitute dispatch, acknowledgment or app verdict.
3. Emit one JSON object per line in order, including failures. The scorer
   trusts the observer for provenance. Keep raw logs, audio and paths private.

Each row requires the following fields.

- `source="mac_fixture"`, scheduled `run`, outer `generation=0` (one fresh trial),
  measured `reset_sha256`, `build` (full lowercase commit), `clock="system_uptime"`.
- `hardware`, `os_version`, positive `display_scale`, `network_region`, measured
  `rtt_ms`, `cache`, `route` (hosted or deterministic), `resolved_model` (version
  or "none" for deterministic), `cost_basis` (invoice or dated rate), integer
  `cost_micro_usd` including retries, integer `interventions`, boolean `timeout`.
- For speech include lowercase `audio_sha256`, `speech_start` and `speech_end`
  (last voiced sample). All timestamps are monotonic seconds.
- For `reason="verified"` supply `accepted_at`, `verified_at` (first independently
  observed useful change), `goal_at` (full goal verified), and `observed` with the
  manifest goal's keys read from main fixture state. For two windows read both
  selections by tenant. For exact open observe the frontmost bundle transition.
  The canvas goal requires reading the drawn label into Note.
- Otherwise set `reason` to timeout, interrupted, owner_input, wrong_state or
  missing_verification. Set `timeout` true only for timeout.

First and completion percentiles cover autonomous successes from acceptance
or speech end. Speech onset is reported separately. All-attempt first latency
charges failures at the deadline. Spend includes failures and is undefined
per success when none verify. Missing or incompatible evidence blocks comparison.
Complete reports remain exploratory. This pilot leaves release gates untouched.

## Parallel mode scorecard

`bench/parallel_scorecard.py` (`deskagent.parallel.v1`) and
`bench/manifests/parallel.json` score the qualification gates across
`baseline` (`a79a022`), `scene_batching` (`18c603d`), `serial`, `two_tasks`, and
optional `four_read_only` (off by default, read-only cases only, never part of
the other arms' verdicts). Cold starts, deterministic routes, hosted routes, and
typed vs spoken inputs stay in separate cohorts.

```sh
python -m bench.parallel_scorecard --format markdown
python -m bench.parallel_scorecard --seed 7 --pairs 100 --plan > parallel-jobs.jsonl
# An external Mac runner executes parallel-jobs.jsonl and writes receipts.jsonl
# (optional first line {"type":"header","spend_review":{...},"supporting_evidence":[...]}).
python -m bench.parallel_scorecard --seed 7 --pairs 100 --evidence receipts.jsonl --format both
python -m bench.parallel_scorecard --simulate
```

Statuses: `PASS` (all thresholds met with ≥100 paired live samples and a 95%
paired interval excluding no improvement), `FAIL` (threshold missed, accuracy
regression, or any isolation violation — one violation fails the arm across
every cohort), `EXPLORATORY` (<100 paired samples), `SPEND_REVIEW` (higher
spend than baseline without a recorded human review in the receipts header), and
`BLOCKED` (no live evidence, simulated receipts, missing verification, or mixed
builds/hosts). The committed no-evidence report lives in
`bench/baselines/parallel-scorecard.md`. Today live qualification is **BLOCKED**:
CU-04 driver proof, approved paid provider runs, and ≥100 paired live Mac
fixture receipts per cohort are still missing. Supporting offline/simulation
reports (`catalog_compare`, `provider_compare`, `cloud_speech_compare`, CU-31
stress) never count as live Mac samples.

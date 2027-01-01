# Parallel mode qualification scorecard (`deskagent.parallel.v1`)

- **Overall status:** `BLOCKED`
- **Source:** `none`
- **Reason:** missing live Mac fixture receipts
- **Manifest SHA-256:** `7822b67051c85aafdf5b3e8c212d95fb05839047be52aa6ddb575e863815a533`
- **Dropped incomplete pairs:** `0`
- **Spend review recorded:** `no`

## Switch recommendations

| Switch | Recommendation | Reason |
| --- | --- | --- |
| `batching` | `keep opt-in` | missing live Mac fixture receipts (on by default since 18c603d, before any qualification) |
| `cloud_voice` | `keep opt-in` | no arm compares cloud with on-device speech; the speech cohorts only check spoken requests |
| `background_work` | `keep off` | missing live Mac fixture receipts |
| `concurrency` | `keep off` | missing live Mac fixture receipts |

## Gate verdicts

| Cohort | Arm | Reference | Paired n | Status | Reason |
| --- | --- | --- | --- | --- | --- |
| `warm_exact_command_typed` | `scene_batching` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `warm_exact_command_typed` | `serial` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `warm_exact_command_typed` | `two_tasks` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `warm_exact_command_typed` | `two_tasks` | `serial` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `warm_exact_command_speech` | `scene_batching` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `warm_exact_command_speech` | `serial` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `warm_exact_command_speech` | `two_tasks` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `warm_exact_command_speech` | `two_tasks` | `serial` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `warm_simple_cloud_typed` | `scene_batching` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `warm_simple_cloud_typed` | `serial` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `warm_simple_cloud_typed` | `two_tasks` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `warm_simple_cloud_typed` | `two_tasks` | `serial` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `warm_simple_cloud_speech` | `scene_batching` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `warm_simple_cloud_speech` | `serial` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `warm_simple_cloud_speech` | `two_tasks` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `warm_simple_cloud_speech` | `two_tasks` | `serial` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `cold_simple_cloud_typed` | `scene_batching` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `cold_simple_cloud_typed` | `serial` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `cold_simple_cloud_typed` | `two_tasks` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `cold_simple_cloud_typed` | `two_tasks` | `serial` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `multi_step_typed` | `scene_batching` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `multi_step_typed` | `serial` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `multi_step_typed` | `two_tasks` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `multi_step_typed` | `two_tasks` | `serial` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `two_independent_jobs` | `scene_batching` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `two_independent_jobs` | `serial` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `two_independent_jobs` | `two_tasks` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `two_independent_jobs` | `two_tasks` | `serial` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `stop_and_isolation` | `scene_batching` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `stop_and_isolation` | `serial` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `stop_and_isolation` | `two_tasks` | `baseline` | 0 | `BLOCKED` | missing live Mac fixture receipts |
| `stop_and_isolation` | `two_tasks` | `serial` | 0 | `BLOCKED` | missing live Mac fixture receipts |

## Accuracy and cost gate

| Arm | Reference | Status | Reason |
| --- | --- | --- | --- |
| `scene_batching` | `baseline` | `BLOCKED` | missing live Mac fixture receipts |
| `serial` | `baseline` | `BLOCKED` | missing live Mac fixture receipts |
| `two_tasks` | `baseline` | `BLOCKED` | missing live Mac fixture receipts |

## Missing live runs and prerequisites

- CU-04 driver pin review and real scoped-cancel / background-action proof on macOS (driverSessionsProven remains false).
- No paid hosted provider runs approved yet (spend cap and explicit opt-in required).
- No live Mac AppKit fixture receipts collected for baseline (a79a022), scene_batching (18c603d), serial, or two_tasks.
- At least 100 paired live samples per reported cohort are required before any gate can leave EXPLORATORY.

## Supporting evidence (never counted as live Mac samples)

| ID | Kind | Counts as live Mac | Note |
| --- | --- | --- | --- |
| `catalog_compare` | `offline` | `no` | Local Chromium loopback comparison for two shops; no live Mac or provider calls. |
| `provider_compare` | `offline` | `no` | Fake CLI stream-json and fake SSE replay pipeline check; not a speed result. |
| `cloud_speech_compare` | `simulation` | `no` | Recorded-shape cloud speech fixture replay; synthetic timings only. |
| `cu31_isolation_stress` | `simulation` | `no` | Seeded Swift/Python isolation, privacy, and crash-recovery stress tests. |

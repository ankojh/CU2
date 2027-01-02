# CU-04 · Cua Driver session evidence

Observed on BMBP (macOS 27.3.1, arm64) on 2027-01-01 at `f6c6dd5` plus the shared-daemon probe (`exit 0`, `observations collected`). This table is from the reading-only run: no clicks, typing or screenshots. The clicking and typing run has its own section below.

| Check | Result on macOS 0.55.0 |
| --- | --- |
| Signed installation | PASS. Developer ID `com.trycua.driver`, team `YCK386LBJ7`, executable SHA-256 `cfcbf081f6aece19c723eb9b83b20ef94fcbf477ba5df33a9b35ff9f7fb6e250` |
| Tool definitions | PASS for `list_windows`, `get_window_state` and `zoom` against the separate macOS pins. `click`, `type_text`, `press_key` and `scroll` are not reviewed and stay refused. |
| One shared daemon | PASS. Every proxy used one daemon, as in the app, and its PID stayed the same after every close. |
| Targeting | PASS. Each transport read a fresh challenge from its own window. |
| Overlap | PASS. Reads from both transports were pending at the same time. |
| A closes, B survives | PASS during a read, during a batch of reads and while idle. |
| Snapshots | PASS. IDs are distinct. CU2 refuses A's stale token in B locally; the driver's own refusal was not tried. |
| Session IDs | BLOCKED. Replies carry no `session_id`, so only labels and transports were distinct. |
| Focus and pointer | Unchanged at the samples. |
| Cursor visibility | BLOCKED. Not observed. |
| Writes, scoped cancellation of input | Not tried in this run. See the clicking and typing check. |
| Native batch | BLOCKED. Not tried. |

Reply shape: `elements` rows carry `label`, `title`, `description`, `role`, `actions`, `enabled`, `frame` and `element_token`; static text is in `observations`. Without a screenshot the reply has no `window_bounds`, `coordinate_frame` or `frame_scale`.

The first run that day stopped with `KeyError`: the probe expected `window_bounds` without a screenshot. It also showed that a proxy with a private `HOME` starts its own daemon, which outlives the proxy. `CuaClient.close()` now stops that private daemon.

In the default macOS temporary folder the private socket path of `CuaClient` was 118 characters, over the system's 104-character limit. One definitions-only start there ended with `CUA MCP session ended`, most likely for this reason. `CuaClient` now uses `/tmp` on macOS; that start has not been repeated live. It matters for **DA > Advanced > Verify Setup**, whose one driver call is a window read.

These results do not enable a second task.

## Clicking and typing check

Observed once on BMBP on 2027-01-01 at `0a8e4b9` (`exit 0`, 22 s, `each window changed once`). The owner approved this run and the use of the two definitions inside it.

| Check | Result on macOS 0.55.0 |
| --- | --- |
| Click or type in both windows at once | PASS. Both requests were pending together, and each window got its own input exactly once |
| A closes while both are pending | PASS. B's click and text landed once. A's click and text, already sent, also landed once: closing a connection does not take back input |
| Stale token | PASS. After a newer read of the same window the driver refuses it with `stale_element_token` and nothing changes |
| A's token used by B after A closed | PASS. Refused with `stale_element_token`. A's own input came first, so either that or the close made it stale |
| A's current token used for B's window | PASS. Refused with `stale_element_token`, nothing changed |
| A's current token used by B for A's window | **Accepted.** The driver clicked A's window. It does not tie tokens to a connection, so CU2 has to |
| Driver's word on the effect | Typing `confirmed`, clicking `unverifiable`. A click needs its own check afterwards |
| Focus, front app and pointer | Unchanged at the samples, without bringing either window to the front |
| Daemon | One shared daemon survived every close |

Limits: one run, native AppKit controls only, no web or Electron fields, keys, scrolling, coordinates or agent cursor. Overlap is measured at the clients, so the driver may still handle the two requests one after the other. The system idle time was reset about 6 s before the end, and the run does not tell whether the owner or the driver caused that. That matters for owner takeover.


`--input` replaces the reading phases. It accepts the macOS definitions of `click` and `type_text` by their exact hashes, inside this check only. `profiles/desktop.json` still refuses input on macOS. How it works: the client refuses to send anything except background clicks and typing by element token into the two fixture windows: no coordinates, keys, scrolling, foreground delivery or new options.

| Phase | What happens | What must hold |
| --- | --- | --- |
| `click`, `type` | A and B act on their own window at the same time | Each fixture counts exactly one click or one copy of its text |
| `close_click`, `close_type` | A's connection closes while both actions are pending | B's action lands once. A's outcome is unknown to CU2, is looked up in the fixture and is never sent again |
| `tokens` (first) | A uses its stale token; B uses A's token for its own window, then for A's window | The stale token changes nothing. The other two are recorded as observed |

The fixtures report the click count and field text themselves, so the driver's reply is never the proof. A wrong, partial or repeated input stops the run. So does a change of front app, focus or pointer.

## Two tasks inside the app

Passed once on BMBP on 2027-01-01 with the real driver (22 s). `tests/desktop/test_two_tasks.py` runs two tasks through the app's own coordinator, window checks, leases and driver connections. Claude is a script, so nothing is sent to a model. The product still allows one task: `driverSessionsProven` stays `false`.

| Part | What happens | What must hold |
| --- | --- | --- |
| `together` | Both tasks click and type twice, each in its own window | Every planned step lands once in the right window and neither task is paused |
| `foreign` | B uses A's button token for A's window, then for its own | The app denies both calls, so nothing reaches the driver |
| `stop` | A is stopped while it acts | The driver restarts once, B finishes, and nothing is repeated |
| `after` | A gets a new task | It works again |

`test_two_tasks_rehearsal` runs on any Mac with a simulated driver and opens no windows. It found two faults, both fixed in the app:

- Each time one task brought its window forward, the other task counted that as the owner switching apps. Two such switches within 10 s paused it, unless they came within 0.4 s of its own.
- After a read with a screenshot, the app refused that read's own tokens and asked for a new read. Claude Code 2.1.358 passes such a reply on as a list (image, then text), which the window check did not read. This affected single tasks too.

`test_two_tasks_live` uses the real driver and two fixture windows. It needs the owner's separate approval. The windows come to the front in turn and take the focus, the pointer may move, and the app's own mouse and key watcher runs. The report counts the events the watcher saw by kind and origin (hardware, driver, other), never keys, characters or positions. No screenshots are requested.

It needs the fixture built as shown under "Reproduce", and a Mac nobody uses meanwhile: a real switch of apps may pause a task.

Two earlier starts that day stopped before the driver did anything: the test suite's network guard blocked the fixture's loopback port, then an older fixture build was opened. Both are fixed.

| Result of the run | |
| --- | --- |
| `together` | PASS. Each window got its own 2 clicks and 2 texts once, neither task was paused. 10.4 s for 8 actions |
| `foreign` | PASS. Both calls denied by the app |
| `stop` | PASS. One driver restart. A's click was in flight, its outcome unknown to the app, and it did not land. B had one call denied and one broken connection, looked again and finished |
| `after` | PASS |
| Mouse and key watcher | No click, scroll or key press seen from any source during the 14 completed actions, and no pause. The app pauses every task when the watcher fails, so it was running. Clicks and typing by element token therefore did not look like the owner's input |

Limits and open points:

- One run with native AppKit controls and element tokens. Coordinates, keys, scrolling, web and Electron fields were not tried, and no model was involved.
- Nobody touched the Mac, so the run does not show that the watcher sees the owner's real clicks and keys.
- Foreground actions take turns, at about 1.1 to 1.3 s each. Two tasks that only click and type do not finish sooner than one after the other.
- The first window read of each task was refused once and worked on the second try. The report did not keep the reason; it does now.
- The system idle time was reset again about 1 s before the end without a click or key press being seen. The cause is still unknown.

```sh
DESKAGENT_MAC_LIVE=1 DESKAGENT_TWO_TASKS_LIVE=1 .venv/bin/python -m pytest -q -s \
  tests/desktop/test_two_tasks.py::test_two_tasks_live
```

## The owner's own input

`test_own_input_live` needs the owner at the Mac and their separate approval. Both tasks work in their own fixture window, side by side, and the windows show in large letters what to do. Each step waits up to 60 s.

| Step | The owner | What must hold |
| --- | --- | --- |
| `click` | Clicks once in A's window | Only A pauses, with `owner_window_hit`, and sends nothing more. B goes on |
| `scroll` | Scrolls over B's window | Only B pauses. A goes on |
| `key` | Presses one letter while A's window is in front | Only A pauses. B only reads here, because a key goes to whichever window is in front |

Before each step both tasks work for a moment without any owner input, and neither may pause by itself. The first input in a task's window has to pause that task, and only that one, within 1 s. A step counts only when that input was the one asked for. Otherwise it is repeated, three tries at most. The report lists up to twelve inputs per step with their kind, time, window (`A`, `B` or `elsewhere`) and whether they lay under one of the driver's own windows. It never says which key, the exact position or which other app. `test_own_input_rehearsal` runs the same steps on any Mac with a simulated driver and simulated input, without windows.

Runs on BMBP with real input (2027-01-01):

| Run | Result |
| --- | --- |
| 1 | `scroll` held. `click` paused only A, but after three clicks. `key` proved nothing: a click had caused the pause. The check did not look at the cause then |
| 2 | All three steps held, each on the first try. The pause came 0.02 s after the click, 0.03 s after the scroll and 0.01 s after the key. Six scroll events 1.5 s before the one that paused B, and one after it, counted as `elsewhere` |
| 3 | At `9321fe1`, with the change below: all three steps held, each on the first try, in 42 s. The watcher saw one click, six scroll events and one key. None counted as `elsewhere`, and the first one of each step paused the right task within 0.02 s. The click and all six scroll events lay under one of the driver's own windows |

The driver shows its cursor in a window of its own above the target, at the normal window level. Until run 2 the app took such a window for the one that receives the input. That most likely explains the `elsewhere` events of run 2, which did not record it. The app now looks through windows of the verified driver. The rehearsal has such a window over everything and fails without that change.

This watcher runs only while two tasks are registered, so the product does not use it today. A single task keeps the switch-away check.

```sh
DESKAGENT_MAC_LIVE=1 DESKAGENT_OWN_INPUT_LIVE=1 .venv/bin/python -m pytest -q -s \
  tests/desktop/test_two_tasks.py::test_own_input_live
```

## Observed `0.55.0` schema mismatch on BMBP

The pinned column below is the Linux build's definition. The macOS build of the same release differs in five tools (first seen on 2026-12-31).

`serverInfo`: `{"name": "cua-driver", "version": "0.55.0"}`. Only `get_window_state` would be called by the probe; no tool calls ran.

| Tool | Pinned SHA-256 | Observed SHA-256 | Key diff (`exp` -> `obs`) |
| --- | --- | --- | --- |
| `list_windows` | `6c104a487a90a2ae...` | `6c104a487a90a2ae7cbab341ac1b89ed987b35c1e3ea5d64e2a4d8175b7059b2` | Identical |
| `zoom` | `b92e43bdc62c0094...` | `b92e43bdc62c009400ba1746b14e5fd84565d7d9f885db868bbfb57b83a30f0b` | Identical |
| `get_window_state` | `a3c4cfa53784e236...` | `bc455decae2e464dab45d4df3aef63046d6d448e76819dfbe9998f0f68d69fbc` | +`screenshot_format`, +`screenshot_quality`; `required` `["pid"]` -> `["pid","window_id"]` |
| `click` | `ea9171c990cd313a...` | `8b016cede0520aac0f3500b1dbbf8dc99c21ad132b71add768cdaf3a14a637bc` | +`action`, +`debug_image_out`, +`post_action_wait`; -`coordinate_frame`, -`cursor_id`; dropped `count` bounds and `delivery_mode`/`scope` defaults |
| `press_key` | `bb2b8990f889fd2a...` | `64869ac000579721f8928c8251440407d80bfffc2c55931810d9d77d5417ce9d` | +`post_action_wait`; -`coordinate_frame`; dropped `delivery_mode` default |
| `scroll` | `b36622a97cb69bbf...` | `43293d0f95db1d729223e94e0b4018508ffc7bfc23b5954b685f3f4e3c60cf0b` | +`post_action_wait`; -`coordinate_frame`, -`cursor_id`; dropped `delivery_mode` default |
| `type_text` | `74baaac2ed3e0fa9...` | `d4dbdbe81820efd1a1628a0b174972ecb6e7d99c00a30aa1e1134eacf8140ca6` | +`post_action_wait`; -`coordinate_frame`; dropped `delivery_mode` default |

`run_steps` (not pinned) SHA-256: `07874d328bc63bb8aab04e21adaa5671e08b109e325da026364dee51c667fa7e`. `move_cursor` (not pinned) still carries `cursor_id`, whereas `click` and `scroll` do not. No 0.91.1 comparison or upgrade. All capabilities stay disabled.

## Reproduce from the repo root

Run `.venv/bin/python -m bench.driver_probe` offline for the empty report (exit 2).
The synthetic transport check is `.venv/bin/python -m pytest -q tests/desktop/test_x11.py::test_two_proxy_probe_uses_only_scoped_reads`.

For an authorized pilot only, use a disposable, unlocked Apple silicon macOS 14+ login with existing driver permissions, Xcode and the repo's Python 3.12 environment. Close other controllers and personal apps. Keep a blank owner window frontmost and the pointer still. Stop on takeover or any permission prompt. Grant nothing.

```sh
xcodebuild -project mac/DeskAgent.xcodeproj -scheme Fixture -configuration Debug \
  -destination 'platform=macOS,arch=arm64' -derivedDataPath "$PWD/build/cu04" build &&
DESKAGENT_MAC_LIVE=1 .venv/bin/python -m bench.driver_probe --live
```

Add `--input` for the clicking and typing check. It makes at most 23 tool calls, and it needs the owner's separate approval.

One run holds the session lease, launches two disposable fixtures and uses at most two proxies at once. Limits are 5 s per fixture startup, 2 s per fixture request, 4 s per MCP handshake request and 3 s per tool call (at most 13 when reading). No screenshots requested, global input, model calls or spend. The probe uses one daemon under its own temporary `HOME`, and cleanup stops it together with the proxies and fixtures. The app's daemon is not touched. Keep the JSON with the checkout revision and OS build. Exit 2 means blocked or incomplete cancellation. Exit 0 means observations collected. Retain each BLOCKED cell.

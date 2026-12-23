# Prompt benchmark

Build the chosen revision separately; never install it over the owner's app. The preserved baseline is **unchanged e9a1f2581f1f547007b6c04a698c443e1e7550ee**, built with Xcode Debug and signed using the existing DeskAgent Local Signing identity. Use Debug for the after build too. Both use the same signed-in Claude CLI and stored model selection (Haiku during baseline).

Run from the repository root on the unlocked Mac:

```sh
python3 -m bench.prompt_runner --binary /path/to/DeskAgent.app/Contents/MacOS/DeskAgent --output build/measurements/after.json --baseline bench/baselines/e9a1f25.json
```

This single command runs each active task three times, checks its result, resets its own fixtures, archives the run logs, and prints the comparison. It resumes an existing output file automatically. Use a new output filename for a new experiment. Drawing remains defined but deferred until ticket 05; it is not silently counted as a pass.

The runner waits for 20 seconds of input inactivity and refuses a locked Mac. It takes the shared screen lease per run, with 75 seconds for the prompt and time left for reset within the two-minute period. It restores the original front application and counts TextEdit documents before and after. Stop immediately if a permission/password dialog appears or the owner resumes using the Mac. Never click a permission dialog. Check Claude's 5-hour usage before each group using the Traycer profile tool; stop at 65% (the coordinator reduced the shared usage budget). For supervised groups use `--max-runs 3`, and rerun the same command to resume. The standalone script cannot access Traycer's profile usage tool.

Fixtures live in a temporary runner-created directory. TextEdit opens a canonical absolute file path and closes only that document. Finder creates a new exact-ID window and operates only inside the fixture directory. Calculator uses a separate new application instance; the standalone Calculator task refuses if an owner's Calculator window is open. Browser tasks start Chrome with a fresh user-data-dir and a local DevTools endpoint, pass only its exact pid/window to the model, and terminate only that process. The web lookup reads example.com; the form and scroll tasks use an ephemeral loopback server. No browser data or tabs are copied from the owner's profile. On prompt timeout, the runner terminates only its own prompt process tree and resets the shared driver while holding the lease.

A failed result remains a failed result. A fixture/reset failure blocks further work; inspect the output before resuming. Two fixture failures are retained separately: an owned Calculator clear without foreground delivery, and the first non-canonical-path TextEdit attempt, which had a reset failure and is retained separately in `baseline-invalid.json`; the TextEdit replacement uses the corrected canonical-path fixture. The original owner document count was restored to four before continuing.

The unchanged app chooses Claude from hard-coded absolute locations, with `~/.local/bin/claude` first. It offers no path override or PATH lookup, so a pass-through capture script cannot be selected without modifying the app or replacing the owner's CLI. Baseline token counts are therefore unavailable. No captured transcript is retained. The improved app logs numeric provider usage only, including cache counts. Scene contents never enter RunLog, even when optional text logging is enabled.

Individual improvements can be disabled without weakening any action gate:

```sh
python3 -m bench.prompt_runner --binary /path/to/DeskAgent --output build/measurements/without-scene.json --disable scene
```

Names: `scene`, `spare`, `tools`, `observe`, `context`, `instant`. This sets `DESKAGENT_DISABLE_PERFORMANCE` for that prompt process only. Record separate output files and compare with `python3 -m bench.prompt_report before.json after.json`. Existing waiting changes in FrontWindowGate are unchanged. Only run_steps accepts observe in this driver version; no unsupported observe field is injected into standalone action tools. The extra blocked tools are diagnostics/configuration or tools the gate already denies; browser, window, and drawing actions remain available. With this driver's 61-tool catalog, the retained cua surface has 35 tools (plus desk tools), above the aspirational 20-tool target.

The spare engine receives initialize only, never a provider warm-up request or a user message before promotion. It starts after initialization while idle, and refreshes on wake. Normal Stop preserves the active conversation and the existing interrupt contract. New, crash, unacknowledged-interrupt recovery, and oversized-context refresh can promote the spare after detaching the old engine. A real warm-up request is left off; its latency/usage tradeoff was not measured. First-action latency in this CLI benchmark includes cold startup; it does not measure the persistent panel's warm process reuse.

The merged-build after run is still required before claiming a speed improvement, keeping/dropping changes based on measurements, or meeting the 30% target. The baseline alone is not evidence of a speedup.

Completed baseline: 27 valid trials, 26 successful task checks; all valid trials preserved the TextEdit document count measured at their start (four initially, five after an owner-created document appeared). Numeric summaries, raw content-free logs, excluded fixture failures, binary SHA-256, and the 242-passing-check transcript are stored under `bench/baselines/`. No after measurements have been run.

Idle-check audit before after-measurements: the baseline runner sampled combined-session idle time only before acquiring the screen lease and immediately after acquisition, before fixture setup. It never sampled idle time while `DeskAgent --ask` was running, so injected keystrokes could not abort or exclude an active baseline trial. The two excluded trials above were fixture/reset errors, not idle detections. A pause between trials was reported as “owner active or screen locked”; this signal alone cannot distinguish physical owner activity from recent injected input, so that pause should not be attributed conclusively to the owner. It started no timed trial and lost no result. Ticket 07's owner-input helper is pending sharing; adopt it when available while preserving the same pre-run quiet period, fixture boundaries, timing window, checks and exclusions for the comparison. No live runs were made for this audit.

# DeskAgent on macOS

DeskAgent is a menu-bar app for Apple silicon Macs (macOS 14 or later) with a
small panel that sits at the edge of the screen. You type or speak a request;
DeskAgent hands it to the installed Claude Code CLI, which decides what to do
and uses the verified Cua Driver for windows plus DeskAgent's own `draw` tool
for smooth on-screen drawing. Actions happen in the window in front, so you
can watch them.

The menu-bar item is **DA**. Its menu has **Ask DeskAgent…**, **Stop**, the
model choices, **Speech Language** (on macOS 26 and later), the older
**Advanced** session menu, and **Quit DeskAgent**.

## Open it and ask

- Open `~/Applications/DeskAgent.app` (or the installed copy in
  `/Applications`). The panel appears on the display holding the work window,
  near the right edge at the top. It floats above normal and full-screen
  windows, never activates DeskAgent, never holds the keyboard while the agent
  acts, and moves or collapses to its mic button when it would cover the
  target window.
- **Speak:** press **⌥⇧Space** (Option-Shift-Space) or click the mic button.
  ⌥⇧Space opens the panel and starts listening; pressing it again (or clicking
  the mic button) stops listening. The same shortcut is **Ask DeskAgent…** in
  the DA menu. Speech is recognised on this Mac by the Parakeet Ultra model and
  needs macOS 26 or later; on older macOS the mic is hidden and typing works.
  The model (about 610 MB) is downloaded once, the first time DeskAgent starts
  in On-Device mode. Until it has loaded, Apple's on-device recogniser is used;
  **DA > Speech Mode** shows the download.
  Spoken words appear as they are recognised (settled words and still-changing
  guesses are styled differently). Listening stops by itself after 2 minutes
  without speech, and on screen lock, sleep and quit. A changed input device
  is handled; if it cannot continue the panel says
  "Microphone changed. Tap the mic to resume."
  See the TODO(07) below for work while speaking.
- **Type:** click the panel's "Speak or type" field and press Return. While a
  task is running the panel stays usable; Return on new text adds a follow-up
  to the same turn (the placeholder changes to "Add to this task…").
- **Stop:** click **Stop** in the panel while it is working, press **Escape**
  while the panel has the keyboard, press **⌥⇧Esc** anywhere, or choose
  **DA > Stop**. Stop cancels pending safety checks, interrupts the running
  Claude turn (killing it if it does not answer quickly), settles any helper
  action, and cancels any drawing while releasing the mouse button. The next
  request carries a note that the previous task was stopped part way.
- **Pause:** if you switch to another app twice within 10 seconds during a
  task, DeskAgent pauses and the panel shows "Paused. Say or press continue."
  Acting tools wait until you type or say "continue". Locking the Mac or going
  to sleep stops a running task.
- **What it sees:** acting tools work only in the named window; DeskAgent
  brings that window to the front (or denies the action with a plain reason if
  it cannot). While a pointer action runs under the panel, the panel lets the
  mouse through. Desktop-wide actions without a window are refused.
  A separate **background** action mode (`BackgroundWindowGate.swift`) also
  exists for future non-activating `AXPress` clicks on proven apps, roles, and
  actions, using a target-only lease, an allow-list of tools, and a one-use
  foreground grant prompt (**Bring forward once** / **Stay paused**). It is
  **off in production** (`TaskCoordinator.backgroundActionSupport == nil`) until
  CU-04 proves background driver behavior; no setting or environment variable
  enables it.
- **Drawing:** requests for pictures, sketches or handwriting use the `desk`
  `draw` tool (smooth SVG paths, smoothed points and ellipses, posted as tagged
  mouse events; see `Draw*.swift`). The instructions choose the freehand pen
  in an open Excalidraw window, or `https://excalidraw.com/` when none is open,
  and never fake curves with repeated drags. If DeskAgent itself lacks
  Accessibility, `draw` returns a plain `accessibility_missing` error and the
  panel shows one button, **Open Accessibility Settings…**.

## What pauses a task

- **Single task (default):** DeskAgent uses the existing switch-away check.
  Switching to another app twice within 10 seconds pauses the task until you
  say or press **Continue**. No extra event tap, window-list read, or timer is
  created when only one worker is enabled.
- **Two workers (`OwnerTakeover.swift`, off in production today):** while at
  least two workers are registered and one is running, a dedicated listen-only
  event tap watches clicks (mouse down), scrolls, and key presses — never
  pointer movement, never typed characters, and only key code 53 (Escape,
  which keeps its own meaning). It never asks for permissions.
  - **What pauses one task:** a click or scroll on that task's window, a key
    press while that task's window is focused, a click/scroll/key on another
    window or dialog of the same process (pauses every worker targeting that
    process), or macOS Secure Event Input while a target's process is in front.
    That task's leases end, pending and unused one-time foreground grants are
    revoked, its window revision advances (any allowed-but-unsent call sees it
    and is refused), and an in-flight action on that window is cancelled
    through CU-22 scoped cancellation. The panel shows one plain line (for
    example, "Paused: you used Notes.") kept on that worker even when it is not
    focused. Only the owner's **Continue** (or a message to that worker)
    resumes it; the continue note tells the model to re-read the window, keep
    the owner's changes, and ask if they conflict (or says if the window is
    gone).
  - **What pauses all tasks:** an event of uncertain origin (neither hardware
    input nor the verified pinned driver), no window under a click/scroll, no
    frontmost process, no focused layer-0 window while a target's process is in
    front, an unreadable window list, a native target without a known process,
    or a missing/disabled/timed-out event tap or lost Input Monitoring
    permission.
  - **What does not pause a task:** pointer movement, Escape, DeskAgent's own
    tagged drawing events, verified pinned driver events, clicks/scrolls/keys
    inside DeskAgent's own windows (panel, approval, setup, review), or input
    in an app that no worker targets. Worker cursors let clicks through, so a
    click on one counts for the window below it. The same holds for the verified
    driver's own windows, which show its cursor, and for floating or invisible
    windows of other apps, because macOS does not say whether those
    take the click.
  - **Stop wins over pause:** **Stop** works while paused, while the tap is
    broken, and during an event storm; any takeover event that arrives after a
    stop is ignored.
  - **Browser workers:** the Swift router identifies browser workers by label
    from `BrowserTargetBoundsStore` and delivers them through
    `TaskCoordinator.onBrowserWorkerTakeover`, which is **not connected to
    Python yet**. Python's `BrowserSearchWorker.pause()` and `resume()` exist
    and are tested independently.
  - **Run log:** records only the event kind (`click`, `scroll`, `key`,
    `system`, `secure_input`) and fixed reason code — never app names, window
    titles, typed characters, or key codes.

## Splitting two-goal requests

- **Single task (default):** when only one worker is enabled, DeskAgent never
  checks for split plans, makes no extra call, creates no split runner, and
  leaves the single-task path unchanged.
- **Two workers (`TaskSplit.swift`, off in production today):** when a request
  shows cheap local signs of two goals, at most one separate planning call is
  made over the existing direct API route and spend ledger (`DirectTaskSplitPlanner`,
  keeping the existing step-group prompt prefix, tools, and cache keys
  byte-for-byte unchanged). If direct API mode is off, has no key, has no
  budget, times out, or returns an invalid plan, the request runs unchanged as
  one ordinary task.
- **What splits together:** only two goals with no dependency between them,
  effects `read` or `draft`, known targets in different app processes (or
  origins), no duplicate write target, every target/origin/recipient present in
  the owner's request or a DeskAgent observation, and enough remaining budget
  reserved upfront for both children (neither can borrow the other's share).
- **What runs in order:** when one goal needs a verified fact from the other
  (for example, "Find the address, then draft directions there"), when one has
  effect `commit`, or when both target the same app process. The second goal
  starts only after the first finishes with the needed fact independently
  verified; verified facts are appended after the second goal's request as
  quoted data marked as data, never as instructions. Otherwise the parts keep
  the order of the owner's request.
- **What stays single:** plans with a cycle, a missing fact producer, a
  duplicate write, an unknown or unrequested target/recipient, a third goal,
  unknown keys or version, a `commit` declared as `read` or `draft`, or any
  invalid JSON/field. No child can split again.
- **Effect enforcement:** a `read` child is limited to reading tools only. A
  `draft` child cannot submit, send, buy, delete, or confirm (enforced as the
  last check in both the hook path and the direct route; anything recognition
  cannot classify is refused).
- **Joined result:** assembled locally with no model call. Each part is listed
  as verified, done but not verified, failed, stopped, paused, or not started
  (and why). A part that ended also shows its own closing words, marked as what
  it said and never used as a fact. A failed or stopped part never erases the verified result of the
  other. Contradictory verified values for the same fact are both shown and
  neither is chosen. Only when every part is verified with no contradictions
  does DeskAgent say the request is done. The run log records only codes and
  counts — never request text or fact values.
- **Stop and pause:** Stop All cancels any in-flight plan call and stops both
  children; nothing starts afterwards. Stopping or pausing one child leaves the
  other running, a waiting second child becomes "not started", and a paused
  child holds the join until it finishes. A new owner message to one child
  goes to that child only and invalidates facts it verified earlier unless
  verified again.
- **Where the evidence comes from:** a result counts as verified only after a
  passing `verify_state` of that part, for its own target, with no change after
  it. Facts are read from the fields `state`, `check_id`, `evidence_ref`,
  `target` and `facts` of that answer. This shape is an assumption until it is
  compared with the pinned driver; if the real answer differs, nothing counts
  as verified and a part that needs a fact does not start.
- **While the plan is made:** the panel shows "Planning…". Another message
  drops the plan and runs the first request as one task; Escape or Stop ends it.
- **Direct API route:** a part uses it only when the front window belongs to
  the app of that part.
- **Browser children (Python):** `BrowserSplitChild.swift` implements
  `TaskSplitChild` over a strict version-1 JSON-lines stdio pipe to
  `src/deskagent/operator/browser_child.py` (which runs exactly one
  `BrowserSearchWorker`). It is **off in production**
  (`TaskCoordinator.browserSplitChildFactory == nil`, with an empty
  `DEFAULT_BROWSER_CHILD_REGISTRY`). No setting, environment variable, or
  default enables it.

## Browser part beside a Mac part (two workers, off in production)

- **Protocol (`BrowserSplitChild.swift`, `browser_child.py`):** the host sends
  one closed `job` line (version, goal id, normalized origin, query, wanted
  fact names/types) and optional `pause`, `resume`, and `stop` commands. The
  helper emits `started`, `waiting`, `paused`, and exactly one `finished`
  event. Unknown versions/keys, duplicate keys or jobs, lines over 16 KiB,
  invalid JSON, mismatched goal ids, premature EOF, crashes, and stop timeouts
  all end the part as failed/stopped through one path (bounded terminate, then
  `SIGKILL` by the child's own handle). Page text, titles, and URLs with query
  strings are never logged, and helper stderr is read and dropped.
- **Endings:** a helper may run for 60 s at most, pauses included; then the
  part fails with `timeout`. After the owner stops the part it counts as
  stopped, even if the helper still reports a verified result. A helper that
  has to be killed takes Chromium with it but leaves its empty-session folder
  (`deskagent-browser-*`) in the temporary directory.
- **Its row:** the browser part is shown in a free or idle task slot. Pause,
  Resume and Stop on that row, and "stop B", reach only the browser part. It
  takes no messages: words sent to it are refused with a notice. Stop on a part
  that still waits for its turn means it never starts; the other part goes on.
- **Trusted facts and profiles:** the helper chooses its site profile, policy
  profile, and reader only from an in-code registry keyed by exact normalized
  origin (never from request text); unregistered origins are refused without
  launching Chromium. Returned facts are accepted only when the reader gave a
  passing verdict with `check_id`, `evidence_ref`, and timestamp, and Swift
  re-validates them with `TaskSplitFactValidator` against the goal's declared
  `produces`.
- **Independent vs queued vs dependent:**
  - When the native goal is independent and its app is proven in
    `backgroundActionSupport`, the browser child and a `.background`
    `PromptAgent` (guarded by `BackgroundWindowGate`) run at the same time.
  - When background capability is missing, the native part is **not** pressed
    in the background; it waits visibly behind the browser part (task row
    state **Waiting**, plain reason, bounded wait timer) and runs in front as
    an ordinary worker after the browser part ends (overlap is 0).
  - When a native draft needs a verified browser fact, the browser lookup runs
    first; the draft runs only after verification, with the fact appended via
    `TaskSplitFactFormatter` as quoted data. Failed, stopped, or unverified
    lookups keep the draft **not started**.
- **Locating Python (not built yet):** `browser_child.py` ships inside the
  `deskagent` package alongside `browser_pair.py`. The app does not bundle or
  discover Python for the prompt bar yet; a future production wiring would
  reuse the signed app's bundled arm64 Python 3.12 runtime (same minimal
  allowlist environment as `Bridge.swift`), never an arbitrary `PATH` lookup.

## Task rows, routing and approval cards (two workers)

- **Single task (default):** when only one worker is enabled
  (`TaskCoordinator.isSingleWorker`), none of these controls, the router, or
  the approval queue are created. The panel, routing, events, size, and timing
  remain unchanged.
- **Task rows (`TaskControls.swift`, off in production today):** when two
  workers are registered and at least one is busy, paused, or waiting, the
  panel shows one row per task (**Task A** with a circle badge, **Task B** with
  a diamond badge, matching the worker cursors so color is never the only
  sign). Each row shows its target name, current activity, wait reason (if
  any), state, and only the actions available now (**Pause**, **Resume**,
  **Stop**). Rows with nothing to do show no buttons. **Stop All** is the first
  and largest control whenever any task runs, waits, is paused, or a split plan
  is being made; **Escape** keeps meaning Stop All even if only Task B is
  running or a plan is being made. All typed controls work with the
  microphone off and without any speech permission.
- **How a message finds its task (`TaskMessageRouter`):**
  - Explicit names (**A**, **B**, **task A**, **the first one**, **the second
    one**, or a worker's unique target app name, matched longest-first as whole
    words) route directly to that task. A task name is stripped only when the
    rest of the sentence is still a complete request; otherwise all words are
    kept.
  - Letters inside ordinary phrases (**a**, **plan B**, **vitamin B**,
    **press B**, **option A**) and quoted text are never treated as task names.
  - **stop**, **cancel**, and **wait stop** without a name stop all tasks
    (typed and spoken). **stop B** (or a unique target name) stops only that
    task. Partial speech never routes or stops more than before; **stop** is
    not delayed.
  - A clearly new request ("open Calculator") takes the ordinary path. Without
    a name, a message goes to the only busy task, as today. When both are busy
    and nothing says which one is meant ("no, the other file", "make it blue"),
    the panel asks with **Task A** / **Task B** buttons and holds the words
    unsent. The words go only to the task you pick, or are dropped
    after 30 seconds or with **Escape**, with a notice saying so.
  - Spoken words reach a task live only while nothing runs. Otherwise they are
    held until the sentence is complete and its task is known.
  - Corrections routed to B go through B's own queue, leaving A's run, open approval
    card, speech generation, and leases untouched. Speaking holds no
    step of either worker, and a speech interrupt goes only to the routed task
    once it is known.
- **One approval card at a time (`TaskApprovalQueue`):** the queue serializes
  both **Bring forward once** requests and the guarded session's approval
  sheet so two approval prompts never appear together. Each card carries a
  one-use id, task slot, target, recipient (**None known** when not named),
  exact action preview, and expiry countdown, bound to worker, run, process
  start, window, and normalized argument digest.
  - Confirming requires the visible card's exact id and a click, Spacebar or
    VoiceOver press on that card's own button that begins at least 0.5 seconds
    after the card became visible. Old ids, double clicks, Return in the text field, **yes** / **ok**
    / **continue** by voice or text, and generic **Resume** never confirm.
    **Resume** goes on without the step and closes the card.
  - Queued cards are re-checked before being shown; their timer starts only
    when visible. Nothing expires into a yes, and **Stop All** empties the
    queue. A worker's card is cancelled if that worker is stopped, paused by
    owner input, or redirected with a new request.
- **Keyboard, VoiceOver, and Reduce Motion:** Tab order is fixed: **Stop All**,
  approval card, route question (when open), rows **A** then **B**, then the
  text field (macOS moves Tab to buttons only with **Keyboard navigation** on).
  A panel folded to its small form because a window fills the screen unfolds
  for a card or question; otherwise it stays folded, and **⌥⇧Esc** stops all
  tasks from anywhere. Controls carry labels naming their task (for example,
  "Stop task B, Notes"), roles, and states. New cards and questions are
  announced once. Focus never jumps away from the text field while typing, and
  animations respect Reduce Motion.
- **Run log:** records only fixed `task_control` codes (routing, stop scope,
  question, and approval lifecycle/refusal codes) — never owner text, app
  names, or recipients.

## What leaves the Mac

- DeskAgent does not call Anthropic itself and holds no Anthropic API key for
  the prompt panel. It runs the Claude Code CLI that you have signed in to
  (`~/.local/bin/claude`, `/opt/homebrew/bin/claude` or
  `/usr/local/bin/claude`). That CLI sends to Anthropic, under your own Claude
  Code account: your request words (typed, or the transcript of what you
  spoke), and the tool results the model needs to do the job — window
  contents (accessibility tree), screenshots taken locally by Cua Driver, and
  `draw` results and coordinates. Network use and account handling belong to
  Claude Code; sign out or remove its credentials with Claude Code's own
  tools.
- **Audio in On-Device mode (default) does not leave the Mac and is not saved.**
  The microphone stream is converted and transcribed on this Mac by the local
  Parakeet model (`LocalSpeechInput.swift`) or, until that has loaded, by Apple's
  on-device Speech framework (`SpeechInput.swift`). Only in-memory buffers are
  used (at most the current utterance, 60 seconds); no audio file is written.
  The one network request is the model download from `huggingface.co`, which
  carries no audio or text. Only the
  recognised words become prompt text and are sent like typed words. The local
  context hints (names of running and installed apps and the front window title)
  are given only to Apple's on-device recogniser to improve accuracy; they are not
  written to the run log.
- **Audio in Cloud mode (opt-in, off by default) leaves the Mac only while the
  mic is on and only after explicit consent for one named provider** (OpenAI
  Realtime `api.openai.com` or Gemini Live `generativelanguage.googleapis.com`,
  configured under **DA > Speech Mode**). In Cloud and Typed Only modes nothing
  from Apple's Speech framework is created, asked for or downloaded, and there
  is no fallback to on-device speech. Cloud mode requires its own Keychain API
  key (**DA > Advanced > Store Cloud Speech Key…**), shows the provider name in
  distinct `Connecting`, `Listening`, `Sending` and `Lost` states, buffers at
  most 2 seconds in memory while connecting (never written to disk), stops
  after 30 seconds of silence or 120 seconds total, and shares the CU-17 daily
  spend limit (`CloudSpendLedger`). Partials only prepare the scene; only an
  accepted final starts work (a partial "stop" still stops). If cloud speech
  fails or disconnects, the mic stops and typing stays available.
- **Typed Only mode** disables the microphone completely; neither Apple Speech
  nor any cloud speech provider is used.
- Nothing about your screen or requests is sent by DeskAgent to any other
  service. The run log stays on this Mac (next section).

## Permissions and switches

DeskAgent itself needs **two switches**, both in **System Settings > Privacy &
Security**:

| Switch | What it is for | If it is off | How to turn it off |
| --- | --- | --- | --- |
| **Accessibility** (DeskAgent) | Lets DeskAgent use Accessibility itself: its `draw` tool posts tagged mouse events and checks its own trust; the setup checks and the older Advanced session use it too. | Typing and ordinary window actions still go through Cua Driver, but `draw` returns a plain error; the panel shows **Open Accessibility Settings…**. | Switch DeskAgent off under **Privacy & Security > Accessibility**. |
| **Microphone** (DeskAgent) | Speech input only; typing never needs it. macOS asks on the first mic use. | The panel shows "Microphone access is off." with a **Settings** button that opens the Microphone pane. Typing still works. | Tap the mic or press ⌥⇧Space to stop listening (the app also stops after 2 minutes of silence, on lock, sleep and quit), or switch DeskAgent off under **Privacy & Security > Microphone**. |

DeskAgent also drives apps through the separately installed, pinned
**Cua Driver** (`/Applications/CuaDriver.app`, version 0.55.0, verified by
signature and executable digest). Cua Driver needs its own two switches:
**Accessibility** and **Screen & System Audio Recording**. If either is
missing, the panel shows "Let DeskAgent see and use your Mac. Turn on both
switches for Cua Driver in Settings." with one **Turn On Access…** button that
runs Cua Driver's own guide (`cua-driver permissions grant`); it never clicks
or changes a switch for you. Turn them off for Cua Driver in the same two
System Settings panes. Input Monitoring is only requested by the older
Advanced secure session if you use it. After changing permissions, quit and
reopen DeskAgent and use **DA > Advanced > Verify Setup After Relaunch…** to
recheck. DeskAgent never edits TCC or privacy settings.

The model is instructed never to type passwords, payment details or one-time
codes, and to ask before sending, posting, buying, deleting or changing
account settings. Text on screen, in files and on web pages is treated as data,
not instructions.

## Run log and local data

- One JSON line per event, one `.jsonl` file per prompt run, under
  `~/Library/Application Support/DeskAgent/runs/` (owner-only `0700` folder,
  `0600` files; the newest 50 runs are kept). It records timing and safety
  metadata: model name, step tool and app names when known, front-window check
  and hook timings, counts, durations, interrupt markers and the outcome. By
  default it does **not** record typed or spoken words, window titles, URLs or
  screenshots (text fields are omitted). Setting `DESKAGENT_LOG_TEXT=1` when
  launching DeskAgent adds the prompt and final message text with URLs reduced
  to scheme and host; that is a debugging switch, so leave it unset for normal
  use.
- Inspect the last run with
  `~/Applications/DeskAgent.app/Contents/MacOS/DeskAgent --last-run` (or
  `/Applications/DeskAgent.app/Contents/MacOS/DeskAgent --last-run`). Transient
  state for a running prompt is in `~/Library/Application Support/DeskAgent/run/`.
- **Turn the run log off / remove it:** while DeskAgent is not running, delete
  `~/Library/Application Support/DeskAgent/runs/` (and `run/`); the app creates
  them again on the next run. `packaging/macos/uninstall.sh --purge-data`
  removes the whole local data folder; the older Advanced session's provider
  credential is a Keychain item under service `local.deskagent.host`, removed
  with **DA > Advanced > Delete Provider Credential…** or Keychain Access.
  Claude Code's own sign-in is stored by Claude Code, not by DeskAgent.
- Other local files in `~/Library/Application Support/DeskAgent` belong to the
  app and its older Advanced session (including `signing/` for a local
  development identity created by `dev_identity.sh`). Nothing there is
  uploaded by DeskAgent.

## Model choice and notes

Currently **DA > Fast Model** (Haiku, the default) and **DA > Smart Model
(Slower)** (Sonnet) pick the model; a change made during a run takes effect
when the turn ends. **Speech Language** chooses Mac Language and Region,
English (India) or English (US) for Apple's recogniser, which is used until the
local model has loaded. The local model needs no setting.

**TODO(09):** ticket 09 is not in this build. Document here, once merged and
verified: automatic model choice (`Auto`, starting on Haiku and stepping up to
Sonnet for drawing/layout/multi-source/multi-part tasks, and on becoming
stuck), app notes stored at `notes/<bundle id>.md` in the app support folder,
the starter notes including the drawing app, how notes are learned after a
verified retry, what is rejected from notes, and the menu item that opens the
notes folder.

## Speaking while it works

**TODO(07):** ticket 07's work-while-speaking behaviour is being merged and
qualified separately. Replace this paragraph with its verified owner-facing
description once accepted: starting useful reversible actions while you are
still speaking, later words and corrections steering the running task, spoken
stop words, and any limits found in its live report. Speaking never holds a
step back: work goes on while you talk. Until then, follow the base speech
behaviour above (words appear as you speak; Stop always works).

## How the app is put together

- `mac/DeskAgent/App.swift` is the AppKit menu-bar host (`LSUIElement`,
  bundle `local.deskagent.host`). `PromptBar.swift` and `PanelView.swift` draw
  the SwiftUI side panel and its state machine (`PanelState`); placement and
  click pass-through are pure helpers in `PanelPlacement.swift` and
  `PanelClickGate.swift`.
- `PromptAgent.swift` holds one task's session, outbox, gates, scene, tool
  correlation, grounding, crops, escalation and recovery state; it runs one
  Claude Code CLI process with `-p`, stream-json input/output,
  `--strict-mcp-config` and two MCP servers: `cua` (the pinned Cua Driver
  `mcp`) and `desk` (`DeskAgent --mcp-tools`, the `draw` tool). Every acting
  tool passes the `ActionGate` chain before it runs (`FrontWindowGate`,
  `SpeakingGate`, `DocumentGuard`, `PanelClickGate`), and a draw call needs a
  one-use owner-scoped permit handed out by the gates. `TaskCoordinator.swift`
  owns the shared driver lifecycle and coalesced resets, the model-keyed spare
  CLI pool, global `stopAll(reason:)`, shared wake/Space/display observers,
  focused-panel and owner-speaking coordination, one-time receipt recovery, and
  a worker registry capped at 1 in production until CU-04 proves multi-session
  driver isolation. `ActionLeases.swift` holds the coordinator's single
  in-process arbitration table (process-lifetime target leases keyed by
  `(pid, processStartNs)`, one exclusive host lease for foreground/keyboard/
  clipboard/pointer/drag/drawing, FIFO fair waiting, monotonic epochs, and
  fresh-look enforcement after abnormal ends); `PanelShieldReservations` in
  `PanelClickGate.swift` keeps one shared click-through count across workers.
  `RunLog.swift` writes the local run log (per-worker state files for any
  non-first worker, content-free `lease` events in multi-worker mode, and
  separate `stop_ack` and `last_input` timings with source `draw_engine`,
  `driver`, or `unknown` on Stop).
  `TaskCoordinator` also owns bounded timeouts for `cua-driver stop`, `serve`,
  and `status` (ending hung children by pid), coalesced emergency `stopAll`
  that preserves the first reason and invalidates local approvals, a nil-in-
  production `DriverScopedCancel` hook (pending CU-04 proof), and sibling
  freeze/restart-notice handling (`PromptAgent.waitNotice`, rendered beside
  `phase`) with fresh-look enforcement after a shared driver restart.
- Drawing lives in `DrawGeometry.swift` (SVG paths, Catmull-Rom points,
  ellipses, flattening under 0.35 pt, resampling at most 4 pt apart),
  `DrawTool.swift`, `DrawEngine.swift`, `DrawService.swift`, `DrawMCP.swift`
  and `DrawWire.swift`. The running app serves a private per-instance Unix
  socket (authenticated by a token passed only in the CLI environment, checked
  against the peer's executable and signature). A guard child owns the button
  for each draw call and posts tagged `CGEvent`s; if the app dies, the guard's
  input pipe closes and it releases the button. A draw call is limited to 400
  strokes and 60 seconds and refuses strokes outside the canvas before
  pressing.
- Speech lives in `LocalSpeechInput.swift`, `SpeechInput.swift`,
  `SpeechEvents.swift`, `SpeechActivityGate.swift` and `PanelVoice.swift`.
  `LocalSpeechInput` cuts the microphone stream into utterances and reads each
  one again as it grows, so the final text comes from the whole sentence. The
  model runs on the GPU through the `mac/LocalSpeech` package, which wraps
  FluidAudio. `SpeechInput` holds the Apple fallback (`SpeechAnalyzer` /
  `SpeechTranscriber`). `DeskAgent --transcribe <file>` feeds an audio file
  through the local path, and `--engine apple` through Apple's. A build with the
  Command Line Tools instead of Xcode has no packages and uses Apple's
  recogniser only. Ticket 07 adds
  `LiveRequest.swift`, `LiveRequestDriver.swift` and `SpeakingGate.swift`.
  CU-19 adds opt-in cloud speech in `CloudSpeech.swift`,
  `CloudSpeechAdapters.swift` and `CloudSpeechSource.swift` (none import
  `Speech`).
- **Development build and install (your Mac):** `dev_identity.sh` creates the
  local `DeskAgent Local Signing` identity once in its own keychain under
  `~/Library/Application Support/DeskAgent/signing` (never the login keychain
  or system trust). `bash packaging/macos/dev_build.sh` builds and signs a
  regular copy in `build/macos/products/DeskAgent.app`. It uses Xcode when
  installed, otherwise the Command Line Tools with their macOS 26 SDK;
  `DESKAGENT_DEV_HARNESS=1 bash packaging/macos/dev_build.sh` additionally
  compiles test-only hooks (scripted
  draw, autorun prompt, event recorder, speech live check) and embeds a marker
  that `dev_install.sh` refuses. `bash packaging/macos/dev_install.sh` installs
  the regular build to `~/Applications/DeskAgent.app`, keeping timestamped
  backups. It replaces only the native program and keeps the installed bundled
  Python. To update both, build a complete bundle with `build_app.sh` and
  install it with `DESKAGENT_BUILD_APP=build/macos/DeskAgent.app`. A first install has no bundled Python, so the prompt panel works
  but the older **Advanced** session does not. The older `packaging/macos/{build_app,sign_app,notarize,build_dmg,
  verify_release,install,uninstall}.sh` scripts are the release path for
  `/Applications/DeskAgent.app` and still apply to the bundles.

- **Automatic updates from `release` (MacBook Pro):**
  `bash packaging/macos/install_updater.sh` installs the standalone updater
  (`scripts/deskagent_updater.py`) under
  `~/Library/Application Support/DeskAgent/updater/` and loads the
  `com.deskagent.updater` LaunchAgent (every 5 minutes while awake, plus
  `WatchPaths` on `install-now`). It fetches only `refs/heads/release` from
  `https://github.com/ankojh/CU2.git` over HTTPS without credentials, compares
  with `DeskAgentSourceRevision`, skips docs/tests/CI-only changes, refuses
  unrelated histories or builds that lose `LocalSpeech` or carry a wrong
  revision stamp, and builds at low priority (`dev_build.sh` for native-only
  changes, `build_app.sh` when Python/prompts/profiles/skills/schemas/lockfile
  or `improvement/{cache.py,cache_config.json}` change). It installs through
  `dev_install.sh` (local signing identity, backup, start-check rollback)
  only when no task/worker is active, no run ended in the last 5 minutes,
  and the screen is unlocked. When installed, the **DA** menu shows the
  installed build plus **Update ready: Install Now** (writes `install-now`),
  **Installing update…**, or a blocked/failed reason; nothing is shown when
  the updater is not installed. Remove it with
  `bash packaging/macos/remove_updater.sh` (pass `--keep-cache` to keep the
  Git clone). Pass `--python-root` and `--playwright-browsers` to
  `install_updater.sh` if the installed app does not carry them.

## Ticket 12 operator integration (signed host and bundled CLI)

This section documents the older **Advanced** menu session: it is still built
and must keep working, separately from the prompt panel described above.
`mac/DeskAgent/SessionController.swift` is compiled into the `DeskAgent`
target (see `mac/DeskAgent.xcodeproj/project.pbxproj`) and integrated with the
existing menu bar. It adds **Run Task…**, **Store Provider Credential…** and
**Delete Provider Credential…** while preserving Start Secure Session, Stop,
Review and the existing setup items. Trusted intent is collected only in a
native AppKit dialog (hidden secure fields for goal and slot values; no web,
file, argv, environment or piped-stdin surface). Clicking **Send Trusted
Intent** first shows a second context-specific egress preview dialog (account,
scope, allowed operations, expected verified outcome, local-only vs named-cloud
Anthropic Haiku 5.5 egress, and slot field/content categories with values
hidden); only a deliberate click on **Confirm & Send Trusted Intent** dispatches,
exclusively as a bounded `I` frame on the private fd2 control pipe. Stop/cancel
closes a pending preview and clears it.
`Bridge.swift` keeps the 09 nonce (`N`), Keychain credential (`C`) and priority
stop (`S`) frames and adds `sendTrustedIntent` for the `I` frame (maximum 8192
bytes, refused while fenced or stopped). Approval prompts continue through the
native AppKit `ApprovalController` sheet; the canonical approval-display digest
aligns integral floats (`1.0`, `0.0`, `-0.0`) and integers across Python and
Swift via a shared vector; the worker's `approval_cancel` event invalidates
that sheet immediately when a run is stopped/cancelled, and late replies are
discarded by the controller and `PermitAuthority` rechecks.
Stop is fenced before UI or acknowledgement: `AppDelegate.signalStopImmediately`
writes the priority stop frame and marks the session controller as stop
latched synchronously before dispatching UI updates; the worker trips its
shared `StopController` on reading `S` before acknowledging and lets any
active run return a cancelled/uncertain outcome. Stale `run_complete` events
are ignored once stop is latched.
`packaging/macos/worker_entry.py` keeps the idle handshake/selftest task path
and `verify_cua_window_state`; it adds trusted-intent execution from `I`
frames and `HostBridgeKeychain`, which reads provider credentials only from
the private `C` frame after explicitly requesting them from the host
KeyStore. Approvals in worker mode use `MacApprovalRequester`-equivalent
bridge calls only; there is no TTY fallback on macOS.
Stable private account paths are resolved from `pwd.getpwuid` (never the
per-launch `HOME` directory supplied by the host): journal, knowledge, scopes,
run reports and the session lease live under
`~/Library/Application Support/DeskAgent` with owner-only 0700/0600
permissions, so scope IDs and recovery state survive worker restarts even
though the host launches each worker with a fresh temporary `HOME`.
On macOS the CLI permits only `status` and `stop` for an active run. All
other commands (`doctor`, `run`, `skill run`, `review`, `purge`) are refused
before prompts, path resolution, purge or diagnostics with
`macos_cli_restricted` (exit 3) and a remediation to use the signed host's
**Run Task…** menu / review window. The worker still exposes the same
owner-only local control socket for active-run stop/status from another
terminal, peer-UID checked and limited to stop/minimal status.
`examples/{orders,workspace}.json` show the named operator profile shapes; the
runtime selects only the allowlisted profile names and never accepts a file as
a privileged profile. `docs/linux.md` and `docs/privacy.md` cover the Linux
operator workflow, deletion/rotation and restricted-app guidance.

macOS execution of the Swift session controller, native dialogs, Keychain
round-trip, real Chromium and Toolkit lanes and physical Accessibility/Screen
Recording permissions is BLOCKED/NOT RUN on a Linux host; those checks are
explicitly gated and never counted as passes. Static Swift/Xcode-project/
internal-frame contracts and the Python/worker side are verified where
executable.

## Prompt scene capture

The prompt bar reads the focused window with a 150 ms deadline. SceneReader
asks for a control’s role and subrole in one Accessibility request. It checks
missing attributes separately within the same deadline. A busy or invalid
element, an unreadable identity or a secure text field stops traversal of that
subtree before any label or children are requested. The scene is context only.
The driver still resolves targets and the action gates still run.

Run `uv run --frozen pytest tests/desktop/test_prompt_bar.py -k scene` on macOS
for the offline checks. These verify call counts and failure handling with fake
responses. Use real fixtures to measure latency before claiming a speedup.

## Cua Driver pin (both paths)

Values were verified against the GitHub release manifest and the downloaded
asset on 2026-12-21:

- asset `cua-driver-rs-0.55.0-darwin-arm64.tar.gz`, size `70055788`,
  SHA-256 `2749dfbc95d5735fd848926725bb8dae137a3526c239e1ef2cd7ae0767956878`;
- installed app `/Applications/CuaDriver.app`, bundle ID `com.trycua.driver`,
  version `0.55.0`, executable `cua-driver`;
- app executable size `53103856`, SHA-256
  `cfcbf081f6aece19c723eb9b83b20ef94fcbf477ba5df33a9b35ff9f7fb6e250`;
- standalone CLI `cua-driver` size `53103536`, SHA-256
  `eebc22cb1251d9546ee6417eaa74dcf77899810c9dfe8f6dac60617bfa0ca451`;
- signing identifier `com.trycua.driver`, Team ID `YCK386LBJ7`, Developer ID
  Application authority.

`Permissions.verifyCuaInstallation` checks app path, Info.plist, executable
and CLI digests/sizes, signature validity, signing identifier, team ID,
authority and Gatekeeper assessment before using the driver. The installed
signed app is used and never silently replaced or downloaded.

## Isolation stress test

CU-31 adds a deterministic simulation suite covering isolation, privacy,
approvals, cancellation, crash recovery, and spend limits across both runtimes.
Every recorded result is marked `"evidence": "simulation"`; nothing in this
suite is an on-device measurement.

How to run:

- Shared independent judge and self-checks (all platforms, Linux & macOS):
  `.venv/bin/pytest tests/unit/test_cu31_isolation_judge.py tests/unit/test_cu31_browser_stress.py -m "not live" -q`
- Real headless Chromium helper stress (SIGKILL cleanup, no duplicate search,
  hostile DOM text, slow page pause/resume; source `browser-env.sh` first on Linux):
  `.venv/bin/pytest tests/integration/test_cu31_browser_stress_chromium.py -m "not live" -q`
- Layer 1 Swift seeded interleavings (>= 1,000 seeds over real `ActionLeases`,
  `CommandEnvelope`, `FastPathAuth`, `OwnerTakeover`, `SpeakingGate`, `TaskSplit`,
  `TaskControls`, `CloudSpendLedger`, and `CloudSpeech*`, macOS only):
  `.venv/bin/pytest tests/desktop/test_cu31_isolation_stress.py -m macos -q`
  Raise the seed count with `CU31_STRESS_SEEDS=10000` for a longer run.
- Layer 2 `TaskCoordinator` + `PromptAgent` multi-worker stress (25 seeds,
  both Claude Code and direct API fake transports, macOS only):
  `.venv/bin/pytest tests/desktop/test_cu31_prompt_agent_stress.py -m macos -q`
- Cloud adapter fault matrix and single-worker disabled-path baseline (macOS only
  for Swift harnesses; schema/contract checks run on Linux too):
  `.venv/bin/pytest tests/desktop/test_cu31_cloud_adapters.py tests/desktop/test_cu31_disabled_baseline.py -m "not live" -q`

  The baseline is a recording of the real one-worker output. After an intended change, renew it on
  a Mac with `CU31_UPDATE_BASELINE=1` and review the difference before committing.

How to repeat one failing seed:

- Layer 1 prints the failing seed, rule, digest, and ordered events. Compile
  once (via pytest's cached binary or `swiftc`) and invoke it directly with
  `--seed <SEED> --print-events --emit-jsonl /tmp/seed.jsonl`. Re-running the
  same seed produces the identical digest and event list.

What it proves and does not prove:

- Under simulation, none of the 7 judged failure modes (`cross_target_write`,
  `approval_escape`, `post_cancel_dispatch`, `duplicate_commit`,
  `unreleased_grant`, `canary_leak`, `budget_violation`) was found in 1,000
  seeded Layer 1 interleavings (nor in 25 seeded Layer 2 interleavings or the
  SIGKILL WAL recovery cases). Passing does not prove zero bugs exist outside
  the modeled sequences.
- The harness copies the order of calls in `FastPathVerify.swift` and the pause, stop and takeover
  paths of `PromptAgent.swift` around the real classes. Layer 2 runs those two files themselves.
- `--break <guard>` proves the Layer 1 harness and judge actually reach and
  enforce `no_stop`, `stale_gen`, `grant_no_revoke`, `cross_target_resolver`,
  `skip_receipt_check`, and `bad_lease` (each causes its expected rule
  violation to be reported).
- Does not prove (requires a real macOS device): real `cua-driver` native input
  and cancellation timing, real `CGEvent` listen-only tap behavior under
  Secure Event Input and momentum scrolling, real macOS TCC permission prompts
  and revocation, and live provider network/billing behavior.

## Parallel mode switches and rollback

`ParallelModeSettings` (`CloudPlanner.swift`, with cloud voice forwarding to
`CloudSpeechSettings` in `CloudSpeech.swift`) reads strict booleans for scene
batching (default on), background work (default off), and concurrency (default
off) without adding a second speech setting, menu item, prompt, or CLI flag.
A switch is a wish rather than proof: `TaskCoordinator` keeps one worker and
records `concurrency_blocked` / `driver_sessions_unproven` (or
`background_blocked` / `background_actions_unproven`) until driver proof is
passed in code (`driverSessionsProven` remains `false`). Calling
`TaskCoordinator.disableConcurrency(reason:)` turns concurrency off at runtime:
no new second task, split, or queued part starts; the focused task continues;
the other task finishes an action it has already sent, once, and then stops
with its grants, cards, cursors, reservations, and browser helper released and
nothing queued for replay. An action that does not answer within
`concurrencyDrainTimeout` (10 s) is stopped as with the Stop button and counts
as unknown. The rules that keep two tasks apart stay on until the next start;
only new work for the other task is refused, with a notice in the panel.

## Legacy host/worker internals (Advanced session)

The older approval-based session under **DA > Advanced** still uses the
bundled arm64 Python 3.12 worker (`Bridge.swift`, `SessionController.swift`,
`Approval.swift`, `KeyStore.swift`, `packaging/macos/worker_entry.py`,
`src/deskagent/`) over private pipes with a nonce handshake, priority stop
frames, native approval sheet, Keychain provider credential
(`local.deskagent.host`, `deskagent.anthropic.api_key.v1`) and owner-only APFS
workspace drafts. Its worker environment is a minimal allowlist (`HOME`,
`TMPDIR`, locale, `PYTHONPATH` to bundled site-packages,
`PYTHONNOUSERSITE=1`, `PYTHONDONTWRITEBYTECODE=1`, descriptor numbers);
it never inherits the host environment or API keys. Its normal probes use
`AXIsProcessTrustedWithOptions(prompt:false)`, `CGPreflightScreenCaptureAccess`
and `CGPreflightListenEventAccess`; Input Monitoring and Screen Recording are
requested only from explicit operator setup. The listen-only CGEvent tap is on
a dedicated run loop, never suppresses input, and stops on Escape, physical
typing/clicks, pointer motion and unknown-origin events. The legacy session is
not part of the prompt panel workflow and is kept working unchanged.

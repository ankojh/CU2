# Privacy, data boundaries and operator controls

DeskAgent keeps task evidence local. This page documents what is stored, what
can leave the device, how to delete or rotate it, and which trust boundaries
apply to the operator CLI and the signed macOS host.

## Local state and permissions

Private state is resolved from the account database (`pwd.getpwuid`), not from
ambient `HOME` (the macOS host intentionally launches each worker with a fresh
temporary `HOME`):

- Linux: `~/.local/state/deskagent/` (override only with the explicit
  `DESKAGENT_STATE_ROOT` test/isolation variable).
- macOS: `~/Library/Application Support/DeskAgent/`.

Every state directory is owner-only `0700`; every private file (journal,
knowledge store, scope store, run reports, last status, lock file, control
socket, sockets are `0600`) is owner-only `0600`. Symlinks, hard-linked files,
wrong owners or unsafe permissions fail closed rather than being repaired or
followed. The state root must be outside a workspace root. The per-user session
lease is an exclusive non-blocking OS file lock (`session.lock`) released on
process death; a second worker fails closed with `session_locked`.

Stored records contain only safe metadata:

- SQLite journal: opaque run/action IDs, scope hash, state transitions, safe
  evidence references, provider usage counts/cost fields, sanitized stage
  timings and events. Raw goals, slot values, prompts, files, DOM/HTML,
  screenshots, cookies, credentials and secrets are never persisted. The
  journal request digest is keyed through the OS keychain (`secret-tool` on
  Linux, Keychain on macOS); if no key is available the journal degrades to no
  cross-run comparison without writing plaintext key material.
- Knowledge store: reviewed built-in bundles and SQLite active pointers under
  `knowledge/` with canonical bytes verified on load.
- Run reports/status: only the safe terminal report subset (status, reason,
  safe check/action IDs, safe evidence refs, costs, timings, sanitized
  clarification). No raw slots or goals.
- Scope store: canonical scope definition hash -> stable UUIDv4, so scope IDs
  survive restarts and worker HOME changes.

Importing DeskAgent modules opens no database, credential, display or socket.
The CLI creates private state only for explicit commands. `--live` is the only
doctor flag that enables any live local smoke check; there are no network
provider calls by default.

## What can leave the device

- Reviewed local skills (`deskagent skill run NAME`) execute with zero provider
  calls and no API key: browser orders loopback search and scoped workspace
  draft stay local. Only the explicitly granted loopback origin or workspace
  root is in scope.
- macOS prompt-bar scene and note context (CU-06) enforces target-scoped privacy
  before collecting text or pixels:
  - Exclusions run before AX traversal or note loading using bundle IDs,
    normalized bundle paths (case-insensitive, trailing slashes stripped), and
    app names when no bundle ID is available. `AXSecureTextField` subtrees,
    protected system prompts, password managers, and DeskAgent itself are
    skipped before reading labels, notes, or pixels. No clipboard reads
    (`NSPasteboard` / `clipboard_read`) occur on the prompt path.
  - `other_visible_windows` omits unrelated window titles and app names,
    emitting only opaque target IDs (`t_...`) and frames for non-excluded
    windows. Target IDs are salted by task, provider, and user and use the
    window's `processStartNs` for both the selected target and siblings, so a
    window keeps the same opaque ID whether focused or in the background.
    Controls carry opaque IDs (`c_...`), bounded labels (up to 200 chars), and
    bounded diffs (`added`/`removed`, up to 20 entries per side) computed from
    the previous successful capture of the same window in the same task,
    provider, user, and scope. The diff baseline is kept across `.mutation`,
    `.move`, and `.displayChange` invalidations and cleared on context change,
    scope grant, exclusion, stop, takeover, focus change, wake, and space
    change. Scene and note content are placed in explicit untrusted-data
    envelopes (`<desktop_scene_data>` and `<notes>`).
  - Scene and prompt context are separated by task, provider, and user. The
    first switch to a non-default provider or any later provider change clears
    carried state, settles any active run (`.stopped`), clears queued outbound
    state (`outbox`, `sceneOutbox`, `pendingAcks`, `runSent`), ends active and
    spare sessions, and requires a fresh allowed scope before scene or note
    context is attached again. Once a scope is granted (or while waiting for a
    fresh grant), `SceneReader.read(scope:)` enforces an exact match against
    that granted scope and provider. Switching users likewise settles the active
    run, clears queues and carried state, and rotates the task context.
  - Redaction fails closed on decoded JSON field values rather than raw JSON
    syntax, so ordinary UI labels such as `"Password:"`, `"API key:"`, and
    `"Token:"` and app names such as `"Google Chrome Canary"` stay intact. An
    unsafe control or diff entry (secrets, incomplete redactions, envelope
    breakouts, or instruction-like labels) is dropped individually without
    discarding the scene; malformed envelopes, nested tag breakouts, or unsafe
    selected-target metadata drop the scene. Logs strip untrusted envelopes and
    reduce URL queries first, and drop text containing secrets or incomplete
    redactions (even with `DESKAGENT_LOG_TEXT=1`).
  - Owner words are kept separate from generated `<notes>` and
    `<desktop_scene_data>` blocks: literal unclosed tags in an owner message are
    not truncated during outbound scrubbing, and the owner's request text is
    preserved across model step-ups, unfinished-request continuations, stop
    interruptions, and carried task summaries while screen-, tool-, and
    model-derived text is scrubbed. Debug `message_sent` events report the
    validated `notes_chars` and `scene_chars` actually sent.
  - Redacted visual crop fallback (CU-12, not yet wired into the live route)
    runs only from an explicit `.visualNeeded` grounding result for the same
    window and performs one window-only combined tree+screenshot read (never
    desktop fallback or `screenshot_out_file`). Excluded apps, protected OS
    surfaces, DeskAgent's own panel, and unapproved provider scopes are refused
    before capture. Secure/password/secret rows across both `elements` and
    `observations`, and rows whose text fields (including labels, transient
    values, titles, descriptions, placeholders, and help text) `CloudPrivacy`
    flags as sensitive, are painted solid black outward to whole pixels before
    cropping, downscaling, or metadata-free PNG encoding, using
    `screenshot_frame` pixels and screen-coordinate `frame` rects relative to
    the verified window bounds. Truncated or malformed trees/`observations`,
    invalid or disagreeing frame metadata, and unmaskable sensitive rows fail
    closed with no image. Unchanged frames are suppressed per task, provider,
    user, and window (and cleared on Stop, takeover, context switch, driver
    reset, or session end); images are never written to disk or logged, and run
    logs record only outcome, code, byte count, pixel size, mask count, and
    duration.
  - The existing single-task path remains intact; hosted inference is used only
    in the new mode. Persistent raw screenshots, wake words, and automatic
    provider failover are outside scope.
- Speech input has three modes (`On-Device` by default, `Cloud`, and `Typed
  Only`):
  - **On-Device (default):** audio does not leave the Mac and is not saved.
    A local Parakeet model transcribes in memory (Apple's on-device Speech
    framework until the model has loaded); only recognised words become prompt
    text. The model is downloaded once from `huggingface.co`; that request
    carries no audio or text.
  - **Cloud (opt-in, off by default):** nothing from Apple's Speech framework
    is created, asked for, or downloaded, and there is no fallback to on-device
    speech. Before any microphone capture or WebSocket connection opens, the
    owner must store a separate Keychain API key for that provider
    (`deskagent.openai.realtime.api_key.v1` or
    `deskagent.gemini.live.api_key.v1`) and explicitly consent in a dialog that
    names the provider, states that microphone audio leaves the Mac while the
    mic is on, and states the shared daily spend limit. Consent belongs to one
    provider: switching provider asks again and turning cloud mode off
    withdraws it. Audio is buffered only in bounded memory (2 s while
    connecting, never written to disk) and cleared on Stop, lock, sleep, quit,
    device change, overflow, or loss. API keys are sent only in WebSocket
    headers (`Authorization: Bearer` for OpenAI Realtime; `x-goog-api-key` for
    Gemini Live), never in URLs, logs, errors, or transcripts. Both providers
    only transcribe (`gpt-live-transcribe`, `gemini-transcribe-live-1`). With an
    unpaid Google key, Google may use the audio to improve its products and
    people may review it (https://aistudio.google.com/docs/terms). Only final
    accepted transcripts authorize actions; partials only prepare the scene.
    Spend is reserved in bounded 1-minute slices through the shared CU-17
    `CloudSpendLedger`, and unknown usage is charged at its upper bound.
  - **Typed Only:** the microphone is disabled and neither on-device nor cloud
    speech runs.
- Natural-language planning uses exactly one pinned Anthropic Haiku planner
  (`claude-haiku-5-5`) and the fixed standard endpoint. The trusted goal
  (secret-masked, up to 2048 chars), task and trusted-check metadata,
  allowlisted slot field values after secret masking (text values up to 1024
  chars, including query, dest and draft body), redacted safe observation
  fields (safe-field allowlist, no hidden/sensitive controls, no raw DOM, no
  raw images unless explicitly prepared/masked) and planning metadata are sent.
  Local reviewed skills make no cloud calls. Orders searches send the query
  to the selected loopback service on this device. Before consent, both the Linux CLI and native macOS dialog show the
  context-specific egress preview naming local-only vs named-cloud egress and
  the slot field/content categories that may leave; raw sensitive values are
  hidden. No alternate provider, model router, telemetry or SDK debug logging
  is used. Without a
  configured provider credential, natural-language planning is blocked before
  driver launch and no network attempt is made; local skills and diagnostics
  still work.
- Credentials live in macOS Keychain (`service local.deskagent.host`,
  `account deskagent.anthropic.api_key.v1`) and are released to the worker only
  as a private `C` control frame after the worker requests them. On Linux they
  come from `secret-tool` or `ANTHROPIC_API_KEY` in the development process.
  Secrets never enter argv, environment of child tools/browser/CUA, logs,
  prompts, journal or reports; approval displays are masked with
  `mask_text` and escape terminal control/bidi characters. Evidence and
  approval surfaces remain local.

## Operator trust and approvals

- Linux approvals use the foreground TTY only: secret/challenge input is read
  with echo/canonical mode off, queued typeahead is flushed, fresh challenge
  words (`approve <code>`/`confirm <code>`) are required, Enter never confirms,
  and denial/expiry/stop/cancel restore terminal state and invalidate the
  prompt. No approval is accepted from piped stdin, a file, a web page, model
  output, MCP or clipboard. Approval callbacks are asynchronous/cancellable
  and late replies are discarded by the controller/permit authority.
- macOS approvals use only the signed AppKit host's native sheet; Escape/Deny
  stop the run, Return/Enter never confirms, the sheet is closed on
  stop/cancel, and a synthetic/unknown input event stops the run while
  ordinary typing is only suspended inside trusted approval mode with
  actuation fenced. The host never edits TCC or infers permissions between
  processes.
- Stop (Linux local socket/Ctrl+C, macOS priority stop frame/menu/Escape) trips
  the shared `StopController` and fences the dispatch lock before UI or
  acknowledgement. A blocked/denied approval has zero side effects; unknown
  writes are never replayed automatically and require manual review.

## Deleting stored state, rotating credentials and restricting apps

- **Delete local state**: stop active runs first, review unresolved receipts
  (`deskagent review RUN_ID`), then remove the private state directory
  (`~/.local/state/deskagent` on Linux or
  `~/Library/Application Support/DeskAgent` on macOS, or run the macOS
  uninstaller with `--purge-data`). `deskagent purge --scope ID` applies
  retention (events 7 days, resolved receipts 30 days) and refuses/preserves
  unresolved receipts unless explicitly reviewed; it never deletes unresolved
  writes automatically. Evidence references never include raw content.
- **Rotate credentials**: replace/delete the provider credential through the
  macOS host's Store/Delete Provider Credential menu or Keychain Access
  (`service local.deskagent.host`), or on Linux clear/store the
  `secret-tool` item (`service deskagent key deskagent.anthropic.api_key.v1`)
  or restart with a new `ANTHROPIC_API_KEY`. The old value is never written to
  logs by DeskAgent. Do not put credentials in shell arguments or files.
- **Restrict apps**: on macOS grant/revoke Accessibility, Screen & System Audio
  Recording and optional Input Monitoring per app in System Settings > Privacy
  & Security; DeskAgent checks only its own grants and the signed CuaDriver
  identity, and never edits TCC. On Linux only grant an explicit owner-only
  workspace root and explicit loopback origin; leave desktop control disabled
  unless an isolated X11 session and pinned CUA Driver are deliberately
  provisioned. No physical desktop monitoring, global text logging, wake words
  or public control server is implemented.

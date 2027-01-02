import AppKit
import Darwin
import Foundation

/// One JSON line per event, one file per prompt run, under
/// `~/Library/Application Support/DeskAgent/runs/`.
///
/// Writes happen on a private serial queue. The file for a run is complete
/// (closed, result written) before `endRun` returns, and `flush()` waits for
/// everything queued. A logging failure is swallowed: a run must never break
/// because its log could not be written.
final class RunLog {
    typealias Clock = () -> Double

    static let retentionLimit = 50
    static let testSessionMarkerName = "test-session"
    static let maxTestSessionWindow: TimeInterval = 4 * 3600
    static let maxTestSessionBytes = 256

    enum Origin: String {
        case user
        case command
        case test
    }

    #if DESKAGENT_DEV_HARNESS
    static let isDevHarnessBuild = true
    #else
    static let isDevHarnessBuild = false
    #endif

    struct Step: Equatable {
        let index: Int
        let tool: String
        let app: String?
        let start: Double
        let duration: Double
    }

    struct Summary: Equatable {
        let file: String
        let runID: String
        let outcome: String?
        let total: Double
        let firstAction: Double?
        let steps: [Step]
        let modelTime: Double
        let actionTime: Double
        let roundTrips: Int
    }

    private struct OpenAction {
        let tool: String
        let app: String?
        let at: Double
        let generation: Int
    }

    private struct ActiveRun {
        let id: String
        let workerID: String?
        let origin: Origin
        let file: URL
        let startAt: Double
        var model: String
        var generation: Int
        var firstOutputLogged = false
        var seenMessageIDs: Set<String> = []
        var openActions: [String: OpenAction] = [:]
        var autoID = 0

        func timed(_ event: [String: Any]) -> [String: Any] {
            var extra: [String: Any] = ["run": id, "generation": generation, "clock": "system_uptime"]
            if let workerID, !workerID.isEmpty { extra["worker"] = workerID }
            return event.merging(extra) { value, _ in value }
        }
    }

    /// The file is opened, written and closed on `queue` only.
    private final class FileSink {
        let url: URL
        var fd: Int32 = -1

        init(url: URL) { self.url = url }

        func open() {
            guard fd < 0 else { return }
            fd = Darwin.open(url.path, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0o600)
            if fd >= 0 {
                // Umask can only narrow permissions; make sure the file is 0600
                // even if it already existed.
                _ = fchmod(fd, 0o600)
            }
        }

        func write(_ line: Data) {
            open()
            guard fd >= 0 else { return }
            line.withUnsafeBytes { raw in
                guard let base = raw.bindMemory(to: UInt8.self).baseAddress else { return }
                var offset = 0
                while offset < raw.count {
                    let written = Darwin.write(fd, base + offset, raw.count - offset)
                    if written <= 0 {
                        if errno == EINTR { continue }
                        break
                    }
                    offset += written
                }
            }
        }

        func close() {
            if fd >= 0 {
                _ = Darwin.close(fd)
                fd = -1
            }
        }
    }

    static let defaultDirectory: URL = {
        let base: URL
        if let support = try? ApplicationSupportDirectory.ensure() {
            base = support
        } else {
            base = URL(fileURLWithPath: NSHomeDirectory())
                .appendingPathComponent("Library/Application Support/DeskAgent", isDirectory: true)
        }
        return base.appendingPathComponent("runs", isDirectory: true)
    }()

    static var stateDir: URL {
        defaultDirectory.deletingLastPathComponent().appendingPathComponent("run", isDirectory: true)
    }

    let directory: URL
    private let stateFileSuffix: String?
    private let workerID: String?
    private let clock: Clock
    private let queue = DispatchQueue(label: "local.deskagent.runlog", qos: .utility)
    private let lock = NSLock()
    private var active: ActiveRun?
    private var sink: FileSink?
    /// The run that ended last: a split is joined after its focused run ended.
    private var lastEnded: ActiveRun?
    private let stateDirURL: URL

    init(directory: URL? = nil, stateFileSuffix: String? = nil, workerID: String? = nil,
         clock: @escaping Clock = { ProcessInfo.processInfo.systemUptime }) {
        let dir = directory ?? Self.defaultDirectory
        self.directory = dir
        self.stateFileSuffix = stateFileSuffix
        self.workerID = workerID
        self.clock = clock
        self.stateDirURL = dir.deletingLastPathComponent().appendingPathComponent("run", isDirectory: true)
    }

    private func stateFileURL() -> URL {
        if let stateFileSuffix, !stateFileSuffix.isEmpty {
            return stateDirURL.appendingPathComponent("prompt-state-\(getpid())-\(stateFileSuffix).json")
        }
        return stateDirURL.appendingPathComponent("prompt-state-\(getpid()).json")
    }

    /// Validated lowercase hex Git commit SHA from Info.plist
    /// (`DeskAgentSourceRevision`), or nil when absent/non-hex.
    static let bundleSourceRevision: String? = {
        guard let raw = Bundle.main.object(forInfoDictionaryKey: "DeskAgentSourceRevision") as? String else {
            return nil
        }
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard (7...40).contains(trimmed.count),
              trimmed.unicodeScalars.allSatisfy({
                  (48...57).contains($0.value) || (97...102).contains($0.value)
              })
        else { return nil }
        return trimmed
    }()

    /// True when `<supportDir>/test-session` is a small regular file holding a
    /// finite epoch expiry in `(now, now + 4h]`.
    static func activeTestSession(supportDir: URL, now: TimeInterval = Date().timeIntervalSince1970) -> Bool {
        let marker = supportDir.appendingPathComponent(testSessionMarkerName)
        let fd = Darwin.open(marker.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
        guard fd >= 0 else { return false }
        defer { _ = Darwin.close(fd) }

        var st = stat()
        guard Darwin.fstat(fd, &st) == 0,
              (st.st_mode & S_IFMT) == S_IFREG,
              st.st_size > 0,
              st.st_size <= off_t(maxTestSessionBytes) else {
            return false
        }

        let limit = maxTestSessionBytes + 1
        var buffer = [UInt8](repeating: 0, count: limit)
        var total = 0
        while total < limit {
            let count = buffer.withUnsafeMutableBytes { raw -> Int in
                guard let base = raw.baseAddress else { return -1 }
                return Darwin.read(fd, base.advanced(by: total), limit - total)
            }
            if count > 0 {
                total += count
            } else if count == 0 {
                break
            } else if errno == EINTR {
                continue
            } else {
                return false
            }
        }
        guard total > 0, total <= maxTestSessionBytes,
              let raw = String(data: Data(buffer[0..<total]), encoding: .utf8) else {
            return false
        }
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let expiry = Double(trimmed), expiry.isFinite else { return false }
        return expiry > now && expiry <= now + maxTestSessionWindow
    }

    /// Resolve the effective run origin. Dev-harness builds always record `test`.
    /// Environment (`DESKAGENT_RUN_ORIGIN=test`) and the `test-session` marker can
    /// only downgrade `user` to `test`, never the reverse.
    static func resolveOrigin(
        base: Origin,
        isDevHarness: Bool = isDevHarnessBuild,
        environment: [String: String] = ProcessInfo.processInfo.environment,
        supportDir: URL? = nil,
        now: TimeInterval = Date().timeIntervalSince1970
    ) -> Origin {
        if isDevHarness { return .test }
        if base != .user { return base }
        if environment["DESKAGENT_RUN_ORIGIN"]?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() == "test" {
            return .test
        }
        let dir = supportDir ?? defaultDirectory.deletingLastPathComponent()
        if activeTestSession(supportDir: dir, now: now) {
            return .test
        }
        return .user
    }

    func resolveOrigin(base: Origin) -> Origin {
        lock.lock()
        let current = active?.origin
        lock.unlock()
        if let current { return current }
        return Self.resolveOrigin(base: base, supportDir: directory.deletingLastPathComponent())
    }

    /// Monotonic now, for callers that must stamp an event before acting.
    func now() -> Double { clock() }

    // MARK: - Events

    func startRun(input: String, chars: Int, model: String, text: String? = nil,
                  generation: Int = 0, acceptedAt: Double? = nil,
                  path: String? = nil, driverWarm: Bool? = nil,
                  origin: Origin = .user) {
        let at = acceptedAt ?? clock()
        let id = UUID().uuidString.lowercased()
        let day = Self.dayString()
        let url = directory.appendingPathComponent("\(day)-\(id).jsonl")
        let resolvedOrigin = Self.resolveOrigin(
            base: origin,
            supportDir: directory.deletingLastPathComponent()
        )
        lock.lock()
        if active != nil { lock.unlock(); return }
        let run = ActiveRun(id: id, workerID: workerID, origin: resolvedOrigin, file: url, startAt: at, model: model, generation: generation)
        active = run
        lock.unlock()

        var start: [String: Any] = [
            "event": "run_start", "at": at, "run": id, "input": input,
            "chars": chars, "model": model, "origin": resolvedOrigin.rawValue,
        ]
        if let path { start["path"] = path }
        if let driverWarm { start["driver_warm"] = driverWarm }
        if let rev = Self.bundleSourceRevision { start["source_rev"] = rev }
        if Self.logTextEnabled, let text {
            start["text"] = Self.sanitize(text)
        }
        let newSink = FileSink(url: url)
        lock.lock()
        if active?.id == id { sink = newSink }
        lock.unlock()

        let stateURL = stateFileURL()
        queue.async { [weak self] in
            self?.prepareDirectory()
            newSink.write(Self.encode(run.timed(start)))
            Self.writeStateFile(stateURL, runID: id)
        }
    }

    enum Milestone: String {
        case engineReady = "engine_ready", sceneReady = "scene_ready"
        case commandReady = "command_ready", speechAccepted = "speech_accepted"
        case targetFrontmost = "target_frontmost"
        case commandDispatched = "command_dispatched"
        case changeVerified = "change_verified"
    }

    @discardableResult
    func mark(_ kind: Milestone, id: String? = nil, startedAt: Double? = nil,
              driverWarm: Bool? = nil) -> [String: Any]? {
        var entry: [String: Any] = ["event": kind.rawValue, "at": clock()]
        entry["id"] = id
        entry["started_at"] = startedAt
        if let driverWarm { entry["driver_warm"] = driverWarm }
        return emit { $0.timed(entry) }
    }

    func advanceGeneration(to generation: Int) {
        lock.lock()
        defer { lock.unlock() }
        guard let run = active, let sink, run.generation != generation else { return }
        let entry = run.timed(["event": "interrupt", "at": clock()])
        active?.generation = generation
        queue.async { sink.write(Self.encode(entry)) }
    }

    /// Records the concrete model name the CLI alias resolved to (for example
    /// sonnet -> claude-sonnet-5-5), without changing the alias tracked in the run.
    func modelResolved(alias: String, resolved: String?) {
        let at = clock()
        let currentSink = sink
        guard currentSink != nil else { return }
        var entry: [String: Any] = ["event": "model_resolved", "at": at, "alias": alias]
        if let resolved, !resolved.isEmpty { entry["model"] = resolved }
        queue.async { currentSink?.write(Self.encode(entry)) }
    }

    func modelChanged(_ model: String) {
        let at = clock()
        lock.lock()
        guard var run = active else { lock.unlock(); return }
        let previous = run.model
        if previous == model { lock.unlock(); return }
        run.model = model
        active = run
        let currentSink = sink
        lock.unlock()
        let entry: [String: Any] = [
            "event": "model_change", "at": at, "model": model, "from": previous,
        ]
        queue.async { currentSink?.write(Self.encode(entry)) }
    }

    /// Numeric provider accounting only; never persist the request or scene.
    func usage(_ raw: [String: Any]) {
        let keys = ["input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"]
        var entry: [String: Any] = ["event": "usage", "at": clock()]
        for key in keys {
            if let number = raw[key] as? NSNumber { entry[key] = max(0, number.intValue) }
        }
        guard entry.count > 2 else { return }
        let value = entry
        emit { _ in value }
    }

    func messageSent(chars: Int, text: String? = nil) {
        let at = clock()
        emit { _ in
            var entry: [String: Any] = ["event": "message", "at": at, "chars": chars]
            if Self.logTextEnabled, let text { entry["text"] = Self.sanitize(text) }
            return entry
        }
    }

    /// Called for every assistant event from the CLI. One model reply can
    /// arrive as several assistant events (one per content block) sharing a
    /// message.id; those count as one round trip. An event without an id
    /// counts as its own trip. The first event records "first model output".
    func modelOutput(messageID: String?, toolCalls: Int) {
        let at = clock()
        var first = false
        var newTrip = true
        lock.lock()
        if var run = active {
            if !run.firstOutputLogged {
                run.firstOutputLogged = true
                first = true
            }
            if let messageID, !messageID.isEmpty {
                if run.seenMessageIDs.contains(messageID) {
                    newTrip = false
                } else {
                    run.seenMessageIDs.insert(messageID)
                }
            }
            active = run
        }
        let currentSink = sink
        lock.unlock()
        guard first || newTrip, currentSink != nil else { return }
        queue.async {
            if first {
                currentSink?.write(Self.encode(["event": "first_output", "at": at]))
            }
            if newTrip {
                currentSink?.write(Self.encode(["event": "round_trip", "at": at, "tools": toolCalls]))
            }
        }
    }

    /// Records the first streamed output of the run as "first model output".
    /// Only the first call for a run writes the event.
    func firstOutput() {
        let at = clock()
        var first = false
        lock.lock()
        if var run = active, !run.firstOutputLogged {
            run.firstOutputLogged = true
            first = true
            active = run
        }
        let currentSink = sink
        lock.unlock()
        guard first, let currentSink else { return }
        queue.async {
            currentSink.write(Self.encode(["event": "first_output", "at": at]))
        }
    }

    /// A gate held this tool call for `duration` seconds. Tool name and
    /// duration only: never the arguments or the reason.
    func hookWait(tool: String, duration: Double) {
        let at = clock()
        emit { _ in ["event": "hook_wait", "at": at, "tool": tool, "duration": duration] }
    }

    /// Fixed reason codes allowed in the run log for hook_deny. Anything else
    /// is written as "denied", so free text can never reach the log.
    static let hookDenyCodes: Set<String> = [
        "stopped", "timeout", "gate_error", "denied", "paused", "look_again", "no_target",
        "bad_token", "multi_app", "multi_window", "bad_batch", "bad_tool", "desktop_scope",
        "own_panel", "owner_typing", "panel_keyboard", "not_front", "background_tab",
        "driver_not_ready", "lease_busy", "lease_revoked", "lease_needs_look", "lease_expired",
        "bg_tool_unsupported", "bg_tool_needs_fg", "bg_tool_blocked", "bg_click_bad_arg",
        "bg_missing_target", "bg_read_bad_target", "bg_process_changed", "bg_window_missing",
        "concurrency_disabled",
        "bg_window_pid_mismatch", "bg_window_not_normal", "bg_window_offscreen",
        "bg_overlay_or_modal", "bg_overlay_unknown", "bg_stale_token", "bg_token_mismatch",
        "bg_element_disabled", "bg_element_secure", "bg_no_axpress", "bg_app_unknown",
        "bg_app_unsupported", "bg_app_demoted", "bg_role_unsupported", "bg_doc_changed",
        "bg_target_frontmost", "owner_changed", "split_effect_denied",
    ]

    static let ownerTakeoverEventKinds: Set<String> = [
        "click", "scroll", "key", "system", "secure_input",
    ]

    static let splitDecisionCodes: Set<String> = ["together", "in_order", "single"]
    static let splitReasonCodes: Set<String> = Set(TaskSplitReason.allCases.map(\.rawValue))
    static let splitOutcomeCodes: Set<String> = [
        "verified", "done_unverified", "failed", "stopped", "paused",
        "not_started", "contradictory", "incomplete",
    ]

    /// Content-free CU-27 split telemetry: fixed codes and counts only.
    /// Never logs request text, fact values, app names, or targets.
    func taskSplit(
        decision: String,
        reason: String,
        goalCount: Int,
        outcomeA: String?,
        outcomeB: String?,
        verifiedFacts: Int,
        contradictions: Int,
        joinOutcome: String
    ) {
        let at = clock()
        let safeDecision = Self.splitDecisionCodes.contains(decision) ? decision : "single"
        let safeReason = Self.splitReasonCodes.contains(reason) ? reason : "invalid_json"
        let safeA = outcomeA.flatMap { Self.splitOutcomeCodes.contains($0) ? $0 : "unknown" }
        let safeB = outcomeB.flatMap { Self.splitOutcomeCodes.contains($0) ? $0 : "unknown" }
        let safeJoin = Self.splitOutcomeCodes.contains(joinOutcome) ? joinOutcome : "incomplete"
        let build: (ActiveRun) -> [String: Any] = { run in
            var entry: [String: Any] = [
                "event": "task_split",
                "at": at,
                "decision": safeDecision,
                "reason": safeReason,
                "goals": max(0, goalCount),
                "verified_facts": max(0, verifiedFacts),
                "contradictions": max(0, contradictions),
                "join_outcome": safeJoin,
            ]
            if let safeA { entry["outcome_a"] = safeA }
            if let safeB { entry["outcome_b"] = safeB }
            return run.timed(entry)
        }
        guard emit(build) == nil else { return }
        // No run is open: add the line to the file of the run that just ended.
        lock.lock()
        let ended = lastEnded
        lock.unlock()
        guard let ended else { return }
        let line = Self.encode(build(ended))
        queue.async {
            guard FileManager.default.fileExists(atPath: ended.file.path) else { return }
            let file = FileSink(url: ended.file)
            file.write(line)
            file.close()
        }
    }

    static let taskControlEventCodes: Set<String> = [
        "route_task_a", "route_task_b", "route_focused", "route_asked",
        "route_answered_a", "route_answered_b",
        "route_dropped_escape", "route_dropped_expired",
        "stop_all", "stop_task_a", "stop_task_b",
        "card_shown", "card_answered", "card_declined", "card_expired",
        "card_refused", "card_cancelled",
        "concurrency_blocked", "background_blocked", "concurrency_disabled",
    ]

    static let taskControlReasonCodes: Set<String> = [
        "typed", "voice", "question", "escape", "expired", "ambiguous", "shared_target",
        "no_active_card", "wrong_id", "already_used", "too_soon",
        "click_before_shown", "invalid_binding", "stopped", "paused_by_owner",
        "redirected", "approved", "denied", "foreground_once", "guarded_session",
        "slot_a", "slot_b",
        "driver_sessions_unproven", "background_actions_unproven", "rollback",
        "unknown",
    ]

    /// Content-free CU-28 routing/stop/approval telemetry: fixed codes only.
    /// Never records owner text, app names, or recipients.
    func taskControl(code: String, reason: String? = nil) {
        let at = clock()
        let safeCode = Self.taskControlEventCodes.contains(code) ? code : "unknown"
        let safeReason = reason.map { Self.taskControlReasonCodes.contains($0) ? $0 : "unknown" }
        let build: (ActiveRun) -> [String: Any] = { run in
            var entry: [String: Any] = [
                "event": "task_control",
                "at": at,
                "code": safeCode,
            ]
            if let safeReason { entry["reason"] = safeReason }
            return run.timed(entry)
        }
        guard emit(build) == nil else { return }
        // No run is open: append to the file of the run that just ended so
        // late events (expiry, Stop All, dropped questions) are never lost.
        lock.lock()
        let ended = lastEnded
        lock.unlock()
        guard let ended else { return }
        let line = Self.encode(build(ended))
        queue.async {
            guard FileManager.default.fileExists(atPath: ended.file.path) else { return }
            let file = FileSink(url: ended.file)
            file.write(line)
            file.close()
        }
    }

    static let ownerTakeoverReasonCodes: Set<String> = [
        "owner_window_hit", "owner_process_hit", "owner_browser_window_hit",
        "uncertain_origin", "no_window_for_click", "no_frontmost_process",
        "no_focused_window", "window_list_unavailable", "target_without_window",
        "tap_create_failed", "tap_disabled", "tap_timeout", "permission_lost",
        "secure_input",
    ]

    /// Content-free CU-26 owner takeover event: event kind and fixed reason code
    /// only. Never records app names, window titles, typed characters, or key codes.
    func ownerTakeover(kind: String, reason: String) {
        let at = clock()
        let safeKind = Self.ownerTakeoverEventKinds.contains(kind) ? kind : "unknown"
        let safeReason = Self.ownerTakeoverReasonCodes.contains(reason) ? reason : "unknown"
        emit { run in
            run.timed([
                "event": "owner_takeover",
                "at": at,
                "kind": safeKind,
                "reason": safeReason,
            ])
        }
    }

    static let backgroundEventCodes: Set<String> = [
        "target_came_front", "front_changed", "clipboard_changed",
        "fg_grant_created", "fg_grant_used", "fg_grant_expired",
        "fg_grant_declined", "fg_grant_revoked",
    ]

    /// Content-free CU-23 background-mode event: fixed code only, never app
    /// names, window titles, element labels, or clipboard contents.
    func backgroundEvent(code: String) {
        let at = clock()
        let fixed = Self.backgroundEventCodes.contains(code) ? code : "unknown"
        emit { run in
            run.timed([
                "event": "background_check",
                "at": at,
                "code": fixed,
            ])
        }
    }

    /// Content-free CU-21 action lease event: resource kind, waiting time,
    /// outcome code and epoch only. Never titles, text or app/user names.
    func lease(resource: String, waitMs: Double, code: String, epoch: UInt64) {
        let at = clock()
        emit { run in
            run.timed([
                "event": "lease",
                "at": at,
                "resource": resource,
                "wait_ms": max(0.0, waitMs),
                "code": code,
                "epoch": epoch,
            ])
        }
    }

    /// A gate or a stop denied this tool call after `duration` seconds. Tool
    /// name, duration and a short fixed code only: never the arguments or any
    /// free text.
    func hookDenied(tool: String, duration: Double, reason code: String) {
        let at = clock()
        let fixed = Self.hookDenyCodes.contains(code) ? code : "denied"
        emit { _ in ["event": "hook_deny", "at": at, "tool": tool, "duration": duration, "reason": fixed] }
    }

    /// The front-window check for one acting tool call: tool, validated app
    /// name, whether a window switch was needed and how long the check took.
    /// Never the window title, typed text or URL.
    func frontCheck(tool: String, app: String?, switched: Bool, duration: Double) {
        let at = clock()
        emit { _ in
            ["event": "front_check", "at": at, "tool": tool, "app": app ?? NSNull(),
             "switched": switched, "duration": duration]
        }
    }

    @discardableResult
    func actionStart(id: String?, tool: String, app: String?, gateAt: Double? = nil,
                     exactCommandAt: Double? = nil) -> String {
        let at = clock()
        lock.lock()
        guard var run = active else { lock.unlock(); return "" }
        var key = id ?? ""
        if key.isEmpty {
            run.autoID += 1
            key = "local-\(run.autoID)"
        }
        run.openActions[key] = OpenAction(tool: tool, app: app, at: at, generation: run.generation)
        active = run
        let currentSink = sink
        lock.unlock()
        var entry = run.timed([
            "event": "action_start", "at": at, "id": key, "tool": tool,
            "app": app ?? NSNull(),
        ])
        entry["gate_at"] = gateAt
        entry["exact_command_at"] = exactCommandAt
        queue.async { currentSink?.write(Self.encode(entry)) }
        return key
    }

    func actionEnd(id: String, ok: Bool, errorChars: Int, errorCode: String? = nil) {
        let at = clock()
        lock.lock()
        guard var run = active, let action = run.openActions.removeValue(forKey: id) else {
            lock.unlock()
            return
        }
        active = run
        let currentSink = sink
        lock.unlock()
        var entry = run.timed([
            "event": "action_end", "at": at, "id": id, "tool": action.tool,
            "app": action.app ?? NSNull(), "ok": ok, "error_chars": errorChars,
            "generation": action.generation,
        ])
        if let errorCode { entry["error_code"] = errorCode }
        queue.async { currentSink?.write(Self.encode(entry)) }
    }

    func interrupt(at: Double? = nil) {
        let time = at ?? clock()
        emit { $0.timed(["event": "interrupt", "at": time]) }
    }

    static let stopInputSources: Set<String> = ["draw_engine", "driver", "unknown"]

    /// Content-free CU-22 stop timing event. Records when local revocation
    /// finished (`stop_ack`) separately from the last observed input
    /// (`last_input`) and its source (`draw_engine`, `driver`, or `unknown`).
    /// Never presents `stop_ack` as `last_input` and never logs titles, text, or names.
    func stopAck(at stopAckAt: Double, lastInputAt: Double?, source: String) {
        let safeSource = Self.stopInputSources.contains(source) ? source : "unknown"
        let lastInputValue: Any = lastInputAt ?? NSNull()
        emit { run in
            run.timed([
                "event": "stop_ack",
                "at": stopAckAt,
                "stop_ack": stopAckAt,
                "last_input": lastInputValue,
                "source": safeSource,
            ])
        }
    }

    /// Content-free CU-11 grounding log entry. Never accepts labels, values, or titles.
    func grounding(
        outcome: String,
        code: String,
        candidateCount: Int,
        reobserved: Bool,
        narrowed: Bool,
        durationMs: Double,
        coverageTier: String? = nil,
        elementCount: Int? = nil,
        truncated: Bool? = nil
    ) {
        let time = clock()
        emit { run in
            var entry: [String: Any] = [
                "event": "grounding",
                "at": time,
                "outcome": outcome,
                "code": code,
                "candidate_count": candidateCount,
                "reobserved": reobserved,
                "narrowed": narrowed,
                "duration_ms": max(0.0, durationMs),
            ]
            if let coverageTier { entry["coverage_tier"] = coverageTier }
            if let elementCount { entry["element_count"] = elementCount }
            if let truncated { entry["truncated"] = truncated }
            return run.timed(entry)
        }
    }

    /// Content-free CU-12 visual crop log entry.
    /// Never accepts labels, titles, digests, image bytes, or coordinates.
    func visualCrop(
        outcome: String,
        code: String,
        byteCount: Int,
        pixelWidth: Int,
        pixelHeight: Int,
        maskCount: Int,
        durationMs: Double
    ) {
        let time = clock()
        emit { run in
            run.timed([
                "event": "visual_crop",
                "at": time,
                "outcome": outcome,
                "code": code,
                "byte_count": max(0, byteCount),
                "pixel_width": max(0, pixelWidth),
                "pixel_height": max(0, pixelHeight),
                "mask_count": max(0, maskCount),
                "duration_ms": max(0.0, durationMs),
            ])
        }
    }

    /// Content-free CU-13 step-group log entry.
    /// Never accepts labels, values, titles, tokens, or arguments.
    func stepGroup(
        code: String,
        verifiedSteps: Int,
        stoppedAtStep: Int?,
        effectKnown: Bool,
        planningTurns: Int,
        driverCalls: Int,
        groundingCalls: Int,
        writeCalls: Int,
        durationMs: Double
    ) {
        let time = clock()
        emit { run in
            var entry: [String: Any] = [
                "event": "step_group",
                "at": time,
                "code": code,
                "verified_steps": max(0, verifiedSteps),
                "effect_known": effectKnown,
                "planning_turns": max(0, planningTurns),
                "driver_calls": max(0, driverCalls),
                "grounding_calls": max(0, groundingCalls),
                "write_calls": max(0, writeCalls),
                "duration_ms": max(0.0, durationMs),
            ]
            if let stoppedAtStep { entry["stopped_at_step"] = stoppedAtStep }
            return run.timed(entry)
        }
    }

    /// Content-free CU-14 verification-wait log entry.
    /// Never records labels, values, titles, tokens, or arguments.
    func verifyWait(wakeSource: String, elapsedMs: Double, attempts: Int, ok: Bool) {
        let time = clock()
        emit { run in
            run.timed([
                "event": "verify_wait",
                "at": time,
                "wake_source": wakeSource,
                "elapsed_ms": max(0.0, elapsedMs),
                "attempts": max(0, attempts),
                "ok": ok,
            ])
        }
    }

    /// Content-free CU-16/CU-17 planner telemetry for both CLI and direct API routes.
    /// Never records prompts, screen text, headers, API keys, or tool arguments.
    func plannerAttempt(
        route: String,
        costBasis: String,
        timings: CloudPlannerTimings,
        usage: CloudPlannerUsage,
        outcome: String,
        attempts: Int,
        planningTurn: Int,
        errorKind: String? = nil,
        reservedMicroUSD: Int? = nil,
        settledMicroUSD: Int? = nil,
        unknownMicroUSD: Int? = nil,
        refusalLimit: String? = nil,
        callsInFlight: Int? = nil,
        usageConflict: Bool? = nil
    ) {
        let time = clock()
        emit { run in
            var entry: [String: Any] = [
                "event": "planner_attempt",
                "at": time,
                "route": route,
                "cost_basis": costBasis,
                "outcome": outcome,
                "attempts": max(0, attempts),
                "planning_turn": max(1, planningTurn),
            ]
            for (key, value) in timings.summaryDictionary() {
                entry[key] = value
            }
            for (key, value) in usage.summaryDictionary() {
                entry[key] = value
            }
            if let errorKind { entry["error_kind"] = errorKind }
            if let reservedMicroUSD { entry["reserved_micro_usd"] = max(0, reservedMicroUSD) }
            if let settledMicroUSD { entry["settled_micro_usd"] = max(0, settledMicroUSD) }
            if let unknownMicroUSD { entry["unknown_micro_usd"] = max(0, unknownMicroUSD) }
            if let refusalLimit { entry["refusal_limit"] = refusalLimit }
            if let callsInFlight { entry["calls_in_flight"] = max(0, callsInFlight) }
            if let usageConflict { entry["usage_conflict"] = usageConflict }
            return run.timed(entry)
        }
    }

    /// Content-free CU-18 model escalation event.
    /// Never records prompts, screen text, labels, values, or handoff text.
    func modelEscalation(
        reason: String,
        fromModel: String,
        toModel: String,
        fromRoute: String,
        toRoute: String,
        verifiedSteps: Int,
        remainingSteps: Int,
        turnsBefore: Int,
        turnsAfter: Int,
        timeToSwitchMs: Double
    ) {
        let time = clock()
        emit { run in
            run.timed([
                "event": "model_escalation",
                "at": time,
                "reason": reason,
                "from_model": fromModel,
                "to_model": toModel,
                "from_route": fromRoute,
                "to_route": toRoute,
                "verified_steps": max(0, verifiedSteps),
                "remaining_steps": max(0, remainingSteps),
                "turns_before": max(0, turnsBefore),
                "turns_after": max(0, turnsAfter),
                "time_to_switch_ms": max(0.0, timeToSwitchMs),
            ])
        }
    }

    /// Content-free CU-18 summary emitted at run end when an escalation happened.
    func modelEscalationResult(
        reason: String,
        fromModel: String,
        toModel: String,
        fromRoute: String,
        toRoute: String,
        verifiedSteps: Int,
        remainingSteps: Int,
        turnsBefore: Int,
        turnsAfter: Int,
        timeToSwitchMs: Double,
        outcome: String
    ) {
        let time = clock()
        emit { run in
            run.timed([
                "event": "model_escalation_result",
                "at": time,
                "reason": reason,
                "from_model": fromModel,
                "to_model": toModel,
                "from_route": fromRoute,
                "to_route": toRoute,
                "verified_steps": max(0, verifiedSteps),
                "remaining_steps": max(0, remainingSteps),
                "turns_before": max(0, turnsBefore),
                "turns_after": max(0, turnsAfter),
                "time_to_switch_ms": max(0.0, timeToSwitchMs),
                "outcome": outcome,
            ])
        }
    }

    /// Ends the active run and waits until its file is complete on disk.
    func endRun(outcome: String, ok: Bool, messageChars: Int, message: String? = nil) {
        let at = clock()
        lock.lock()
        guard let run = active else { lock.unlock(); return }
        active = nil
        lastEnded = run
        let currentSink = sink
        sink = nil
        let runID = run.id
        lock.unlock()

        var entry: [String: Any] = [
            "event": "result", "at": at, "ok": ok, "outcome": outcome,
            "message_chars": messageChars, "run": runID,
        ]
        if Self.logTextEnabled, let message { entry["message"] = Self.sanitize(message) }
        let line = Self.encode(run.timed(entry))
        let dir = directory
        let state = stateFileURL()
        queue.async {
            currentSink?.write(line)
            currentSink?.close()
            Self.prune(in: dir)
            try? FileManager.default.removeItem(at: state)
        }
        // The result line and the idle state must be on disk before the run is
        // reported as finished, and before the app quits.
        queue.sync {}
    }

    /// Writes a content-free scene cache telemetry event (outcome, reason,
    /// elapsed ms, work avoided). Never includes window contents or labels.
    func sceneCache(outcome: String, reason: String, durationMs: Double, workAvoided: Int = 0) {
        let time = clock()
        let safeDuration = durationMs.isFinite && durationMs > 0 ? durationMs : 0.0
        emit { run in
            run.timed([
                "event": "cache_event",
                "at": time,
                "tool": "scene_cache",
                "cache_outcome": outcome,
                "reason": reason,
                "duration_ms": safeDuration,
                "work_avoided": max(0, workAvoided),
            ])
        }
    }

    /// Writes a content-free cloud speech lifecycle event (provider, state,
    /// durations, byte count, error code, endpoint delay). Never includes
    /// transcript words, audio bytes, or API keys.
    func recordCloudSpeech(_ fields: [String: Any]) {
        let allowed: Set<String> = [
            "event", "provider", "state", "session_generation",
            "utterance_generation", "byte_count", "duration_ms",
            "error_code", "endpoint_delay_ms",
        ]
        var safe: [String: Any] = ["at": clock()]
        for (key, value) in fields where allowed.contains(key) {
            safe[key] = value
        }
        emit { run in run.timed(safe) }
    }

    /// Waits for queued writes. Call when the app is about to quit.
    func flush() {
        queue.sync {}
    }

    @discardableResult
    private func emit(_ build: (ActiveRun) -> [String: Any]?) -> [String: Any]? {
        lock.lock()
        defer { lock.unlock() }
        guard let run = active, let currentSink = sink, let entry = build(run) else { return nil }
        queue.async { currentSink.write(Self.encode(entry)) }
        return entry
    }

    private func prepareDirectory() {
        var isDir: ObjCBool = false
        if FileManager.default.fileExists(atPath: directory.path, isDirectory: &isDir) {
            if isDir.boolValue { try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: directory.path) }
            return
        }
        try? FileManager.default.createDirectory(
            at: directory, withIntermediateDirectories: true,
            attributes: [.posixPermissions: 0o700])
        try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: directory.path)
    }

    private static func writeStateFile(_ url: URL, runID: String) {
        let now = Date().timeIntervalSince1970
        let text = "{\"pid\":\(getpid()),\"running\":true,"
            + "\"run\":\"\(runID)\",\"updated\":\(now)}\n"
        do {
            try FileManager.default.createDirectory(
                at: url.deletingLastPathComponent(), withIntermediateDirectories: true,
                attributes: [.posixPermissions: 0o700])
            try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: url.deletingLastPathComponent().path)
            try Data(text.utf8).write(to: url, options: .atomic)
            try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
        } catch {
            // A state file failure never breaks a run.
        }
    }

    private static func prune(in directory: URL) {
        let fm = FileManager.default
        guard let names = try? fm.contentsOfDirectory(atPath: directory.path) else { return }
        let files: [(URL, Date, String)] = names.filter { $0.hasSuffix(".jsonl") }.compactMap { name in
            let url = directory.appendingPathComponent(name)
            let date = (try? url.resourceValues(forKeys: [.contentModificationDateKey]))?.contentModificationDate
                ?? (try? url.resourceValues(forKeys: [.creationDateKey]))?.creationDate
                ?? Date.distantPast
            return (url, date, name)
        }
        guard files.count > retentionLimit else { return }
        let sorted = files.sorted {
            if $0.1 != $1.1 { return $0.1 > $1.1 }
            return $0.2 > $1.2
        }
        for extra in sorted.dropFirst(retentionLimit) {
            try? fm.removeItem(at: extra.0)
        }
    }

    private static func encode(_ entry: [String: Any]) -> Data {
        var data = (try? JSONSerialization.data(withJSONObject: entry, options: [.sortedKeys]))
            ?? Data("{\"event\":\"log_error\"}".utf8)
        data.append(0x0A)
        return data
    }

    static var logTextEnabled: Bool {
        ProcessInfo.processInfo.environment["DESKAGENT_LOG_TEXT"] == "1"
    }

    private static func dayString() -> String {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.calendar = Calendar(identifier: .gregorian)
        formatter.timeZone = TimeZone(identifier: "UTC")
        formatter.dateFormat = "yyyy-MM-dd"
        return formatter.string(from: Date())
    }

    // MARK: - Privacy helpers

    /// URLs are reduced to scheme and host, so query strings and paths are
    /// never written to a log.
    static func sanitize(_ text: String) -> String {
        guard let regex = try? NSRegularExpression(pattern: "[A-Za-z][A-Za-z0-9+.-]*://[^\\s\"'<>]+")
        else { return text }
        let ns = text as NSString
        let matches = regex.matches(in: text, range: NSRange(location: 0, length: ns.length))
        guard !matches.isEmpty else { return text }
        var result = text
        for match in matches.reversed() {
            let found = ns.substring(with: match.range)
            let replacement: String
            if let components = URLComponents(string: found), let scheme = components.scheme,
               let host = components.host {
                replacement = "\(scheme)://\(host)"
            } else if let scheme = found.split(separator: ":", maxSplits: 1).first {
                replacement = "\(scheme)://"
            } else {
                replacement = "url"
            }
            if let range = Range(match.range, in: result) {
                result.replaceSubrange(range, with: replacement)
            }
        }
        return result
    }

    private static let appNameLock = NSLock()
    private static var installedNamesCache: [String: String]?

    /// Case-insensitive map of lowercased app name -> canonical app name for
    /// apps installed in the usual places and currently running.
    private static func knownAppNames() -> [String: String] {
        var names: [String: String] = [:]
        let fm = FileManager.default
        let directories = [
            "/Applications", "/System/Applications", "/System/Applications/Utilities",
            "/System/Library/CoreServices", "\(NSHomeDirectory())/Applications",
        ]
        for directory in directories {
            guard let items = try? fm.contentsOfDirectory(atPath: directory) else { continue }
            for item in items where item.hasSuffix(".app") {
                let name = String(item.dropLast(4))
                if !name.isEmpty { names[name.lowercased()] = name }
            }
        }
        for app in NSWorkspace.shared.runningApplications {
            if let name = app.localizedName, !name.isEmpty, names[name.lowercased()] == nil {
                names[name.lowercased()] = name
            }
        }
        return names
    }

    private static func validInstalledApp(_ raw: String) -> String? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, !trimmed.contains("/") || trimmed.hasSuffix(".app") else { return nil }
        var name = (trimmed as NSString).lastPathComponent
        if name.hasSuffix(".app") { name = String(name.dropLast(4)) }
        guard !name.isEmpty else { return nil }
        appNameLock.lock()
        defer { appNameLock.unlock() }
        if installedNamesCache == nil { installedNamesCache = knownAppNames() }
        var table = installedNamesCache ?? [:]
        // Running apps can change during the process lifetime; refresh them.
        for app in NSWorkspace.shared.runningApplications {
            if let running = app.localizedName, !running.isEmpty { table[running.lowercased()] = running }
        }
        installedNamesCache = table
        return table[name.lowercased()]
    }

    private static func runningApp(pid: pid_t) -> String? {
        guard let app = NSRunningApplication(processIdentifier: pid), let name = app.localizedName,
              !name.isEmpty else { return nil }
        return validInstalledApp(name)
    }

    /// A safe app name for an action, or nil. The name comes from model-written
    /// tool input, so it is logged only when it matches a running or installed
    /// app; a window or document title therefore never reaches the log.
    static func appName(tool: String, input: [String: Any]) -> String? {
        if let app = input["app"] as? String {
            return validInstalledApp(app)
        }
        if tool == "launch_app" {
            if let name = input["name"] as? String, let matched = validInstalledApp(name) {
                return matched
            }
            if let bundleID = input["bundle_id"] as? String, !bundleID.isEmpty {
                for app in NSRunningApplication.runningApplications(withBundleIdentifier: bundleID) {
                    if let name = app.localizedName, let matched = validInstalledApp(name) {
                        return matched
                    }
                }
                if let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: bundleID),
                   let matched = validInstalledApp(url.lastPathComponent) {
                    return matched
                }
                return nil
            }
        }
        if let pid = input["pid"] as? Int {
            return runningApp(pid: pid_t(pid))
        }
        if let number = input["pid"] as? NSNumber {
            return runningApp(pid: pid_t(number.intValue))
        }
        return nil
    }

    // MARK: - Last-run report

    static func latestRunFile(in directory: URL) -> URL? {
        let fm = FileManager.default
        guard let names = try? fm.contentsOfDirectory(atPath: directory.path) else { return nil }
        let files: [(URL, Date, String)] = names.filter { $0.hasSuffix(".jsonl") }.compactMap { name in
            let url = directory.appendingPathComponent(name)
            guard (try? url.resourceValues(forKeys: [.isRegularFileKey]))?.isRegularFile != false else {
                return nil
            }
            let date = (try? url.resourceValues(forKeys: [.contentModificationDateKey]))?.contentModificationDate
                ?? Date.distantPast
            return (url, date, name)
        }
        return files.sorted {
            if $0.1 != $1.1 { return $0.1 > $1.1 }
            return $0.2 > $1.2
        }.first?.0
    }

    static func summarize(file url: URL) -> Summary? {
        guard let content = try? String(contentsOf: url, encoding: .utf8) else { return nil }
        var events: [[String: Any]] = []
        for line in content.split(whereSeparator: \.isNewline) {
            guard let data = line.data(using: .utf8),
                  let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
            else { continue }
            events.append(object)
        }
        guard !events.isEmpty else { return nil }
        func at(_ event: [String: Any]) -> Double? { (event["at"] as? NSNumber)?.doubleValue }
        let timed = events.compactMap(at)
        let startEvent = events.first { $0["event"] as? String == "run_start" }
        let t0 = startEvent.flatMap(at) ?? timed.first ?? 0
        let maxAt = timed.max() ?? t0
        let total = max(0, maxAt - t0)

        struct RawAction {
            let id: String
            let tool: String
            let app: String?
            let start: Double
            var end: Double?
        }
        var actions: [RawAction] = []
        var indexByID: [String: Int] = [:]
        var roundTrips = 0
        var sawRoundTrip = false
        var sawFirstOutput = false
        var outcome: String?
        for event in events.sorted(by: { (at($0) ?? t0) < (at($1) ?? t0) }) {
            let kind = event["event"] as? String ?? ""
            let time = at(event) ?? t0
            switch kind {
            case "action_start":
                let id = event["id"] as? String ?? "step-\(actions.count)"
                let action = RawAction(
                    id: id, tool: event["tool"] as? String ?? "unknown",
                    app: event["app"] as? String, start: time, end: nil)
                indexByID[id] = actions.count
                actions.append(action)
            case "action_end":
                if let id = event["id"] as? String, let index = indexByID[id] {
                    actions[index].end = time
                }
            case "round_trip":
                sawRoundTrip = true
                roundTrips += 1
            case "first_output":
                sawFirstOutput = true
            case "result":
                outcome = event["outcome"] as? String
            default:
                break
            }
        }

        if !sawRoundTrip && sawFirstOutput { roundTrips = 1 }
        let startOffset = actions.map { max(0, $0.start - t0) }
        let sortedOrder = actions.indices.sorted {
            if startOffset[$0] != startOffset[$1] { return startOffset[$0] < startOffset[$1] }
            return $0 < $1
        }
        var steps: [Step] = []
        var intervals: [(Double, Double)] = []
        for (position, index) in sortedOrder.enumerated() {
            let action = actions[index]
            let start = min(max(0, action.start - t0), total)
            let rawEnd = (action.end ?? maxAt) - t0
            let end = min(max(start, min(rawEnd, total)), total)
            steps.append(Step(index: position + 1, tool: action.tool, app: action.app,
                              start: start, duration: max(0, end - start)))
            intervals.append((start, end))
        }
        let merged = intervals.sorted { $0.0 < $1.0 }.reduce(into: [(Double, Double)]()) { acc, item in
            if let last = acc.last, item.0 <= last.1 {
                acc[acc.count - 1].1 = max(last.1, item.1)
            } else {
                acc.append(item)
            }
        }
        let actionTime = min(total, merged.reduce(0) { $0 + ($1.1 - $1.0) })
        let modelTime = max(0, total - actionTime)
        let firstAction = steps.map(\.start).min()
        let runID = startEvent?["run"] as? String
            ?? url.deletingPathExtension().lastPathComponent
        return Summary(
            file: url.lastPathComponent, runID: runID, outcome: outcome, total: total,
            firstAction: firstAction, steps: steps, modelTime: modelTime,
            actionTime: actionTime, roundTrips: roundTrips)
    }

    static func table(for summary: Summary) -> String {
        var lines: [String] = []
        lines.append("Last run: \(summary.file)")
        lines.append("Outcome: \(summary.outcome ?? "unknown")")
        lines.append(String(format: "Total: %.3f s", summary.total))
        if let first = summary.firstAction {
            lines.append(String(format: "Time to first action: %.3f s", first))
        } else {
            lines.append("Time to first action: none")
        }
        if summary.steps.isEmpty {
            lines.append("Steps: none")
        } else {
            lines.append("Steps:")
            let toolWidth = max(4, summary.steps.map(\.tool.count).max() ?? 4)
            let appWidth = max(3, summary.steps.map { $0.app?.count ?? 1 }.max() ?? 3)
            lines.append("  #  " + "Tool".padding(toLength: toolWidth, withPad: " ", startingAt: 0)
                + "  " + "App".padding(toLength: appWidth, withPad: " ", startingAt: 0)
                + "  Start     Duration")
            for step in summary.steps {
                let number = String(step.index).padding(toLength: 2, withPad: " ", startingAt: 0)
                let tool = step.tool.padding(toLength: toolWidth, withPad: " ", startingAt: 0)
                let app = (step.app ?? "-").padding(toLength: appWidth, withPad: " ", startingAt: 0)
                lines.append(String(format: "  %@  %@  %@  %.3f s  %.3f s",
                                    number, tool, app, step.start, step.duration))
            }
        }
        let total = summary.total > 0 ? summary.total : 1
        let modelShare = summary.total > 0 ? summary.modelTime / total * 100 : 0
        let actionShare = summary.total > 0 ? summary.actionTime / total * 100 : 0
        lines.append(String(format: "Model time: %.3f s (%.1f%%)", summary.modelTime, modelShare))
        lines.append(String(format: "Action time: %.3f s (%.1f%%)", summary.actionTime, actionShare))
        lines.append("Model round trips: \(summary.roundTrips)")
        return lines.joined(separator: "\n")
    }

    static func lastRunTable(in directory: URL = RunLog.defaultDirectory) -> String {
        guard let file = latestRunFile(in: directory), let summary = summarize(file: file) else {
            return "No runs recorded."
        }
        return table(for: summary)
    }

    static func printLastRun() {
        print(lastRunTable(in: RunLog.defaultDirectory))
    }
}

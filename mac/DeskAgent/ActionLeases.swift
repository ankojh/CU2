import Foundation

// MARK: - Resource keys and requirements

/// Process lifetime identity for an application target.
/// Pairing `pid` with `processStartNs` ensures a reused pid after an app quits
/// and relaunches is treated as a distinct application.
struct LeaseAppKey: Hashable, Equatable {
    let pid: pid_t
    /// Process launch time in nanoseconds (0 only when single-worker mode skips
    /// the syscall because no other worker can exist).
    let processStartNs: Int
}

/// Target metadata recorded on a lease grant.
struct LeaseTargetSpec: Equatable {
    let app: LeaseAppKey
    let windowID: Int?
    let documentRevision: Int64?
    /// Human-readable app name used solely for plain denial messages.
    /// Never written to `RunLog`.
    let displayName: String?

    init(
        app: LeaseAppKey,
        windowID: Int? = nil,
        documentRevision: Int64? = nil,
        displayName: String? = nil
    ) {
        self.app = app
        self.windowID = windowID
        self.documentRevision = documentRevision
        self.displayName = displayName
    }
}

/// Fixed resource kind written to `RunLog` (never free text, titles, or names).
enum LeaseResourceKind: String, Equatable {
    case none
    case target
    case host
    case targetAndHost = "target_and_host"
    case hostUnknownTarget = "host_unknown_target"
    case all
}

/// Mode controlling whether target actions also require the exclusive host lease.
enum LeaseMode: Equatable {
    /// Today's visible path: every mutating action brings a window forward and
    /// therefore requires both the target lease and the host lease.
    case foreground
    /// Reserved for CU-23 non-activating background actions: target lease only.
    /// Not enabled in production by CU-21.
    case backgroundTargetOnly
}

/// All resources one action needs. Requested all-or-none.
struct LeaseRequirement: Equatable {
    /// Exclusive lock for the whole Mac: foreground, keyboard, clipboard,
    /// real pointer, drag, drawing, and app open/raise.
    let needsHost: Bool
    /// Applications locked by `(pid, processStartNs)`.
    let targets: [LeaseTargetSpec]
    /// True when a target cannot be resolved or the tool is unknown; conflicts
    /// with every other worker's active or waiting non-read request.
    let conflictsWithAll: Bool
    /// Fixed resource label for logs.
    let kind: LeaseResourceKind
    /// Optional label used only in the plain denial message (never logged).
    let displayLabel: String?

    static let read = LeaseRequirement(
        needsHost: false,
        targets: [],
        conflictsWithAll: false,
        kind: .none,
        displayLabel: nil
    )

    static func hostOnly(displayLabel: String? = nil) -> LeaseRequirement {
        LeaseRequirement(
            needsHost: true,
            targets: [],
            conflictsWithAll: false,
            kind: .host,
            displayLabel: displayLabel
        )
    }

    static func unknownAll(displayLabel: String? = nil) -> LeaseRequirement {
        LeaseRequirement(
            needsHost: true,
            targets: [],
            conflictsWithAll: true,
            kind: .all,
            displayLabel: displayLabel
        )
    }

    var requiresLease: Bool {
        needsHost || !targets.isEmpty || conflictsWithAll
    }

    func covers(_ other: LeaseRequirement) -> Bool {
        if other.conflictsWithAll && !conflictsWithAll { return false }
        if other.needsHost && !needsHost { return false }
        if !other.targets.isEmpty {
            let heldApps = Set(targets.map(\.app))
            if other.targets.contains(where: { !heldApps.contains($0.app) }) {
                return false
            }
        }
        return true
    }

    func merging(_ other: LeaseRequirement) -> LeaseRequirement {
        var seenApps = Set<LeaseAppKey>()
        var mergedTargets: [LeaseTargetSpec] = []
        for spec in targets + other.targets {
            if seenApps.insert(spec.app).inserted {
                mergedTargets.append(spec)
            }
        }
        let mergedHost = needsHost || other.needsHost
        let mergedAll = conflictsWithAll || other.conflictsWithAll
        let kind: LeaseResourceKind
        if mergedAll {
            kind = .all
        } else if mergedHost && !mergedTargets.isEmpty {
            kind = .targetAndHost
        } else if mergedHost {
            kind = .host
        } else if !mergedTargets.isEmpty {
            kind = .target
        } else {
            kind = .none
        }
        let label = displayLabel ?? other.displayLabel ?? mergedTargets.compactMap(\.displayName).first
        return LeaseRequirement(
            needsHost: mergedHost,
            targets: mergedTargets,
            conflictsWithAll: mergedAll,
            kind: kind,
            displayLabel: label
        )
    }
}

// MARK: - Classification table (single source of truth)

enum ActionLeaseToolClass: Equatable {
    /// Pure reads: no lease, overlap freely.
    case read
    /// Visible app/window mutations: target + host in foreground (target-only in future CU-23).
    case targetAction
    /// Opening or raising an app: host lease, plus target when known.
    case appOpenOrRaise
    /// Host-wide effects without a required app target (clipboard, cursor appearance).
    case hostOnly
    /// Multi-step batch: read if all steps are reads/checks, else host + every named target.
    case batch
    /// Unknown or unsupported tool: conflicts with everything.
    case unknown
}

/// Pure, system-call-free classifier mapping tools and arguments to lease requirements.
/// Callers inject target lookup so this file has no AppKit or window-server dependency.
enum ActionLeaseClassifier {
    struct TargetLookup {
        var processStartNs: (pid_t) -> Int
        var displayNameForPid: (pid_t) -> String?
        var snapshotTarget: (String) -> (pid: pid_t, windowID: Int)?
        var browserTarget: (String) -> (pid: pid_t, windowID: Int)?
        var runningAppPid: (String) -> (pid: pid_t, name: String)?
        var documentRevision: ((LeaseAppKey, Int?) -> Int64?)?

        static let passthrough = TargetLookup(
            processStartNs: { _ in 0 },
            displayNameForPid: { _ in nil },
            snapshotTarget: { _ in nil },
            browserTarget: { _ in nil },
            runningAppPid: { _ in nil },
            documentRevision: nil
        )
    }

    /// Keep in sync with `PromptAgent.readOnlyTools` plus `zoom` and `verify_state`.
    static let readTools: Set<String> = [
        "list_windows", "list_apps", "get_window_state", "get_desktop_state", "get_browser_state",
        "list_sessions", "get_session", "get_cursor_position", "get_screen_size", "get_config",
        "check_permissions", "get_recording_state", "get_agent_cursor_state", "health_report",
        "get_guide", "zoom", "verify_state",
    ]

    static let targetActionTools: Set<String> = [
        "click", "double_click", "right_click", "type_text", "set_value", "press_key", "hotkey",
        "scroll", "drag", "invoke_menu", "draw", "set_window_frame",
        "browser_click", "browser_type", "browser_navigate", "browser_select", "browser_pointer",
        "browser_prepare", "browser_dialog", "browser_download", "browser_set_input_files",
        "browser_motion_policy",
    ]

    static let appOpenOrRaiseTools: Set<String> = [
        "launch_app", "bring_to_front",
    ]

    static let hostOnlyTools: Set<String> = [
        "clipboard_write", "move_cursor",
        "set_agent_cursor_enabled", "set_agent_cursor_motion", "set_agent_cursor_theme",
        "start_session", "end_session",
    ]

    static let batchReadTools: Set<String> = ["get_window_state", "zoom"]
    static let batchHostOnlyTools: Set<String> = ["move_cursor"]
    private static let checkKeys: Set<String> = ["wait_for", "expect", "timeout_ms"]

    static func shortTool(_ raw: String) -> String {
        raw.replacingOccurrences(of: "mcp__cua__", with: "")
            .replacingOccurrences(of: "mcp__desk__", with: "")
    }

    /// Single classification table for every tool.
    static func toolClass(for rawTool: String, arguments: [String: Any]) -> ActionLeaseToolClass {
        let tool = shortTool(rawTool)
        if tool.isEmpty { return .unknown }
        if tool == "browser_dialog", (arguments["action"] as? String) == "inspect" {
            return .read
        }
        if readTools.contains(tool) { return .read }
        if tool == "run_steps" { return .batch }
        if appOpenOrRaiseTools.contains(tool) { return .appOpenOrRaise }
        if targetActionTools.contains(tool) { return .targetAction }
        if hostOnlyTools.contains(tool) { return .hostOnly }
        return .unknown
    }

    /// Computes the full all-or-none lease requirement for one tool call.
    static func requirement(
        tool rawTool: String,
        arguments: [String: Any],
        mode: LeaseMode = .foreground,
        lookup: TargetLookup = .passthrough
    ) -> LeaseRequirement {
        let tool = shortTool(rawTool)
        let cls = toolClass(for: tool, arguments: arguments)
        let needsHostForTarget = (mode == .foreground)

        switch cls {
        case .read:
            return .read

        case .hostOnly:
            return .hostOnly()

        case .unknown:
            return .unknownAll()

        case .appOpenOrRaise:
            if let spec = resolveSingleTarget(tool: tool, arguments: arguments, lookup: lookup) {
                return LeaseRequirement(
                    needsHost: true,
                    targets: [spec],
                    conflictsWithAll: false,
                    kind: .targetAndHost,
                    displayLabel: spec.displayName
                )
            }
            let appName = (arguments["name"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            return .hostOnly(displayLabel: (appName?.isEmpty == false) ? appName : nil)

        case .targetAction:
            if tool == "browser_prepare", intValue(arguments["pid"]) == nil {
                return LeaseRequirement(
                    needsHost: true,
                    targets: [],
                    conflictsWithAll: true,
                    kind: .hostUnknownTarget,
                    displayLabel: nil
                )
            }
            if let spec = resolveSingleTarget(tool: tool, arguments: arguments, lookup: lookup) {
                return LeaseRequirement(
                    needsHost: needsHostForTarget,
                    targets: [spec],
                    conflictsWithAll: false,
                    kind: needsHostForTarget ? .targetAndHost : .target,
                    displayLabel: spec.displayName
                )
            }
            return LeaseRequirement(
                needsHost: true,
                targets: [],
                conflictsWithAll: true,
                kind: .hostUnknownTarget,
                displayLabel: nil
            )

        case .batch:
            return batchRequirement(arguments: arguments, mode: mode, lookup: lookup)
        }
    }

    /// Requirement for a typed fast-path target (instant command, step group, standalone draw).
    static func requirement(
        pid: pid_t,
        windowID: Int?,
        processStartNs: Int,
        displayName: String? = nil,
        mode: LeaseMode = .foreground,
        documentRevision: Int64? = nil
    ) -> LeaseRequirement {
        let app = LeaseAppKey(pid: pid, processStartNs: processStartNs)
        let spec = LeaseTargetSpec(
            app: app,
            windowID: windowID,
            documentRevision: documentRevision,
            displayName: displayName
        )
        let needsHost = (mode == .foreground)
        return LeaseRequirement(
            needsHost: needsHost,
            targets: [spec],
            conflictsWithAll: false,
            kind: needsHost ? .targetAndHost : .target,
            displayLabel: displayName
        )
    }

    private static func batchRequirement(
        arguments: [String: Any],
        mode: LeaseMode,
        lookup: TargetLookup
    ) -> LeaseRequirement {
        guard let rawSteps = arguments["steps"] as? [Any], !rawSteps.isEmpty else {
            return .unknownAll()
        }
        let topPid = intValue(arguments["pid"])
        let topWindow = intValue(arguments["window_id"])
        let topApp = arguments["app"] as? String

        var resolvedTargets: [LeaseTargetSpec] = []
        var seenApps = Set<LeaseAppKey>()
        var hasActing = false
        var hasHostOnly = false
        var hasUnresolved = false
        let needsHostForTarget = (mode == .foreground)

        for entry in rawSteps {
            guard let step = entry as? [String: Any] else {
                return .unknownAll()
            }
            guard let parsed = parseStep(step) else {
                return .unknownAll()
            }
            guard let stepTool = parsed.tool else {
                // check-only step (wait_for / expect / timeout_ms)
                continue
            }
            if batchReadTools.contains(stepTool) || readTools.contains(stepTool) {
                continue
            }
            if batchHostOnlyTools.contains(stepTool) {
                hasHostOnly = true
                hasActing = true
                continue
            }
            let stepCls = toolClass(for: stepTool, arguments: parsed.args)
            switch stepCls {
            case .read:
                continue
            case .hostOnly:
                hasHostOnly = true
                hasActing = true
            case .unknown, .batch:
                hasActing = true
                hasUnresolved = true
            case .targetAction, .appOpenOrRaise:
                hasActing = true
                var effective = parsed.args
                let hasIdentity = effective["pid"] != nil || effective["window_id"] != nil
                    || effective["element_token"] != nil || effective["target_id"] != nil
                    || effective["app"] != nil || effective["target"] != nil
                if !hasIdentity {
                    if let topPid { effective["pid"] = topPid }
                    if let topWindow { effective["window_id"] = topWindow }
                    if let topApp { effective["app"] = topApp }
                } else {
                    if effective["pid"] == nil, effective["window_id"] != nil, let topPid {
                        effective["pid"] = topPid
                    }
                }
                if let spec = resolveSingleTarget(tool: stepTool, arguments: effective, lookup: lookup) {
                    if seenApps.insert(spec.app).inserted {
                        resolvedTargets.append(spec)
                    }
                } else {
                    hasUnresolved = true
                }
            }
        }

        if !hasActing { return .read }
        let needsHost = needsHostForTarget || hasHostOnly || hasUnresolved
        let kind: LeaseResourceKind
        if hasUnresolved {
            kind = .all
        } else if needsHost && !resolvedTargets.isEmpty {
            kind = .targetAndHost
        } else if needsHost {
            kind = .host
        } else {
            kind = .target
        }
        return LeaseRequirement(
            needsHost: needsHost,
            targets: resolvedTargets,
            conflictsWithAll: hasUnresolved,
            kind: kind,
            displayLabel: resolvedTargets.compactMap(\.displayName).first
        )
    }

    private static func parseStep(_ step: [String: Any]) -> (tool: String?, args: [String: Any])? {
        if let rawTool = step["tool"] {
            guard let name = rawTool as? String, !name.isEmpty else { return nil }
            let tool = shortTool(name)
            if let explicit = step["args"] {
                guard let dict = explicit as? [String: Any] else { return nil }
                return (tool, dict)
            }
            var rest = step
            for key in ["tool", "args", "wait_for", "expect", "timeout_ms"] {
                rest.removeValue(forKey: key)
            }
            return (tool, rest)
        }
        var keyedTools: [(String, [String: Any])] = []
        var otherKeys: [String] = []
        for (key, value) in step where !checkKeys.contains(key) {
            if let dict = value as? [String: Any] {
                keyedTools.append((key, dict))
            } else {
                otherKeys.append(key)
            }
        }
        if !otherKeys.isEmpty || keyedTools.count > 1 { return nil }
        if let first = keyedTools.first {
            return (shortTool(first.0), first.1)
        }
        if step["wait_for"] != nil || step["expect"] != nil {
            return (nil, [:])
        }
        return nil
    }

    /// The app one call names, or nil when it cannot be told.
    static func resolveSingleTarget(
        tool: String,
        arguments: [String: Any],
        lookup: TargetLookup
    ) -> LeaseTargetSpec? {
        let targetObj = arguments["target"] as? [String: Any]
        if (arguments["scope"] as? String) == "desktop"
            || (targetObj?["kind"] as? String) == "desktop" {
            return nil
        }

        let pidArg = intValue(arguments["pid"]) ?? intValue(targetObj?["pid"])
        let widArg = intValue(arguments["window_id"]) ?? intValue(targetObj?["window_id"])

        var resolvedPid: pid_t?
        var resolvedWid: Int?
        var resolvedName: String?

        if let pidArg, pidArg > 0 {
            resolvedPid = pid_t(pidArg)
            resolvedWid = widArg
        } else if let token = arguments["element_token"] as? String,
                  let target = lookup.snapshotTarget(token) {
            resolvedPid = target.pid
            resolvedWid = widArg ?? target.windowID
        } else if tool.hasPrefix("browser_") || tool == "get_browser_state",
                  let targetID = arguments["target_id"] as? String,
                  let target = lookup.browserTarget(targetID) {
            resolvedPid = target.pid
            resolvedWid = widArg ?? target.windowID
        } else if let appQuery = (arguments["app"] as? String) ?? (arguments["name"] as? String),
                  !appQuery.isEmpty,
                  let found = lookup.runningAppPid(appQuery) {
            resolvedPid = found.pid
            resolvedWid = widArg
            resolvedName = found.name
        }

        guard let pid = resolvedPid, pid > 0 else { return nil }
        let startNs = lookup.processStartNs(pid)
        let app = LeaseAppKey(pid: pid, processStartNs: startNs)
        let name = resolvedName ?? lookup.displayNameForPid(pid)
        let docRev = lookup.documentRevision?(app, resolvedWid)
        return LeaseTargetSpec(
            app: app,
            windowID: resolvedWid,
            documentRevision: docRev,
            displayName: name
        )
    }

    private static func intValue(_ value: Any?) -> Int? {
        guard let value else { return nil }
        if let i = value as? Int { return i }
        if let n = value as? NSNumber {
            if CFGetTypeID(n) == CFBooleanGetTypeID() { return nil }
            let d = n.doubleValue
            return d.isFinite ? Int(d) : nil
        }
        if let s = value as? String { return Int(s) }
        return nil
    }
}

// MARK: - Handles, outcomes, events

enum LeaseEndOutcome: String, Equatable {
    case normal
    case refused
    case stopped
    case paused
    case engineLost = "engine_lost"
    case workerDropped = "worker_dropped"
    case driverReset = "driver_reset"
    case windowClosed = "window_closed"
    case appQuit = "app_quit"
    case timedOut = "timed_out"
    case unknown

    /// True when the action may have had a partial or unknown effect on the app
    /// so another worker must take a fresh look before acting there.
    var requiresFreshLook: Bool {
        switch self {
        case .normal, .refused, .windowClosed, .appQuit:
            return false
        case .stopped, .paused, .engineLost, .workerDropped, .driverReset, .timedOut, .unknown:
            return true
        }
    }

    /// Fixed log code for ending a lease.
    var logCode: String {
        switch self {
        case .normal: return "released"
        case .refused: return "released_refused"
        case .stopped: return "revoked_stopped"
        case .paused: return "revoked_paused"
        case .engineLost: return "revoked_engine_lost"
        case .workerDropped: return "revoked_worker_dropped"
        case .driverReset: return "revoked_driver_reset"
        case .windowClosed: return "revoked_window_closed"
        case .appQuit: return "revoked_app_quit"
        case .timedOut: return "revoked_timed_out"
        case .unknown: return "released_unknown"
        }
    }
}

/// Returned when a lease is granted. `epoch` is strictly monotonic and never reused.
struct ActionLeaseHandle: Equatable {
    let epoch: UInt64
    let workerID: String
    let holderID: String
    let requirement: LeaseRequirement
    let acquiredAt: TimeInterval
    let expiresAt: TimeInterval
}

enum LeaseAcquireResult: Equatable {
    /// Pure read: no lease taken, overlaps freely.
    case noLeaseNeeded
    /// Lease granted immediately (or shared with the same worker's active lease).
    case granted(ActionLeaseHandle, shared: Bool, waitDuration: TimeInterval)
    /// Request queued in FIFO order; wait up to `suggestedDelay` seconds (or until `onWaitOutcome`).
    case wait(suggestedDelay: TimeInterval, busyLabel: String?, reason: String)
    /// Denied because wait deadline expired or upgrading would risk deadlock.
    case denied(reason: String, code: String, busyLabel: String?)
    /// Denied because another worker left this app with an unknown/interrupted outcome.
    case needsFreshLook(reason: String, code: String, busyLabel: String?)
}

enum LeaseWaitOutcome: Equatable {
    case granted(ActionLeaseHandle, waitDuration: TimeInterval)
    case denied(reason: String, code: String)
    case needsFreshLook(reason: String, code: String)
    case cancelled(reason: String, code: String)
}

struct LeaseRevocation: Equatable {
    let epoch: UInt64
    let workerID: String
    let holderID: String
    let kind: LeaseResourceKind
    let outcome: LeaseEndOutcome
}

/// Content-free event emitted by `ActionLeases` for logging.
/// Never carries titles, typed text, or app names.
struct LeaseLogEvent: Equatable {
    let workerID: String
    let resource: LeaseResourceKind
    let waitMs: Double
    let code: String
    let epoch: UInt64
}

// MARK: - The lease table (main thread only, pure logic, no clocks/syscalls)

final class ActionLeases {
    /// Safety limit, longer than any single action may run: a CLI tool call is
    /// given up after 90 s (`MCP_TOOL_TIMEOUT`) and a drawing lasts at most 60 s.
    static let defaultMaxHoldDuration: TimeInterval = 120.0
    static let defaultWaitPollInterval: TimeInterval = 0.04

    /// Callback invoked when a lease ends abnormally (stop, crash, quit, close, timeout).
    /// Always called after the table state has been updated.
    var onRevoked: ((LeaseRevocation) -> Void)?
    /// Callback invoked when a queued waiter transitions (granted, needs fresh look,
    /// timed out, or cancelled). Always called after the table state has been updated.
    var onWaitOutcome: ((_ holderID: String, _ workerID: String, _ outcome: LeaseWaitOutcome) -> Void)?
    /// Callback for content-free lease telemetry.
    var onLogEvent: ((LeaseLogEvent) -> Void)?

    var maxHoldDuration: TimeInterval
    /// Off with one worker: there is nobody else whose unknown result could matter.
    var tracksUnknownOutcomes = true

    private struct ActiveLease {
        let handle: ActionLeaseHandle
    }

    private struct WaitEntry {
        let sequence: UInt64
        let workerID: String
        let holderID: String
        let requirement: LeaseRequirement
        let enqueuedAt: TimeInterval
        let deadline: TimeInterval
        let holdDuration: TimeInterval?
    }

    private struct DirtyMark {
        let seq: UInt64
        let causingWorkerID: String
        let displayLabel: String?
        let isDriverRestart: Bool
        let isOwnerInput: Bool

        init(
            seq: UInt64,
            causingWorkerID: String,
            displayLabel: String?,
            isDriverRestart: Bool,
            isOwnerInput: Bool = false
        ) {
            self.seq = seq
            self.causingWorkerID = causingWorkerID
            self.displayLabel = displayLabel
            self.isDriverRestart = isDriverRestart
            self.isOwnerInput = isOwnerInput
        }
    }

    private var activeByEpoch: [UInt64: ActiveLease] = [:]
    private var waiters: [WaitEntry] = []
    private var nextEpoch: UInt64 = 0
    private var nextWaitSequence: UInt64 = 0
    private var dirtySequence: UInt64 = 0

    /// Per-app abnormal-outcome marks so another worker must read before mutating.
    private var dirtyApps: [LeaseAppKey: DirtyMark] = [:]
    private var dirtyAll: DirtyMark?
    private var workerObservedApps: [String: [LeaseAppKey: UInt64]] = [:]
    private var workerObservedAll: [String: UInt64] = [:]
    /// Newest look of any kind, enough for actions that name no app.
    private var workerObservedAny: [String: UInt64] = [:]

    init(maxHoldDuration: TimeInterval = ActionLeases.defaultMaxHoldDuration) {
        self.maxHoldDuration = max(0.01, maxHoldDuration)
    }

    // MARK: - Introspection (tests and diagnostics)

    var activeCount: Int { activeByEpoch.count }
    var waiterCount: Int { waiters.count }
    var currentEpochCounter: UInt64 { nextEpoch }

    func activeHandles() -> [ActionLeaseHandle] {
        activeByEpoch.values.map(\.handle).sorted { $0.epoch < $1.epoch }
    }

    func activeHandles(forWorker workerID: String) -> [ActionLeaseHandle] {
        activeByEpoch.values.map(\.handle).filter { $0.workerID == workerID }.sorted { $0.epoch < $1.epoch }
    }

    func isWaiting(holderID: String) -> Bool {
        waiters.contains { $0.holderID == holderID }
    }

    /// True if no waiting request could legally run right now.
    /// Useful for invariants in randomized interleaving tests.
    func hasRunnableWaiter() -> Bool {
        var blocked: [WaitEntry] = []
        for entry in waiters {
            if needsFreshLook(workerID: entry.workerID, requirement: entry.requirement) != nil {
                return true
            }
            let conflictsActive = activeByEpoch.values.contains {
                $0.handle.workerID != entry.workerID && Self.conflicts($0.handle.requirement, entry.requirement)
            }
            if conflictsActive {
                blocked.append(entry)
                continue
            }
            let conflictsAhead = blocked.contains {
                $0.workerID != entry.workerID && Self.conflicts($0.requirement, entry.requirement)
            }
            if conflictsAhead {
                blocked.append(entry)
                continue
            }
            return true
        }
        return false
    }

    // MARK: - Plain messages

    static func busyReason(for label: String?) -> String {
        let name = normalizedLabel(label)
        return "Another task is using \(name). Look again before you try this."
    }

    static func freshLookReason(for label: String?) -> String {
        let name = normalizedLabel(label)
        return "Another task stopped or had an unknown result in \(name). Look again before you try this."
    }

    static let driverRestartLookReason =
        "Computer control restarted after the other task stopped. Look again before you try this."

    static func ownerFreshLookReason(for label: String?) -> String {
        let name = normalizedLabel(label)
        return "You used \(name) while this task was paused. Look again before you try this."
    }

    static let ownerAllFreshLookReason =
        "DeskAgent could not tell which window you used while this task was paused. Look again before you try this."

    static func lostLeaseReason() -> String {
        "The window lease changed before this action could run. Look again before you try this."
    }

    private static func normalizedLabel(_ label: String?) -> String {
        guard let raw = label?.trimmingCharacters(in: .whitespacesAndNewlines),
              !raw.isEmpty, raw.count <= 48,
              !raw.contains("\n"), !raw.contains("\r") else {
            return "the keyboard and screen"
        }
        return raw
    }

    // MARK: - Conflict predicate

    static func conflicts(_ lhs: LeaseRequirement, _ rhs: LeaseRequirement) -> Bool {
        if !lhs.requiresLease || !rhs.requiresLease { return false }
        if lhs.conflictsWithAll || rhs.conflictsWithAll { return true }
        if lhs.needsHost && rhs.needsHost { return true }
        if !lhs.targets.isEmpty && !rhs.targets.isEmpty {
            let leftApps = Set(lhs.targets.map(\.app))
            if rhs.targets.contains(where: { leftApps.contains($0.app) }) {
                return true
            }
        }
        return false
    }

    // MARK: - Acquisition (all-or-none, FIFO fair)

    func request(
        workerID: String,
        holderID: String,
        requirement: LeaseRequirement,
        now: TimeInterval,
        deadline: TimeInterval? = nil,
        holdDuration: TimeInterval? = nil
    ) -> LeaseAcquireResult {
        var revocations: [LeaseRevocation] = []
        var waitNotifications: [(String, String, LeaseWaitOutcome)] = []
        var logs: [LeaseLogEvent] = []

        expireStaleLocked(now: now, revocations: &revocations, logs: &logs)
        drainWaitersLocked(now: now, waitNotifications: &waitNotifications, logs: &logs)

        let result: LeaseAcquireResult
        if !requirement.requiresLease {
            result = .noLeaseNeeded
        } else if let dirty = needsFreshLook(workerID: workerID, requirement: requirement) {
            removeWaiterLocked(holderID: holderID)
            let reason = dirty.reason
            logs.append(LeaseLogEvent(
                workerID: workerID, resource: requirement.kind,
                waitMs: 0, code: "denied_needs_look", epoch: 0
            ))
            result = .needsFreshLook(reason: reason, code: "lease_needs_look", busyLabel: dirty.label)
        } else if let existing = activeByEpoch.values.first(where: {
            $0.handle.workerID == workerID && $0.handle.holderID == holderID
        }) {
            // Idempotent re-request for an already-held holder whose resources cover this call.
            if existing.handle.requirement.covers(requirement) {
                result = .granted(existing.handle, shared: true, waitDuration: 0)
            } else {
                logs.append(LeaseLogEvent(
                    workerID: workerID, resource: requirement.kind,
                    waitMs: 0, code: "denied_busy", epoch: existing.handle.epoch
                ))
                result = .denied(
                    reason: Self.busyReason(for: requirement.displayLabel),
                    code: "lease_busy",
                    busyLabel: requirement.displayLabel
                )
            }
        } else if workerCovers(workerID: workerID, requirement: requirement) {
            // Two parallel calls of the same worker share the worker's already-held resources.
            let handle = mintLeaseLocked(
                workerID: workerID, holderID: holderID, requirement: requirement,
                now: now, holdDuration: holdDuration
            )
            removeWaiterLocked(holderID: holderID)
            logs.append(LeaseLogEvent(
                workerID: workerID, resource: requirement.kind,
                waitMs: 0, code: "shared", epoch: handle.epoch
            ))
            result = .granted(handle, shared: true, waitDuration: 0)
        } else {
            let existingWaitIndex = waiters.firstIndex(where: { $0.holderID == holderID && $0.workerID == workerID })
            let position = existingWaitIndex ?? waiters.count
            let activeConflict = firstActiveConflict(workerID: workerID, requirement: requirement)
            let aheadConflict = firstAheadConflict(workerID: workerID, requirement: requirement, beforeIndex: position)

            if activeConflict == nil && aheadConflict == nil {
                var waitDuration: TimeInterval = 0
                if let idx = existingWaitIndex {
                    waitDuration = max(0, now - waiters[idx].enqueuedAt)
                    waiters.remove(at: idx)
                }
                let handle = mintLeaseLocked(
                    workerID: workerID, holderID: holderID, requirement: requirement,
                    now: now, holdDuration: holdDuration
                )
                logs.append(LeaseLogEvent(
                    workerID: workerID, resource: requirement.kind,
                    waitMs: waitDuration * 1000.0,
                    code: waitDuration > 0 ? "waited" : "acquired",
                    epoch: handle.epoch
                ))
                result = .granted(handle, shared: false, waitDuration: waitDuration)
            } else {
                let busyLabel = activeConflict?.displayLabel ?? aheadConflict?.displayLabel
                let reason = Self.busyReason(for: busyLabel)
                let holdsOther = activeByEpoch.values.contains { $0.handle.workerID == workerID }
                if holdsOther && existingWaitIndex == nil {
                    // Never hold one resource while waiting for another (deadlock impossible).
                    logs.append(LeaseLogEvent(
                        workerID: workerID, resource: requirement.kind,
                        waitMs: 0, code: "denied_busy", epoch: 0
                    ))
                    result = .denied(reason: reason, code: "lease_busy", busyLabel: busyLabel)
                } else {
                    let effectiveDeadline = deadline ?? (now + Self.defaultWaitPollInterval)
                    if now >= effectiveDeadline {
                        let waited = existingWaitIndex.map { max(0, now - waiters[$0].enqueuedAt) } ?? 0
                        if let idx = existingWaitIndex { waiters.remove(at: idx) }
                        logs.append(LeaseLogEvent(
                            workerID: workerID, resource: requirement.kind,
                            waitMs: waited * 1000.0, code: "denied_busy", epoch: 0
                        ))
                        result = .denied(reason: reason, code: "lease_busy", busyLabel: busyLabel)
                    } else {
                        if existingWaitIndex == nil {
                            nextWaitSequence += 1
                            waiters.append(WaitEntry(
                                sequence: nextWaitSequence,
                                workerID: workerID,
                                holderID: holderID,
                                requirement: requirement,
                                enqueuedAt: now,
                                deadline: effectiveDeadline,
                                holdDuration: holdDuration
                            ))
                        }
                        let remaining = max(0, effectiveDeadline - now)
                        let delay = min(Self.defaultWaitPollInterval, remaining)
                        result = .wait(suggestedDelay: delay, busyLabel: busyLabel, reason: reason)
                    }
                }
            }
        }

        deliver(revocations: revocations, waitNotifications: waitNotifications, logs: logs)
        return result
    }

    // MARK: - Last check before input

    enum ValidationFailure: Equatable {
        case staleEpoch
        case wrongOwner
        case expired
        case appQuit
        case windowClosed
    }

    /// Verifies the lease still has the exact same epoch, owner, process start time,
    /// and window. Pass `processStartNs` / `windowExists` only when checking live
    /// system state; pass `nil` in single-worker mode for zero extra syscalls.
    func validate(
        _ handle: ActionLeaseHandle,
        expectedWorkerID: String,
        now: TimeInterval,
        processStartNs: ((pid_t) -> Int)? = nil,
        windowExists: ((pid_t, Int) -> Bool)? = nil
    ) -> ValidationFailure? {
        guard let active = activeByEpoch[handle.epoch] else { return .staleEpoch }
        let live = active.handle
        guard live.epoch == handle.epoch,
              live.workerID == expectedWorkerID,
              live.holderID == handle.holderID else {
            return .wrongOwner
        }
        if now >= live.expiresAt {
            revoke(epoch: handle.epoch, outcome: .timedOut, now: now)
            return .expired
        }
        if let processStartNs {
            for target in live.requirement.targets where target.app.processStartNs > 0 {
                let currentStart = processStartNs(target.app.pid)
                if currentStart <= 0 || currentStart != target.app.processStartNs {
                    revokeApp(target.app, outcome: .appQuit, now: now)
                    return .appQuit
                }
            }
        }
        if let windowExists {
            for target in live.requirement.targets {
                guard let wid = target.windowID else { continue }
                if !windowExists(target.app.pid, wid) {
                    revokeWindow(app: target.app, windowID: wid, outcome: .windowClosed, now: now)
                    return .windowClosed
                }
            }
        }
        return nil
    }

    // MARK: - Release and revocation

    /// The holder ends its own lease. Releasing twice or with an old epoch is a safe no-op.
    /// The holder already knows, so `onRevoked` is not called for it.
    @discardableResult
    func release(epoch: UInt64, outcome: LeaseEndOutcome = .normal, now: TimeInterval) -> Bool {
        end(epoch: epoch, outcome: outcome, now: now, tellHolder: false)
    }

    private func end(epoch: UInt64, outcome: LeaseEndOutcome, now: TimeInterval, tellHolder: Bool) -> Bool {
        var revocations: [LeaseRevocation] = []
        var waitNotifications: [(String, String, LeaseWaitOutcome)] = []
        var logs: [LeaseLogEvent] = []

        expireStaleLocked(now: now, revocations: &revocations, logs: &logs)

        guard let removed = activeByEpoch.removeValue(forKey: epoch) else {
            drainWaitersLocked(now: now, waitNotifications: &waitNotifications, logs: &logs)
            deliver(revocations: revocations, waitNotifications: waitNotifications, logs: logs)
            return false
        }
        let handle = removed.handle
        if outcome.requiresFreshLook {
            markDirtyLocked(handle: handle)
        }
        logs.append(LeaseLogEvent(
            workerID: handle.workerID,
            resource: handle.requirement.kind,
            waitMs: 0,
            code: outcome.logCode,
            epoch: handle.epoch
        ))
        if tellHolder {
            revocations.append(LeaseRevocation(
                epoch: handle.epoch,
                workerID: handle.workerID,
                holderID: handle.holderID,
                kind: handle.requirement.kind,
                outcome: outcome
            ))
        }
        drainWaitersLocked(now: now, waitNotifications: &waitNotifications, logs: &logs)
        deliver(revocations: revocations, waitNotifications: waitNotifications, logs: logs)
        return true
    }

    /// Revokes one lease by epoch (always emits a revocation event if it was active).
    @discardableResult
    func revoke(epoch: UInt64, outcome: LeaseEndOutcome, now: TimeInterval) -> Bool {
        end(epoch: epoch, outcome: outcome, now: now, tellHolder: true)
    }

    /// Removes a waiting request without granting it, then lets unblocked waiters proceed.
    @discardableResult
    func cancelWaiter(holderID: String, reason: String = "Stopped.", code: String = "stopped", now: TimeInterval) -> Bool {
        var waitNotifications: [(String, String, LeaseWaitOutcome)] = []
        var revocations: [LeaseRevocation] = []
        var logs: [LeaseLogEvent] = []
        expireStaleLocked(now: now, revocations: &revocations, logs: &logs)
        let removed = removeWaiterLocked(holderID: holderID)
        if let removed {
            waitNotifications.append((removed.holderID, removed.workerID, .cancelled(reason: reason, code: code)))
        }
        drainWaitersLocked(now: now, waitNotifications: &waitNotifications, logs: &logs)
        deliver(revocations: revocations, waitNotifications: waitNotifications, logs: logs)
        return removed != nil
    }

    /// Revokes every active lease and cancels every waiting request owned by `workerID`.
    @discardableResult
    func revokeWorker(_ workerID: String, outcome: LeaseEndOutcome, now: TimeInterval) -> Int {
        var revocations: [LeaseRevocation] = []
        var waitNotifications: [(String, String, LeaseWaitOutcome)] = []
        var logs: [LeaseLogEvent] = []

        let matchingActive = activeByEpoch.values.filter { $0.handle.workerID == workerID }
            .sorted { $0.handle.epoch < $1.handle.epoch }
        for entry in matchingActive {
            let h = entry.handle
            activeByEpoch.removeValue(forKey: h.epoch)
            if outcome.requiresFreshLook {
                markDirtyLocked(handle: h)
            }
            logs.append(LeaseLogEvent(
                workerID: h.workerID, resource: h.requirement.kind,
                waitMs: 0, code: outcome.logCode, epoch: h.epoch
            ))
            revocations.append(LeaseRevocation(
                epoch: h.epoch, workerID: h.workerID, holderID: h.holderID,
                kind: h.requirement.kind, outcome: outcome
            ))
        }

        let matchingWaiters = waiters.filter { $0.workerID == workerID }
        waiters.removeAll { $0.workerID == workerID }
        for entry in matchingWaiters {
            waitNotifications.append((entry.holderID, entry.workerID, .cancelled(
                reason: outcome == .paused ? "Paused." : "Stopped.",
                code: outcome == .paused ? "paused" : "stopped"
            )))
        }

        if outcome == .workerDropped {
            workerObservedApps.removeValue(forKey: workerID)
            workerObservedAll.removeValue(forKey: workerID)
            workerObservedAny.removeValue(forKey: workerID)
        }

        drainWaitersLocked(now: now, waitNotifications: &waitNotifications, logs: &logs)
        deliver(revocations: revocations, waitNotifications: waitNotifications, logs: logs)
        return matchingActive.count + matchingWaiters.count
    }

    /// Revokes every active lease and cancels every waiter targeting `app`.
    @discardableResult
    func revokeApp(_ app: LeaseAppKey, outcome: LeaseEndOutcome = .appQuit, now: TimeInterval) -> Int {
        var revocations: [LeaseRevocation] = []
        var waitNotifications: [(String, String, LeaseWaitOutcome)] = []
        var logs: [LeaseLogEvent] = []

        let matchingActive = activeByEpoch.values.filter { entry in
            entry.handle.requirement.targets.contains { $0.app == app }
        }.sorted { $0.handle.epoch < $1.handle.epoch }

        for entry in matchingActive {
            let h = entry.handle
            activeByEpoch.removeValue(forKey: h.epoch)
            if outcome.requiresFreshLook { markDirtyLocked(handle: h) }
            logs.append(LeaseLogEvent(
                workerID: h.workerID, resource: h.requirement.kind,
                waitMs: 0, code: outcome.logCode, epoch: h.epoch
            ))
            revocations.append(LeaseRevocation(
                epoch: h.epoch, workerID: h.workerID, holderID: h.holderID,
                kind: h.requirement.kind, outcome: outcome
            ))
        }

        let matchingWaiters = waiters.filter { entry in
            entry.requirement.targets.contains { $0.app == app }
        }
        waiters.removeAll { entry in
            entry.requirement.targets.contains { $0.app == app }
        }
        for entry in matchingWaiters {
            waitNotifications.append((entry.holderID, entry.workerID, .cancelled(
                reason: Self.lostLeaseReason(),
                code: "lease_revoked"
            )))
        }

        if outcome == .appQuit {
            dirtyApps.removeValue(forKey: app)
            for key in Array(workerObservedApps.keys) {
                workerObservedApps[key]?.removeValue(forKey: app)
            }
        }

        drainWaitersLocked(now: now, waitNotifications: &waitNotifications, logs: &logs)
        deliver(revocations: revocations, waitNotifications: waitNotifications, logs: logs)
        return matchingActive.count + matchingWaiters.count
    }

    /// Revokes every active lease and cancels every waiter bound to `(app, windowID)`.
    @discardableResult
    func revokeWindow(
        app: LeaseAppKey,
        windowID: Int,
        outcome: LeaseEndOutcome = .windowClosed,
        now: TimeInterval
    ) -> Int {
        var revocations: [LeaseRevocation] = []
        var waitNotifications: [(String, String, LeaseWaitOutcome)] = []
        var logs: [LeaseLogEvent] = []

        let matches: (LeaseRequirement) -> Bool = { req in
            req.targets.contains { $0.app == app && $0.windowID == windowID }
        }

        let matchingActive = activeByEpoch.values.filter { matches($0.handle.requirement) }
            .sorted { $0.handle.epoch < $1.handle.epoch }
        for entry in matchingActive {
            let h = entry.handle
            activeByEpoch.removeValue(forKey: h.epoch)
            if outcome.requiresFreshLook { markDirtyLocked(handle: h) }
            logs.append(LeaseLogEvent(
                workerID: h.workerID, resource: h.requirement.kind,
                waitMs: 0, code: outcome.logCode, epoch: h.epoch
            ))
            revocations.append(LeaseRevocation(
                epoch: h.epoch, workerID: h.workerID, holderID: h.holderID,
                kind: h.requirement.kind, outcome: outcome
            ))
        }

        let matchingWaiters = waiters.filter { matches($0.requirement) }
        waiters.removeAll { matches($0.requirement) }
        for entry in matchingWaiters {
            waitNotifications.append((entry.holderID, entry.workerID, .cancelled(
                reason: Self.lostLeaseReason(),
                code: "lease_revoked"
            )))
        }

        drainWaitersLocked(now: now, waitNotifications: &waitNotifications, logs: &logs)
        deliver(revocations: revocations, waitNotifications: waitNotifications, logs: logs)
        return matchingActive.count + matchingWaiters.count
    }

    /// Revokes all active leases and cancels all waiters (e.g. driver reset, global Stop, shutdown).
    @discardableResult
    func revokeAll(outcome: LeaseEndOutcome, now: TimeInterval) -> Int {
        var revocations: [LeaseRevocation] = []
        var waitNotifications: [(String, String, LeaseWaitOutcome)] = []
        var logs: [LeaseLogEvent] = []

        let allActive = activeByEpoch.values.sorted { $0.handle.epoch < $1.handle.epoch }
        activeByEpoch.removeAll()
        for entry in allActive {
            let h = entry.handle
            if outcome.requiresFreshLook { markDirtyLocked(handle: h) }
            logs.append(LeaseLogEvent(
                workerID: h.workerID, resource: h.requirement.kind,
                waitMs: 0, code: outcome.logCode, epoch: h.epoch
            ))
            revocations.append(LeaseRevocation(
                epoch: h.epoch, workerID: h.workerID, holderID: h.holderID,
                kind: h.requirement.kind, outcome: outcome
            ))
        }

        let allWaiters = waiters
        waiters.removeAll()
        for entry in allWaiters {
            waitNotifications.append((entry.holderID, entry.workerID, .cancelled(
                reason: outcome == .paused ? "Paused." : "Stopped.",
                code: outcome == .paused ? "paused" : "stopped"
            )))
        }

        deliver(revocations: revocations, waitNotifications: waitNotifications, logs: logs)
        return allActive.count + allWaiters.count
    }

    /// Expires any lease past its hold time limit and any waiter past its deadline.
    @discardableResult
    func expireStale(now: TimeInterval) -> Int {
        var revocations: [LeaseRevocation] = []
        var waitNotifications: [(String, String, LeaseWaitOutcome)] = []
        var logs: [LeaseLogEvent] = []

        expireStaleLocked(now: now, revocations: &revocations, logs: &logs)
        drainWaitersLocked(now: now, waitNotifications: &waitNotifications, logs: &logs)
        deliver(revocations: revocations, waitNotifications: waitNotifications, logs: logs)
        return revocations.count + waitNotifications.count
    }

    /// Position in the order of abnormal ends. Take it when a read starts, so a read
    /// that began before another task broke off does not count as a fresh look.
    var lookMark: UInt64 { dirtySequence }

    /// Records that `workerID` completed a read that started at `mark` (default: now).
    /// With an app, it clears that app's abnormal-outcome requirement for this worker.
    /// Without one (`list_windows`), it only clears it for actions that name no app.
    func noteFreshLook(workerID: String, app: LeaseAppKey?, mark: UInt64? = nil) {
        let mark = mark ?? dirtySequence
        workerObservedAny[workerID] = max(mark, workerObservedAny[workerID] ?? 0)
        guard let app else { return }
        workerObservedApps[workerID, default: [:]][app] = max(mark, workerObservedApps[workerID]?[app] ?? 0)
    }

    /// Records a completed read of the whole desktop (`get_desktop_state`).
    func noteFreshLookAll(workerID: String, mark: UInt64? = nil) {
        let mark = mark ?? dirtySequence
        workerObservedAny[workerID] = max(mark, workerObservedAny[workerID] ?? 0)
        workerObservedAll[workerID] = max(mark, workerObservedAll[workerID] ?? 0)
    }

    /// Clears all dirty marks (used after explicit full reconciliation).
    func clearDirtyMarks() {
        dirtyApps.removeAll()
        dirtyAll = nil
        workerObservedApps.removeAll()
        workerObservedAll.removeAll()
        workerObservedAny.removeAll()
    }

    /// Records that the shared driver restarted so every worker other than
    /// `excludingWorkerID` must take a fresh look before its next acting call,
    /// whatever application it is in. No-op with one worker.
    func markDriverRestart(excludingWorkerID: String?) {
        guard tracksUnknownOutcomes else { return }
        dirtySequence += 1
        dirtyAll = DirtyMark(
            seq: dirtySequence,
            causingWorkerID: excludingWorkerID ?? "",
            displayLabel: nil,
            isDriverRestart: true
        )
    }

    /// Records that the owner touched `app` while multi-worker monitoring was active,
    /// so every worker — including the paused worker itself — must take a fresh look
    /// before acting there. No-op with one worker.
    func markOwnerInput(app: LeaseAppKey, displayLabel: String?) {
        guard tracksUnknownOutcomes else { return }
        dirtySequence += 1
        dirtyApps[app] = DirtyMark(
            seq: dirtySequence,
            causingWorkerID: "",
            displayLabel: displayLabel,
            isDriverRestart: false,
            isOwnerInput: true
        )
    }

    /// Records an ambiguous owner takeover (or tap/permission loss) requiring every
    /// worker to take a fresh look before acting again. No-op with one worker.
    func markOwnerInputAll() {
        guard tracksUnknownOutcomes else { return }
        dirtySequence += 1
        dirtyAll = DirtyMark(
            seq: dirtySequence,
            causingWorkerID: "",
            displayLabel: nil,
            isDriverRestart: false,
            isOwnerInput: true
        )
    }

    /// True while `workerID` still owes a fresh look after a shared driver restart.
    func needsRestartLook(workerID: String) -> Bool {
        guard let allDirty = dirtyAll,
              allDirty.isDriverRestart,
              allDirty.causingWorkerID != workerID else {
            return false
        }
        return (workerObservedAll[workerID] ?? 0) < allDirty.seq
            && (workerObservedAny[workerID] ?? 0) < allDirty.seq
    }

    // MARK: - Internal helpers

    private func mintLeaseLocked(
        workerID: String,
        holderID: String,
        requirement: LeaseRequirement,
        now: TimeInterval,
        holdDuration: TimeInterval?
    ) -> ActionLeaseHandle {
        nextEpoch += 1
        let duration = max(0.01, holdDuration ?? maxHoldDuration)
        let handle = ActionLeaseHandle(
            epoch: nextEpoch,
            workerID: workerID,
            holderID: holderID,
            requirement: requirement,
            acquiredAt: now,
            expiresAt: now + duration
        )
        activeByEpoch[handle.epoch] = ActiveLease(handle: handle)
        return handle
    }

    private func workerCovers(workerID: String, requirement: LeaseRequirement) -> Bool {
        let held = activeByEpoch.values.filter { $0.handle.workerID == workerID }
        guard !held.isEmpty else { return false }
        var union = LeaseRequirement.read
        for entry in held {
            union = union.merging(entry.handle.requirement)
        }
        return union.covers(requirement)
    }

    private func firstActiveConflict(workerID: String, requirement: LeaseRequirement) -> LeaseRequirement? {
        for entry in activeByEpoch.values.sorted(by: { $0.handle.epoch < $1.handle.epoch }) {
            guard entry.handle.workerID != workerID else { continue }
            if Self.conflicts(entry.handle.requirement, requirement) {
                return entry.handle.requirement
            }
        }
        return nil
    }

    private func firstAheadConflict(workerID: String, requirement: LeaseRequirement, beforeIndex: Int) -> LeaseRequirement? {
        let upper = min(beforeIndex, waiters.count)
        guard upper > 0 else { return nil }
        for index in 0..<upper {
            let entry = waiters[index]
            guard entry.workerID != workerID else { continue }
            if Self.conflicts(entry.requirement, requirement) {
                return entry.requirement
            }
        }
        return nil
    }

    private func markDirtyLocked(handle: ActionLeaseHandle) {
        guard tracksUnknownOutcomes else { return }
        dirtySequence += 1
        let seq = dirtySequence
        let mark = DirtyMark(
            seq: seq,
            causingWorkerID: handle.workerID,
            displayLabel: handle.requirement.displayLabel,
            isDriverRestart: false
        )
        if handle.requirement.conflictsWithAll || (handle.requirement.needsHost && handle.requirement.targets.isEmpty) {
            dirtyAll = mark
        }
        for spec in handle.requirement.targets {
            dirtyApps[spec.app] = DirtyMark(
                seq: seq,
                causingWorkerID: handle.workerID,
                displayLabel: spec.displayName ?? handle.requirement.displayLabel,
                isDriverRestart: false
            )
        }
    }

    private func needsFreshLook(workerID: String, requirement: LeaseRequirement) -> (label: String, reason: String)? {
        guard requirement.requiresLease, dirtyAll != nil || !dirtyApps.isEmpty else { return nil }
        let observedAll = workerObservedAll[workerID] ?? 0
        let observed = workerObservedApps[workerID] ?? [:]
        if let allDirty = dirtyAll, allDirty.causingWorkerID != workerID, observedAll < allDirty.seq {
            // A look at the app this action names is enough; with no app, any look is.
            let seen = requirement.targets.isEmpty
                ? (workerObservedAny[workerID] ?? 0) >= allDirty.seq
                : requirement.targets.allSatisfy { (observed[$0.app] ?? 0) >= allDirty.seq }
            if !seen {
                let reason: String
                if allDirty.isOwnerInput {
                    reason = Self.ownerAllFreshLookReason
                } else if allDirty.isDriverRestart {
                    reason = Self.driverRestartLookReason
                } else {
                    reason = Self.freshLookReason(for: allDirty.displayLabel)
                }
                return (allDirty.displayLabel ?? "", reason)
            }
        }
        for target in requirement.targets {
            if let mark = dirtyApps[target.app],
               mark.causingWorkerID != workerID,
               observedAll < mark.seq,
               (observed[target.app] ?? 0) < mark.seq {
                let label = mark.displayLabel ?? target.displayName ?? ""
                let reason = mark.isOwnerInput
                    ? Self.ownerFreshLookReason(for: label)
                    : Self.freshLookReason(for: label)
                return (label, reason)
            }
        }
        if requirement.conflictsWithAll {
            for (app, mark) in dirtyApps where mark.causingWorkerID != workerID {
                if observedAll < mark.seq && (observed[app] ?? 0) < mark.seq {
                    let label = mark.displayLabel ?? ""
                    return (label, Self.freshLookReason(for: label))
                }
            }
        }
        return nil
    }

    @discardableResult
    private func removeWaiterLocked(holderID: String) -> WaitEntry? {
        guard let idx = waiters.firstIndex(where: { $0.holderID == holderID }) else { return nil }
        return waiters.remove(at: idx)
    }

    private func expireStaleLocked(
        now: TimeInterval,
        revocations: inout [LeaseRevocation],
        logs: inout [LeaseLogEvent]
    ) {
        let expired = activeByEpoch.values.filter { $0.handle.expiresAt <= now }
            .sorted { $0.handle.epoch < $1.handle.epoch }
        for entry in expired {
            let h = entry.handle
            activeByEpoch.removeValue(forKey: h.epoch)
            markDirtyLocked(handle: h)
            logs.append(LeaseLogEvent(
                workerID: h.workerID, resource: h.requirement.kind,
                waitMs: 0, code: LeaseEndOutcome.timedOut.logCode, epoch: h.epoch
            ))
            revocations.append(LeaseRevocation(
                epoch: h.epoch, workerID: h.workerID, holderID: h.holderID,
                kind: h.requirement.kind, outcome: .timedOut
            ))
        }
    }

    private func drainWaitersLocked(
        now: TimeInterval,
        waitNotifications: inout [(String, String, LeaseWaitOutcome)],
        logs: inout [LeaseLogEvent]
    ) {
        guard !waiters.isEmpty else { return }
        var remaining: [WaitEntry] = []
        var blocked: [WaitEntry] = []
        for entry in waiters {
            if now >= entry.deadline {
                let busy = firstActiveConflict(workerID: entry.workerID, requirement: entry.requirement)?.displayLabel
                    ?? blocked.first(where: { $0.workerID != entry.workerID && Self.conflicts($0.requirement, entry.requirement) })?.requirement.displayLabel
                let waited = max(0, now - entry.enqueuedAt)
                logs.append(LeaseLogEvent(
                    workerID: entry.workerID, resource: entry.requirement.kind,
                    waitMs: waited * 1000.0, code: "denied_busy", epoch: 0
                ))
                waitNotifications.append((entry.holderID, entry.workerID, .denied(
                    reason: Self.busyReason(for: busy),
                    code: "lease_busy"
                )))
                continue
            }
            if let dirty = needsFreshLook(workerID: entry.workerID, requirement: entry.requirement) {
                let waited = max(0, now - entry.enqueuedAt)
                logs.append(LeaseLogEvent(
                    workerID: entry.workerID, resource: entry.requirement.kind,
                    waitMs: waited * 1000.0, code: "denied_needs_look", epoch: 0
                ))
                waitNotifications.append((entry.holderID, entry.workerID, .needsFreshLook(
                    reason: dirty.reason,
                    code: "lease_needs_look"
                )))
                continue
            }
            let conflictsActive = activeByEpoch.values.contains {
                $0.handle.workerID != entry.workerID && Self.conflicts($0.handle.requirement, entry.requirement)
            }
            let conflictsAhead = blocked.contains {
                $0.workerID != entry.workerID && Self.conflicts($0.requirement, entry.requirement)
            }
            if conflictsActive || conflictsAhead {
                blocked.append(entry)
                remaining.append(entry)
                continue
            }
            let waited = max(0, now - entry.enqueuedAt)
            let handle = mintLeaseLocked(
                workerID: entry.workerID, holderID: entry.holderID,
                requirement: entry.requirement, now: now, holdDuration: entry.holdDuration
            )
            logs.append(LeaseLogEvent(
                workerID: entry.workerID, resource: entry.requirement.kind,
                waitMs: waited * 1000.0, code: "waited", epoch: handle.epoch
            ))
            waitNotifications.append((entry.holderID, entry.workerID, .granted(handle, waitDuration: waited)))
        }
        waiters = remaining
    }

    private func deliver(
        revocations: [LeaseRevocation],
        waitNotifications: [(String, String, LeaseWaitOutcome)],
        logs: [LeaseLogEvent]
    ) {
        if let onLogEvent {
            for event in logs { onLogEvent(event) }
        }
        if let onRevoked {
            for rev in revocations { onRevoked(rev) }
        }
        if let onWaitOutcome {
            for (holderID, workerID, outcome) in waitNotifications {
                onWaitOutcome(holderID, workerID, outcome)
            }
        }
    }
}

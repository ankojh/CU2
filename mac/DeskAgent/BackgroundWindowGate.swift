import AppKit
import ApplicationServices
import CoreGraphics
import Foundation

// MARK: - Action mode & capability

/// Fixed per worker for the length of a run.
/// Production always runs in `.foreground`.
enum WorkerActionMode: String, Equatable {
    case foreground
    case background
}

/// One proven `(bundleID, role, action)` triple that may run without raising its window.
struct ProvenBackgroundAction: Hashable, Equatable {
    let bundleID: String
    let role: String
    let action: String

    init(bundleID: String, role: String, action: String) {
        self.bundleID = bundleID.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        self.role = ControlGroundingNormalizer.normalizeRole(role)
        self.action = action.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    }
}

/// Capability proving which background actions the real driver can perform
/// without raising windows or changing focus/clipboard.
///
/// Production holds NO instance (`TaskCoordinator.backgroundActionSupport == nil`)
/// because CU-04 has not proven background driver behaviour. No setting,
/// environment variable, or default may enable it; only test harnesses supply one.
protocol BackgroundActionSupport: AnyObject {
    func hasProvenActions(forBundleID bundleID: String) -> Bool
    func isProven(bundleID: String, role: String, action: String) -> Bool
}

/// Fail-closed fallback used only if a background worker is somehow constructed
/// without a coordinator capability. Never allows any background action.
final class NeverProvenBackgroundSupport: BackgroundActionSupport {
    func hasProvenActions(forBundleID bundleID: String) -> Bool { false }
    func isProven(bundleID: String, role: String, action: String) -> Bool { false }
}

// MARK: - One-use foreground transition

/// Plain description shown in the panel when a background worker needs one
/// action to run in the foreground.
struct BackgroundForegroundRequest: Equatable {
    let workerID: String
    let runID: Int
    let pid: pid_t
    let processStartNs: Int
    let windowID: Int
    let appLabel: String
    let tool: String
    let reasonCode: String
    let why: String
    let promptLine: String
    fileprivate let argumentsDigest: String?
    fileprivate let normalizedArguments: [String: Any]

    /// Read-only access to the normalized argument digest for approval-card binding.
    var bindingDigest: String? { argumentsDigest }

    static func == (lhs: BackgroundForegroundRequest, rhs: BackgroundForegroundRequest) -> Bool {
        lhs.workerID == rhs.workerID
            && lhs.runID == rhs.runID
            && lhs.pid == rhs.pid
            && lhs.processStartNs == rhs.processStartNs
            && lhs.windowID == rhs.windowID
            && lhs.appLabel == rhs.appLabel
            && lhs.tool == rhs.tool
            && lhs.reasonCode == rhs.reasonCode
            && lhs.why == rhs.why
            && lhs.promptLine == rhs.promptLine
            && lhs.argumentsDigest == rhs.argumentsDigest
    }
}

/// A one-use grant allowing exactly one matching action to run through the
/// ordinary `FrontWindowGate` and `PanelClickGate` with a foreground lease.
struct BackgroundForegroundGrant: Equatable {
    let workerID: String
    let runID: Int
    let pid: pid_t
    let processStartNs: Int
    let windowID: Int
    let appLabel: String
    let tool: String
    let argumentsDigest: String?
    let expiresAt: TimeInterval
    /// Reserved while an async gate check or `.wait` retry is in flight for the
    /// exact same tool call, so a second call cannot consume it concurrently.
    var reservedToolUseID: String?
    var reservedStartedAt: TimeInterval?
}

// MARK: - Gate

/// Distinct non-activating policy for background workers (CU-23).
/// Main-thread only. Runs beside `FrontWindowGate` without modifying it.
final class BackgroundWindowGate: ActionGate, ActionEndObserving, FrontWindowObserving {
    // MARK: Three-group CLI tool lists

    /// Group 1 (allowed): always permitted by the background CLI process and gate.
    static let allowedTools: Set<String> = [
        "list_windows",
        "list_apps",
        "get_window_state",
        "click",
    ]

    /// CLI `--allowedTools` value for a background worker process.
    static let cliAllowedTools: [String] = [
        "mcp__cua__list_windows",
        "mcp__cua__list_apps",
        "mcp__cua__get_window_state",
        "mcp__cua__click",
    ]

    /// Group 2 (grant-eligible): window tools that `FrontWindowGate` checks by
    /// `pid` + `window_id` and that are not in `blockedTools`.
    /// Offered in NEITHER `--allowedTools` NOR `--disallowedTools` for the
    /// background CLI process; our PreToolUse hook sees them and refuses them
    /// without a matching one-use grant. If the hook were missing, `-p` mode
    /// refuses them itself because nobody can answer a permission prompt.
    static let grantEligibleTools: Set<String> = [
        "double_click", "right_click", "type_text", "set_value", "press_key",
        "hotkey", "scroll", "drag", "invoke_menu", "run_steps",
    ]

    /// Group 3 (disallowed): explicitly added to `--disallowedTools` alongside
    /// `PromptAgent.blockedTools`. Never granted.
    static let disallowedExtraTools: [String] = [
        "run_script", "launch_app", "bring_to_front", "get_desktop_state", "get_browser_state",
        "zoom", "verify_state", "move_cursor", "set_window_frame",
        "start_session", "end_session", "clipboard_write", "get_guide",
        "list_sessions", "get_session", "get_cursor_position", "get_screen_size",
        "get_config", "check_permissions", "get_recording_state", "get_agent_cursor_state",
        "health_report", "parse_visual_regions",
        "set_agent_cursor_enabled", "set_agent_cursor_motion", "set_agent_cursor_theme",
        "browser_click", "browser_type", "browser_navigate", "browser_select",
        "browser_pointer", "browser_prepare", "browser_dialog", "browser_download",
        "browser_set_input_files", "browser_motion_policy",
    ].map { "mcp__cua__" + $0 } + ["mcp__desk__draw"]

    /// Keys permitted on a background `click`. `button` (if sent) must be `"left"`,
    /// `count` (if sent) must be `1`, and `delivery_mode` (if sent) must be `"background"`.
    static let allowedClickKeys: Set<String> = [
        "pid", "window_id", "element_token", "session", "delivery_mode", "button", "count",
    ]

    /// Argument keys ignored when comparing a retried call against a one-use foreground grant.
    static let grantIgnoredArgumentKeys: Set<String> = [
        "element_token", "session", "delivery_mode",
    ]

    /// System dialog processes that belong to another app's window when touching it.
    static let systemDialogBundlePrefixes: [String] = [
        "com.apple.appkit.xpc.",
        "com.apple.SecurityAgent",
    ]

    static let defaultGrantTTL: TimeInterval = 60.0
    static let defaultDelayedFrontCheckDelay: TimeInterval = 0.5

    // MARK: Plain reasons (no tool names in owner-facing prompt lines)

    static let pausedReason = "DeskAgent is paused waiting for your choice. Stop calling tools until the owner responds."
    static let blockedToolReason = "That tool is blocked for safety and cannot be run, even in the foreground."
    static let unsupportedToolReason = "That action isn't allowed in background mode. Stop and tell the owner what cannot be done."
    static let badClickArgReason = "Background click only accepts pid, window_id, element_token, session, and delivery_mode \"background\" (optional button \"left\", count 1). Extra or foreground arguments were refused instead of repaired."
    static let missingTargetReason = "Background click requires pid, window_id, and element_token from your newest read of that window."
    static let badReadTargetReason = "In background mode, get_window_state must target one named window with pid and window_id."
    static let ownPanelReason = "DeskAgent's own panel is not a target."
    static let processChangedReason = "The target process is no longer running or restarted since the window was read. Read the window again."
    static let windowMissingReason = "That window no longer exists."
    static let windowPidMismatchReason = "That window belongs to a different process than the pid given."
    static let windowNotNormalReason = "That window is not a normal window (layer 0), so it cannot be pressed in the background."
    static let windowOffscreenReason = "That window is minimized, hidden, or on another Space, so it cannot be pressed in the background."
    static let overlayReason = "Another window, sheet, dialog, or menu of the app (or a modal dialog) covers that window, so it cannot be pressed in the background."
    static let overlayUnknownReason = "DeskAgent could not confirm whether a sheet, dialog, or modal covers that window, so the press was refused."
    static let staleTokenReason = "That element_token is not from your newest read of this window in this run and session. Call get_window_state again."
    static let tokenMismatchReason = "That element_token belongs to a different window than the pid and window_id given."
    static let elementDisabledReason = "That control is disabled, so it cannot be pressed."
    static let elementSecureReason = "That control is a secure field, so it cannot be pressed."
    static let noAXPressReason = "That control does not offer AXPress, so it cannot be pressed in the background."
    static let appUnknownReason = "DeskAgent could not identify the target app, so the background press was refused."
    static let appUnsupportedReason = "That app is not on the proven background-action list."
    static let appDemotedReason = "That app came to the front during an earlier background press in this run, so it was removed from background support for the rest of this run."
    static let roleUnsupportedReason = "That control role is not on the proven background-action list for this app."
    static let docChangedReason = "The window changed since you read it (its title or bounds changed). Call get_window_state again before pressing."
    static let targetFrontmostReason = "That app is currently in front, so the owner may be working in it. The background press was refused."

    /// Plain English description of what a grant-eligible tool does, for the owner.
    /// Never emits raw tool names.
    static func plainActionPhrase(for tool: String) -> String {
        switch tool {
        case "click": return "press a control there"
        case "double_click": return "double-click there"
        case "right_click": return "open a context menu there"
        case "type_text": return "type there"
        case "set_value": return "change a field there"
        case "press_key": return "press a key there"
        case "hotkey": return "use a keyboard shortcut there"
        case "scroll": return "scroll there"
        case "drag": return "drag something there"
        case "invoke_menu": return "use a menu command there"
        case "run_steps": return "run several steps there"
        default: return "do that there"
        }
    }

    /// Real fail-closed modal check via Accessibility with a short 0.1 s timeout.
    /// Only called for background clicks. Any error, missing permission, or
    /// unreadable state returns `nil` so the click is refused.
    static func liveModalState(pid: pid_t) -> Bool? {
        guard AXIsProcessTrusted() else { return nil }
        let deadline = ProcessInfo.processInfo.systemUptime + 0.3
        // nil: no answer. `.some(nil)`: answered, the attribute has no value.
        func read(_ element: AXUIElement, _ name: String) -> CFTypeRef?? {
            guard ProcessInfo.processInfo.systemUptime < deadline else { return nil }
            AXUIElementSetMessagingTimeout(element, 0.1)
            var value: CFTypeRef?
            switch AXUIElementCopyAttributeValue(element, name as CFString, &value) {
            case .success: return .some(value)
            case .attributeUnsupported, .noValue: return .some(nil)
            default: return nil
            }
        }
        guard let rawWindows = read(AXUIElementCreateApplication(pid), kAXWindowsAttribute as String),
              let axWindows = rawWindows as? [AXUIElement] else { return nil }
        for window in axWindows {
            guard let subrole = read(window, kAXSubroleAttribute as String),
                  let modal = read(window, "AXModal"),
                  let sheets = read(window, "AXSheets") else { return nil }
            if (modal as? Bool) == true { return true }
            if let sheets = sheets as? [AXUIElement], !sheets.isEmpty { return true }
            let name = ((subrole as? String) ?? "").lowercased()
            if name == "axdialog" || name == "axsystemdialog" { return true }
        }
        return false
    }

    // MARK: Dependencies & injectable world (live by default)

    let workerID: String
    let support: BackgroundActionSupport
    let frontGate: FrontWindowGate
    let clickGate: PanelClickGate
    weak var log: RunLog?

    /// Tools that `PromptAgent.blockedTools` never offers; they stay refused
    /// even under a foreground grant.
    var isPermanentlyBlocked: (String) -> Bool = { _ in false }
    var isPaused: () -> Bool = { false }
    var onNeedsForeground: ((BackgroundForegroundRequest) -> Void)?
    var onForegroundGrantChanged: ((BackgroundForegroundRequest?) -> Void)?
    var onForegroundGrantExpired: (() -> Void)?

    var frontmostPid: () -> pid_t? = { NSWorkspace.shared.frontmostApplication?.processIdentifier }
    var windows: () -> [FrontWindowInfo] = { FrontWindowInfo.onScreen() }
    var allWindows: () -> [FrontWindowInfo] = { FrontWindowInfo.list(optionOnScreenOnly: false) }
    var processStartNs: (pid_t) -> Int = { SceneReader.processLaunchTimeNs(pid: $0) }
    var bundleIDForPid: (pid_t) -> String? = {
        NSRunningApplication(processIdentifier: $0)?.bundleIdentifier
    }
    var appNameForPid: (pid_t) -> String? = {
        RunLog.appName(tool: "click", input: ["pid": Int($0)])
    }
    var clipboardChangeCount: () -> Int = { NSPasteboard.general.changeCount }
    /// Fail-closed modal check: `true` if modal open, `false` if confirmed clear,
    /// `nil` if modal state cannot be determined. Defaults to the real AX probe.
    var modalState: (pid_t) -> Bool? = BackgroundWindowGate.liveModalState
    /// Returns `false` when the window inventory itself cannot be trusted.
    var overlayCheckAvailable: () -> Bool = { true }
    var clock: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }
    var grantTTL: TimeInterval = BackgroundWindowGate.defaultGrantTTL
    var delayedFrontCheckDelay: TimeInterval = BackgroundWindowGate.defaultDelayedFrontCheckDelay
    var schedule: (TimeInterval, @escaping () -> Void) -> DispatchWorkItem = { delay, work in
        let item = DispatchWorkItem(block: work)
        DispatchQueue.main.asyncAfter(deadline: .now() + max(0, delay), execute: item)
        return item
    }

    // MARK: State (main thread only)

    private struct WindowKey: Hashable {
        let pid: pid_t
        let windowID: Int
    }

    private struct PendingReadSnapshot {
        let pid: pid_t
        let windowID: Int
        let processStartNs: Int
        let bundleID: String?
        let title: String?
        let bounds: CGRect?
        let windowFound: Bool
    }

    private struct WindowRead {
        let runID: Int
        let sessionEpoch: Int
        let snapshotID: String
        let pid: pid_t
        let processStartNs: Int
        let windowID: Int
        let bundleID: String
        let title: String?
        let bounds: CGRect
        let elementsByToken: [String: GroundedElement]
    }

    private struct InFlightPress {
        let pid: pid_t
        let windowID: Int
        let bundleID: String
        let frontmostPid: pid_t?
        let clipboardCount: Int
    }

    private(set) var runID = 0
    private(set) var sessionEpoch = 1
    private(set) var demotedBundles: Set<String> = []
    private var reads: [WindowKey: WindowRead] = [:]
    /// Maps every seen `element_token` to the window it belonged to, so stale
    /// tokens and cross-window tokens return distinct codes.
    private var tokenOwners: [String: WindowKey] = [:]
    private var inFlightPresses: [String: InFlightPress] = [:]
    private var inFlightForegroundGrantToolUseIDs: Set<String> = []
    private(set) var pendingForegroundRequest: BackgroundForegroundRequest?
    private(set) var activeForegroundGrant: BackgroundForegroundGrant?
    private var pendingPauseAfterDeny = false
    private var grantExpiryTimer: DispatchWorkItem?
    private var delayedFrontCheckTimers: [DispatchWorkItem] = []
    private var pendingReadInputs: [String: PendingReadSnapshot] = [:]

    /// Optional read-only diagnostics for tests/harnesses.
    private(set) var lastObservedSideEffects: [String] = []

    init(
        workerID: String,
        support: BackgroundActionSupport,
        frontGate: FrontWindowGate,
        clickGate: PanelClickGate,
        log: RunLog? = nil
    ) {
        self.workerID = workerID
        self.support = support
        self.frontGate = frontGate
        self.clickGate = clickGate
        self.log = log
    }

    deinit {
        grantExpiryTimer?.cancel()
        for timer in delayedFrontCheckTimers { timer.cancel() }
    }

    // MARK: Lifecycle

    private func cancelDelayedFrontChecks() {
        for timer in delayedFrontCheckTimers { timer.cancel() }
        delayedFrontCheckTimers.removeAll()
    }

    /// Begins a new run: bumps runID, clears reads, demotions, and grants.
    func beginRun() {
        runID += 1
        demotedBundles.removeAll()
        reads.removeAll()
        tokenOwners.removeAll()
        inFlightPresses.removeAll()
        inFlightForegroundGrantToolUseIDs.removeAll()
        pendingReadInputs.removeAll()
        lastObservedSideEffects.removeAll()
        pendingPauseAfterDeny = false
        cancelDelayedFrontChecks()
        clearPendingRequest()
        revokeActiveGrant(logEvent: activeForegroundGrant != nil ? "fg_grant_revoked" : nil)
        frontGate.cancelWatchers()
        frontGate.resetOwnerTracking()
    }

    /// Clears active grants, pending prompts, and in-flight press tracking on Stop.
    func revokeActiveState() {
        inFlightPresses.removeAll()
        inFlightForegroundGrantToolUseIDs.removeAll()
        pendingReadInputs.removeAll()
        pendingPauseAfterDeny = false
        cancelDelayedFrontChecks()
        clearPendingRequest()
        revokeActiveGrant(logEvent: activeForegroundGrant != nil ? "fg_grant_revoked" : nil)
        frontGate.cancelWatchers()
        frontGate.resetOwnerTracking()
    }

    /// Called when the driver resets or restarts: bumps sessionEpoch, invalidates
    /// all reads, and revokes any foreground grant.
    func driverDidReset() {
        sessionEpoch += 1
        reads.removeAll()
        tokenOwners.removeAll()
        inFlightPresses.removeAll()
        inFlightForegroundGrantToolUseIDs.removeAll()
        pendingReadInputs.removeAll()
        pendingPauseAfterDeny = false
        cancelDelayedFrontChecks()
        clearPendingRequest()
        revokeActiveGrant(logEvent: activeForegroundGrant != nil ? "fg_grant_revoked" : nil)
        frontGate.cancelWatchers()
        frontGate.driverDidReset()
        frontGate.resetOwnerTracking()
    }

    /// Called on `newConversation()`: starts a fresh session epoch and clears state.
    func newConversation() {
        sessionEpoch += 1
        beginRun()
    }

    /// Clears any pending foreground request without creating a grant (e.g. plain "continue").
    func clearPendingRequest() {
        pendingPauseAfterDeny = false
        if pendingForegroundRequest != nil {
            pendingForegroundRequest = nil
            onForegroundGrantChanged?(nil)
        }
    }

    /// True once per denial that offered the owner a foreground transition.
    func consumePendingPauseAfterDeny() -> Bool {
        guard pendingPauseAfterDeny else { return false }
        pendingPauseAfterDeny = false
        return true
    }

    func cancelWatchers(clearLookAgain: Bool = true) {
        frontGate.cancelWatchers(clearLookAgain: clearLookAgain)
    }

    func releaseSharedReservations(on panel: PanelMouseShield?) {
        clickGate.releaseSharedReservations(on: panel)
    }

    private func revokeActiveGrant(logEvent: String?) {
        grantExpiryTimer?.cancel()
        grantExpiryTimer = nil
        let hadGrant = activeForegroundGrant != nil
        activeForegroundGrant = nil
        if hadGrant, let logEvent {
            log?.backgroundEvent(code: logEvent)
        }
    }

    // MARK: One-use foreground grant control

    /// Approves the currently pending foreground request once. Returns the grant
    /// if issued, or nil if there is no valid pending request or the tool is blocked.
    @discardableResult
    func approveForegroundOnce() -> BackgroundForegroundGrant? {
        guard let request = pendingForegroundRequest else { return nil }
        guard request.runID == runID, request.workerID == workerID else {
            clearPendingRequest()
            return nil
        }
        guard !isPermanentlyBlocked(request.tool) else {
            clearPendingRequest()
            return nil
        }
        guard Self.allowedTools.contains(request.tool) || Self.grantEligibleTools.contains(request.tool) else {
            clearPendingRequest()
            return nil
        }
        let liveStart = processStartNs(request.pid)
        guard liveStart > 0, request.processStartNs > 0, liveStart == request.processStartNs else {
            clearPendingRequest()
            return nil
        }
        guard allWindows().contains(where: { $0.pid == request.pid && $0.windowID == request.windowID }) else {
            clearPendingRequest()
            return nil
        }
        let now = clock()
        let grant = BackgroundForegroundGrant(
            workerID: request.workerID,
            runID: request.runID,
            pid: request.pid,
            processStartNs: request.processStartNs,
            windowID: request.windowID,
            appLabel: request.appLabel,
            tool: request.tool,
            argumentsDigest: request.argumentsDigest,
            expiresAt: now + max(0.01, grantTTL),
            reservedToolUseID: nil,
            reservedStartedAt: nil
        )
        clearPendingRequest()
        revokeActiveGrant(logEvent: nil)
        activeForegroundGrant = grant
        log?.backgroundEvent(code: "fg_grant_created")
        let expectedExpiry = grant.expiresAt
        grantExpiryTimer = schedule(max(0.01, grantTTL)) { [weak self] in
            guard let self, let current = self.activeForegroundGrant,
                  current.expiresAt == expectedExpiry else { return }
            self.revokeActiveGrant(logEvent: "fg_grant_expired")
            self.onForegroundGrantExpired?()
        }
        return grant
    }

    /// Declines the foreground request and leaves the worker paused.
    func stayPaused() {
        guard pendingForegroundRequest != nil else { return }
        clearPendingRequest()
        log?.backgroundEvent(code: "fg_grant_declined")
    }

    /// Non-consuming check used when choosing a lease mode (`.foreground` vs `.backgroundTargetOnly`).
    /// Also prunes any expired, cross-run, restarted-process, or closed-window grant.
    func matchesActiveForegroundGrant(tool rawTool: String, arguments: [String: Any],
                                      toolUseID: String? = nil, startedAt: TimeInterval? = nil) -> Bool {
        let tool = FrontWindowGate.shortTool(rawTool)
        guard !isPermanentlyBlocked(tool) else { return false }
        guard let grant = validActiveGrant() else { return false }
        if let reservedID = grant.reservedToolUseID {
            if let toolUseID, toolUseID == reservedID, startedAt == grant.reservedStartedAt {
                // Retry of the same call after `.wait`.
            } else {
                return false
            }
        }
        return Self.grantMatches(grant, workerID: workerID, runID: runID, tool: tool, arguments: arguments)
    }

    /// Returns true if a tool call would be refused immediately without needing a lease.
    func skipsLeaseAcquisition(tool rawTool: String, arguments: [String: Any]) -> Bool {
        let tool = FrontWindowGate.shortTool(rawTool)
        if matchesActiveForegroundGrant(tool: tool, arguments: arguments) {
            return false
        }
        guard Self.allowedTools.contains(tool) else { return true }
        if tool == "click" {
            if validateClickShape(arguments) != nil { return true }
        }
        return false
    }

    private func validActiveGrant() -> BackgroundForegroundGrant? {
        guard let grant = activeForegroundGrant else { return nil }
        if clock() >= grant.expiresAt {
            revokeActiveGrant(logEvent: "fg_grant_expired")
            onForegroundGrantExpired?()
            return nil
        }
        if grant.workerID != workerID || grant.runID != runID {
            revokeActiveGrant(logEvent: "fg_grant_revoked")
            return nil
        }
        let liveStart = processStartNs(grant.pid)
        if liveStart <= 0 || grant.processStartNs <= 0 || liveStart != grant.processStartNs {
            revokeActiveGrant(logEvent: "fg_grant_revoked")
            return nil
        }
        let exists = allWindows().contains(where: { $0.pid == grant.pid && $0.windowID == grant.windowID })
        if !exists {
            revokeActiveGrant(logEvent: "fg_grant_revoked")
            return nil
        }
        return grant
    }

    private static func grantMatches(_ grant: BackgroundForegroundGrant,
                                     workerID: String, runID: Int,
                                     tool: String, arguments: [String: Any]) -> Bool {
        guard grant.workerID == workerID,
              grant.runID == runID,
              grant.tool == tool else {
            return false
        }
        guard let argPid = Self.strictPid(arguments["pid"]),
              let argWindowID = Self.strictPositiveInt(arguments["window_id"]),
              argPid == grant.pid,
              argWindowID == grant.windowID else {
            return false
        }
        guard let digest = Self.normalizedArgumentsDigest(arguments),
              let expectedDigest = grant.argumentsDigest else {
            return false
        }
        return digest == expectedDigest
    }

    private static func normalizedArguments(_ arguments: [String: Any]) -> [String: Any] {
        var copy = arguments
        for key in grantIgnoredArgumentKeys {
            copy.removeValue(forKey: key)
        }
        return copy
    }

    private static func normalizedArgumentsDigest(_ arguments: [String: Any]) -> String? {
        FastPathCanonical.digestAny(normalizedArguments(arguments))
    }

    // MARK: ActionGate

    func check(tool rawTool: String, arguments: [String: Any], state: ActionState,
               completion: @escaping (GateDecision) -> Void) throws {
        if state.stopped {
            completion(.denyWithCode("Stopped.", code: "stopped"))
            return
        }
        let tool = FrontWindowGate.shortTool(rawTool)
        guard !tool.isEmpty else {
            completion(.denyWithCode(Self.unsupportedToolReason, code: "bg_tool_unsupported"))
            return
        }

        // Permanently blocked tools stay refused even with a foreground grant.
        if isPermanentlyBlocked(tool) {
            completion(.denyWithCode(Self.blockedToolReason, code: "bg_tool_blocked"))
            return
        }

        // Allow-listed reads work without a grant.
        if tool == "list_windows" || tool == "list_apps" {
            completion(.allow)
            return
        }
        if tool == "get_window_state" {
            checkWindowRead(arguments: arguments, state: state, completion: completion)
            return
        }

        // Check for a matching one-use foreground grant first (only when not paused).
        if !isPaused(),
           matchesActiveForegroundGrant(tool: tool, arguments: arguments,
                                        toolUseID: state.toolUseID, startedAt: state.startedAt),
           var grant = activeForegroundGrant {
            grant.reservedToolUseID = state.toolUseID ?? "fg-grant"
            grant.reservedStartedAt = state.startedAt
            activeForegroundGrant = grant
            runThroughForegroundGates(tool: tool, arguments: arguments, state: state,
                                      completion: completion)
            return
        }

        if isPaused() {
            completion(.denyWithCode(Self.pausedReason, code: "paused"))
            return
        }

        // Strict allow-list: only `click` runs in background.
        // Grant-eligible window tools may offer a one-use foreground transition
        // (only if they name an existing process and window). Everything else
        // is refused without offering a grant or pausing.
        guard tool == "click" else {
            if Self.grantEligibleTools.contains(tool) {
                denyAndOfferForeground(
                    tool: tool,
                    arguments: arguments,
                    code: "bg_tool_needs_fg",
                    why: "DeskAgent can \(Self.plainActionPhrase(for: tool))",
                    reason: Self.unsupportedToolReason,
                    useActionPrompt: true,
                    completion: completion
                )
            } else {
                completion(.denyWithCode(Self.unsupportedToolReason, code: "bg_tool_unsupported"))
            }
            return
        }

        checkBackgroundClick(arguments: arguments, state: state, completion: completion)
    }

    private func runThroughForegroundGates(tool: String, arguments: [String: Any],
                                           state: ActionState,
                                           completion: @escaping (GateDecision) -> Void) {
        let toolUseKey = state.toolUseID
        do {
            try frontGate.check(tool: tool, arguments: arguments, state: state) { [weak self] decision in
                guard let self else {
                    completion(.denyWithCode("Stopped.", code: "stopped"))
                    return
                }
                switch decision {
                case .wait(let delay):
                    // Keep the grant reserved for this exact retry.
                    completion(.wait(delay))
                case .deny(let reason):
                    self.revokeActiveGrant(logEvent: "fg_grant_used")
                    self.frontGate.resetOwnerTracking()
                    completion(.deny(reason))
                case .denyWithCode(let reason, let code):
                    self.revokeActiveGrant(logEvent: "fg_grant_used")
                    self.frontGate.resetOwnerTracking()
                    completion(.denyWithCode(reason, code: code))
                case .allow, .allowWithChanges:
                    let nextArgs: [String: Any]
                    if case .allowWithChanges(let changed) = decision {
                        nextArgs = changed
                    } else {
                        nextArgs = arguments
                    }
                    do {
                        try self.clickGate.check(tool: tool, arguments: nextArgs, state: state) { [weak self] clickDecision in
                            guard let self else {
                                completion(.denyWithCode("Stopped.", code: "stopped"))
                                return
                            }
                            switch clickDecision {
                            case .wait(let delay):
                                completion(.wait(delay))
                            case .deny(let reason):
                                self.revokeActiveGrant(logEvent: "fg_grant_used")
                                self.frontGate.resetOwnerTracking()
                                completion(.deny(reason))
                            case .denyWithCode(let reason, let code):
                                self.revokeActiveGrant(logEvent: "fg_grant_used")
                                self.frontGate.resetOwnerTracking()
                                completion(.denyWithCode(reason, code: code))
                            case .allow:
                                self.revokeActiveGrant(logEvent: "fg_grant_used")
                                if let toolUseKey {
                                    self.inFlightForegroundGrantToolUseIDs.insert(toolUseKey)
                                }
                                completion(.allowWithChanges(nextArgs))
                            case .allowWithChanges(let finalArgs):
                                self.revokeActiveGrant(logEvent: "fg_grant_used")
                                if let toolUseKey {
                                    self.inFlightForegroundGrantToolUseIDs.insert(toolUseKey)
                                }
                                completion(.allowWithChanges(finalArgs))
                            }
                        }
                    } catch {
                        self.revokeActiveGrant(logEvent: "fg_grant_used")
                        self.frontGate.resetOwnerTracking()
                        completion(.denyWithCode(ActionGateRunner.failedReason, code: "gate_error"))
                    }
                }
            }
        } catch {
            revokeActiveGrant(logEvent: "fg_grant_used")
            frontGate.resetOwnerTracking()
            completion(.denyWithCode(ActionGateRunner.failedReason, code: "gate_error"))
        }
    }

    // MARK: Window read check

    private func checkWindowRead(arguments: [String: Any], state: ActionState,
                                 completion: @escaping (GateDecision) -> Void) {
        if (arguments["scope"] as? String) == "desktop" {
            completion(.denyWithCode(Self.badReadTargetReason, code: "bg_read_bad_target"))
            return
        }
        if let targetObj = arguments["target"] as? [String: Any],
           (targetObj["kind"] as? String) == "desktop" {
            completion(.denyWithCode(Self.badReadTargetReason, code: "bg_read_bad_target"))
            return
        }
        guard let pid = Self.strictPid(arguments["pid"]),
              let windowID = Self.strictPositiveInt(arguments["window_id"]) else {
            completion(.denyWithCode(Self.badReadTargetReason, code: "bg_read_bad_target"))
            return
        }
        if let targetObj = arguments["target"] as? [String: Any] {
            if let rawTPid = targetObj["pid"], Self.strictPid(rawTPid) != pid {
                completion(.denyWithCode(Self.badReadTargetReason, code: "bg_read_bad_target"))
                return
            }
            if let rawTWid = targetObj["window_id"], Self.strictPositiveInt(rawTWid) != windowID {
                completion(.denyWithCode(Self.badReadTargetReason, code: "bg_read_bad_target"))
                return
            }
        }
        if pid == getpid() {
            completion(.denyWithCode(Self.ownPanelReason, code: "own_panel"))
            return
        }
        var changed = arguments
        changed["tree_format"] = "elements"
        if changed["include_screenshot"] == nil || changed["include_screenshot"] is NSNull {
            changed["include_screenshot"] = false
        }
        // Snapshot document identity when the read is allowed (point 8), so any
        // change that happens while the read is running invalidates the read.
        let winAtAllow = windows().first(where: { $0.pid == pid && $0.windowID == windowID && $0.layer == 0 })
            ?? allWindows().first(where: { $0.pid == pid && $0.windowID == windowID && $0.layer == 0 })
        if let id = state.toolUseID {
            pendingReadInputs[id] = PendingReadSnapshot(
                pid: pid,
                windowID: windowID,
                processStartNs: processStartNs(pid),
                bundleID: bundleIDForPid(pid),
                title: winAtAllow?.title,
                bounds: winAtAllow?.bounds,
                windowFound: winAtAllow != nil
            )
        }
        completion(.allowWithChanges(changed))
    }

    // MARK: Background click validation

    private enum ClickShapeFailure {
        case badArg(offersForeground: Bool, why: String)
        case missingTarget
    }

    private func validateClickShape(_ arguments: [String: Any]) -> ClickShapeFailure? {
        for key in arguments.keys where !Self.allowedClickKeys.contains(key) {
            return .badArg(offersForeground: false, why: "that option is not supported in background mode")
        }
        if let delivery = arguments["delivery_mode"] {
            guard let mode = delivery as? String else {
                return .badArg(offersForeground: false, why: "delivery mode must be background")
            }
            if mode == "foreground" {
                return .badArg(offersForeground: true, why: "it needs to act in the foreground")
            }
            if mode != "background" {
                return .badArg(offersForeground: false, why: "delivery mode must be background")
            }
        }
        if let button = arguments["button"] {
            guard let name = button as? String, name == "left" else {
                return .badArg(offersForeground: false, why: "only left button presses are allowed in background mode")
            }
        }
        if let count = arguments["count"] {
            guard let value = Self.strictInt(count), value == 1 else {
                return .badArg(offersForeground: false, why: "only single presses are allowed in background mode")
            }
        }
        if let session = arguments["session"], !(session is String) {
            return .badArg(offersForeground: false, why: "session must be a string")
        }
        guard Self.strictPid(arguments["pid"]) != nil,
              Self.strictPositiveInt(arguments["window_id"]) != nil,
              let token = arguments["element_token"] as? String, !token.isEmpty else {
            return .missingTarget
        }
        return nil
    }

    private func isCoveredByOverlay(targetWindow: FrontWindowInfo, at targetIndex: Int,
                                    in onScreen: [FrontWindowInfo]) -> Bool {
        let selfPid = getpid()
        for earlier in onScreen[..<targetIndex] {
            guard earlier.isOnScreen,
                  earlier.windowID != targetWindow.windowID,
                  earlier.pid != selfPid else {
                continue
            }
            guard earlier.layer >= 0, earlier.bounds.intersects(targetWindow.bounds) else { continue }
            // A window, sheet, dialog or menu of the same process over the target.
            if earlier.pid == targetWindow.pid { return true }
            // A system dialog that belongs to somebody's window.
            if let bundle = bundleIDForPid(earlier.pid),
               Self.systemDialogBundlePrefixes.contains(where: { bundle.hasPrefix($0) }) {
                return true
            }
        }
        return false
    }

    private func checkBackgroundClick(arguments: [String: Any], state: ActionState,
                                      completion: @escaping (GateDecision) -> Void) {
        if let shapeFailure = validateClickShape(arguments) {
            switch shapeFailure {
            case .badArg(let offersForeground, let why):
                if offersForeground {
                    denyAndOfferForeground(
                        tool: "click", arguments: arguments,
                        code: "bg_click_bad_arg", why: why,
                        reason: Self.badClickArgReason, completion: completion
                    )
                } else {
                    completion(.denyWithCode(Self.badClickArgReason, code: "bg_click_bad_arg"))
                }
            case .missingTarget:
                completion(.denyWithCode(Self.missingTargetReason, code: "bg_missing_target"))
            }
            return
        }

        guard let pid = Self.strictPid(arguments["pid"]),
              let windowID = Self.strictPositiveInt(arguments["window_id"]),
              let token = arguments["element_token"] as? String else {
            completion(.denyWithCode(Self.missingTargetReason, code: "bg_missing_target"))
            return
        }

        if pid == getpid() {
            completion(.denyWithCode(Self.ownPanelReason, code: "own_panel"))
            return
        }

        // 1. Target app must not be frontmost (owner may be working in it).
        guard let front = frontmostPid() else {
            completion(.denyWithCode(Self.overlayUnknownReason, code: "bg_overlay_unknown"))
            return
        }
        if front == pid {
            denyAndOfferForeground(
                tool: "click", arguments: arguments,
                code: "bg_target_frontmost", why: "you may be working in it right now",
                reason: Self.targetFrontmostReason, completion: completion
            )
            return
        }

        // 2. Exact window exists, belongs to pid, is layer 0, and is on screen.
        let all = allWindows()
        guard let allEntry = all.first(where: { $0.windowID == windowID }) else {
            completion(.denyWithCode(Self.windowMissingReason, code: "bg_window_missing"))
            return
        }
        guard allEntry.pid == pid else {
            completion(.denyWithCode(Self.windowPidMismatchReason, code: "bg_window_pid_mismatch"))
            return
        }
        guard allEntry.layer == 0 else {
            denyAndOfferForeground(
                tool: "click", arguments: arguments,
                code: "bg_window_not_normal", why: "its window is not a normal window",
                reason: Self.windowNotNormalReason, completion: completion
            )
            return
        }

        let onScreen = windows()
        guard overlayCheckAvailable() else {
            denyAndOfferForeground(
                tool: "click", arguments: arguments,
                code: "bg_overlay_unknown", why: "DeskAgent cannot verify whether the window is covered",
                reason: Self.overlayUnknownReason, completion: completion
            )
            return
        }
        guard let targetIndex = onScreen.firstIndex(where: {
            $0.windowID == windowID && $0.pid == pid && $0.layer == 0 && $0.isOnScreen
        }) else {
            denyAndOfferForeground(
                tool: "click", arguments: arguments,
                code: "bg_window_offscreen", why: "its window is minimized, hidden, or on another Space",
                reason: Self.windowOffscreenReason, completion: completion
            )
            return
        }
        let liveWindow = onScreen[targetIndex]

        // 3. Only count same-process windows above the target and touching system
        //    dialog processes (never Dock/system overlays from other apps).
        if isCoveredByOverlay(targetWindow: liveWindow, at: targetIndex, in: onScreen) {
            denyAndOfferForeground(
                tool: "click", arguments: arguments,
                code: "bg_overlay_or_modal", why: "a sheet, dialog, menu, or another window covers it",
                reason: Self.overlayReason, completion: completion
            )
            return
        }
        guard let isModal = modalState(pid) else {
            denyAndOfferForeground(
                tool: "click", arguments: arguments,
                code: "bg_overlay_unknown", why: "DeskAgent cannot verify whether a modal dialog is open",
                reason: Self.overlayUnknownReason, completion: completion
            )
            return
        }
        if isModal {
            denyAndOfferForeground(
                tool: "click", arguments: arguments,
                code: "bg_overlay_or_modal", why: "a modal dialog is open in the app",
                reason: Self.overlayReason, completion: completion
            )
            return
        }

        // 4. Token ownership, newest read of this window in this run & session epoch,
        //    and process alive with matching start time.
        let key = WindowKey(pid: pid, windowID: windowID)
        if let ownerKey = tokenOwners[token], ownerKey != key {
            completion(.denyWithCode(Self.tokenMismatchReason, code: "bg_token_mismatch"))
            return
        }
        guard let read = reads[key],
              read.runID == runID,
              read.sessionEpoch == sessionEpoch else {
            completion(.denyWithCode(Self.staleTokenReason, code: "bg_stale_token"))
            return
        }

        let liveStartNs = processStartNs(pid)
        guard liveStartNs > 0, read.processStartNs > 0, liveStartNs == read.processStartNs else {
            completion(.denyWithCode(Self.processChangedReason, code: "bg_process_changed"))
            return
        }

        // 5. Element must come from this worker's newest read of this window in this run & epoch.
        guard let element = read.elementsByToken[token] else {
            completion(.denyWithCode(Self.staleTokenReason, code: "bg_stale_token"))
            return
        }
        let expectedPrefix = read.snapshotID + ":"
        guard !read.snapshotID.isEmpty,
              token.hasPrefix(expectedPrefix),
              token == "\(read.snapshotID):\(element.elementIndex)" else {
            completion(.denyWithCode(Self.staleTokenReason, code: "bg_stale_token"))
            return
        }

        // 6. Element enabled, not secure, offers AXPress.
        guard element.enabled else {
            completion(.denyWithCode(Self.elementDisabledReason, code: "bg_element_disabled"))
            return
        }
        guard !element.isSecure,
              ControlGroundingNormalizer.normalizeRole(element.role) != "securetextfield" else {
            completion(.denyWithCode(Self.elementSecureReason, code: "bg_element_secure"))
            return
        }
        let offersAXPress = element.actions.contains {
            $0.caseInsensitiveCompare("AXPress") == .orderedSame
        }
        guard offersAXPress else {
            denyAndOfferForeground(
                tool: "click", arguments: arguments,
                code: "bg_no_axpress", why: "that control does not support background pressing",
                reason: Self.noAXPressReason, completion: completion
            )
            return
        }

        // 7. Bundle ID proven, not demoted, and (bundleID, role, AXPress) proven.
        guard let bundleID = bundleIDForPid(pid), !bundleID.isEmpty else {
            denyAndOfferForeground(
                tool: "click", arguments: arguments,
                code: "bg_app_unknown", why: "DeskAgent cannot identify the app",
                reason: Self.appUnknownReason, completion: completion
            )
            return
        }
        if demotedBundles.contains(bundleID.lowercased()) {
            denyAndOfferForeground(
                tool: "click", arguments: arguments,
                code: "bg_app_demoted", why: "it came forward during an earlier background press",
                reason: Self.appDemotedReason, completion: completion
            )
            return
        }
        guard support.hasProvenActions(forBundleID: bundleID) else {
            denyAndOfferForeground(
                tool: "click", arguments: arguments,
                code: "bg_app_unsupported", why: "it is not proven for background actions",
                reason: Self.appUnsupportedReason, completion: completion
            )
            return
        }
        guard support.isProven(bundleID: bundleID, role: element.role, action: "AXPress") else {
            denyAndOfferForeground(
                tool: "click", arguments: arguments,
                code: "bg_role_unsupported", why: "that control cannot be pressed safely in the background",
                reason: Self.roleUnsupportedReason, completion: completion
            )
            return
        }

        // 8. Window still shows the same document (title when readable, bounds).
        if liveWindow.bounds != read.bounds {
            completion(.denyWithCode(Self.docChangedReason, code: "bg_doc_changed"))
            return
        }
        if read.title != nil || liveWindow.title != nil {
            guard read.title == liveWindow.title else {
                completion(.denyWithCode(Self.docChangedReason, code: "bg_doc_changed"))
                return
            }
        }

        // All checks passed: record pre-press snapshot for post-action check.
        var outgoing = arguments
        outgoing["pid"] = Int(pid)
        outgoing["window_id"] = windowID
        outgoing["element_token"] = token
        outgoing["delivery_mode"] = "background"
        if let id = state.toolUseID {
            inFlightPresses[id] = InFlightPress(
                pid: pid,
                windowID: windowID,
                bundleID: bundleID,
                frontmostPid: front,
                clipboardCount: clipboardChangeCount()
            )
        }
        completion(.allowWithChanges(outgoing))
    }

    private func denyAndOfferForeground(
        tool: String,
        arguments: [String: Any],
        code: String,
        why: String,
        reason: String,
        useActionPrompt: Bool = false,
        completion: @escaping (GateDecision) -> Void
    ) {
        // Point 10: offer the choice only when the call names an existing process and window.
        guard let pid = Self.strictPid(arguments["pid"]),
              let windowID = Self.strictPositiveInt(arguments["window_id"]) else {
            completion(.denyWithCode(reason, code: code))
            return
        }
        let startNs = processStartNs(pid)
        guard startNs > 0,
              allWindows().contains(where: { $0.pid == pid && $0.windowID == windowID }) else {
            completion(.denyWithCode(reason, code: code))
            return
        }
        let label = appNameForPid(pid) ?? "That app"
        let promptLine: String
        if code == "bg_target_frontmost" {
            promptLine = "You may be working in \(label) right now, so DeskAgent has not pressed anything there."
        } else if useActionPrompt {
            promptLine = "\(label) needs to come to the front so \(why)."
        } else {
            promptLine = "\(label) needs to come to the front because \(why)."
        }
        let request = BackgroundForegroundRequest(
            workerID: workerID,
            runID: runID,
            pid: pid,
            processStartNs: startNs,
            windowID: windowID,
            appLabel: label,
            tool: tool,
            reasonCode: code,
            why: why,
            promptLine: promptLine,
            argumentsDigest: Self.normalizedArgumentsDigest(arguments),
            normalizedArguments: Self.normalizedArguments(arguments)
        )
        pendingForegroundRequest = request
        pendingPauseAfterDeny = true
        onForegroundGrantChanged?(request)
        onNeedsForeground?(request)
        completion(.denyWithCode(reason, code: code))
    }

    // MARK: ActionEndObserving

    func actionEnded(toolUseID: String?) {
        clickGate.actionEnded(toolUseID: toolUseID)
        if let id = toolUseID {
            pendingReadInputs.removeValue(forKey: id)
            if inFlightForegroundGrantToolUseIDs.remove(id) != nil {
                frontGate.resetOwnerTracking()
            }
            _ = checkAfterPress(toolUseID: id)
        }
    }

    func cancelAllActions() {
        clickGate.cancelAllActions()
        frontGate.cancelWatchers()
    }

    // MARK: FrontWindowObserving

    func postToolUse(tool rawTool: String, toolUseID: String?, input: [String: Any], response: Any?,
                     completion: @escaping () -> Void) {
        postToolUse(tool: rawTool, toolUseID: toolUseID, input: input, response: response) { (_: String?) in
            completion()
        }
    }

    func postToolUse(tool rawTool: String, toolUseID: String?, input: [String: Any], response: Any?,
                     completion: @escaping (String?) -> Void) {
        let tool = FrontWindowGate.shortTool(rawTool)
        switch tool {
        case "get_window_state":
            observeWindowRead(toolUseID: toolUseID, input: input, response: response)
            // `FrontWindowGate` expects the reply's own fields at the top level. Hand it
            // what was read here, or an approved press would fail on an unknown token.
            let payload = Self.responseObject(response)
            let fields: Any? = (payload?["structuredContent"] as? [String: Any]) ?? payload ?? response
            frontGate.postToolUse(tool: tool, toolUseID: toolUseID, input: input, response: fields) { _ in
                completion(nil)
            }
        case "click":
            if let id = toolUseID, inFlightForegroundGrantToolUseIDs.remove(id) != nil {
                frontGate.resetOwnerTracking()
                completion(nil)
                return
            }
            let note = checkAfterPress(toolUseID: toolUseID)
            completion(note)
        default:
            if let id = toolUseID, inFlightForegroundGrantToolUseIDs.remove(id) != nil {
                frontGate.resetOwnerTracking()
            }
            if tool == "run_steps" {
                frontGate.postToolUse(tool: tool, toolUseID: toolUseID, input: input, response: response) { _ in
                    completion(nil)
                }
            } else {
                completion(nil)
            }
        }
    }

    func actionResult(toolUseID: String?) {
        actionEnded(toolUseID: toolUseID)
        frontGate.actionResult(toolUseID: toolUseID)
    }

    private func observeWindowRead(toolUseID: String?, input: [String: Any], response: Any?) {
        let snapshot = toolUseID.flatMap { pendingReadInputs.removeValue(forKey: $0) }
        guard let pid = snapshot?.pid ?? Self.strictPid(input["pid"]),
              let windowID = snapshot?.windowID ?? Self.strictPositiveInt(input["window_id"]) else {
            return
        }
        let key = WindowKey(pid: pid, windowID: windowID)
        // Point 8: drop the read if we have no allow-time snapshot or the window was missing then.
        guard let snapshot, snapshot.windowFound else {
            reads.removeValue(forKey: key)
            return
        }
        guard let payload = Self.responseObject(response) else {
            reads.removeValue(forKey: key)
            return
        }
        let liveStart = processStartNs(pid)
        guard liveStart > 0, snapshot.processStartNs > 0, liveStart == snapshot.processStartNs else {
            reads.removeValue(forKey: key)
            return
        }
        let windowInfo = windows().first(where: { $0.pid == pid && $0.windowID == windowID && $0.layer == 0 })
            ?? allWindows().first(where: { $0.pid == pid && $0.windowID == windowID && $0.layer == 0 })
        guard let windowInfo else {
            reads.removeValue(forKey: key)
            return
        }
        // Drop the read if title, bounds, or bundle ID changed while the read was running.
        if let beforeBounds = snapshot.bounds, windowInfo.bounds != beforeBounds {
            reads.removeValue(forKey: key)
            return
        }
        if snapshot.title != nil || windowInfo.title != nil {
            guard snapshot.title == windowInfo.title else {
                reads.removeValue(forKey: key)
                return
            }
        }
        let bundleID = bundleIDForPid(pid) ?? ""
        if let beforeBundle = snapshot.bundleID, beforeBundle != bundleID {
            reads.removeValue(forKey: key)
            return
        }

        let observation = GroundingTreeParser.parse(
            reply: .result(payload),
            pid: pid,
            windowID: windowID,
            bundleID: bundleID,
            processStartNs: liveStart,
            sessionEpoch: sessionEpoch,
            revision: UInt64(runID)
        )
        guard observation.unavailableCode == nil, !observation.snapshotID.isEmpty else {
            reads.removeValue(forKey: key)
            return
        }
        var elementsByToken: [String: GroundedElement] = [:]
        for element in observation.elements where !element.elementToken.isEmpty {
            elementsByToken[element.elementToken] = element
            tokenOwners[element.elementToken] = key
        }
        if tokenOwners.count > 2000 {
            tokenOwners = tokenOwners.filter { tok, owner in
                reads[owner]?.elementsByToken[tok] != nil
            }
        }
        reads[key] = WindowRead(
            runID: runID,
            sessionEpoch: sessionEpoch,
            snapshotID: observation.snapshotID,
            pid: pid,
            processStartNs: liveStart,
            windowID: windowID,
            bundleID: bundleID,
            title: snapshot.title,
            bounds: snapshot.bounds ?? windowInfo.bounds,
            elementsByToken: elementsByToken
        )
    }

    private func checkAfterPress(toolUseID: String?) -> String? {
        guard let id = toolUseID, let press = inFlightPresses.removeValue(forKey: id) else {
            return nil
        }
        let afterFront = frontmostPid()
        let afterClipboard = clipboardChangeCount()
        var notes: [String] = []
        var sawTargetFront = false
        if afterFront == press.pid && press.frontmostPid != press.pid {
            sawTargetFront = true
            demotedBundles.insert(press.bundleID.lowercased())
            lastObservedSideEffects.append("target_came_front")
            log?.backgroundEvent(code: "target_came_front")
            notes.append("Observation: the target app came to the front after the press (this could also be the owner switching to it). It has been taken off the background-supported list for the rest of this run. Nothing was raised back.")
        } else if afterFront != press.frontmostPid {
            lastObservedSideEffects.append("front_changed")
            log?.backgroundEvent(code: "front_changed")
            notes.append("Observation: the frontmost app changed while this press ran (this could also be the owner switching apps).")
        }
        if afterClipboard != press.clipboardCount {
            lastObservedSideEffects.append("clipboard_changed")
            log?.backgroundEvent(code: "clipboard_changed")
            notes.append("Observation: the clipboard change count changed while this press ran (this could also be from the owner). The clipboard was not restored.")
        }
        // Point 9: activation often arrives slightly after the reply. Check once
        // more after ~0.5 s only when the first look did not see the target come front.
        if !sawTargetFront {
            let expectedRunID = runID
            let pressCopy = press
            let item = schedule(max(0.01, delayedFrontCheckDelay)) { [weak self] in
                guard let self, self.runID == expectedRunID else { return }
                let laterFront = self.frontmostPid()
                guard laterFront == pressCopy.pid && pressCopy.frontmostPid != pressCopy.pid else { return }
                let lowered = pressCopy.bundleID.lowercased()
                guard !self.demotedBundles.contains(lowered) else { return }
                self.demotedBundles.insert(lowered)
                self.lastObservedSideEffects.append("target_came_front")
                self.log?.backgroundEvent(code: "target_came_front")
            }
            delayedFrontCheckTimers.append(item)
        }
        return notes.isEmpty ? nil : notes.joined(separator: " ")
    }

    // MARK: Safe integer parsing (point 6)

    static func strictInt(_ value: Any?) -> Int? {
        guard let value else { return nil }
        // `is Bool` would also be true for the numbers 0 and 1.
        if let n = value as? NSNumber {
            if CFGetTypeID(n) == CFBooleanGetTypeID() { return nil }
            if CFNumberIsFloatType(n) {
                let d = n.doubleValue
                guard d.isFinite, d == floor(d) else { return nil }
                return Int(exactly: d)
            }
            return Int(exactly: n.int64Value)
        }
        if let i = value as? Int { return i }
        if let d = value as? Double {
            guard d.isFinite, d == floor(d) else { return nil }
            return Int(exactly: d)
        }
        return nil
    }

    static func strictPositiveInt(_ value: Any?) -> Int? {
        guard let i = strictInt(value), i > 0 else { return nil }
        return i
    }

    static func strictPid(_ value: Any?) -> pid_t? {
        guard let i = strictInt(value), let pid = pid_t(exactly: i), pid > 0 else { return nil }
        return pid
    }

    private static func responseObject(_ value: Any?) -> [String: Any]? {
        guard let value else { return nil }
        let top: [String: Any]?
        if let dict = value as? [String: Any] {
            top = dict
        } else if let text = value as? String, let data = text.data(using: .utf8),
                  let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            top = object
        } else {
            top = nil
        }
        guard let top else { return nil }
        if top["structuredContent"] != nil || top["snapshot_id"] != nil || top["elements"] != nil {
            return top
        }
        if let content = top["content"] as? [[String: Any]],
           let text = content.first?["text"] as? String,
           let data = text.data(using: .utf8),
           let parsed = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            if (top["isError"] as? Bool) == true {
                var merged = parsed
                merged["isError"] = true
                return merged
            }
            return parsed
        }
        return top
    }
}

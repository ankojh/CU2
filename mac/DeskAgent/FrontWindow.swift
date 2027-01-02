import AppKit
import CoreGraphics
import Foundation

// MARK: - Window inventory

/// One top-level window as reported by WindowServer.
struct FrontWindowInfo: Equatable {
    let windowID: Int
    let pid: pid_t
    let layer: Int
    let bounds: CGRect
    let isOnScreen: Bool
    let ownerName: String?
    let title: String?
    let zIndex: Int?

    static func onScreen() -> [FrontWindowInfo] {
        list(optionOnScreenOnly: true)
    }

    static func list(optionOnScreenOnly: Bool) -> [FrontWindowInfo] {
        let options: CGWindowListOption = optionOnScreenOnly
            ? [.optionOnScreenOnly, .excludeDesktopElements]
            : [.optionAll, .excludeDesktopElements]
        guard let raw = CGWindowListCopyWindowInfo(options, kCGNullWindowID) as? [[String: Any]] else {
            return []
        }
        return raw.compactMap { entry in
            guard let number = entry[kCGWindowNumber as String] as? NSNumber,
                  let owner = entry[kCGWindowOwnerPID as String] as? NSNumber else { return nil }
            let layer = (entry[kCGWindowLayer as String] as? NSNumber)?.intValue ?? 0
            var bounds = CGRect.zero
            if let rect = entry[kCGWindowBounds as String] as? NSDictionary,
               let parsed = CGRect(dictionaryRepresentation: rect) {
                bounds = parsed
            }
            let isOnScreen = (entry[kCGWindowIsOnscreen as String] as? NSNumber)?.boolValue ?? false
            return FrontWindowInfo(
                windowID: number.intValue, pid: owner.int32Value, layer: layer, bounds: bounds,
                isOnScreen: isOnScreen, ownerName: entry[kCGWindowOwnerName as String] as? String,
                title: entry[kCGWindowName as String] as? String, zIndex: nil)
        }
    }

    /// Display frames converted to the top-left origin of CGWindowList bounds.
    static func screenFrames() -> [CGRect] {
        let screens = NSScreen.screens
        guard let primary = screens.first(where: { $0.frame.origin == .zero }) ?? screens.first else { return [] }
        let height = primary.frame.height
        return screens.map { screen in
            CGRect(x: screen.frame.minX, y: height - screen.frame.maxY,
                   width: screen.frame.width, height: screen.frame.height)
        }
    }
}

struct FrontRunningApp {
    let pid: pid_t
    let name: String
    let bundleID: String?
}

/// What the gate needs from the owner's keyboard in DeskAgent's own panel.
protocol PanelKeyboardState: AnyObject {
    /// True while DeskAgent's panel is the key window (it would receive typed keys).
    var hasKeyboard: Bool { get }
    /// Seconds since the owner last pressed a key in the panel, or nil if not recently/never.
    func secondsSinceLastKey() -> TimeInterval?
    /// Gives the keyboard back to the app that had it before the panel took it.
    func handBackKeyboard()
}

/// Raises windows and lists windows through the driver. All callbacks on the main thread.
protocol WindowRaising: AnyObject {
    func bringToFront(pid: Int, windowID: Int, completion: @escaping (Bool) -> Void)
    func listWindows(pid: Int?, completion: @escaping ([FrontWindowInfo]) -> Void)
}

/// Raw MCP `tools/call` reply for ready-only callers without depending on `FastPathAuth.swift`.
enum DriverToolReply {
    case result([String: Any]?)
    case rpcError([String: Any])
    case noReply
}

/// A persistent `cua-driver mcp` connection of our own. Used for bring_to_front,
/// list_windows, and ready-only CU-10 instant commands; it survives a driver
/// restart by relaunching on the next call.
final class DriverMCPClient: WindowRaising {
    private let driverPath: String
    private var process: Process?
    private var input: FileHandle?
    private var buffer = LineBuffer()
    private var generation = 0
    private var nextID = 0
    private var initialized = false
    private var startWaiters: [() -> Void] = []
    private var pending: [Int: (completion: (Any?, Bool) -> Void, timeout: DispatchWorkItem)] = [:]

    init(path: String = CuaPin.appPath + "/Contents/MacOS/cua-driver") {
        self.driverPath = path
    }

    deinit { teardown(failWaiters: false) }

    /// Called when the driver daemon is restarted (Stop): drop the old bridge.
    func reset() {
        teardown(failWaiters: true)
    }

    // MARK: WindowRaising

    func bringToFront(pid: Int, windowID: Int, completion: @escaping (Bool) -> Void) {
        callTool("bring_to_front", arguments: ["pid": pid, "window_id": windowID], timeout: 4.5) { result in
            guard let result else { completion(false); return }
            if (result["isError"] as? Bool) != true {
                completion(true)
                return
            }
            // A sheet attached to the target makes the driver report the exact
            // window as unverified (isError true) even though it raised the app
            // and the target stays visible under the sheet. Treat that as a
            // successful raise; the gate still requires the window above to be a
            // confirmed sheet before it counts the target as in front.
            let structured = result["structuredContent"] as? [String: Any]
            let observed = structured?["observed"] as? [String: Any]
            let effect = structured?["exact_window_effect"] as? [String: Any]
            let raised = (observed?["front_process_matches_target"] as? Bool) == true
                && (effect?["target_visible_ordinary"] as? Bool) == true
            completion(raised)
        }
    }

    func listWindows(pid: Int?, completion: @escaping ([FrontWindowInfo]) -> Void) {
        var arguments: [String: Any] = [:]
        if let pid { arguments["pid"] = pid }
        callTool("list_windows", arguments: arguments, timeout: 3.0) { result in
            guard let result else { completion([]); return }
            let structured = result["structuredContent"] as? [String: Any]
            let raw = structured?["windows"] as? [[String: Any]] ?? []
            completion(raw.compactMap { Self.window(from: $0) })
        }
    }

    // MARK: JSON-RPC over stdio

    private func whenReady(_ work: @escaping () -> Void) {
        if initialized, process?.isRunning == true {
            work()
            return
        }
        startWaiters.append(work)
        ensureStarted()
    }

    private func ensureStarted() {
        if let child = process, child.isRunning { return }
        launch()
    }

    private func launch() {
        teardown(failWaiters: false)
        let child = Process()
        child.executableURL = URL(fileURLWithPath: driverPath)
        child.arguments = ["mcp"]
        let stdin = Pipe(), stdout = Pipe()
        child.standardInput = stdin
        child.standardOutput = stdout
        child.standardError = FileHandle.nullDevice
        child.environment = ProcessInfo.processInfo.environment
        generation += 1
        let current = generation
        let lines = LineBuffer()
        buffer = lines
        stdout.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let chunk = handle.availableData
            if chunk.isEmpty {
                handle.readabilityHandler = nil
                DispatchQueue.main.async { self?.ended(current) }
                return
            }
            for line in lines.append(chunk) {
                guard let object = try? JSONSerialization.jsonObject(with: line) as? [String: Any] else { continue }
                DispatchQueue.main.async { self?.receive(object, generation: current) }
            }
        }
        do {
            try child.run()
        } catch {
            finishStartWaiters()
            return
        }
        process = child
        input = stdin.fileHandleForWriting
        initialized = false
        let rid = nextRequestID()
        let body: [String: Any] = [
            "jsonrpc": "2.0", "id": rid, "method": "initialize",
            "params": [
                "protocolVersion": "2025-06-18", "capabilities": [:],
                "clientInfo": ["name": "DeskAgent", "version": "1"],
            ],
        ]
        register(rid: rid, timeout: 4.0) { [weak self] result, _ in
            guard let self else { return }
            guard result != nil else {
                self.teardown(failWaiters: true)
                return
            }
            self.write(["jsonrpc": "2.0", "method": "notifications/initialized", "params": [:]])
            self.initialized = true
            let waiting = self.startWaiters
            self.startWaiters = []
            for item in waiting { item() }
        }
        write(body)
    }

    private func finishStartWaiters() {
        let waiting = startWaiters
        startWaiters = []
        for item in waiting { item() }
    }

    // MARK: Ready-only instant dispatch

    /// Monotonic epoch bumped on every teardown and relaunch so bound handles
    /// invalidate when this driver connection restarts.
    var connectionEpoch: Int { generation }

    var isReadyForInstantCall: Bool {
        initialized && process?.isRunning == true && input != nil
    }

    func warmConnection() {
        ensureStarted()
    }

    func callToolReplyIfReady(
        _ name: String,
        arguments: [String: Any],
        timeout: TimeInterval,
        completion: @escaping (DriverToolReply) -> Void
    ) -> Bool {
        guard Thread.isMainThread else {
            return false
        }
        guard isReadyForInstantCall else {
            ensureStarted()
            return false
        }
        let rid = nextRequestID()
        let body: [String: Any] = [
            "jsonrpc": "2.0", "id": rid, "method": "tools/call",
            "params": ["name": name, "arguments": arguments],
        ]
        guard let data = try? JSONSerialization.data(withJSONObject: body), let handle = input else {
            return false
        }
        register(rid: rid, timeout: timeout) { result, isRPCError in
            if isRPCError, let dict = result as? [String: Any] {
                completion(.rpcError(dict))
            } else if let dict = result as? [String: Any] {
                completion(.result(dict))
            } else {
                completion(.noReply)
            }
        }
        do {
            try handle.write(contentsOf: data + Data([0x0A]))
        } catch {
            // Write may or may not have reached the driver; teardown fails pending as noReply.
            reset()
        }
        return true
    }

    private func callTool(_ name: String, arguments: [String: Any], timeout: TimeInterval,
                          completion: @escaping ([String: Any]?) -> Void) {
        whenReady { [weak self] in
            guard let self else { completion(nil); return }
            guard self.process?.isRunning == true, self.initialized else { completion(nil); return }
            let rid = self.nextRequestID()
            self.register(rid: rid, timeout: timeout) { result, _ in
                completion(result as? [String: Any])
            }
            let body: [String: Any] = [
                "jsonrpc": "2.0", "id": rid, "method": "tools/call",
                "params": ["name": name, "arguments": arguments],
            ]
            self.write(body)
        }
    }

    private func nextRequestID() -> Int {
        nextID += 1
        return nextID
    }

    private func register(rid: Int, timeout: TimeInterval, completion: @escaping (Any?, Bool) -> Void) {
        let item = DispatchWorkItem { [weak self] in
            guard let self, let waiting = self.pending.removeValue(forKey: rid) else { return }
            waiting.timeout.cancel()
            waiting.completion(nil, false)
        }
        pending[rid] = (completion, item)
        DispatchQueue.main.asyncAfter(deadline: .now() + max(0.05, timeout), execute: item)
    }

    private func write(_ object: [String: Any]) {
        guard let input, let data = try? JSONSerialization.data(withJSONObject: object) else { return }
        do {
            try input.write(contentsOf: data + Data([0x0A]))
        } catch {
            reset()
        }
    }

    private func receive(_ object: [String: Any], generation current: Int) {
        guard current == generation else { return }
        guard let number = object["id"] as? NSNumber,
              let waiting = pending.removeValue(forKey: number.intValue) else { return }
        waiting.timeout.cancel()
        if let error = object["error"] as? [String: Any] {
            waiting.completion(error, true)
        } else {
            waiting.completion(object["result"], false)
        }
    }

    private func ended(_ current: Int) {
        guard current == generation else { return }
        teardown(failWaiters: true)
    }

    private func teardown(failWaiters: Bool) {
        generation += 1
        let child = process
        let handle = input
        process = nil
        input = nil
        initialized = false
        try? handle?.close()
        let waiting = pending
        pending.removeAll()
        for (_, item) in waiting {
            item.timeout.cancel()
            item.completion(nil, false)
        }
        if let child, child.isRunning { child.terminate() }
        if failWaiters {
            let leftover = startWaiters
            startWaiters = []
            for item in leftover { item() }
        }
    }

    private static func window(from raw: [String: Any]) -> FrontWindowInfo? {
        let wid = int(raw["window_id"]) ?? int(raw["windowID"])
        let pid = int(raw["pid"])
        guard let wid, let pid else { return nil }
        var bounds = CGRect.zero
        if let b = raw["bounds"] as? [String: Any] {
            bounds = CGRect(x: number(b["x"]) ?? 0, y: number(b["y"]) ?? 0,
                            width: number(b["width"]) ?? 0, height: number(b["height"]) ?? 0)
        }
        return FrontWindowInfo(
            windowID: wid, pid: pid_t(pid), layer: int(raw["layer"]) ?? 0, bounds: bounds,
            isOnScreen: (raw["is_on_screen"] as? Bool) ?? false,
            ownerName: raw["app_name"] as? String, title: raw["title"] as? String,
            zIndex: int(raw["z_index"]))
    }
}

// MARK: - Helpers

private func int(_ value: Any?) -> Int? {
    if let number = value as? NSNumber { return number.intValue }
    if let value = value as? Int { return value }
    if let text = value as? String { return Int(text) }
    return nil
}

private func number(_ value: Any?) -> CGFloat? {
    if let n = value as? NSNumber { return CGFloat(n.doubleValue) }
    if let d = value as? Double { return CGFloat(d) }
    if let i = value as? Int { return CGFloat(i) }
    return nil
}

/// Called on the main thread after a tool finishes (PostToolUse hook). The gate learns
/// snapshot ids and browser tabs from reads and raises the window opened by launch_app.
protocol FrontWindowObserving: AnyObject {
    func postToolUse(tool: String, toolUseID: String?, input: [String: Any], response: Any?,
                     completion: @escaping () -> Void)
    func postToolUse(tool: String, toolUseID: String?, input: [String: Any], response: Any?,
                     completion: @escaping (String?) -> Void)
}

extension FrontWindowObserving {
    func postToolUse(tool: String, toolUseID: String?, input: [String: Any], response: Any?,
                     completion: @escaping (String?) -> Void) {
        postToolUse(tool: tool, toolUseID: toolUseID, input: input, response: response) {
            completion(nil)
        }
    }
}

// MARK: - The gate

/// Keeps every acting tool in the window the owner can see. Main-thread only.
final class FrontWindowGate: ActionGate, FrontWindowObserving {
    struct ResolvedTarget: Equatable {
        let pid: pid_t
        let windowID: Int
    }

    private struct BrowserBinding {
        let pid: pid_t
        let windowID: Int
        var tabs: [String: Bool]
    }

    private struct TargetPlan {
        let target: ResolvedTarget?
        let arguments: [String: Any]
        let isKeyboard: Bool
        let needsFrontCheck: Bool
    }

    private enum StepShape {
        case toolArgs, toolFields, keyed(String), checkOnly
    }

    private struct ParsedStep {
        let index: Int
        let original: [String: Any]
        let tool: String
        let args: [String: Any]
        let shape: StepShape
        let isActing: Bool
    }

    private enum ResolveOutcome {
        case success(TargetPlan)
        case failure(reason: String, code: String)
    }

    static let pausedReason = "DeskAgent is paused by the owner. Stop working now and wait: tell the owner you are paused and do not call more tools until they say continue."
    static let desktopReason = "Desktop-wide actions aren't allowed because they go to whatever window is in front. Name the window with pid and window_id."
    static let missingTargetReason = "DeskAgent needs the exact window for this action. Include pid and window_id from list_windows in the call."
    static let unknownTokenReason = "DeskAgent can't tell which window that element_token belongs to. Call get_window_state with pid and window_id again, then use the new token or include pid and window_id."
    static let tokenMismatchReason = "That element_token belongs to a different window than the pid and window_id given. Call get_window_state for the window you want and use its token and pid and window_id."
    static let runScriptReason = "run_script is not allowed because DeskAgent can't check which window each scripted action would use. Use run_steps with pid and window_id instead."
    static let multiAppReason = "A run_steps batch may only work in one app. Use one batch per app, naming pid and window_id."
    static let multiWindowReason = "A run_steps batch may only work in one window. Use one batch per app and window, naming pid and window_id."
    static let batchUnreadableReason = "DeskAgent couldn't read that run_steps batch, so it was not run. Each step must name a tool, or contain only wait_for, expect or timeout_ms checks."
    static let batchEmptyReason = "run_steps needs at least one step."
    static let batchUnknownToolReason = "That tool can't run inside run_steps. A batch step may only use click, double_click, right_click, set_value, type_text, press_key, hotkey, scroll, drag, move_cursor, get_window_state or zoom. Call other tools directly."
    static let lookAgainReason = "The last batch was stopped because another window of the same app came to the front. Read the window again with get_window_state or list_windows before the next action, because it may show something different."
    static let unsupportedReason = "That tool isn't covered by DeskAgent's window check, so it was not run. Use the window actions instead."
    static let ownPanelReason = "DeskAgent's own panel is not a target. Choose the app window to work in."
    static let typingReason = "The owner is typing in DeskAgent. Wait for them to finish, then try again."
    static let panelKeyboardReason = "DeskAgent's panel still has the keyboard, so nothing was typed. Try again."
    static let bringFailedReason = "Couldn't bring the target window to the front, so nothing was sent to any window. Bring the window into view or try again."

    static let actingTools: Set<String> = [
        "click", "double_click", "right_click", "type_text", "set_value", "press_key", "hotkey",
        "scroll", "drag", "invoke_menu", "run_steps", "draw",
        "browser_click", "browser_type", "browser_navigate", "browser_select", "browser_pointer",
        "browser_prepare", "browser_dialog", "browser_download", "browser_set_input_files",
        "browser_motion_policy",
    ]
    static let keyboardTools: Set<String> = ["type_text", "press_key", "hotkey"]
    static let deliveryModeTools: Set<String> = [
        "click", "double_click", "right_click", "type_text", "press_key", "hotkey", "scroll", "drag",
        "invoke_menu", "run_steps", "browser_click", "browser_pointer", "browser_dialog", "browser_prepare",
    ]
    /// The only tools a run_steps step may use: the driver's own step tools
    /// (move_cursor is a non-acting step) and the reads it documents skipping.
    static let batchStepTools: Set<String> = [
        "click", "double_click", "right_click", "set_value", "type_text", "press_key",
        "hotkey", "scroll", "drag", "move_cursor",
    ]
    static let batchReadTools: Set<String> = ["get_window_state", "zoom"]

    /// Key names the model uses for symbols, and symbols typed with type_text.
    static let symbolKeyNames: [String: String] = [
        "multiply": "*", "asterisk": "*", "plus": "+", "add": "+", "minus": "-",
        "subtract": "-", "divide": "/", "slash": "/", "equal": "=", "equals": "=",
        "percent": "%", "period": ".", "decimal": ".", "comma": ",",
    ]
    static let forbiddenModifiers: Set<String> = ["cmd", "command", "ctrl", "control", "option", "alt", "fn"]
    static let typeTextArgumentKeys: Set<String> = [
        "pid", "window_id", "element_token", "target", "scope", "session", "delivery_mode",
        "post_action_wait", "delay_ms",
    ]
    static let passThroughExtra: Set<String> = [
        "bring_to_front", "launch_app", "zoom", "verify_state", "start_session", "end_session",
        "move_cursor", "clipboard_write", "set_window_frame", "set_agent_cursor_enabled",
        "set_agent_cursor_motion", "set_agent_cursor_theme",
    ]
    /// Reads that tell the model what a window looks like now, so they clear the
    /// "look again before acting" requirement after an interrupted batch.
    static let lookTools: Set<String> = [
        "get_window_state", "list_windows", "get_desktop_state", "get_browser_state",
        "verify_state", "list_apps",
    ]
    static let systemBundlePrefixes: [String] = [
        "com.apple.appkit.xpc.", "com.apple.SecurityAgent", "com.apple.loginwindow",
        "com.apple.SystemUIServer", "com.apple.dock", "com.apple.controlcenter",
        "com.apple.notificationcenterui", "com.apple.UserNotificationCenter", "com.apple.WindowManager",
        "com.apple.viewbridge", "com.apple.TextInputMenuAgent", "com.apple.TextInputSwitcher",
        "com.apple.universalaccess",
    ]

    static func shortTool(_ raw: String) -> String {
        raw.replacingOccurrences(of: "mcp__cua__", with: "")
            .replacingOccurrences(of: "mcp__desk__", with: "")
    }

    // MARK: Injectable environment (live by default)

    var frontmostPid: () -> pid_t? = { NSWorkspace.shared.frontmostApplication?.processIdentifier }
    var windows: () -> [FrontWindowInfo] = { FrontWindowInfo.onScreen() }
    /// Every window of every app, including minimised, hidden and off-Space ones.
    var allWindows: () -> [FrontWindowInfo] = { FrontWindowInfo.list(optionOnScreenOnly: false) }
    var screens: () -> [CGRect] = { FrontWindowInfo.screenFrames() }
    var runningApps: () -> [FrontRunningApp] = {
        NSWorkspace.shared.runningApplications.map {
            FrontRunningApp(pid: $0.processIdentifier, name: $0.localizedName ?? "",
                            bundleID: $0.bundleIdentifier)
        }
    }
    var raiser: WindowRaising = DriverMCPClient()
    var panel: () -> PanelKeyboardState? = { nil }
    var isPaused: () -> Bool = { false }
    var onPause: () -> Void = {}
    /// True while another running task works in this app. Its own window check brings
    /// that app forward, so the change of app is not the owner's.
    var isOtherTaskTarget: (pid_t) -> Bool = { _ in false }
    /// Called when an in-flight run_steps batch was stopped because an existing
    /// non-target window of the same app came to the front. The app stops the
    /// driver and tells the model it must look again.
    var onInterruptBatch: (() -> Void)?
    var onFocusChange: (() -> Void)?
    var clock: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }
    var schedule: (TimeInterval, @escaping () -> Void) -> Void = { delay, work in
        DispatchQueue.main.asyncAfter(deadline: .now() + max(0, delay), execute: work)
    }
    var appNameForPid: (pid_t) -> String? = {
        RunLog.appName(tool: "click", input: ["pid": Int($0)])
    }
    var gateLimit: () -> TimeInterval = { ActionGateRunner.limit }
    var log: RunLog?
    var bringLimit: TimeInterval = 1.5
    var typingQuiet: TimeInterval = 1.5
    var pollInterval: TimeInterval = 0.04
    var watchInterval: TimeInterval = 0.025
    var switchWindow: TimeInterval = 10.0
    var switchLimit: Int = 2

    // MARK: State (main thread only)

    private struct BatchWatch {
        let key: String
        let token: Int
        let target: ResolvedTarget
        let existing: Set<Int>
        let display: CGRect?
    }

    private var snapshots: [String: ResolvedTarget] = [:]
    private var browserBindings: [String: BrowserBinding] = [:]
    private var recentTargets: [String: ResolvedTarget] = [:]
    private var activeTarget: ResolvedTarget?
    private var watchers: [String: BatchWatch] = [:]
    private var watchCounter = 0
    private var needsLookAgain = false
    /// Sheets confirmed by watching them stay above a window after that window
    /// was raised: target key "pid:windowID" -> sheet window ids.
    private var confirmedSheets: [String: Set<Int>] = [:]
    private var targetPid: pid_t?
    private var expectedActivations: [(pid: pid_t, until: TimeInterval)] = []
    private var ownerSwitches: [TimeInterval] = []
    private var lastOwnerApp: pid_t?
    private var lastOwnerSwitchAt: TimeInterval = 0
    private var lastTargetActivationAt: TimeInterval = 0
    private var lastFrontPid: pid_t?
    private var observer: NSObjectProtocol?

    init(log: RunLog? = nil) {
        self.log = log
        lastFrontPid = NSWorkspace.shared.frontmostApplication?.processIdentifier
        observer = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didActivateApplicationNotification, object: nil, queue: .main
        ) { [weak self] note in
            guard let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication
            else { return }
            self?.noteActivation(pid: app.processIdentifier, bundleID: app.bundleIdentifier)
        }
    }

    deinit {
        if let observer { NSWorkspace.shared.notificationCenter.removeObserver(observer) }
    }

    /// Called when the driver daemon is stopped for a Stop: drop the stale bridge.
    func driverDidReset() {
        (raiser as? DriverMCPClient)?.reset()
    }

    // MARK: Owner switches

    func noteActivation(pid: pid_t, bundleID: String?) {
        let now = clock()
        expectedActivations.removeAll { $0.until < now }
        if pid == getpid() { lastFrontPid = pid; return }
        if lastFrontPid == pid { return }
        lastFrontPid = pid
        onFocusChange?()
        ownerSwitches.removeAll { now - $0 > switchWindow }
        if pid == targetPid {
            // Our bring, the driver briefly fronting the target for a foreground
            // step, or the target app raising one of its own windows.
            lastTargetActivationAt = now
            return
        }
        if isPaused() { return }
        guard targetPid != nil else { return }
        if let index = expectedActivations.firstIndex(where: { $0.pid == pid }) {
            expectedActivations.remove(at: index)
            return
        }
        if let bundleID, Self.systemBundlePrefixes.contains(where: { bundleID.hasPrefix($0) }) { return }
        if isOtherTaskTarget(pid) { return }
        // Foreground delivery briefly fronts the target and restores the owner's
        // app after each step; do not count that restore as a second switch.
        if lastOwnerApp == pid, lastTargetActivationAt > lastOwnerSwitchAt,
           now - lastTargetActivationAt < 0.4 {
            return
        }
        ownerSwitches.append(now)
        lastOwnerApp = pid
        lastOwnerSwitchAt = now
        if ownerSwitches.count >= switchLimit {
            ownerSwitches.removeAll()
            lastOwnerApp = nil
            onPause()
        }
    }

    private func expectActivation(pid: pid_t, seconds: TimeInterval = 3.0) {
        let now = clock()
        expectedActivations.removeAll { $0.until < now }
        expectedActivations.append((pid, now + seconds))
    }

    /// True when this task works in the app or is bringing it forward now.
    func isBringingForward(_ pid: pid_t) -> Bool {
        let now = clock()
        return targetPid == pid || expectedActivations.contains { $0.pid == pid && $0.until >= now }
    }

    private func setTarget(_ pid: pid_t) {
        if targetPid != pid {
            targetPid = pid
            ownerSwitches.removeAll()
        }
    }

    /// Clear the target and owner-switch history between tasks and on Stop, so
    /// switches before one task cannot count towards pausing the next.
    func resetOwnerTracking() {
        targetPid = nil
        activeTarget = nil
        ownerSwitches.removeAll()
        lastOwnerApp = nil
        lastOwnerSwitchAt = 0
        lastTargetActivationAt = 0
    }

    /// Bounds of the window the gate last allowed work in, in global screen
    /// points (top-left origin), while that window still exists.
    func activeTargetBounds() -> CGRect? {
        guard let activeTarget else { return nil }
        return windows().first {
            $0.windowID == activeTarget.windowID && $0.pid == activeTarget.pid && $0.layer == 0
        }?.bounds
    }

    // MARK: ActionGate

    func check(tool rawTool: String, arguments rawArguments: [String: Any], state: ActionState,
               completion: @escaping (GateDecision) -> Void) throws {
        let startedAt = clock()
        let (tool, arguments) = normalized(tool: Self.shortTool(rawTool), arguments: rawArguments)
        if tool.isEmpty { completion(.denyWithCode(Self.unsupportedReason, code: "bad_tool")); return }
        let pureRead = PromptAgent.readOnlyTools.contains(tool)
            || ["zoom", "verify_state"].contains(tool)
            || (tool == "browser_dialog" && (arguments["action"] as? String) == "inspect")
        if pureRead {
            if Self.lookTools.contains(tool) { needsLookAgain = false }
            completion(.allow)
            return
        }
        if isPaused() { completion(.denyWithCode(Self.pausedReason, code: "paused")); return }
        if needsLookAgain { completion(.denyWithCode(Self.lookAgainReason, code: "look_again")); return }
        if isPassThrough(tool, arguments) {
            if tool == "launch_app" {
                let sanitized = Self.sanitizedLaunchArguments(arguments)
                if sanitized.count != arguments.count || !Self.sameArguments(sanitized, arguments) {
                    completion(.allowWithChanges(sanitized))
                } else {
                    completion(.allow)
                }
                return
            }
            if tool == "bring_to_front", let pid = int(arguments["pid"]) {
                expectActivation(pid: pid_t(pid))
            }
            completion(.allow)
            return
        }
        if tool == "run_script" { completion(.denyWithCode(Self.runScriptReason, code: "bad_tool")); return }
        guard Self.actingTools.contains(tool) else {
            completion(.denyWithCode(Self.unsupportedReason, code: "bad_tool"))
            return
        }
        resolve(tool: tool, arguments: arguments) { [weak self] outcome in
            guard let self else { return }
            switch outcome {
            case .failure(let reason, let code):
                completion(.denyWithCode(reason, code: code))
            case .success(let plan):
                self.proceed(tool: tool, plan: plan, state: state, startedAt: startedAt,
                             completion: completion)
            }
        }
    }

    // MARK: Symbol keys -> type_text

    /// press_key and hotkey sometimes carry a symbol the model names in words
    /// ("multiply") or as one symbol character, which the driver's key grammar
    /// rejects. Turn those into type_text with the symbol. Combinations with cmd,
    /// ctrl, option or fn are never touched; shift+digit/punctuation is left alone
    /// because the driver applies shift correctly.
    private func normalized(tool: String, arguments: [String: Any]) -> (String, [String: Any]) {
        if let converted = convertedToText(tool: tool, arguments: arguments) {
            return ("type_text", converted)
        }
        return (tool, arguments)
    }

    private func convertedToText(tool: String, arguments: [String: Any]) -> [String: Any]? {
        if tool == "press_key" {
            guard let rawKey = arguments["key"] as? String else { return nil }
            let key = rawKey.trimmingCharacters(in: .whitespacesAndNewlines)
            let modifiers = (arguments["modifiers"] as? [String] ?? []).map { $0.lowercased() }
            if modifiers.contains(where: Self.forbiddenModifiers.contains) { return nil }
            guard modifiers.allSatisfy({ $0 == "shift" }) else { return nil }
            if let symbol = Self.symbolKeyNames[key.lowercased()] {
                return Self.textArguments(from: arguments, text: symbol)
            }
            if key.count == 1, let character = key.first, !character.isLetter,
               !character.isNumber, !character.isWhitespace {
                return Self.textArguments(from: arguments, text: key)
            }
            return nil
        }
        if tool == "hotkey" {
            guard let keys = arguments["keys"] as? [String], keys.count >= 2 else { return nil }
            let modifiers = keys.dropLast().map { $0.lowercased() }
            if modifiers.contains(where: Self.forbiddenModifiers.contains) { return nil }
            guard modifiers.allSatisfy({ $0 == "shift" }) else { return nil }
            let key = keys[keys.count - 1]
            if let symbol = Self.symbolKeyNames[key.lowercased()] {
                return Self.textArguments(from: arguments, text: symbol)
            }
            if key.count == 1, let character = key.first, !character.isLetter,
               !character.isNumber, !character.isWhitespace {
                return Self.textArguments(from: arguments, text: key)
            }
            return nil
        }
        return nil
    }

    private static func textArguments(from arguments: [String: Any], text: String) -> [String: Any] {
        var converted: [String: Any] = ["text": text]
        for (key, value) in arguments where Self.typeTextArgumentKeys.contains(key) {
            converted[key] = value
        }
        return converted
    }

    /// launch_app options this product never wants: a second copy of a running
    /// app, extra argv, and a WebKit inspector port.
    static func sanitizedLaunchArguments(_ arguments: [String: Any]) -> [String: Any] {
        var changed = arguments
        changed.removeValue(forKey: "creates_new_application_instance")
        changed.removeValue(forKey: "additional_arguments")
        changed.removeValue(forKey: "webkit_inspector_port")
        return changed
    }

    private static func sameArguments(_ lhs: [String: Any], _ rhs: [String: Any]) -> Bool {
        guard lhs.count == rhs.count else { return false }
        for (key, value) in lhs {
            guard let other = rhs[key] else { return false }
            if let a = value as? NSObject, let b = other as? NSObject, a.isEqual(b) { continue }
            return false
        }
        return true
    }

    private func isPassThrough(_ tool: String, _ arguments: [String: Any]) -> Bool {
        if tool == "browser_dialog", (arguments["action"] as? String) == "inspect" { return true }
        if tool == "browser_prepare", int(arguments["pid"]) == nil { return true }
        if tool == "launch_app" { return true }
        if Self.passThroughExtra.contains(tool) { return true }
        if Self.actingTools.contains(tool) { return false }
        if tool == "run_script" { return false }
        return PromptAgent.readOnlyTools.contains(tool)
    }

    // MARK: Proceed: panel, front check, bring

    private func proceed(tool: String, plan: TargetPlan, state: ActionState, startedAt: TimeInterval,
                         completion: @escaping (GateDecision) -> Void) {
        if !plan.needsFrontCheck {
            completion(.allow)
            return
        }
        guard let target = plan.target else {
            completion(.allow)
            return
        }
        if isPaused() { completion(.denyWithCode(Self.pausedReason, code: "paused")); return }
        if plan.isKeyboard, let panel = panel() {
            if panel.hasKeyboard {
                if let since = panel.secondsSinceLastKey(), since >= 0, since < typingQuiet {
                    let remaining = typingQuiet - since
                    let budget = gateLimit() - (clock() - state.startedAt)
                    if remaining + 0.05 >= budget {
                        completion(.denyWithCode(Self.typingReason, code: "owner_typing"))
                    } else {
                        completion(.wait(remaining))
                    }
                    return
                }
                panel.handBackKeyboard()
                if panel.hasKeyboard {
                    completion(.denyWithCode(Self.panelKeyboardReason, code: "panel_keyboard"))
                    return
                }
            }
        }
        if isInFront(target) {
            finalise(tool: tool, plan: plan, target: target, state: state, startedAt: startedAt,
                     switched: false, attempt: 0, completion: completion)
            return
        }
        bringAndVerify(tool: tool, plan: plan, target: target, state: state, startedAt: startedAt,
                       attempt: 0, completion: completion)
    }

    private func finalise(tool: String, plan: TargetPlan, target: ResolvedTarget, state: ActionState,
                          startedAt: TimeInterval, switched: Bool, attempt: Int,
                          completion: @escaping (GateDecision) -> Void) {
        if isPaused() { completion(.denyWithCode(Self.pausedReason, code: "paused")); return }
        if plan.isKeyboard, let panel = panel(), panel.hasKeyboard {
            completion(.denyWithCode(Self.panelKeyboardReason, code: "panel_keyboard"))
            return
        }
        guard isInFront(target) else {
            if attempt < 2 {
                bringAndVerify(tool: tool, plan: plan, target: target, state: state,
                               startedAt: startedAt, attempt: attempt + 1, completion: completion)
            } else {
                logFrontCheck(tool: tool, target: target, switched: true,
                              duration: clock() - startedAt)
                completion(.denyWithCode(Self.bringFailedReason, code: "not_front"))
            }
            return
        }
        let previousTarget = activeTarget
        setTarget(target.pid)
        activeTarget = target
        if let previousTarget, previousTarget != target { onFocusChange?() }
        if let id = state.toolUseID {
            if recentTargets.count > 200 { recentTargets.removeAll() }
            recentTargets[id] = target
        }
        logFrontCheck(tool: tool, target: target, switched: switched, duration: clock() - startedAt)
        if tool == "run_steps" { startWatcher(toolUseID: state.toolUseID, target: target) }
        completion(.allowWithChanges(plan.arguments))
    }

    private func bringAndVerify(tool: String, plan: TargetPlan, target: ResolvedTarget,
                                state: ActionState, startedAt: TimeInterval, attempt: Int,
                                completion: @escaping (GateDecision) -> Void) {
        let budget = min(bringLimit, gateLimit() - (clock() - state.startedAt) - 0.15)
        let deadline = clock() + budget
        if budget <= 0.02 {
            logFrontCheck(tool: tool, target: target, switched: true, duration: clock() - startedAt)
            completion(.denyWithCode(Self.bringFailedReason, code: "not_front"))
            return
        }
        var finished = false
        let failed: () -> Void = { [weak self] in
            guard let self, !finished else { return }
            finished = true
            self.logFrontCheck(tool: tool, target: target, switched: true,
                               duration: self.clock() - startedAt)
            completion(.denyWithCode(Self.bringFailedReason, code: "not_front"))
        }
        let succeed: () -> Void = { [weak self] in
            guard let self, !finished else { return }
            finished = true
            self.finalise(tool: tool, plan: plan, target: target, state: state,
                          startedAt: startedAt, switched: true, attempt: attempt + 1,
                          completion: completion)
        }
        expectActivation(pid: target.pid, seconds: budget + 3.0)
        raiser.bringToFront(pid: Int(target.pid), windowID: target.windowID) { [weak self] success in
            guard let self, !finished else { return }
            if success {
                // A separate window goes behind the target when it is raised; a
                // sheet attached to it stays above. Only after a successful raise
                // do we accept a remaining window above as a confirmed sheet.
                _ = self.confirmSheetsAfterRaise(for: target)
            }
            guard self.clock() < deadline, self.isInFront(target) else { return }
            succeed()
        }
        schedule(min(pollInterval, max(0.005, deadline - clock()))) { [weak self] in
            guard let self, !finished else { return }
            self.pollForFront(target: target, deadline: deadline, isFinished: { finished },
                              onFront: succeed, onTimeout: failed)
        }
    }

    private func pollForFront(target: ResolvedTarget, deadline: TimeInterval,
                              isFinished: @escaping () -> Bool,
                              onFront: @escaping () -> Void, onTimeout: @escaping () -> Void) {
        if isFinished() { return }
        if clock() >= deadline { onTimeout(); return }
        if isInFront(target) { onFront(); return }
        let delay = min(pollInterval, max(0.005, deadline - clock()))
        schedule(delay) { [weak self] in
            guard let self, !isFinished() else { return }
            self.pollForFront(target: target, deadline: deadline, isFinished: isFinished,
                              onFront: onFront, onTimeout: onTimeout)
        }
    }

    private func logFrontCheck(tool: String, target: ResolvedTarget, switched: Bool, duration: Double) {
        log?.frontCheck(tool: tool, app: appNameForPid(target.pid), switched: switched,
                        duration: max(0, duration))
    }

    // MARK: Front check (in-process, cheap)

    func snapshotTarget(for token: String) -> ResolvedTarget? {
        guard let snapshot = Self.snapshotID(from: token) else { return nil }
        return snapshots[snapshot]
    }

    func browserTarget(for targetID: String) -> ResolvedTarget? {
        guard let binding = browserBindings[targetID] else { return nil }
        return ResolvedTarget(pid: binding.pid, windowID: binding.windowID)
    }

    /// True while the window exists, on this Space or another, at any level.
    func windowExists(pid: pid_t, windowID: Int) -> Bool {
        windows().contains { $0.pid == pid && $0.windowID == windowID }
            || allWindows().contains { $0.pid == pid && $0.windowID == windowID }
    }

    func runningAppTarget(for query: String) -> FrontRunningApp? {
        findRunningApp(query)
    }

    func bundleID(forPid pid: pid_t) -> String? {
        runningApps().first(where: { $0.pid == pid })?.bundleID
    }

    /// True when the target window is the window in front of its app on its display, the
    /// app is frontmost, and the window is on screen (not minimised, hidden or on another Space).
    /// A window above the target always counts as not in front unless it is a sheet
    /// already confirmed by staying above the target after a successful raise.
    func isInFront(_ target: ResolvedTarget) -> Bool {
        guard let front = frontmostPid(), front == target.pid else { return false }
        let list = windows()
        guard let index = list.firstIndex(where: {
            $0.windowID == target.windowID && $0.pid == target.pid && $0.layer == 0
        }) else { return false }
        let targetWindow = list[index]
        guard targetWindow.isOnScreen else { return false }
        pruneConfirmedSheets(for: target, list: list)
        let confirmed = confirmedSheets[Self.targetKey(target)] ?? []
        let displayList = screens()
        let display = displayRect(for: targetWindow.bounds, screens: displayList)
        for earlier in list[..<index] {
            guard earlier.pid == target.pid, earlier.layer == 0, earlier.isOnScreen else { continue }
            guard earlier.windowID != target.windowID else { continue }
            let sameDisplay: Bool
            if let display {
                sameDisplay = displayRect(for: earlier.bounds, screens: displayList) == display
            } else {
                sameDisplay = true
            }
            guard sameDisplay else { continue }
            if confirmed.contains(earlier.windowID) { continue }
            if earlier.bounds.width >= 100 && earlier.bounds.height >= 80 { return false }
        }
        return true
    }

    private static func targetKey(_ target: ResolvedTarget) -> String {
        "\(target.pid):\(target.windowID)"
    }

    private func pruneConfirmedSheets(for target: ResolvedTarget, list: [FrontWindowInfo]) {
        let key = Self.targetKey(target)
        guard var set = confirmedSheets[key] else { return }
        let targetExists = list.contains {
            $0.windowID == target.windowID && $0.pid == target.pid && $0.layer == 0
        }
        if !targetExists {
            confirmedSheets.removeValue(forKey: key)
            return
        }
        let alive = Set(list.filter { $0.pid == target.pid && $0.layer == 0 && $0.isOnScreen }
            .map(\.windowID))
        set.formIntersection(alive)
        if set.isEmpty {
            confirmedSheets.removeValue(forKey: key)
        } else {
            confirmedSheets[key] = set
        }
    }

    /// Called only after bring_to_front reported success for the target. Any
    /// window still above the target that fits the sheet shape and is centred
    /// horizontally on it becomes a confirmed sheet for this target.
    @discardableResult
    private func confirmSheetsAfterRaise(for target: ResolvedTarget) -> Bool {
        let list = windows()
        guard let index = list.firstIndex(where: {
            $0.windowID == target.windowID && $0.pid == target.pid && $0.layer == 0
        }), list[index].isOnScreen else { return false }
        let targetWindow = list[index]
        let displayList = screens()
        let display = displayRect(for: targetWindow.bounds, screens: displayList)
        var added = false
        for earlier in list[..<index] {
            guard earlier.pid == target.pid, earlier.layer == 0, earlier.isOnScreen else { continue }
            if let display, let windowDisplay = displayRect(for: earlier.bounds, screens: displayList),
               windowDisplay != display {
                continue
            }
            if Self.isAttachedSheetShape(earlier, of: targetWindow) {
                let key = Self.targetKey(target)
                var set = confirmedSheets[key] ?? []
                set.insert(earlier.windowID)
                confirmedSheets[key] = set
                added = true
            }
        }
        return added
    }

    /// Shape test used only together with the raise behaviour and horizontal
    /// centring: inside the target frame, narrower and shorter, starting near its
    /// top, and centred within about 2 pt.
    static func isAttachedSheetShape(_ window: FrontWindowInfo, of target: FrontWindowInfo) -> Bool {
        guard window.pid == target.pid, window.windowID != target.windowID else { return false }
        let sheet = window.bounds, frame = target.bounds
        guard sheet.width > 0, sheet.height > 0, frame.width > 0, frame.height > 0 else { return false }
        let tolerance: CGFloat = 2
        guard sheet.width <= frame.width + tolerance,
              sheet.height >= 60, sheet.height < frame.height,
              sheet.minX >= frame.minX - tolerance, sheet.maxX <= frame.maxX + tolerance,
              sheet.minY >= frame.minY - tolerance, sheet.maxY <= frame.maxY + tolerance else { return false }
        guard (sheet.minY - frame.minY) <= min(140, frame.height * 0.5) else { return false }
        return abs(sheet.midX - frame.midX) <= tolerance
    }

    private func displayRect(for bounds: CGRect, screens: [CGRect]) -> CGRect? {
        guard !screens.isEmpty else { return nil }
        let center = CGPoint(x: bounds.midX, y: bounds.midY)
        if let hit = screens.first(where: { $0.contains(center) }) { return hit }
        var best: (CGRect, CGFloat)?
        for screen in screens {
            let overlap = screen.intersection(bounds)
            guard !overlap.isNull else { continue }
            let area = overlap.width * overlap.height
            if best == nil || area > best!.1 { best = (screen, area) }
        }
        return best?.0 ?? screens.first
    }

    // MARK: Resolution

    private func resolve(tool: String, arguments: [String: Any],
                         completion: @escaping (ResolveOutcome) -> Void) {
        if tool == "run_steps" {
            resolveRunSteps(arguments, completion: completion)
        } else if tool.hasPrefix("browser_") {
            resolveBrowser(tool: tool, arguments: arguments, completion: completion)
        } else {
            resolveSingle(tool: tool, arguments: arguments) { outcome in
                switch outcome {
                case .failure(let reason, let code):
                    completion(.failure(reason: reason, code: code))
                case .success(let plan):
                    completion(.success(plan))
                }
            }
        }
    }

    private func resolveBrowser(tool: String, arguments: [String: Any],
                                completion: @escaping (ResolveOutcome) -> Void) {
        if tool == "browser_prepare", int(arguments["pid"]) != nil, int(arguments["window_id"]) != nil {
            let target = ResolvedTarget(pid: pid_t(int(arguments["pid"])!), windowID: int(arguments["window_id"])!)
            finishSingle(tool: tool, arguments: arguments, target: target, injectIdentity: false,
                         completion: completion)
            return
        }
        guard let targetID = arguments["target_id"] as? String else {
            completion(.failure(reason: "DeskAgent needs the browser window for this action. Call get_browser_state with pid and window_id first.", code: "no_target"))
            return
        }
        guard let binding = browserBindings[targetID] else {
            completion(.failure(reason: "DeskAgent doesn't know which window that browser tab is in yet. Call get_browser_state with the browser's pid and window_id, then try again.", code: "no_target"))
            return
        }
        if let tabID = arguments["tab_id"] as? String, let active = binding.tabs[tabID], !active {
            completion(.failure(reason: "That browser tab is not the visible tab of its window. Select that tab in the browser window, call get_browser_state again so DeskAgent sees it, then try again.", code: "background_tab"))
            return
        }
        let target = ResolvedTarget(pid: binding.pid, windowID: binding.windowID)
        finishSingle(tool: tool, arguments: arguments, target: target, injectIdentity: false,
                     completion: completion)
    }

    private func resolveSingle(tool: String, arguments: [String: Any],
                               completion: @escaping (ResolveOutcome) -> Void) {
        if (arguments["scope"] as? String) == "desktop" {
            completion(.failure(reason: Self.desktopReason, code: "desktop_scope"))
            return
        }
        var targetObject: [String: Any]?
        if let t = arguments["target"] as? [String: Any] {
            if (t["kind"] as? String) == "desktop" {
                completion(.failure(reason: Self.desktopReason, code: "desktop_scope"))
                return
            }
            targetObject = t
        }
        let pidArg = int(arguments["pid"]) ?? int(targetObject?["pid"])
        let widArg = int(arguments["window_id"]) ?? int(targetObject?["window_id"])
        let token = arguments["element_token"] as? String
        let appArg = arguments["app"] as? String
        let windowArg = arguments["window"] as? String

        if let token {
            guard let snapshot = Self.snapshotID(from: token) else {
                completion(.failure(reason: Self.unknownTokenReason, code: "bad_token"))
                return
            }
            guard let mapped = snapshots[snapshot] else {
                completion(.failure(reason: Self.unknownTokenReason, code: "bad_token"))
                return
            }
            if let pidArg, pidArg != Int(mapped.pid) {
                completion(.failure(reason: Self.tokenMismatchReason, code: "bad_token"))
                return
            }
            if let widArg, widArg != mapped.windowID {
                completion(.failure(reason: Self.tokenMismatchReason, code: "bad_token"))
                return
            }
            finishSingle(tool: tool, arguments: arguments, target: mapped, injectIdentity: true,
                         completion: completion)
            return
        }
        if let pidArg, let widArg {
            finishSingle(tool: tool, arguments: arguments,
                         target: ResolvedTarget(pid: pid_t(pidArg), windowID: widArg),
                         injectIdentity: true, completion: completion)
            return
        }
        if let pidArg {
            let pid = pid_t(pidArg)
            if let wid = frontmostWindowID(forPid: pid) {
                finishSingle(tool: tool, arguments: arguments,
                             target: ResolvedTarget(pid: pid, windowID: wid),
                             injectIdentity: true, completion: completion)
                return
            }
            raiser.listWindows(pid: pidArg) { [weak self] list in
                guard let self else { return }
                if let wid = Self.frontWindowID(in: list, forPid: pid) {
                    self.finishSingle(tool: tool, arguments: arguments,
                                      target: ResolvedTarget(pid: pid, windowID: wid),
                                      injectIdentity: true, completion: completion)
                } else {
                    completion(.failure(reason: Self.missingTargetReason, code: "no_target"))
                }
            }
            return
        }
        if let appArg, !appArg.isEmpty {
            guard let app = findRunningApp(appArg) else {
                completion(.failure(reason: "The app \(appArg) isn't running, so there is no window to work in. Open it first or include pid and window_id.", code: "no_target"))
                return
            }
            if let windowArg, !windowArg.isEmpty {
                raiser.listWindows(pid: Int(app.pid)) { [weak self] list in
                    guard let self else { return }
                    let matches = list.filter {
                        $0.pid == app.pid && $0.layer == 0
                            && ($0.title ?? "").localizedCaseInsensitiveContains(windowArg)
                    }
                    if matches.count == 1 {
                        self.finishSingle(tool: tool, arguments: arguments,
                                          target: ResolvedTarget(pid: app.pid, windowID: matches[0].windowID),
                                          injectIdentity: true, completion: completion)
                    } else if matches.isEmpty {
                        completion(.failure(reason: "No window of \(app.name) matches that title. Call list_windows and name pid and window_id.", code: "no_target"))
                    } else {
                        completion(.failure(reason: "More than one window of \(app.name) matches that title. Call list_windows and name pid and window_id.", code: "no_target"))
                    }
                }
                return
            }
            if let wid = frontmostWindowID(forPid: app.pid) {
                finishSingle(tool: tool, arguments: arguments,
                             target: ResolvedTarget(pid: app.pid, windowID: wid),
                             injectIdentity: true, completion: completion)
                return
            }
            raiser.listWindows(pid: Int(app.pid)) { [weak self] list in
                guard let self else { return }
                if let wid = Self.frontWindowID(in: list, forPid: app.pid) {
                    self.finishSingle(tool: tool, arguments: arguments,
                                      target: ResolvedTarget(pid: app.pid, windowID: wid),
                                      injectIdentity: true, completion: completion)
                } else {
                    completion(.failure(reason: Self.missingTargetReason, code: "no_target"))
                }
            }
            return
        }
        completion(.failure(reason: Self.missingTargetReason, code: "no_target"))
    }

    private func finishSingle(tool: String, arguments: [String: Any], target: ResolvedTarget,
                              injectIdentity: Bool, completion: @escaping (ResolveOutcome) -> Void) {
        if target.pid == getpid() {
            completion(.failure(reason: Self.ownPanelReason, code: "own_panel"))
            return
        }
        var changed = arguments
        if injectIdentity {
            changed["pid"] = Int(target.pid)
            changed["window_id"] = target.windowID
        }
        if Self.deliveryModeTools.contains(tool) {
            changed["delivery_mode"] = "foreground"
        }
        completion(.success(TargetPlan(target: target, arguments: changed,
                                       isKeyboard: Self.keyboardTools.contains(tool),
                                       needsFrontCheck: true)))
    }

    private func resolveRunSteps(_ arguments: [String: Any],
                                 completion: @escaping (ResolveOutcome) -> Void) {
        guard let rawSteps = arguments["steps"] as? [Any] else {
            completion(.failure(reason: Self.batchUnreadableReason, code: "bad_batch"))
            return
        }
        guard !rawSteps.isEmpty else {
            completion(.failure(reason: Self.batchEmptyReason, code: "bad_batch"))
            return
        }
        let topPid = int(arguments["pid"])
        let topWindow = int(arguments["window_id"])
        let topApp = arguments["app"] as? String
        let topTitle = arguments["window"] as? String

        var parsed: [ParsedStep] = []
        var declaredPids = Set<Int>()
        var declaredApps = Set<String>()
        var declaredWindows = Set<Int>()
        var declaredTitles = Set<String>()
        let checkKeys: Set<String> = ["wait_for", "expect", "timeout_ms"]

        for (index, entry) in rawSteps.enumerated() {
            guard let step = entry as? [String: Any] else {
                completion(.failure(reason: Self.batchUnreadableReason, code: "bad_batch"))
                return
            }
            var toolName: String?
            var stepArgs: [String: Any] = [:]
            var shape: StepShape = .checkOnly
            if let rawTool = step["tool"] {
                guard let name = rawTool as? String, !name.isEmpty else {
                    completion(.failure(reason: Self.batchUnreadableReason, code: "bad_batch"))
                    return
                }
                toolName = Self.shortTool(name)
                if let explicit = step["args"] {
                    guard let dict = explicit as? [String: Any] else {
                        completion(.failure(reason: Self.batchUnreadableReason, code: "bad_batch"))
                        return
                    }
                    stepArgs = dict
                    shape = .toolArgs
                } else {
                    var rest = step
                    for key in ["tool", "args", "wait_for", "expect", "timeout_ms"] { rest.removeValue(forKey: key) }
                    stepArgs = rest
                    shape = .toolFields
                }
            } else {
                var keyedTools: [(String, [String: Any])] = []
                var otherKeys: [String] = []
                for (key, value) in step where !checkKeys.contains(key) {
                    if let dict = value as? [String: Any] {
                        keyedTools.append((key, dict))
                    } else {
                        otherKeys.append(key)
                    }
                }
                if !otherKeys.isEmpty || keyedTools.count > 1 {
                    completion(.failure(reason: Self.batchUnreadableReason, code: "bad_batch"))
                    return
                }
                if let first = keyedTools.first {
                    toolName = Self.shortTool(first.0)
                    stepArgs = first.1
                    shape = .keyed(first.0)
                } else {
                    guard step["wait_for"] != nil || step["expect"] != nil else {
                        completion(.failure(reason: Self.batchUnreadableReason, code: "bad_batch"))
                        return
                    }
                    parsed.append(ParsedStep(index: index, original: step, tool: "", args: [:],
                                             shape: .checkOnly, isActing: false))
                    continue
                }
            }
            guard var tool = toolName else {
                completion(.failure(reason: Self.batchUnreadableReason, code: "bad_batch"))
                return
            }
            var stepOriginal = step
            if let converted = self.convertedToText(tool: tool, arguments: stepArgs) {
                var newStep: [String: Any] = ["tool": "type_text", "args": converted]
                for key in ["wait_for", "expect", "timeout_ms"] {
                    if let value = step[key] { newStep[key] = value }
                }
                stepOriginal = newStep
                stepArgs = converted
                tool = "type_text"
                shape = .toolArgs
            }
            if Self.batchReadTools.contains(tool) {
                parsed.append(ParsedStep(index: index, original: stepOriginal, tool: tool, args: stepArgs,
                                         shape: shape, isActing: false))
                continue
            }
            guard Self.batchStepTools.contains(tool) else {
                completion(.failure(reason: Self.batchUnknownToolReason, code: "bad_batch"))
                return
            }
            guard tool != "move_cursor" else {
                parsed.append(ParsedStep(index: index, original: stepOriginal, tool: tool, args: stepArgs,
                                         shape: shape, isActing: false))
                continue
            }
            // An acting step: collect declared app/window identities for early multi-app refusal.
            let stepPid = int(stepArgs["pid"]) ?? topPid
            let stepApp = (stepArgs["app"] as? String) ?? topApp
            let stepWindow = int(stepArgs["window_id"]) ?? topWindow
            let stepTitle = (stepArgs["window"] as? String) ?? topTitle
            let hasToken = stepArgs["element_token"] != nil
            let hasTargetObject = stepArgs["target"] != nil
            if stepPid != nil || stepApp != nil || stepWindow != nil || stepTitle != nil
                || hasToken || hasTargetObject {
                if let p = stepPid { declaredPids.insert(p) }
                if let a = stepApp, !a.isEmpty { declaredApps.insert(a.lowercased()) }
                if let w = stepWindow { declaredWindows.insert(w) }
                if let t = stepTitle, !t.isEmpty { declaredTitles.insert(t.lowercased()) }
            }
            parsed.append(ParsedStep(index: index, original: stepOriginal, tool: tool, args: stepArgs,
                                     shape: shape, isActing: true))
        }

        let acting = parsed.filter(\.isActing)
        if acting.isEmpty {
            completion(.success(TargetPlan(target: nil, arguments: arguments, isKeyboard: false,
                                           needsFrontCheck: false)))
            return
        }
        // Early refusal when the batch itself names more than one app or window.
        if declaredApps.count > 1 || declaredPids.count > 1 {
            completion(.failure(reason: Self.multiAppReason, code: "multi_app"))
            return
        }
        if let appName = declaredApps.first, let pid = declaredPids.first {
            // Two processes can share an app name (a second TextEdit instance).
            // It is only a different app if none of the matching apps is the pid.
            let matches = matchingApps(appName)
            if !matches.isEmpty && !matches.contains(where: { Int($0.pid) == pid }) {
                completion(.failure(reason: Self.multiAppReason, code: "multi_app"))
                return
            }
        }
        if declaredWindows.count > 1 || declaredTitles.count > 1 {
            completion(.failure(reason: Self.multiWindowReason, code: "multi_window"))
            return
        }

        // Resolve every acting step in order.
        var resolvedTargets: [ResolvedTarget] = []

        func finishRunSteps() {
            let pids = Set(resolvedTargets.map(\.pid))
            if pids.count > 1 {
                completion(.failure(reason: Self.multiAppReason, code: "multi_app"))
                return
            }
            let pairs = Set(resolvedTargets.map { "\($0.pid):\($0.windowID)" })
            if pairs.count > 1 {
                completion(.failure(reason: Self.multiWindowReason, code: "multi_window"))
                return
            }
            guard let target = resolvedTargets.first else {
                completion(.failure(reason: Self.missingTargetReason, code: "no_target"))
                return
            }
            var changed = arguments
            changed["pid"] = Int(target.pid)
            changed["window_id"] = target.windowID
            changed["delivery_mode"] = "foreground"
            changed.removeValue(forKey: "app")
            changed.removeValue(forKey: "window")
            // Only plain key/typing steps that are followed by another plain key
            // or typing step skip the driver's up-to-300 ms post-action wait.
            // The last step, clicks and keys such as return keep the default so
            // dialogs and sheets are still noticed.
            let actingSteps = parsed.filter(\.isActing)
            var actingIndex = 0
            var newSteps: [[String: Any]] = []
            for step in parsed {
                var original = step.original
                guard step.isActing else {
                    newSteps.append(original)
                    continue
                }
                let next = actingIndex + 1 < actingSteps.count ? actingSteps[actingIndex + 1] : nil
                actingIndex += 1
                let noWait = Self.prefersNoPostActionWait(current: step, next: next)
                switch step.shape {
                case .toolArgs:
                    var args = step.args
                    args["pid"] = Int(target.pid)
                    args["window_id"] = target.windowID
                    args.removeValue(forKey: "app")
                    args.removeValue(forKey: "window")
                    if Self.deliveryModeTools.contains(step.tool) { args["delivery_mode"] = "foreground" }
                    if noWait { args["post_action_wait"] = "none" }
                    original["args"] = args
                case .toolFields:
                    original["pid"] = Int(target.pid)
                    original["window_id"] = target.windowID
                    original.removeValue(forKey: "app")
                    original.removeValue(forKey: "window")
                    if Self.deliveryModeTools.contains(step.tool) { original["delivery_mode"] = "foreground" }
                    if noWait { original["post_action_wait"] = "none" }
                case .keyed(let key):
                    var args = step.args
                    args["pid"] = Int(target.pid)
                    args["window_id"] = target.windowID
                    args.removeValue(forKey: "app")
                    args.removeValue(forKey: "window")
                    if Self.deliveryModeTools.contains(step.tool) { args["delivery_mode"] = "foreground" }
                    if noWait { args["post_action_wait"] = "none" }
                    original[key] = args
                case .checkOnly:
                    break
                }
                newSteps.append(original)
            }
            changed["steps"] = newSteps
            let isKeyboard = acting.contains { Self.keyboardTools.contains($0.tool) }
            completion(.success(TargetPlan(target: target, arguments: changed,
                                           isKeyboard: isKeyboard, needsFrontCheck: true)))
        }

        func resolveNext(_ position: Int) {
            guard position < acting.count else {
                finishRunSteps()
                return
            }
            let step = acting[position]
            var effective = step.args
            let namesIdentity = effective["pid"] != nil || effective["window_id"] != nil
                || effective["element_token"] != nil || effective["app"] != nil
                || effective["window"] != nil || effective["target"] != nil
            if !namesIdentity {
                if let topPid { effective["pid"] = topPid }
                if let topWindow { effective["window_id"] = topWindow }
                if let topApp { effective["app"] = topApp }
                if let topTitle { effective["window"] = topTitle }
            } else {
                // A step may give only window_id; fill in the batch's pid.
                if effective["pid"] == nil, effective["window_id"] != nil, let topPid {
                    effective["pid"] = topPid
                }
                if effective["app"] == nil, effective["window"] != nil, let topApp {
                    effective["app"] = topApp
                }
            }
            resolveSingle(tool: step.tool, arguments: effective) { outcome in
                switch outcome {
                case .failure(let reason, let code):
                    completion(.failure(reason: reason, code: code))
                case .success(let plan):
                    guard let target = plan.target else {
                        completion(.failure(reason: Self.missingTargetReason, code: "no_target"))
                        return
                    }
                    resolvedTargets.append(target)
                    resolveNext(position + 1)
                }
            }
        }
        resolveNext(0)
    }

    private func frontmostWindowID(forPid pid: pid_t, requireSized: Bool = false) -> Int? {
        let list = windows().filter { window in
            guard window.pid == pid, window.layer == 0, window.isOnScreen else { return false }
            if requireSized {
                return window.bounds.width >= 50 && window.bounds.height >= 50
            }
            return true
        }
        return list.first?.windowID
    }

    private static func frontWindowID(in list: [FrontWindowInfo], forPid pid: pid_t) -> Int? {
        let matching = list.filter { $0.pid == pid && $0.layer == 0 }
        if let onScreen = matching.first(where: \.isOnScreen) { return onScreen.windowID }
        if let maxZ = matching.compactMap({ item in item.zIndex.map { (item, $0) } }).max(by: { $0.1 < $1.1 }) {
            return maxZ.0.windowID
        }
        return matching.first?.windowID
    }

    private func matchingApps(_ query: String) -> [FrontRunningApp] {
        let needle = query.lowercased()
        let base = (query as NSString).lastPathComponent.replacingOccurrences(of: ".app", with: "")
            .lowercased()
        let apps = runningApps()
        let byBundle = apps.filter { ($0.bundleID ?? "").lowercased() == needle }
        if !byBundle.isEmpty { return byBundle }
        let byName = apps.filter { $0.name.lowercased() == needle || $0.name.lowercased() == base }
        return byName
    }

    private func findRunningApp(_ query: String) -> FrontRunningApp? {
        matchingApps(query).first
    }

    private static func prefersNoPostActionWait(current: ParsedStep, next: ParsedStep?) -> Bool {
        guard let next else { return false }
        return isPlainKeyOrTyping(current.tool, current.args) && isPlainKeyOrTyping(next.tool, next.args)
    }

    private static func isPlainKeyOrTyping(_ tool: String, _ args: [String: Any]) -> Bool {
        if tool == "type_text" { return true }
        guard tool == "press_key", let key = args["key"] as? String, key.count == 1,
              let character = key.first, character.isLetter || character.isNumber else { return false }
        // Any modifier other than shift (cmd, ctrl, option, fn, ...) means the key
        // may open a window, dialog or menu, so it keeps the default wait.
        let modifiers = (args["modifiers"] as? [String] ?? []).map { $0.lowercased() }
        return modifiers.allSatisfy { $0 == "shift" }
    }

    private static func snapshotID(from token: String) -> String? {
        guard let colon = token.firstIndex(of: ":") else { return nil }
        return String(token[..<colon])
    }

    // MARK: PostToolUse: snapshots, browser tabs, launch_app

    func postToolUse(tool rawTool: String, toolUseID: String?, input: [String: Any], response: Any?,
                     completion: @escaping () -> Void) {
        postToolUse(tool: rawTool, toolUseID: toolUseID, input: input, response: response) { (_: String?) in
            completion()
        }
    }

    func postToolUse(tool rawTool: String, toolUseID: String?, input: [String: Any], response: Any?,
                     completion: @escaping (String?) -> Void) {
        let tool = Self.shortTool(rawTool)
        switch tool {
        case "get_window_state":
            observeWindowState(input: input, response: response)
            completion(nil)
        case "get_browser_state":
            observeBrowserState(input: input, response: response)
            completion(nil)
        case "run_steps":
            let fallback = toolUseID.flatMap { recentTargets[$0] }
            collectSnapshots(response, fallback: fallback)
            stopWatcher(toolUseID)
            completion(nil)
        case "launch_app":
            raiseLaunchedApp(input: input, response: response, completion: completion)
        default:
            completion(nil)
        }
    }

    private func observeWindowState(input: [String: Any], response: Any?) {
        // The CLI sends the driver's fields as JSON text, and as one text block beside
        // the image when the read had a screenshot.
        let blocks = (response as? [[String: Any]])?.map { $0["text"] } ?? [response]
        for object in blocks.compactMap({ Self.jsonObject($0) }) {
            if let snapshot = object["snapshot_id"] as? String,
               let pid = int(object["pid"]) ?? int(input["pid"]),
               let wid = int(object["window_id"]) ?? int(input["window_id"]) {
                recordSnapshot(snapshot, pid: pid_t(pid), windowID: wid)
                return
            }
        }
        if let text = response as? String,
           let snapshot = Self.firstMatch(in: text, pattern: "snapshot_id=(s[0-9a-f]+)"),
           let pid = int(input["pid"]), let wid = int(input["window_id"]) {
            recordSnapshot(snapshot, pid: pid_t(pid), windowID: wid)
        }
    }

    private func observeBrowserState(input: [String: Any], response: Any?) {
        guard let object = Self.jsonObject(response),
              let targetID = object["target_id"] as? String else { return }
        var tabs: [String: Bool] = [:]
        if let list = object["tabs"] as? [[String: Any]] {
            for tab in list {
                if let id = tab["tab_id"] as? String { tabs[id] = (tab["active"] as? Bool) ?? false }
            }
        }
        if let pid = int(input["pid"]), let wid = int(input["window_id"]) {
            browserBindings[targetID] = BrowserBinding(pid: pid_t(pid), windowID: wid, tabs: tabs)
        } else if var existing = browserBindings[targetID] {
            if !tabs.isEmpty { existing.tabs = tabs }
            browserBindings[targetID] = existing
        }
        if browserBindings.count > 60 { browserBindings.removeAll() }
    }

    private func recordSnapshot(_ snapshot: String, pid: pid_t, windowID: Int) {
        if snapshots.count > 500 { snapshots.removeAll() }
        snapshots[snapshot] = ResolvedTarget(pid: pid, windowID: windowID)
    }

    private func collectSnapshots(_ value: Any?, fallback: ResolvedTarget?, parseText: Bool = true) {
        guard let value else { return }
        if let dict = value as? [String: Any] {
            if let snapshot = dict["snapshot_id"] as? String {
                let pid = int(dict["pid"]) ?? fallback.map { Int($0.pid) }
                let wid = int(dict["window_id"]) ?? fallback?.windowID
                if let pid, let wid { recordSnapshot(snapshot, pid: pid_t(pid), windowID: wid) }
            }
            for child in dict.values { collectSnapshots(child, fallback: fallback, parseText: parseText) }
        } else if let array = value as? [Any] {
            for child in array { collectSnapshots(child, fallback: fallback, parseText: parseText) }
        } else if parseText, let text = value as? String,
                  let data = text.data(using: .utf8),
                  let parsed = try? JSONSerialization.jsonObject(with: data) {
            collectSnapshots(parsed, fallback: fallback, parseText: false)
        }
    }

    private func raiseLaunchedApp(input: [String: Any], response: Any?,
                                  completion: @escaping (String?) -> Void) {
        let envelope = Self.jsonObject(response)
        if envelope?["isError"] as? Bool == true {
            completion(nil)
            return
        }
        let object = Self.launchPayload(from: envelope, raw: response)
        let appLabel = Self.launchAppLabel(input: input, object: object)
        var launchedPid = int(object?["pid"])
        if launchedPid == nil {
            if let bundle = input["bundle_id"] as? String,
               let app = runningApps().first(where: { ($0.bundleID ?? "").lowercased() == bundle.lowercased() }) {
                launchedPid = Int(app.pid)
            } else if let name = input["name"] as? String, let app = findRunningApp(name) {
                launchedPid = Int(app.pid)
            }
        }
        let windowEntries = object?["windows"] as? [[String: Any]] ?? []
        guard let launchedPid else {
            completion("DeskAgent could not confirm a running pid or window after launch_app for \(appLabel). Call list_windows or launch_app again with bundle_id before acting.")
            return
        }
        let pid = pid_t(launchedPid)
        setTarget(pid)

        var finished = false
        let finish: (String?) -> Void = { note in
            guard !finished else { return }
            finished = true
            completion(note)
        }
        let startedAt = clock()
        schedule(3.8) { [weak self] in
            guard let self else { finish(nil); return }
            if let wid = self.frontmostWindowID(forPid: pid) ?? Self.windowID(fromList: windowEntries, pid: pid) {
                let target = ResolvedTarget(pid: pid, windowID: wid)
                finish(Self.launchGuidance(app: appLabel, pid: pid, windowID: wid, inFront: self.isInFront(target)))
            } else {
                finish(Self.noWindowGuidance(app: appLabel, pid: pid))
            }
        }

        let launchDeadline = startedAt + 2.0
        pollForLaunchedWindow(pid: pid, entries: windowEntries, deadline: launchDeadline,
                              isFinished: { finished }) { [weak self] windowID in
            guard let self, !finished else { return }
            guard let windowID else {
                finish(Self.noWindowGuidance(app: appLabel, pid: pid))
                return
            }
            self.raiseForLaunch(app: appLabel, pid: pid, windowID: windowID, startedAt: startedAt, finish: finish)
        }
    }

    private func pollForLaunchedWindow(pid: pid_t, entries: [[String: Any]], deadline: TimeInterval,
                                       isFinished: @escaping () -> Bool,
                                       completion: @escaping (Int?) -> Void) {
        if isFinished() { return }
        if let wid = frontmostWindowID(forPid: pid, requireSized: true)
            ?? Self.windowID(fromList: entries, pid: pid, requireOnScreen: true) {
            completion(wid)
            return
        }
        if clock() >= deadline {
            let fallback = frontmostWindowID(forPid: pid)
                ?? Self.frontWindowID(in: allWindows(), forPid: pid)
                ?? Self.windowID(fromList: entries, pid: pid, requireOnScreen: false)
            completion(fallback)
            return
        }
        schedule(0.08) { [weak self] in
            guard let self else { return }
            self.pollForLaunchedWindow(pid: pid, entries: entries, deadline: deadline,
                                       isFinished: isFinished, completion: completion)
        }
    }

    private func raiseForLaunch(app: String, pid: pid_t, windowID: Int, startedAt: TimeInterval,
                                finish: @escaping (String?) -> Void) {
        let target = ResolvedTarget(pid: pid, windowID: windowID)
        let deadline = clock() + bringLimit
        var done = false
        let complete: (Bool) -> Void = { [weak self] inFront in
            guard let self, !done else { return }
            done = true
            self.logFrontCheck(tool: "launch_app", target: target, switched: inFront,
                               duration: self.clock() - startedAt)
            finish(Self.launchGuidance(app: app, pid: pid, windowID: windowID, inFront: inFront))
        }
        expectActivation(pid: pid, seconds: bringLimit + 3.0)
        raiser.bringToFront(pid: Int(pid), windowID: windowID) { [weak self] _ in
            guard let self, !done, self.isInFront(target) else { return }
            complete(true)
        }
        schedule(min(pollInterval, 0.02)) { [weak self] in
            guard let self, !done else { return }
            self.pollForFront(target: target, deadline: deadline, isFinished: { done },
                              onFront: { complete(true) },
                              onTimeout: { [weak self] in complete(self?.isInFront(target) ?? false) })
        }
    }

    private static func launchPayload(from envelope: [String: Any]?, raw: Any?) -> [String: Any]? {
        if let structured = envelope?["structuredContent"] as? [String: Any] {
            return structured
        }
        if let content = envelope?["content"] as? [[String: Any]],
           let text = content.first?["text"] as? String,
           let parsed = jsonObject(text) {
            return parsed
        }
        return envelope ?? jsonObject(raw)
    }

    private static func launchAppLabel(input: [String: Any], object: [String: Any]?) -> String {
        // Separate typed steps: some Swift versions time out on one long ?? chain.
        let name: String? = (object?["name"] as? String) ?? (input["name"] as? String)
        func lastPart(_ value: Any?) -> String? {
            (value as? String)?.split(separator: ".").last.map(String.init)
        }
        guard let raw = name ?? lastPart(object?["bundle_id"]) ?? lastPart(input["bundle_id"])
        else { return "the app" }
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, !trimmed.contains("://"),
              !trimmed.contains("\n"), !trimmed.contains("\r") else { return "the app" }
        let leaf = (trimmed as NSString).lastPathComponent.replacingOccurrences(of: ".app", with: "")
        guard !leaf.isEmpty, leaf.count <= 48 else { return "the app" }
        return leaf
    }

    private static func launchGuidance(app: String, pid: pid_t, windowID: Int, inFront: Bool) -> String {
        if inFront {
            return "DeskAgent checked \(app) after launch: pid \(pid), window_id \(windowID) is on screen and in front. Use pid \(pid) and window_id \(windowID) for your next call (for Chrome/Edge/Brave web pages, call get_browser_state with that pid and window_id)."
        }
        return "DeskAgent found window_id \(windowID) for \(app) (pid \(pid)), but it is not in front on this Space (it may be minimised, hidden, or on another Space). Call bring_to_front with pid \(pid) and window_id \(windowID), or list_windows to check its state, before acting."
    }

    private static func noWindowGuidance(app: String, pid: pid_t) -> String {
        "DeskAgent checked after launch: \(app) (pid \(pid)) is running, but it has no open window yet. Open a window (for example, call launch_app with a URL or file, or invoke the app\u{2019}s New Window menu) and then call list_windows before acting."
    }

    private static func windowID(fromList entries: [[String: Any]], pid: pid_t,
                                 requireOnScreen: Bool = false) -> Int? {
        let candidates = entries.compactMap { entry -> (Int, Int, Bool)? in
            guard let wid = int(entry["window_id"]) ?? int(entry["windowID"]),
                  (int(entry["layer"]) ?? 0) == 0 else { return nil }
            if let entryPid = int(entry["pid"]), pid_t(entryPid) != pid { return nil }
            let onScreen = (entry["is_on_screen"] as? Bool) ?? false
            if requireOnScreen && !onScreen { return nil }
            return (wid, int(entry["z_index"]) ?? -1, onScreen)
        }
        if let onScreen = candidates.filter({ $0.2 }).max(by: { $0.1 < $1.1 }) { return onScreen.0 }
        return candidates.max(by: { $0.1 < $1.1 })?.0
    }

    // MARK: Batch window watch

    /// While a run_steps batch runs, watch (in-process, every 25 ms) for an
    /// existing non-target window of the same app coming to the front. The driver
    /// fronts the app rather than the exact window for foreground keystrokes, so
    /// that is the only way typing could land in the wrong window mid-batch.
    private func startWatcher(toolUseID: String?, target: ResolvedTarget) {
        watchCounter += 1
        let token = watchCounter
        let key = toolUseID ?? "local-\(token)"
        watchers.removeValue(forKey: key)
        var existing = Set<Int>()
        for window in windows() + allWindows()
            where window.pid == target.pid && window.layer == 0 && window.windowID != target.windowID {
            existing.insert(window.windowID)
        }
        let display = windows()
            .first(where: { $0.windowID == target.windowID && $0.pid == target.pid })
            .flatMap { displayRect(for: $0.bounds, screens: screens()) }
        watchers[key] = BatchWatch(key: key, token: token, target: target, existing: existing,
                                   display: display)
        scheduleWatch(key, token: token)
    }

    private func scheduleWatch(_ key: String, token: Int) {
        schedule(watchInterval) { [weak self] in self?.watchTick(key, token: token) }
    }

    private func watchTick(_ key: String, token: Int) {
        // A scheduled tick from an earlier watch can never touch a later batch,
        // even if a key were reused.
        guard let watch = watchers[key], watch.token == token else { return }
        if watchInterrupted(watch) {
            watchers.removeValue(forKey: key)
            needsLookAgain = true
            onInterruptBatch?()
            return
        }
        scheduleWatch(key, token: token)
    }

    private func watchInterrupted(_ watch: BatchWatch) -> Bool {
        // A switch to another app does not end the batch (and is handled by the
        // owner-switch tracker).
        guard frontmostPid() == watch.target.pid else { return false }
        let list = windows()
        let screenList = screens()
        pruneConfirmedSheets(for: watch.target, list: list)
        let confirmed = confirmedSheets[Self.targetKey(watch.target)] ?? []
        for window in list {
            guard window.pid == watch.target.pid, window.layer == 0, window.isOnScreen else { continue }
            if let display = watch.display, let windowDisplay = displayRect(for: window.bounds, screens: screenList),
               windowDisplay != display {
                continue
            }
            if window.windowID == watch.target.windowID { return false }
            if confirmed.contains(window.windowID) { continue }
            guard window.bounds.width >= 100 && window.bounds.height >= 80 else { continue }
            // The first substantial window of the app on the target's display is
            // not the target. Only one that already existed ends the batch; a new
            // window (cmd+N, a dialog, a sheet) is expected.
            return watch.existing.contains(window.windowID)
        }
        return false
    }

    private func stopWatcher(_ toolUseID: String?) {
        if let toolUseID {
            watchers.removeValue(forKey: toolUseID)
        } else {
            watchers.removeAll()
        }
    }

    /// The CLI delivered a tool_result for this call: the batch is no longer running.
    func actionResult(toolUseID: String?) {
        stopWatcher(toolUseID)
    }

    /// Stop all watches (Stop, a result, pause, a new run, engine loss or
    /// shutdown). Only a fresh turn/Stop forgets a pending look-again block.
    func cancelWatchers(clearLookAgain: Bool = true) {
        watchers.removeAll()
        if clearLookAgain { needsLookAgain = false }
    }

    // MARK: JSON helpers

    private static func jsonObject(_ value: Any?) -> [String: Any]? {
        guard let value else { return nil }
        if let dict = value as? [String: Any] { return dict }
        if let text = value as? String, let data = text.data(using: .utf8),
           let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            return object
        }
        return nil
    }

    private static func firstMatch(in text: String, pattern: String) -> String? {
        guard let regex = try? NSRegularExpression(pattern: pattern) else { return nil }
        let ns = text as NSString
        guard let match = regex.firstMatch(in: text, range: NSRange(location: 0, length: ns.length)),
              match.numberOfRanges > 1 else { return nil }
        return ns.substring(with: match.range(at: 1))
    }
}

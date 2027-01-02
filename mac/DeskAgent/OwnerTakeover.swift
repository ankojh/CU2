import Carbon.HIToolbox
import CoreGraphics
import Darwin
import Foundation

// MARK: - Pure routing types (no AppKit windows or taps)

/// Identifies one window across process restarts by pairing `pid` with its
/// launch time (`processStartNs`).
struct OwnerTakeoverWindowKey: Hashable, Equatable {
    let pid: pid_t
    let processStartNs: Int
    let windowID: Int
}

/// Revision stamp captured before a tool call waits or dispatches.
/// Comparing against `OwnerWindowRevisionTable` immediately before send
/// catches exact-window touches, same-process touches, and pause-all events.
struct OwnerWindowRevisionStamp: Equatable {
    let global: UInt64
    let process: UInt64
    let window: UInt64
    let pid: pid_t?
    let processStartNs: Int
    let windowID: Int?
}

/// Tracks monotonic revisions bumped whenever owner input affects a window,
/// an app process, or all tasks.
final class OwnerWindowRevisionTable {
    private struct ProcessKey: Hashable {
        let pid: pid_t
        let processStartNs: Int
    }

    private var globalRevision: UInt64 = 0
    private var processRevisions: [ProcessKey: UInt64] = [:]
    private var windowRevisions: [OwnerTakeoverWindowKey: UInt64] = [:]

    func stamp(pid: pid_t, processStartNs: Int, windowID: Int?) -> OwnerWindowRevisionStamp {
        let procKey = ProcessKey(pid: pid, processStartNs: processStartNs)
        let procRev = processRevisions[procKey] ?? 0
        let winRev = windowID.map {
            windowRevisions[OwnerTakeoverWindowKey(pid: pid, processStartNs: processStartNs, windowID: $0)] ?? 0
        } ?? 0
        return OwnerWindowRevisionStamp(
            global: globalRevision,
            process: procRev,
            window: winRev,
            pid: pid,
            processStartNs: processStartNs,
            windowID: windowID
        )
    }

    func globalStamp() -> OwnerWindowRevisionStamp {
        OwnerWindowRevisionStamp(
            global: globalRevision,
            process: 0,
            window: 0,
            pid: nil,
            processStartNs: 0,
            windowID: nil
        )
    }

    func hasChanged(since stamp: OwnerWindowRevisionStamp) -> Bool {
        if globalRevision != stamp.global { return true }
        guard let pid = stamp.pid else { return false }
        let procKey = ProcessKey(pid: pid, processStartNs: stamp.processStartNs)
        if (processRevisions[procKey] ?? 0) != stamp.process { return true }
        if let wid = stamp.windowID {
            let winKey = OwnerTakeoverWindowKey(pid: pid, processStartNs: stamp.processStartNs, windowID: wid)
            if (windowRevisions[winKey] ?? 0) != stamp.window { return true }
        }
        return false
    }

    func bumpWindow(_ key: OwnerTakeoverWindowKey) {
        windowRevisions[key, default: 0] &+= 1
    }

    func bumpProcess(pid: pid_t, processStartNs: Int) {
        let procKey = ProcessKey(pid: pid, processStartNs: processStartNs)
        processRevisions[procKey, default: 0] &+= 1
    }

    func bumpAll() {
        globalRevision &+= 1
    }
}

/// Event kinds observed by the multi-worker owner takeover monitor.
/// Pointer movement never counts as takeover.
enum OwnerTakeoverEventKind: String, Equatable {
    case click
    case scroll
    case key
}

/// Normalized input event passed into `OwnerTakeoverRouter`.
/// Intentionally carries no typed characters and no key code beyond `isEscape`.
struct OwnerTakeoverEvent: Equatable {
    let kind: OwnerTakeoverEventKind
    /// Global top-left screen point (ignored for `.key`).
    let location: CGPoint
    /// Unix process id that posted the event; `0` means hardware input (owner).
    let sourcePID: pid_t
    /// Value of `CGEventField.eventSourceUserData`, matched against the draw tag.
    let userData: Int64
    /// True only when a `.key` event is Escape (key code 53).
    let isEscape: Bool

    init(
        kind: OwnerTakeoverEventKind,
        location: CGPoint = .zero,
        sourcePID: pid_t = 0,
        userData: Int64 = 0,
        isEscape: Bool = false
    ) {
        self.kind = kind
        self.location = location
        self.sourcePID = sourcePID
        self.userData = userData
        self.isEscape = isEscape
    }
}

/// Minimal window entry in front-to-back order (global top-left coordinates).
/// `displayName` is used only for the owner-facing panel line, never logged.
struct OwnerTakeoverWindow: Equatable {
    let windowID: Int
    let pid: pid_t
    let layer: Int
    let bounds: CGRect
    let isOnScreen: Bool
    let alpha: Double
    let displayName: String?

    init(
        windowID: Int,
        pid: pid_t,
        layer: Int = 0,
        bounds: CGRect,
        isOnScreen: Bool = true,
        alpha: Double = 1,
        displayName: String? = nil
    ) {
        self.windowID = windowID
        self.pid = pid
        self.layer = layer
        self.bounds = bounds
        self.isOnScreen = isOnScreen
        self.alpha = alpha
        self.displayName = displayName
    }
}

/// One window or process target belonging to a running worker.
struct OwnerTakeoverTarget: Equatable {
    /// Native worker ID or browser worker label (when `isBrowserWorker == true`).
    let workerID: String
    let pid: pid_t
    let processStartNs: Int
    /// `nil` means any window of the process. A native target without a process
    /// (`pid` 0) can be anything and triggers `pauseAll`.
    let windowID: Int?
    /// Human-readable app name for the panel line only (never logged).
    let displayName: String?
    /// True for browser workers reported via `BrowserTargetBoundsStore`.
    let isBrowserWorker: Bool

    init(
        workerID: String,
        pid: pid_t,
        processStartNs: Int,
        windowID: Int?,
        displayName: String? = nil,
        isBrowserWorker: Bool = false
    ) {
        self.workerID = workerID
        self.pid = pid
        self.processStartNs = processStartNs
        self.windowID = windowID
        self.displayName = displayName
        self.isBrowserWorker = isBrowserWorker
    }
}

/// Fixed, content-free reason codes emitted by `OwnerTakeoverRouter` and
/// `OwnerTakeoverMonitor`. Safe to write to `RunLog`.
enum OwnerTakeoverReasonCode: String, Equatable {
    case ignoredDrawTag = "ignored_draw_tag"
    case ignoredDriver = "ignored_driver"
    case ignoredOwnWindow = "ignored_own_window"
    case ignoredEscape = "ignored_escape"
    case ignoredOtherProcess = "ignored_other_process"
    case ignoredNoTargets = "ignored_no_targets"
    case ownerWindowHit = "owner_window_hit"
    case ownerProcessHit = "owner_process_hit"
    case ownerBrowserWindowHit = "owner_browser_window_hit"
    case uncertainOrigin = "uncertain_origin"
    case noWindowForClick = "no_window_for_click"
    case noFrontmostProcess = "no_frontmost_process"
    case noFocusedWindow = "no_focused_window"
    case windowListUnavailable = "window_list_unavailable"
    case targetWithoutWindow = "target_without_window"
    case tapCreateFailed = "tap_create_failed"
    case tapDisabled = "tap_disabled"
    case tapTimeout = "tap_timeout"
    case permissionLost = "permission_lost"
    case secureInput = "secure_input"
}

/// Output of `OwnerTakeoverRouter`.
enum OwnerTakeoverDecision: Equatable {
    case ignore(reason: OwnerTakeoverReasonCode)
    case pauseWorkers(
        workerIDs: [String],
        browserWorkerLabels: [String],
        reason: OwnerTakeoverReasonCode,
        window: OwnerTakeoverWindowKey?,
        appName: String?
    )
    case pauseAll(reason: OwnerTakeoverReasonCode)
}

/// What the coordinator knows when an event is routed. Read on the main thread,
/// so that a lease granted a moment ago is already part of it.
struct OwnerTakeoverSnapshot {
    let targets: [OwnerTakeoverTarget]
    /// DeskAgent windows that let clicks through to the window below.
    let passThroughWindowIDs: Set<Int>
    let selfPID: pid_t
}

/// Pure, AppKit-free router mapping one event + window list snapshot to a
/// pause decision.
enum OwnerTakeoverRouter {
    /// Matches `DrawPointerTag.value` ("DRAW").
    static let defaultDrawPointerTag: Int64 = 0x4452_4157
    /// WindowServer lists the pointer itself as a window, above everything and
    /// always under the event.
    static let pointerLayer = Int(CGWindowLevelForKey(.cursorWindow))

    /// On-screen windows below the point, front to back, without the pointer.
    static func stack(at point: CGPoint, in windows: [OwnerTakeoverWindow]) -> [OwnerTakeoverWindow] {
        windows.filter { $0.isOnScreen && $0.layer < pointerLayer && $0.bounds.contains(point) }
    }

    /// The window that takes a click at `point`. The window list does not say
    /// whether a floating or invisible window of another app lets clicks through,
    /// so the search goes on below it: pausing a task too often is the safe side.
    /// The driver's own windows only show its cursor and always let clicks through,
    /// also where they lie at the normal window level.
    private static func clickedWindow(
        at point: CGPoint,
        in windows: [OwnerTakeoverWindow],
        passThroughWindowIDs: Set<Int>,
        selfPID: pid_t,
        isDriverProcess: (pid_t) -> Bool,
        isTargetProcess: (pid_t) -> Bool
    ) -> OwnerTakeoverWindow? {
        var floating: OwnerTakeoverWindow?
        for window in stack(at: point, in: windows) where !passThroughWindowIDs.contains(window.windowID) {
            if window.pid == selfPID || isTargetProcess(window.pid) { return window }
            if isDriverProcess(window.pid) { continue }
            if window.layer < 0 { return floating ?? window }
            if window.layer == 0 && window.alpha > 0 { return window }
            floating = floating ?? window
        }
        return floating
    }

    static func route(
        event: OwnerTakeoverEvent,
        windows: [OwnerTakeoverWindow]?,
        frontmostPID: pid_t?,
        targets: [OwnerTakeoverTarget],
        passThroughWindowIDs: Set<Int> = [],
        ownKeyFocus: Bool = false,
        selfPID: pid_t,
        verifiedDriverPIDs: Set<pid_t> = [],
        isVerifiedDriverPID: ((pid_t) -> Bool)? = nil,
        processStartNs: (pid_t) -> Int = { _ in 0 },
        drawPointerTag: Int64 = defaultDrawPointerTag
    ) -> OwnerTakeoverDecision {
        // 1. Escape keeps its own meaning and is never a takeover.
        if event.kind == .key && event.isEscape {
            return .ignore(reason: .ignoredEscape)
        }
        // 2. Our own draw engine events are ignored.
        if event.userData == drawPointerTag {
            return .ignore(reason: .ignoredDrawTag)
        }
        let isDriver = { (pid: pid_t) in
            verifiedDriverPIDs.contains(pid) || isVerifiedDriverPID?(pid) == true
        }
        // 3. Hardware events (pid 0) belong to the owner. Verified pinned driver
        //    events belong to us. Anything else has uncertain origin -> pause all.
        if event.sourcePID != 0 {
            if event.sourcePID > 0, isDriver(event.sourcePID) {
                return .ignore(reason: .ignoredDriver)
            }
            return .pauseAll(reason: .uncertainOrigin)
        }
        // 4. Fail closed if WindowServer did not give us a window list.
        guard let windows else {
            return .pauseAll(reason: .windowListUnavailable)
        }
        if targets.isEmpty {
            return .ignore(reason: .ignoredNoTargets)
        }

        // 5. Resolve the window hit by this event (front-to-back order).
        let hitWindow: OwnerTakeoverWindow
        switch event.kind {
        case .click, .scroll:
            guard let clicked = clickedWindow(
                at: event.location,
                in: windows,
                passThroughWindowIDs: passThroughWindowIDs,
                selfPID: selfPID,
                isDriverProcess: isDriver,
                isTargetProcess: { pid in
                    let liveStartNs = processStartNs(pid)
                    return targets.contains { targetMatchesProcess($0, pid: pid, liveStartNs: liveStartNs) }
                }
            ) else {
                return .pauseAll(reason: .noWindowForClick)
            }
            if clicked.pid == selfPID {
                return .ignore(reason: .ignoredOwnWindow)
            }
            hitWindow = clicked
        case .key:
            // DeskAgent's panel takes the keyboard without becoming the frontmost app.
            if ownKeyFocus {
                return .ignore(reason: .ignoredOwnWindow)
            }
            guard let frontmostPID, frontmostPID > 0 else {
                return .pauseAll(reason: .noFrontmostProcess)
            }
            if frontmostPID == selfPID {
                return .ignore(reason: .ignoredOwnWindow)
            }
            guard let focused = windows.first(where: {
                $0.isOnScreen && $0.pid == frontmostPID && $0.layer == 0
            }) else {
                let liveFrontStart = processStartNs(frontmostPID)
                let isTargetProcess = targets.contains {
                    targetMatchesProcess($0, pid: frontmostPID, liveStartNs: liveFrontStart)
                }
                if isTargetProcess {
                    return .pauseAll(reason: .noFocusedWindow)
                }
                if targets.contains(where: { !$0.isBrowserWorker && $0.pid <= 0 }) {
                    return .pauseAll(reason: .targetWithoutWindow)
                }
                return .ignore(reason: .ignoredOtherProcess)
            }
            hitWindow = focused
        }

        // 6. A native target without a known process can be any window -> pause all.
        if targets.contains(where: { !$0.isBrowserWorker && $0.pid <= 0 }) {
            return .pauseAll(reason: .targetWithoutWindow)
        }

        // 7. Match hit window against targets, checking process start time to
        //    guard against reused pids.
        let liveStartNs = processStartNs(hitWindow.pid)
        var exactNativeIDs = Set<String>()
        var processNativeIDs = Set<String>()
        var anyWindowIDs = Set<String>()
        var browserLabels = Set<String>()
        var matchedDisplayName: String?

        for target in targets {
            guard targetMatchesProcess(target, pid: hitWindow.pid, liveStartNs: liveStartNs) else {
                continue
            }
            if matchedDisplayName == nil, let name = target.displayName, !name.isEmpty {
                matchedDisplayName = name
            }
            if target.isBrowserWorker {
                browserLabels.insert(target.workerID)
            } else if target.windowID == hitWindow.windowID {
                exactNativeIDs.insert(target.workerID)
            } else if target.windowID == nil {
                anyWindowIDs.insert(target.workerID)
                processNativeIDs.insert(target.workerID)
            } else {
                processNativeIDs.insert(target.workerID)
            }
        }

        let resolvedAppName = nonEmpty(hitWindow.displayName) ?? matchedDisplayName
        let windowKey = OwnerTakeoverWindowKey(
            pid: hitWindow.pid,
            processStartNs: liveStartNs,
            windowID: hitWindow.windowID
        )

        if !exactNativeIDs.isEmpty {
            return .pauseWorkers(
                workerIDs: exactNativeIDs.union(anyWindowIDs).sorted(),
                browserWorkerLabels: browserLabels.sorted(),
                reason: .ownerWindowHit,
                window: windowKey,
                appName: resolvedAppName
            )
        }
        if !processNativeIDs.isEmpty {
            return .pauseWorkers(
                workerIDs: processNativeIDs.sorted(),
                browserWorkerLabels: browserLabels.sorted(),
                reason: .ownerProcessHit,
                window: windowKey,
                appName: resolvedAppName
            )
        }
        if !browserLabels.isEmpty {
            return .pauseWorkers(
                workerIDs: [],
                browserWorkerLabels: browserLabels.sorted(),
                reason: .ownerBrowserWindowHit,
                window: windowKey,
                appName: resolvedAppName
            )
        }
        return .ignore(reason: .ignoredOtherProcess)
    }

    /// Evaluates Secure Event Input (`IsSecureEventInputEnabled()`).
    /// While secure input is on, keys cannot be observed; if the frontmost
    /// process belongs to any worker target, pause those workers.
    static func routeSecureInput(
        frontmostPID: pid_t?,
        targets: [OwnerTakeoverTarget],
        selfPID: pid_t,
        processStartNs: (pid_t) -> Int = { _ in 0 }
    ) -> OwnerTakeoverDecision {
        if targets.isEmpty {
            return .ignore(reason: .ignoredNoTargets)
        }
        guard let frontmostPID, frontmostPID > 0 else {
            return .pauseAll(reason: .noFrontmostProcess)
        }
        if frontmostPID == selfPID {
            return .ignore(reason: .ignoredOwnWindow)
        }
        let liveStartNs = processStartNs(frontmostPID)
        var nativeIDs = Set<String>()
        var browserLabels = Set<String>()
        var matchedDisplayName: String?
        for target in targets {
            guard targetMatchesProcess(target, pid: frontmostPID, liveStartNs: liveStartNs) else {
                continue
            }
            if matchedDisplayName == nil, let name = target.displayName, !name.isEmpty {
                matchedDisplayName = name
            }
            if target.isBrowserWorker {
                browserLabels.insert(target.workerID)
            } else {
                nativeIDs.insert(target.workerID)
            }
        }
        if nativeIDs.isEmpty && browserLabels.isEmpty {
            return .ignore(reason: .ignoredOtherProcess)
        }
        return .pauseWorkers(
            workerIDs: nativeIDs.sorted(),
            browserWorkerLabels: browserLabels.sorted(),
            reason: .secureInput,
            window: nil,
            appName: matchedDisplayName
        )
    }

    /// Plain owner-facing message for the panel. Never written to `RunLog`.
    static func panelMessage(for reason: OwnerTakeoverReasonCode, appName: String?) -> String {
        switch reason {
        case .ownerWindowHit, .ownerProcessHit, .ownerBrowserWindowHit:
            if let clean = nonEmpty(appName) {
                return "Paused: you used \(clean)."
            }
            return "Paused: you used that window."
        case .secureInput:
            if let clean = nonEmpty(appName) {
                return "Paused: secure input is on in \(clean)."
            }
            return "Paused: secure input is on, so DeskAgent paused this task."
        case .tapCreateFailed, .tapDisabled, .tapTimeout, .permissionLost:
            return "Paused: DeskAgent could not watch input safely."
        case .uncertainOrigin, .noWindowForClick, .noFrontmostProcess,
             .noFocusedWindow, .windowListUnavailable, .targetWithoutWindow:
            return "Paused: DeskAgent could not tell which task you touched."
        case .ignoredDrawTag, .ignoredDriver, .ignoredOwnWindow,
             .ignoredEscape, .ignoredOtherProcess, .ignoredNoTargets:
            return "Paused. Say or press continue."
        }
    }

    private static func targetMatchesProcess(
        _ target: OwnerTakeoverTarget,
        pid: pid_t,
        liveStartNs: Int
    ) -> Bool {
        guard target.pid == pid, target.pid > 0 else { return false }
        if target.processStartNs > 0 && liveStartNs > 0 {
            return target.processStartNs == liveStartNs
        }
        // Fail closed when start time could not be queried for an active target.
        return true
    }

    private static func nonEmpty(_ raw: String?) -> String? {
        guard let trimmed = raw?.trimmingCharacters(in: .whitespacesAndNewlines),
              !trimmed.isEmpty, trimmed.count <= 64,
              !trimmed.contains("\n"), !trimmed.contains("\r") else {
            return nil
        }
        return trimmed
    }
}

// MARK: - Event source protocol & live listen-only tap

enum OwnerTakeoverSourceFault: String, Equatable {
    case tapCreateFailed = "tap_create_failed"
    case tapDisabled = "tap_disabled"
    case tapTimeout = "tap_timeout"
    case permissionLost = "permission_lost"

    var reasonCode: OwnerTakeoverReasonCode {
        switch self {
        case .tapCreateFailed: return .tapCreateFailed
        case .tapDisabled: return .tapDisabled
        case .tapTimeout: return .tapTimeout
        case .permissionLost: return .permissionLost
        }
    }
}

protocol OwnerTakeoverEventSource: AnyObject {
    var onEvent: ((OwnerTakeoverEvent) -> Void)? { get set }
    var onFault: ((OwnerTakeoverSourceFault) -> Void)? { get set }
    var isRunning: Bool { get }
    /// Never prompts for permission. Returns false if unavailable or denied.
    func start() -> Bool
    func stop()
    /// Attempts to re-enable the tap once after a fault.
    @discardableResult
    func retryEnableOnce() -> Bool
    /// Quiet check (never prompts).
    func hasListenAccess() -> Bool
    func isSecureEventInputEnabled() -> Bool
}

/// Listen-only CGEvent tap dedicated to multi-worker owner takeover detection.
/// Observes only mouse down, scroll wheel, and key down (never pointer movement,
/// never characters, and only key code 53 for Escape). Never prompts for permissions.
final class LiveOwnerTakeoverEventSource: OwnerTakeoverEventSource {
    var onEvent: ((OwnerTakeoverEvent) -> Void)?
    var onFault: ((OwnerTakeoverSourceFault) -> Void)?

    private let lock = NSLock()
    private var tap: CFMachPort?
    private var source: CFRunLoopSource?
    private var runLoop: CFRunLoop?
    private var thread: Thread?
    private var ready = DispatchSemaphore(value: 0)
    private var stopping = false
    private var startedOK = false
    private var didRetryEnable = false

    var isRunning: Bool {
        lock.lock()
        let currentTap = tap
        let isStopping = stopping
        lock.unlock()
        guard !isStopping, let currentTap else { return false }
        return CGEvent.tapIsEnabled(tap: currentTap)
    }

    func hasListenAccess() -> Bool {
        CGPreflightListenEventAccess()
    }

    func isSecureEventInputEnabled() -> Bool {
        IsSecureEventInputEnabled()
    }

    func start() -> Bool {
        guard hasListenAccess() else {
            onFault?(.permissionLost)
            return false
        }
        lock.lock()
        if thread != nil && !stopping {
            let ok = startedOK
            lock.unlock()
            return ok
        }
        stopping = false
        startedOK = false
        didRetryEnable = false
        ready = DispatchSemaphore(value: 0)
        lock.unlock()

        let worker = Thread { [weak self] in self?.runTapLoop() }
        worker.name = "local.deskagent.owner-takeover-tap"
        worker.qualityOfService = .userInteractive
        lock.lock()
        thread = worker
        lock.unlock()
        worker.start()
        _ = ready.wait(timeout: .now() + 0.5)
        lock.lock()
        let ok = startedOK && !stopping
        lock.unlock()
        if !ok {
            stop()
            onFault?(.tapCreateFailed)
        }
        return ok
    }

    private func runTapLoop() {
        let mask: CGEventMask = (CGEventMask(1) << CGEventMask(CGEventType.leftMouseDown.rawValue))
            | (CGEventMask(1) << CGEventMask(CGEventType.rightMouseDown.rawValue))
            | (CGEventMask(1) << CGEventMask(CGEventType.otherMouseDown.rawValue))
            | (CGEventMask(1) << CGEventMask(CGEventType.scrollWheel.rawValue))
            | (CGEventMask(1) << CGEventMask(CGEventType.keyDown.rawValue))

        let callback: CGEventTapCallBack = { _, type, event, refcon in
            if let refcon {
                let owner = Unmanaged<LiveOwnerTakeoverEventSource>.fromOpaque(refcon).takeUnretainedValue()
                owner.handleTapEvent(type: type, event: event)
            }
            // Listen-only: never alter or swallow an event.
            return Unmanaged.passUnretained(event)
        }

        guard let created = CGEvent.tapCreate(
            tap: .cgSessionEventTap,
            place: .headInsertEventTap,
            options: .listenOnly,
            eventsOfInterest: mask,
            callback: callback,
            userInfo: Unmanaged.passUnretained(self).toOpaque()
        ) else {
            lock.lock()
            startedOK = false
            thread = nil
            lock.unlock()
            ready.signal()
            return
        }

        let runLoopSource = CFMachPortCreateRunLoopSource(kCFAllocatorDefault, created, 0)
        let loop = CFRunLoopGetCurrent()
        CFRunLoopAddSource(loop, runLoopSource, .commonModes)
        CGEvent.tapEnable(tap: created, enable: true)
        lock.lock()
        tap = created
        source = runLoopSource
        runLoop = loop
        startedOK = true
        let alreadyStopping = stopping
        lock.unlock()
        ready.signal()

        if !alreadyStopping {
            CFRunLoopRun()
        }

        CGEvent.tapEnable(tap: created, enable: false)
        if let runLoopSource {
            CFRunLoopRemoveSource(loop, runLoopSource, .commonModes)
        }
        lock.lock()
        tap = nil
        source = nil
        runLoop = nil
        thread = nil
        startedOK = false
        lock.unlock()
    }

    @discardableResult
    func retryEnableOnce() -> Bool {
        lock.lock()
        guard !stopping, !didRetryEnable, let currentTap = tap else {
            lock.unlock()
            return false
        }
        didRetryEnable = true
        lock.unlock()
        guard hasListenAccess() else { return false }
        CGEvent.tapEnable(tap: currentTap, enable: true)
        return CGEvent.tapIsEnabled(tap: currentTap)
    }

    func stop() {
        lock.lock()
        if stopping {
            lock.unlock()
            return
        }
        stopping = true
        let currentTap = tap
        let loop = runLoop
        lock.unlock()
        if let currentTap {
            CGEvent.tapEnable(tap: currentTap, enable: false)
        }
        if let loop {
            CFRunLoopStop(loop)
            CFRunLoopWakeUp(loop)
        }
    }

    private func handleTapEvent(type: CGEventType, event: CGEvent) {
        if type == .tapDisabledByTimeout {
            onFault?(.tapTimeout)
            _ = retryEnableOnce()
            return
        }
        if type == .tapDisabledByUserInput {
            onFault?(.tapDisabled)
            _ = retryEnableOnce()
            return
        }
        let kind: OwnerTakeoverEventKind
        var isEscape = false
        switch type {
        case .leftMouseDown, .rightMouseDown, .otherMouseDown:
            kind = .click
        case .scrollWheel:
            // After the fingers left the trackpad the page keeps coasting, wherever
            // the pointer is by then. The owner's own scroll came before that.
            if event.getIntegerValueField(.scrollWheelEventMomentumPhase) != 0 { return }
            kind = .scroll
        case .keyDown:
            kind = .key
            // Read only Escape (key code 53); never read characters or store key codes.
            isEscape = event.getIntegerValueField(.keyboardEventKeycode) == 53
        default:
            return
        }
        let rawPID = event.getIntegerValueField(.eventSourceUnixProcessID)
        let sourcePID = pid_t(exactly: rawPID) ?? -1
        let userData = event.getIntegerValueField(.eventSourceUserData)
        let normalized = OwnerTakeoverEvent(
            kind: kind,
            location: event.location,
            sourcePID: sourcePID,
            userData: userData,
            isEscape: isEscape
        )
        onEvent?(normalized)
    }
}

// MARK: - Live helpers & monitor

enum OwnerTakeoverSystem {
    /// Returns on-screen windows in front-to-back order, or `nil` when WindowServer
    /// could not provide the list (fail closed).
    static func copyOnScreenWindows() -> [OwnerTakeoverWindow]? {
        // With the desktop, so that a click on it is a click in the Finder.
        guard let raw = CGWindowListCopyWindowInfo([.optionOnScreenOnly], kCGNullWindowID) as? [[String: Any]] else {
            return nil
        }
        return raw.compactMap { entry in
            guard let number = entry[kCGWindowNumber as String] as? NSNumber,
                  CFGetTypeID(number) != CFBooleanGetTypeID(),
                  let windowID = Int(exactly: number.int64Value),
                  let owner = entry[kCGWindowOwnerPID as String] as? NSNumber,
                  CFGetTypeID(owner) != CFBooleanGetTypeID(),
                  let pid = pid_t(exactly: owner.int64Value) else {
                return nil
            }
            let layerNumber = entry[kCGWindowLayer as String] as? NSNumber
            let layer = (layerNumber.flatMap { CFGetTypeID($0) != CFBooleanGetTypeID() ? Int(exactly: $0.int64Value) : nil }) ?? 0
            var bounds = CGRect.zero
            if let rect = entry[kCGWindowBounds as String] as? NSDictionary,
               let parsed = CGRect(dictionaryRepresentation: rect) {
                bounds = parsed
            }
            let onScreen = (entry[kCGWindowIsOnscreen as String] as? NSNumber)?.boolValue ?? false
            let ownerName = entry[kCGWindowOwnerName as String] as? String
            return OwnerTakeoverWindow(
                windowID: windowID,
                pid: pid,
                layer: layer,
                bounds: bounds,
                isOnScreen: onScreen,
                alpha: (entry[kCGWindowAlpha as String] as? NSNumber)?.doubleValue ?? 1,
                displayName: ownerName
            )
        }
    }

    static let pinnedDriverPath: String = {
        let raw = "/Applications/CuaDriver.app/Contents/MacOS/cua-driver"
        return URL(fileURLWithPath: raw).resolvingSymlinksInPath().path
    }()

    static func isPinnedDriverPID(_ pid: pid_t, expectedPath: String = pinnedDriverPath) -> Bool {
        guard pid > 0 else { return false }
        var buffer = [CChar](repeating: 0, count: 4096)
        let count = proc_pidpath(pid, &buffer, UInt32(buffer.count))
        guard count > 0 else { return false }
        let resolved = URL(fileURLWithPath: String(cString: buffer)).resolvingSymlinksInPath().path
        return resolved == expectedPath
    }
}

/// Manages one `OwnerTakeoverEventSource`, reads the window list synchronously
/// on the event thread (never on the main thread), throttles redundant scroll
/// reads to at most 10 Hz, checks tap health / permission / secure input, and
/// routes each event on the main thread, where the workers' targets are current.
final class OwnerTakeoverMonitor {
    static let scrollThrottleInterval: TimeInterval = 0.1
    static let healthPollInterval: TimeInterval = 0.25

    struct Action {
        let eventKind: String
        let decision: OwnerTakeoverDecision
    }

    private struct ScrollThrottleState {
        let at: TimeInterval
        let windows: [OwnerTakeoverWindow]
        let hitWindowIDs: [Int]
    }

    private let source: OwnerTakeoverEventSource
    private let readWindows: () -> [OwnerTakeoverWindow]?
    private let frontmostPID: () -> pid_t?
    private let processStartNs: (pid_t) -> Int
    private let isVerifiedDriverPID: (pid_t) -> Bool
    private let ownKeyFocus: () -> Bool
    private let snapshotProvider: () -> OwnerTakeoverSnapshot
    private let clock: () -> TimeInterval
    private let drawPointerTag: Int64
    private let dispatchToMain: (@escaping () -> Void) -> Void
    private let onAction: (Action) -> Void

    private let lock = NSLock()
    private var active = false
    private var lastScroll: ScrollThrottleState?
    private var reportedFault: OwnerTakeoverSourceFault?
    private var healthTimer: Timer?
    /// Worker and frontmost process already paused since secure input went on.
    private var reportedSecureInput: Set<String> = []

    var isActive: Bool {
        lock.lock(); defer { lock.unlock() }
        return active
    }

    init(
        source: OwnerTakeoverEventSource,
        readWindows: @escaping () -> [OwnerTakeoverWindow]? = OwnerTakeoverSystem.copyOnScreenWindows,
        frontmostPID: @escaping () -> pid_t?,
        processStartNs: @escaping (pid_t) -> Int,
        isVerifiedDriverPID: @escaping (pid_t) -> Bool = { OwnerTakeoverSystem.isPinnedDriverPID($0) },
        ownKeyFocus: @escaping () -> Bool = { false },
        snapshotProvider: @escaping () -> OwnerTakeoverSnapshot,
        clock: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime },
        drawPointerTag: Int64 = OwnerTakeoverRouter.defaultDrawPointerTag,
        dispatchToMain: @escaping (@escaping () -> Void) -> Void = { work in
            if Thread.isMainThread {
                work()
            } else {
                DispatchQueue.main.async(execute: work)
            }
        },
        onAction: @escaping (Action) -> Void
    ) {
        self.source = source
        self.readWindows = readWindows
        self.frontmostPID = frontmostPID
        self.processStartNs = processStartNs
        self.isVerifiedDriverPID = isVerifiedDriverPID
        self.ownKeyFocus = ownKeyFocus
        self.snapshotProvider = snapshotProvider
        self.clock = clock
        self.drawPointerTag = drawPointerTag
        self.dispatchToMain = dispatchToMain
        self.onAction = onAction

        source.onEvent = { [weak self] event in
            self?.handleEvent(event)
        }
        source.onFault = { [weak self] fault in
            self?.handleFault(fault)
        }
    }

    deinit {
        stop()
    }

    func start() {
        lock.lock()
        guard !active else { lock.unlock(); return }
        active = true
        lastScroll = nil
        reportedFault = nil
        reportedSecureInput = []
        lock.unlock()

        let started = source.start()
        if !started {
            // Fault was already emitted by `source.start()` (permissionLost or tapCreateFailed).
            // Ensure pause-all is emitted once even if a fake source returned false silently.
            handleFault(source.hasListenAccess() ? .tapCreateFailed : .permissionLost)
        }
        startHealthTimer()
        checkSecureInput()
    }

    func stop() {
        lock.lock()
        guard active else { lock.unlock(); return }
        active = false
        lastScroll = nil
        reportedFault = nil
        reportedSecureInput = []
        let timer = healthTimer
        healthTimer = nil
        lock.unlock()

        timer?.invalidate()
        source.stop()
    }

    private func startHealthTimer() {
        let install = { [weak self] in
            guard let self else { return }
            self.lock.lock()
            guard self.active, self.healthTimer == nil else {
                self.lock.unlock()
                return
            }
            let created = Timer(timeInterval: Self.healthPollInterval, repeats: true) { [weak self] _ in
                self?.checkHealth()
            }
            self.healthTimer = created
            self.lock.unlock()
            RunLoop.main.add(created, forMode: .common)
        }
        if Thread.isMainThread {
            install()
        } else {
            DispatchQueue.main.async(execute: install)
        }
    }

    func checkHealth() {
        lock.lock()
        guard active else { lock.unlock(); return }
        lock.unlock()

        if !source.hasListenAccess() {
            handleFault(.permissionLost)
            return
        }
        if !source.isRunning {
            lock.lock()
            let alreadyFaulted = reportedFault != nil
            lock.unlock()
            if !alreadyFaulted {
                handleFault(.tapDisabled)
            }
            _ = source.retryEnableOnce()
            return
        }
        lock.lock()
        reportedFault = nil
        lock.unlock()
        checkSecureInput()
    }

    func checkSecureInput() {
        lock.lock()
        guard active else { lock.unlock(); return }
        lock.unlock()
        guard source.isSecureEventInputEnabled() else {
            lock.lock()
            reportedSecureInput = []
            lock.unlock()
            return
        }
        if ownKeyFocus() { return }
        let snapshot = snapshotProvider()
        let front = frontmostPID()
        let decision = OwnerTakeoverRouter.routeSecureInput(
            frontmostPID: front,
            targets: snapshot.targets,
            selfPID: snapshot.selfPID,
            processStartNs: processStartNs
        )
        let affected: [String]
        switch decision {
        case .ignore: return
        case .pauseAll: affected = ["all"]
        case .pauseWorkers(let ids, let labels, _, _, _): affected = ids + labels.map { "browser:" + $0 }
        }
        let keys = affected.map { "\($0):\(front ?? 0)" }
        lock.lock()
        let isNew = !reportedSecureInput.isSuperset(of: keys)
        reportedSecureInput.formUnion(keys)
        lock.unlock()
        if isNew {
            deliver { Action(eventKind: "secure_input", decision: decision) }
        }
    }

    private func handleFault(_ fault: OwnerTakeoverSourceFault) {
        lock.lock()
        guard active else { lock.unlock(); return }
        if reportedFault == fault {
            lock.unlock()
            return
        }
        reportedFault = fault
        lastScroll = nil
        lock.unlock()

        deliver { Action(eventKind: "system", decision: .pauseAll(reason: fault.reasonCode)) }
    }

    private func handleEvent(_ event: OwnerTakeoverEvent) {
        lock.lock()
        guard active else { lock.unlock(); return }
        lock.unlock()

        // Fast-path ignores never call the window list.
        if event.kind == .key && event.isEscape { return }
        if event.userData == drawPointerTag { return }
        if event.sourcePID != 0 {
            if event.sourcePID > 0 && isVerifiedDriverPID(event.sourcePID) { return }
            deliver { Action(eventKind: event.kind.rawValue, decision: .pauseAll(reason: .uncertainOrigin)) }
            return
        }

        let now = clock()
        if event.kind == .scroll {
            lock.lock()
            let cached = lastScroll
            lock.unlock()
            if let cached,
               now - cached.at < Self.scrollThrottleInterval,
               OwnerTakeoverRouter.stack(at: event.location, in: cached.windows).map(\.windowID) == cached.hitWindowIDs {
                return
            }
        }

        let windows = readWindows()
        let front = frontmostPID()
        let keyIsOurs = event.kind == .key && ownKeyFocus()
        if event.kind == .scroll {
            let hits = OwnerTakeoverRouter.stack(at: event.location, in: windows ?? []).map(\.windowID)
            lock.lock()
            lastScroll = hits.isEmpty
                ? nil : ScrollThrottleState(at: now, windows: windows ?? [], hitWindowIDs: hits)
            lock.unlock()
        }
        deliver { [self] in
            let snapshot = snapshotProvider()
            return Action(
                eventKind: event.kind.rawValue,
                decision: OwnerTakeoverRouter.route(
                    event: event,
                    windows: windows,
                    frontmostPID: front,
                    targets: snapshot.targets,
                    passThroughWindowIDs: snapshot.passThroughWindowIDs,
                    ownKeyFocus: keyIsOurs,
                    selfPID: snapshot.selfPID,
                    isVerifiedDriverPID: isVerifiedDriverPID,
                    processStartNs: processStartNs,
                    drawPointerTag: drawPointerTag
                )
            )
        }
    }

    /// Runs on the main thread, in the order of the events. After `stop()` nothing
    /// that is still on its way has an effect.
    private func deliver(_ action: @escaping () -> Action) {
        dispatchToMain { [weak self] in
            guard let self, self.isActive else { return }
            let made = action()
            if case .ignore = made.decision { return }
            self.onAction(made)
        }
    }
}

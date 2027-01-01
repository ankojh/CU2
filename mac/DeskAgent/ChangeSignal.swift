import AppKit
import ApplicationServices
import CoreGraphics
import Darwin
import Foundation

// MARK: - Wake-source & change-signal abstractions (CU-14)

enum VerificationWakeSource: String, Equatable {
    case immediate
    case signal
    case poll
    case none
}

enum ChangeSignalDefaults {
    /// Maximum time (off main thread) to wait for a change-signal subscription
    /// before dispatching with polling fallback.
    static let subscribeTimeoutNs: UInt64 = 25_000_000
    /// Bound on signal-triggered rereads per verification wait so a chatty app
    /// cannot spin or cause unbounded reads (last resort behind interval throttling).
    static let maxSignalReads = 32
    /// Minimum gap between consecutive signal-triggered reads so a steady stream
    /// (e.g. an animation) does not burn through `maxSignalReads` in < 1 s.
    static let minSignalReadIntervalNs: UInt64 = 20_000_000
    /// Per-element AX IPC messaging timeout (seconds).
    static let messagingTimeout: Float = 0.05
    /// Concurrent so one hung target app cannot block subscriptions for others.
    static let subscribeQueue = DispatchQueue(
        label: "local.deskagent.changesignal.subscribe",
        qos: .userInitiated,
        attributes: .concurrent
    )
    /// Concurrent cleanup queue so `AXObserverRemoveNotification` never stalls
    /// the main thread or the shared observer run-loop thread.
    static let cleanupQueue = DispatchQueue(
        label: "local.deskagent.changesignal.cleanup",
        qos: .utility,
        attributes: .concurrent
    )
}

struct ChangeSignalEvent: Equatable {
    let pid: pid_t
    let windowID: Int
    let kind: String
}

struct ChangeSignalScope {
    let pid: pid_t
    let windowID: Int
    let windowBounds: CGRect?
    let targetElement: AXUIElement?
    let notifications: Set<String>

    init(
        pid: pid_t,
        windowID: Int,
        windowBounds: CGRect? = nil,
        targetElement: AXUIElement? = nil,
        notifications: Set<String> = []
    ) {
        self.pid = pid
        self.windowID = windowID
        self.windowBounds = windowBounds
        self.targetElement = targetElement
        self.notifications = notifications
    }

    static func notifications(
        for checks: [VerificationCheck],
        verb: CommandVerb? = nil
    ) -> Set<String> {
        var result: Set<String> = []
        switch verb {
        case .scroll:
            result.insert(kAXValueChangedNotification)
            result.insert(kAXLayoutChangedNotification)
        case .hotkey:
            result.insert(kAXValueChangedNotification)
            result.insert(kAXSelectedChildrenChangedNotification)
            result.insert(kAXTitleChangedNotification)
        case .setValue, .typeText:
            result.insert(kAXValueChangedNotification)
            result.insert(kAXFocusedUIElementChangedNotification)
        case .click:
            result.insert(kAXValueChangedNotification)
            result.insert(kAXFocusedUIElementChangedNotification)
            result.insert(kAXTitleChangedNotification)
            result.insert(kAXCreatedNotification)
            result.insert(kAXUIElementDestroyedNotification)
            result.insert(kAXLayoutChangedNotification)
        default:
            break
        }
        for check in checks {
            let field = check.field.lowercased()
            if field.contains("scroll") {
                result.insert(kAXValueChangedNotification)
                result.insert(kAXLayoutChangedNotification)
            } else if field.contains("tab") {
                result.insert(kAXValueChangedNotification)
                result.insert(kAXSelectedChildrenChangedNotification)
                result.insert(kAXTitleChangedNotification)
            } else if field.contains("value") || field.contains("text") || field.contains("field") {
                result.insert(kAXValueChangedNotification)
                result.insert(kAXFocusedUIElementChangedNotification)
            } else if field.contains("title") || check.isNavigation {
                result.insert(kAXTitleChangedNotification)
                result.insert(kAXLayoutChangedNotification)
                result.insert(kAXCreatedNotification)
                result.insert(kAXUIElementDestroyedNotification)
            } else if field.contains("click") || check.op == .exists || check.op == .absent {
                result.insert(kAXValueChangedNotification)
                result.insert(kAXCreatedNotification)
                result.insert(kAXUIElementDestroyedNotification)
                result.insert(kAXLayoutChangedNotification)
                result.insert(kAXFocusedUIElementChangedNotification)
            }
        }
        if result.isEmpty {
            result.insert(kAXValueChangedNotification)
            result.insert(kAXFocusedUIElementChangedNotification)
            result.insert(kAXLayoutChangedNotification)
        }
        return result
    }
}

protocol ChangeSignalSubscription: AnyObject {
    /// Idempotent, thread-safe cancellation. Must never block on a hung app.
    func cancel()
}

protocol ChangeSignalSource: AnyObject {
    /// Subscribes to UI change notifications for `scope`.
    /// May block on AX IPC and must be called off the main thread.
    /// Returns `nil` when notifications are unavailable for this target.
    func subscribe(
        scope: ChangeSignalScope,
        onSignal: @escaping (ChangeSignalEvent) -> Void
    ) -> ChangeSignalSubscription?

    /// Subscribes with a cheap predicate allowing the source to skip expensive
    /// filtering (such as AX IPC) when the caller already has a signal pending
    /// or has cancelled.
    func subscribe(
        scope: ChangeSignalScope,
        shouldSkip: @escaping () -> Bool,
        onSignal: @escaping (ChangeSignalEvent) -> Void
    ) -> ChangeSignalSubscription?
}

extension ChangeSignalSource {
    func subscribe(
        scope: ChangeSignalScope,
        shouldSkip: @escaping () -> Bool,
        onSignal: @escaping (ChangeSignalEvent) -> Void
    ) -> ChangeSignalSubscription? {
        let _ = shouldSkip
        return subscribe(scope: scope, onSignal: onSignal)
    }
}

// MARK: - Per-step relay (subscribe-before-dispatch, coalescing, exact-once cancel)

/// Coordinates one subscription across subscribe -> dispatch -> verify -> cancel.
/// Signals arriving between subscribing and the first read are latched in
/// `pendingSignal` and never lost. Bursts coalesce into a single pending flag.
final class ChangeSignalRelay {
    enum ArmResult {
        case armed
        case wakeNow
        case unavailable
    }

    let scope: ChangeSignalScope

    private let lock = NSLock()
    private var cancelled = false
    private var subscribeStarted = false
    private var subscribeDone = false
    private var subscribeTimedOut = false
    private var subscribeWaiterFired = false
    private var subscription: ChangeSignalSubscription?
    private var subscribeWaiter: (() -> Void)?
    private var subscribeTimer: DispatchWorkItem?
    private var pendingSignal = false
    private var signalCount = 0
    private var waiter: (() -> Void)?
    private var cancelWaiter: (() -> Void)?

    init(scope: ChangeSignalScope) {
        self.scope = scope
    }

    deinit {
        cancel()
    }

    var isCancelled: Bool {
        lock.lock()
        defer { lock.unlock() }
        return cancelled
    }

    var shouldIgnoreSignal: Bool {
        lock.lock()
        defer { lock.unlock() }
        return cancelled || subscribeTimedOut || pendingSignal
    }

    var totalSignalsReceived: Int {
        lock.lock()
        defer { lock.unlock() }
        return signalCount
    }

    /// Starts subscribing off the caller's thread. Safe to call at most once.
    func startSubscribe(
        source: ChangeSignalSource,
        queue: DispatchQueue = ChangeSignalDefaults.subscribeQueue
    ) {
        lock.lock()
        if subscribeStarted || cancelled {
            lock.unlock()
            return
        }
        subscribeStarted = true
        lock.unlock()

        queue.async { [weak self] in
            guard let self, !self.isCancelled else { return }
            let sub = source.subscribe(
                scope: self.scope,
                shouldSkip: { [weak self] in
                    guard let self else { return true }
                    return self.shouldIgnoreSignal
                },
                onSignal: { [weak self] event in
                    self?.receive(event)
                }
            )
            let shouldCancel: Bool
            let ready: (() -> Void)?
            let timer: DispatchWorkItem?
            self.lock.lock()
            self.subscribeDone = true
            if self.cancelled || self.subscribeTimedOut {
                shouldCancel = true
            } else {
                shouldCancel = false
                self.subscription = sub
            }
            if !self.subscribeWaiterFired, let w = self.subscribeWaiter {
                self.subscribeWaiterFired = true
                ready = w
            } else {
                ready = nil
            }
            self.subscribeWaiter = nil
            timer = self.subscribeTimer
            self.subscribeTimer = nil
            self.lock.unlock()

            timer?.cancel()
            if shouldCancel {
                sub?.cancel()
            }
            ready?()
        }
    }

    /// Waits asynchronously (never blocking the main thread) until subscribing
    /// finishes, is cancelled, or `timeoutNs` elapses. On timeout, any late
    /// subscription is cancelled immediately on arrival.
    func waitForSubscribe(timeoutNs: UInt64, onReady: @escaping () -> Void) {
        lock.lock()
        if subscribeDone || cancelled || subscribeTimedOut {
            lock.unlock()
            onReady()
            return
        }
        if timeoutNs == 0 {
            subscribeTimedOut = true
            let sub = subscription
            subscription = nil
            lock.unlock()
            sub?.cancel()
            onReady()
            return
        }
        subscribeWaiter = onReady
        subscribeWaiterFired = false
        let timer = DispatchWorkItem { [weak self] in
            guard let self else { return }
            let subToCancel: ChangeSignalSubscription?
            let ready: (() -> Void)?
            self.lock.lock()
            if self.subscribeDone || self.cancelled || self.subscribeTimedOut {
                self.lock.unlock()
                return
            }
            self.subscribeTimedOut = true
            subToCancel = self.subscription
            self.subscription = nil
            self.waiter = nil
            if !self.subscribeWaiterFired, let w = self.subscribeWaiter {
                self.subscribeWaiterFired = true
                ready = w
            } else {
                ready = nil
            }
            self.subscribeWaiter = nil
            self.subscribeTimer = nil
            self.lock.unlock()
            subToCancel?.cancel()
            ready?()
        }
        subscribeTimer = timer
        lock.unlock()

        ChangeSignalDefaults.subscribeQueue.asyncAfter(
            deadline: .now() + .nanoseconds(Int(clamping: timeoutNs)),
            execute: timer
        )
    }

    /// Receives one signal from the source. Ignores events outside `scope` or
    /// after cancellation, latches `pendingSignal`, and wakes any parked waiter.
    func receive(_ event: ChangeSignalEvent) {
        guard event.pid == scope.pid, event.windowID == scope.windowID else {
            return
        }
        let wake: (() -> Void)?
        lock.lock()
        if cancelled || subscribeTimedOut {
            lock.unlock()
            return
        }
        pendingSignal = true
        signalCount += 1
        wake = waiter
        if wake != nil {
            waiter = nil
            cancelWaiter = nil
        }
        lock.unlock()
        wake?()
    }

    /// Atomically checks whether a signal is already pending or registers a
    /// single-shot wake handler. Calling `disarmWait()` clears it when the
    /// fallback poll timer wins.
    func armWait(
        onWake: @escaping () -> Void,
        onCancel: @escaping () -> Void
    ) -> ArmResult {
        lock.lock()
        if cancelled || subscribeTimedOut {
            lock.unlock()
            return .unavailable
        }
        if pendingSignal {
            pendingSignal = false
            waiter = nil
            cancelWaiter = nil
            lock.unlock()
            return .wakeNow
        }
        if subscribeDone && subscription == nil {
            lock.unlock()
            return .unavailable
        }
        waiter = onWake
        cancelWaiter = onCancel
        lock.unlock()
        return .armed
    }

    func disarmWait() {
        lock.lock()
        waiter = nil
        cancelWaiter = nil
        lock.unlock()
    }

    /// Registers a cancellation callback while throttled between signal reads.
    /// Invokes `onCancel` immediately if already cancelled or timed out.
    func registerCancelWake(_ onCancel: @escaping () -> Void) {
        let callNow: Bool
        lock.lock()
        if cancelled || subscribeTimedOut {
            callNow = true
        } else {
            callNow = false
            cancelWaiter = onCancel
        }
        lock.unlock()
        if callNow {
            onCancel()
        }
    }

    /// Ends the subscription exactly once and drops all retained closures.
    func cancel() {
        let sub: ChangeSignalSubscription?
        let timer: DispatchWorkItem?
        let ready: (() -> Void)?
        let cancelWake: (() -> Void)?
        lock.lock()
        if cancelled {
            lock.unlock()
            return
        }
        cancelled = true
        sub = subscription
        subscription = nil
        timer = subscribeTimer
        subscribeTimer = nil
        if !subscribeWaiterFired, let w = subscribeWaiter {
            subscribeWaiterFired = true
            ready = w
        } else {
            ready = nil
        }
        subscribeWaiter = nil
        waiter = nil
        cancelWake = cancelWaiter
        cancelWaiter = nil
        pendingSignal = false
        lock.unlock()

        timer?.cancel()
        sub?.cancel()
        ready?()
        cancelWake?()
    }
}

// MARK: - Live AXObserver implementation

/// C callback for `AXObserverCreate`; captures nothing and forwards through `refcon`.
private func changeSignalAXCallback(
    _ observer: AXObserver,
    _ element: AXUIElement,
    _ notification: CFString,
    _ refcon: UnsafeMutableRawPointer?
) {
    _ = observer
    guard let refcon else { return }
    let context = Unmanaged<AXObserverContext>.fromOpaque(refcon).takeUnretainedValue()
    context.deliver(element: element, notification: notification as String)
}

/// Shared background thread hosting a `CFRunLoop` for `AXObserver` sources so
/// callbacks and source removal never depend on the main run loop.
private final class AXObserverRunLoopThread {
    static let shared = AXObserverRunLoopThread()

    private let ready = DispatchSemaphore(value: 0)
    private var loop: CFRunLoop?
    private let thread: Thread

    private init() {
        var startedLoop: CFRunLoop?
        let semaphore = ready
        let worker = Thread {
            let rl = CFRunLoopGetCurrent()
            var sourceContext = CFRunLoopSourceContext()
            if let keepAlive = CFRunLoopSourceCreate(kCFAllocatorDefault, 0, &sourceContext) {
                CFRunLoopAddSource(rl, keepAlive, .defaultMode)
            }
            startedLoop = rl
            semaphore.signal()
            CFRunLoopRun()
        }
        worker.name = "local.deskagent.ax.observer"
        worker.qualityOfService = .userInitiated
        self.thread = worker
        worker.start()
        semaphore.wait()
        self.loop = startedLoop
    }

    var runLoop: CFRunLoop? { loop }
}

private final class AXObserverContext {
    private let lock = NSLock()
    private var cancelled = false
    private var callback: ((ChangeSignalEvent) -> Void)?
    private var shouldSkip: (() -> Bool)?
    private var observer: AXObserver?
    private var observedEntries: [(element: AXUIElement, notification: String)] = []
    private var runLoopSource: CFRunLoopSource?
    private var runLoop: CFRunLoop?
    private var retainedRef: UnsafeMutableRawPointer?
    private var terminationObserver: NSObjectProtocol?

    let pid: pid_t
    let windowID: Int
    var windowElement: AXUIElement?
    var targetElement: AXUIElement?

    init(
        pid: pid_t,
        windowID: Int,
        shouldSkip: (() -> Bool)? = nil,
        callback: @escaping (ChangeSignalEvent) -> Void
    ) {
        self.pid = pid
        self.windowID = windowID
        self.shouldSkip = shouldSkip
        self.callback = callback
    }

    func storeSetup(
        observer: AXObserver,
        retainedRef: UnsafeMutableRawPointer,
        terminationObserver: NSObjectProtocol?
    ) {
        lock.lock()
        self.observer = observer
        self.retainedRef = retainedRef
        self.terminationObserver = terminationObserver
        lock.unlock()
    }

    func recordEntry(element: AXUIElement, notification: String) {
        lock.lock()
        observedEntries.append((element: element, notification: notification))
        lock.unlock()
    }

    var entryCount: Int {
        lock.lock()
        defer { lock.unlock() }
        return observedEntries.count
    }

    /// Attaches the observer's run-loop source on the shared observer thread.
    /// If already cancelled, cleans up immediately instead of attaching.
    func attachToRunLoop(_ rl: CFRunLoop, source: CFRunLoopSource) {
        CFRunLoopPerformBlock(rl, CFRunLoopMode.defaultMode.rawValue) { [weak self] in
            guard let self else { return }
            self.lock.lock()
            if self.cancelled {
                self.lock.unlock()
                return
            }
            self.runLoop = rl
            self.runLoopSource = source
            self.lock.unlock()
            CFRunLoopAddSource(rl, source, .defaultMode)
        }
        CFRunLoopWakeUp(rl)
    }

    func deliver(element: AXUIElement, notification: String) {
        let cb: ((ChangeSignalEvent) -> Void)?
        let skip: (() -> Bool)?
        let expectedWindow: AXUIElement?
        let expectedTarget: AXUIElement?
        lock.lock()
        if cancelled {
            lock.unlock()
            return
        }
        cb = callback
        skip = shouldSkip
        expectedWindow = windowElement
        expectedTarget = targetElement
        lock.unlock()
        guard let cb else { return }
        if let skip, skip() {
            return
        }
        if let expectedWindow,
           !Self.belongsToWindow(
               element,
               expectedWindow: expectedWindow,
               expectedTarget: expectedTarget,
               notification: notification
           ) {
            return
        }
        cb(ChangeSignalEvent(pid: pid, windowID: windowID, kind: notification))
    }

    /// Idempotent, non-blocking cancellation. Removes the `CFRunLoopSource` on
    /// the observer thread before releasing `retainedRef` on `cleanupQueue`,
    /// guaranteeing no callback can run concurrently with or after deallocation.
    func cancel() {
        let obs: AXObserver?
        let entries: [(element: AXUIElement, notification: String)]
        let source: CFRunLoopSource?
        let rl: CFRunLoop?
        let ref: UnsafeMutableRawPointer?
        let termObs: NSObjectProtocol?

        lock.lock()
        if cancelled {
            lock.unlock()
            return
        }
        cancelled = true
        callback = nil
        shouldSkip = nil
        obs = observer
        observer = nil
        entries = observedEntries
        observedEntries.removeAll()
        source = runLoopSource
        runLoopSource = nil
        rl = runLoop
        runLoop = nil
        ref = retainedRef
        retainedRef = nil
        termObs = terminationObserver
        terminationObserver = nil
        windowElement = nil
        targetElement = nil
        lock.unlock()

        if let termObs {
            NSWorkspace.shared.notificationCenter.removeObserver(termObs)
        }

        let removeAndRelease = {
            if let obs {
                for entry in entries {
                    AXUIElementSetMessagingTimeout(entry.element, ChangeSignalDefaults.messagingTimeout)
                    _ = AXObserverRemoveNotification(obs, entry.element, entry.notification as CFString)
                }
            }
            if let ref {
                Unmanaged<AXObserverContext>.fromOpaque(ref).release()
            }
        }

        if let rl, let source {
            CFRunLoopPerformBlock(rl, CFRunLoopMode.defaultMode.rawValue) {
                CFRunLoopRemoveSource(rl, source, .defaultMode)
                ChangeSignalDefaults.cleanupQueue.async(execute: removeAndRelease)
            }
            CFRunLoopWakeUp(rl)
        } else {
            ChangeSignalDefaults.cleanupQueue.async(execute: removeAndRelease)
        }
    }

    private static func copyAttribute(_ element: AXUIElement, _ name: String) -> CFTypeRef? {
        var value: CFTypeRef?
        guard AXUIElementCopyAttributeValue(element, name as CFString, &value) == .success else {
            return nil
        }
        return value
    }

    private static func belongsToWindow(
        _ element: AXUIElement,
        expectedWindow: AXUIElement,
        expectedTarget: AXUIElement?,
        notification: String
    ) -> Bool {
        if CFEqual(element, expectedWindow) { return true }
        if let expectedTarget, CFEqual(element, expectedTarget) { return true }
        if notification == kAXUIElementDestroyedNotification { return false }
        AXUIElementSetMessagingTimeout(element, ChangeSignalDefaults.messagingTimeout)
        if let rawWin = copyAttribute(element, kAXWindowAttribute),
           CFGetTypeID(rawWin) == AXUIElementGetTypeID() {
            return CFEqual(unsafeBitCast(rawWin, to: AXUIElement.self), expectedWindow)
        }
        if let role = copyAttribute(element, kAXRoleAttribute) as? String,
           role == kAXApplicationRole,
           let focusedRaw = copyAttribute(element, kAXFocusedWindowAttribute),
           CFGetTypeID(focusedRaw) == AXUIElementGetTypeID() {
            return CFEqual(unsafeBitCast(focusedRaw, to: AXUIElement.self), expectedWindow)
        }
        return false
    }
}

private final class AXChangeSignalSubscription: ChangeSignalSubscription {
    private let context: AXObserverContext

    init(context: AXObserverContext) {
        self.context = context
    }

    deinit {
        context.cancel()
    }

    func cancel() {
        context.cancel()
    }
}

final class LiveAXChangeSignalSource: ChangeSignalSource {
    static let shared = LiveAXChangeSignalSource()

    func subscribe(
        scope: ChangeSignalScope,
        onSignal: @escaping (ChangeSignalEvent) -> Void
    ) -> ChangeSignalSubscription? {
        subscribe(scope: scope, shouldSkip: { false }, onSignal: onSignal)
    }

    func subscribe(
        scope: ChangeSignalScope,
        shouldSkip: @escaping () -> Bool,
        onSignal: @escaping (ChangeSignalEvent) -> Void
    ) -> ChangeSignalSubscription? {
        guard scope.pid > 0, scope.windowID > 0, !scope.notifications.isEmpty else {
            return nil
        }
        // Never prompt for Accessibility permission; fall back to polling if missing.
        guard AXIsProcessTrusted() else { return nil }
        // Fast check for non-existent or exited processes.
        guard kill(scope.pid, 0) == 0 || errno == EPERM else { return nil }
        guard let runLoop = AXObserverRunLoopThread.shared.runLoop else { return nil }

        let app = AXUIElementCreateApplication(scope.pid)
        AXUIElementSetMessagingTimeout(app, ChangeSignalDefaults.messagingTimeout)

        let windowElement = Self.matchWindow(app: app, bounds: scope.windowBounds)
        if let windowElement {
            AXUIElementSetMessagingTimeout(windowElement, ChangeSignalDefaults.messagingTimeout)
        }
        if let targetElement = scope.targetElement {
            AXUIElementSetMessagingTimeout(targetElement, ChangeSignalDefaults.messagingTimeout)
        }
        // Require a window or target element so notifications remain scoped.
        guard windowElement != nil || scope.targetElement != nil else { return nil }

        var createdObserver: AXObserver?
        guard AXObserverCreate(scope.pid, changeSignalAXCallback, &createdObserver) == .success,
              let observer = createdObserver else {
            return nil
        }

        let context = AXObserverContext(
            pid: scope.pid,
            windowID: scope.windowID,
            shouldSkip: shouldSkip,
            callback: onSignal
        )
        context.windowElement = windowElement
        context.targetElement = scope.targetElement
        let retainedRef = Unmanaged.passRetained(context).toOpaque()
        let targetPid = scope.pid
        let termObs = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didTerminateApplicationNotification,
            object: nil,
            queue: nil
        ) { [weak context] note in
            let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication
            if app?.processIdentifier == targetPid {
                context?.cancel()
            }
        }
        context.storeSetup(observer: observer, retainedRef: retainedRef, terminationObserver: termObs)

        for notification in scope.notifications {
            let elements = Self.elements(
                for: notification,
                app: app,
                window: windowElement,
                target: scope.targetElement
            )
            for element in elements {
                if AXObserverAddNotification(observer, element, notification as CFString, retainedRef) == .success {
                    context.recordEntry(element: element, notification: notification)
                }
            }
        }

        guard context.entryCount > 0 else {
            context.cancel()
            return nil
        }

        let source = AXObserverGetRunLoopSource(observer)
        context.attachToRunLoop(runLoop, source: source)
        return AXChangeSignalSubscription(context: context)
    }

    private static func elements(
        for notification: String,
        app: AXUIElement,
        window: AXUIElement?,
        target: AXUIElement?
    ) -> [AXUIElement] {
        // Destroyed elements cannot be matched back to a window, so scope strictly.
        if notification == kAXUIElementDestroyedNotification {
            var out: [AXUIElement] = []
            if let target { out.append(target) }
            if let window {
                if let target {
                    if !CFEqual(target, window) { out.append(window) }
                } else {
                    out.append(window)
                }
            }
            return out
        }
        if notification == kAXFocusedUIElementChangedNotification {
            return window != nil ? [app] : []
        }
        // When the exact target element is known (e.g. instant route), register
        // on it alone instead of also registering the same notification on app.
        if let target {
            return [target]
        }
        // Per AXNotificationConstants.h, control notifications inside a window
        // must be registered on the application element and filtered in deliver.
        return window != nil ? [app] : []
    }

    private static func matchWindow(app: AXUIElement, bounds: CGRect?) -> AXUIElement? {
        var rawWindows: CFTypeRef?
        guard AXUIElementCopyAttributeValue(app, kAXWindowsAttribute as CFString, &rawWindows) == .success,
              let windows = rawWindows as? [AXUIElement],
              !windows.isEmpty else {
            return nil
        }
        guard let bounds, bounds.width > 0, bounds.height > 0 else {
            return windows.count == 1 ? windows[0] : nil
        }
        let matches = windows.prefix(60).filter { win in
            AXUIElementSetMessagingTimeout(win, ChangeSignalDefaults.messagingTimeout)
            guard let frame = elementFrame(win) else { return false }
            return abs(frame.minX - bounds.minX) < 2
                && abs(frame.minY - bounds.minY) < 2
                && abs(frame.width - bounds.width) < 2
                && abs(frame.height - bounds.height) < 2
        }
        return matches.count == 1 ? matches[0] : nil
    }

    private static func elementFrame(_ element: AXUIElement) -> CGRect? {
        var posRaw: CFTypeRef?
        var sizeRaw: CFTypeRef?
        guard AXUIElementCopyAttributeValue(element, kAXPositionAttribute as CFString, &posRaw) == .success,
              let posRaw,
              CFGetTypeID(posRaw) == AXValueGetTypeID(),
              AXUIElementCopyAttributeValue(element, kAXSizeAttribute as CFString, &sizeRaw) == .success,
              let sizeRaw,
              CFGetTypeID(sizeRaw) == AXValueGetTypeID() else {
            return nil
        }
        var point = CGPoint.zero
        var size = CGSize.zero
        guard AXValueGetValue(unsafeBitCast(posRaw, to: AXValue.self), .cgPoint, &point),
              AXValueGetValue(unsafeBitCast(sizeRaw, to: AXValue.self), .cgSize, &size) else {
            return nil
        }
        return CGRect(origin: point, size: size)
    }
}

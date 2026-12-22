import AppKit
import ApplicationServices
import CoreGraphics
import Foundation

enum InputWatchError: Error {
    case unavailable(String)
}

struct PendingAgentOperation {
    let id: String
    let types: Set<String>
    let expiresAt: Date
}

final class InputWatch {
    private let lock = NSLock()
    private var tap: CFMachPort?
    private var source: CFRunLoopSource?
    private var runLoop: CFRunLoop?
    private var thread: Thread?
    private var readySemaphore = DispatchSemaphore(value: 0)
    private var startError: String?
    private var stopping = false
    private var approvalModeFenced = false
    private var verifiedAgentPIDs = Set<pid_t>()
    private var pendingOperations: [String: PendingAgentOperation] = [:]
    private var heldKeys = Set<Int64>()
    private var heldButtons = Set<Int64>()
    private var lastFaultReported: String?
    private var modifications = 0

    var onPriorityStop: ((String) -> Void)?
    var onEvent: (([String: Any]) -> Void)?
    var onTapDisconnected: (() -> Void)?

    var injectionSeparable: Bool {
        lock.lock(); defer { lock.unlock() }
        return !verifiedAgentPIDs.isEmpty
    }

    var isTapHealthy: Bool {
        lock.lock()
        let currentTap = tap
        let failed = startError != nil || stopping
        lock.unlock()
        guard !failed, let currentTap else { return false }
        return CGEvent.tapIsEnabled(tap: currentTap) && CGPreflightListenEventAccess()
    }

    var isTapEnabled: Bool {
        lock.lock()
        let currentTap = tap
        lock.unlock()
        guard let currentTap else { return false }
        return CGEvent.tapIsEnabled(tap: currentTap)
    }

    func start() throws {
        lock.lock()
        if thread != nil {
            lock.unlock()
            return
        }
        stopping = false
        startError = nil
        lock.unlock()
        let worker = Thread { [weak self] in self?.runTapLoop() }
        worker.name = "local.deskagent.host.input-tap"
        worker.qualityOfService = .userInteractive
        lock.lock()
        thread = worker
        lock.unlock()
        worker.start()
        _ = readySemaphore.wait(timeout: .now() + 2.5)
        lock.lock()
        let error = startError
        let currentTap = tap
        lock.unlock()
        if let error {
            throw InputWatchError.unavailable(error)
        }
        if currentTap == nil {
            throw InputWatchError.unavailable("tap_not_ready")
        }
    }

    private func runTapLoop() {
        let eventMask: CGEventMask = (CGEventMask(1) << CGEventMask(CGEventType.keyDown.rawValue))
            | (CGEventMask(1) << CGEventMask(CGEventType.keyUp.rawValue))
            | (CGEventMask(1) << CGEventMask(CGEventType.leftMouseDown.rawValue))
            | (CGEventMask(1) << CGEventMask(CGEventType.leftMouseUp.rawValue))
            | (CGEventMask(1) << CGEventMask(CGEventType.rightMouseDown.rawValue))
            | (CGEventMask(1) << CGEventMask(CGEventType.rightMouseUp.rawValue))
            | (CGEventMask(1) << CGEventMask(CGEventType.otherMouseDown.rawValue))
            | (CGEventMask(1) << CGEventMask(CGEventType.otherMouseUp.rawValue))
            | (CGEventMask(1) << CGEventMask(CGEventType.mouseMoved.rawValue))
            | (CGEventMask(1) << CGEventMask(CGEventType.leftMouseDragged.rawValue))
            | (CGEventMask(1) << CGEventMask(CGEventType.rightMouseDragged.rawValue))
        let callback: CGEventTapCallBack = { _, type, event, refcon in
            if let refcon {
                let watch = Unmanaged<InputWatch>.fromOpaque(refcon).takeUnretainedValue()
                watch.handleTapEvent(type: type, event: event)
            }
            // Listen-only tap: never suppress real input.
            return Unmanaged.passUnretained(event)
        }
        guard let created = CGEvent.tapCreate(
            tap: .cgSessionEventTap,
            place: .headInsertEventTap,
            options: .listenOnly,
            eventsOfInterest: eventMask,
            callback: callback,
            userInfo: Unmanaged.passUnretained(self).toOpaque()
        ) else {
            lock.lock()
            startError = "tap_create_failed"
            lock.unlock()
            readySemaphore.signal()
            return
        }
        let source = CFMachPortCreateRunLoopSource(kCFAllocatorDefault, created, 0)
        let loop = CFRunLoopGetCurrent()
        CFRunLoopAddSource(loop, source, .commonModes)
        CGEvent.tapEnable(tap: created, enable: true)
        lock.lock()
        tap = created
        self.source = source
        runLoop = loop
        lock.unlock()
        readySemaphore.signal()
        CFRunLoopRun()
        CGEvent.tapEnable(tap: created, enable: false)
        if let source {
            CFRunLoopRemoveSource(loop, source, .commonModes)
        }
        lock.lock()
        tap = nil
        self.source = nil
        runLoop = nil
        lock.unlock()
    }

    func stop() {
        lock.lock()
        if stopping {
            lock.unlock()
            return
        }
        stopping = true
        let loop = runLoop
        let currentTap = tap
        lock.unlock()
        if let currentTap {
            CGEvent.tapEnable(tap: currentTap, enable: false)
        }
        if let loop {
            CFRunLoopStop(loop)
            CFRunLoopWakeUp(loop)
        }
    }

    func setApprovalModeFenced(_ fenced: Bool) {
        lock.lock()
        approvalModeFenced = fenced
        lock.unlock()
    }

    func setVerifiedAgentPIDs(_ pids: Set<pid_t>) {
        lock.lock()
        verifiedAgentPIDs = pids
        lock.unlock()
    }

    func noteAgentOperation(id: String, types: Set<String>, validity: TimeInterval = 1.0) -> Bool {
        guard !id.isEmpty else { return false }
        let now = Date()
        lock.lock()
        let separable = !verifiedAgentPIDs.isEmpty && !lockedApprovalMode()
        if separable {
            pendingOperations[id] = PendingAgentOperation(id: id, types: types, expiresAt: now.addingTimeInterval(validity))
            modifications += 1
        }
        lock.unlock()
        return separable
    }

    func clearAgentOperation(id: String) {
        lock.lock()
        pendingOperations.removeValue(forKey: id)
        lock.unlock()
    }

    private func lockedApprovalMode() -> Bool {
        approvalModeFenced
    }

    func heldInputs() -> (keys: [Int64], buttons: [Int64]) {
        lock.lock(); defer { lock.unlock() }
        return (Array(heldKeys).sorted(), Array(heldButtons).sorted())
    }

    private func handleTapEvent(type: CGEventType, event: CGEvent) {
        if type == .tapDisabledByTimeout {
            reportTapFault("tap_timeout")
            return
        }
        if type == .tapDisabledByUserInput {
            reportTapFault("tap_disabled")
            return
        }
        let timestamp = event.timestamp
        let sourcePID = pid_t(event.getIntegerValueField(.eventSourceUnixProcessID))
        let keyCode = event.getIntegerValueField(.keyboardEventKeycode)
        switch type {
        case .keyDown:
            lock.lock(); heldKeys.insert(keyCode); lock.unlock()
        case .keyUp:
            lock.lock(); heldKeys.remove(keyCode); lock.unlock()
        case .leftMouseDown, .rightMouseDown, .otherMouseDown:
            lock.lock(); heldButtons.insert(Int64(type.rawValue)); lock.unlock()
        case .leftMouseUp, .rightMouseUp, .otherMouseUp:
            lock.lock(); heldButtons.remove(Int64(type.rawValue)); lock.unlock()
        default:
            break
        }
        // Escape always stops, even inside trusted local approval mode.
        if type == .keyDown && keyCode == 53 {
            emitStop(reason: "escape", type: "escape", event: event, timestamp: timestamp)
            return
        }
        let category: String
        switch type {
        case .keyDown, .keyUp: category = "key"
        case .leftMouseDown, .rightMouseDown, .otherMouseDown, .leftMouseUp, .rightMouseUp, .otherMouseUp: category = "click"
        case .mouseMoved, .leftMouseDragged, .rightMouseDragged: category = "pointer_motion"
        default: category = "unknown"
        }
        lock.lock()
        let approvalFenced = approvalModeFenced
        let pending = pendingOperations.values.filter { $0.expiresAt > Date() }
        let verifiedPID = verifiedAgentPIDs.contains(sourcePID)
        lock.unlock()
        if approvalFenced {
            // Only ordinary typing/click stop is suspended while trusted local
            // approval is active and all actuation is fenced; Escape handled above.
            return
        }
        if verifiedPID && pending.count == 1 && pending[0].types.contains(category) {
            // Known agent event with verified origin and exactly one matching
            // pending operation may be disregarded; unknown source stops.
            return
        }
        if verifiedPID && !pending.isEmpty && pending.contains(where: { $0.types.contains(category) }) == false {
            emitStop(reason: "unknown_origin", type: "unknown_origin", event: event, timestamp: timestamp)
            return
        }
        let reason: String
        if type == .mouseMoved || type == .leftMouseDragged || type == .rightMouseDragged {
            reason = "pointer_motion"
        } else if sourcePID > 0 && !verifiedPID {
            reason = "unknown_origin"
        } else {
            reason = "unknown_origin"
        }
        emitStop(reason: reason, type: category, event: event, timestamp: timestamp)
    }

    private func reportTapFault(_ reason: String) {
        lock.lock()
        let already = lastFaultReported == reason
        lastFaultReported = reason
        lock.unlock()
        if already { return }
        let callback = onPriorityStop
        onTapDisconnected?()
        callback?(reason)
        onEvent?([
            "type": reason == "tap_timeout" ? "tap_timeout" : "tap_disabled",
            "origin": "system",
            "verified_origin": false,
            "priority_stop": true,
            "input_ns": Int(DispatchTime.now().uptimeNanoseconds),
            "source_pid": 0,
        ])
    }

    private func emitStop(reason: String, type: String, event: CGEvent, timestamp: UInt64) {
        let inputNs = Int(timestamp) > 0 ? Int(timestamp) : Int(DispatchTime.now().uptimeNanoseconds)
        let sourcePID = pid_t(event.getIntegerValueField(.eventSourceUnixProcessID))
        // Priority stop signal first, then the informational event.
        onPriorityStop?(reason)
        onEvent?([
            "type": type,
            "reason": reason,
            "origin": "physical",
            "verified_origin": false,
            "priority_stop": true,
            "input_ns": inputNs,
            "source_pid": Int(sourcePID),
            "key_code": Int(event.getIntegerValueField(.keyboardEventKeycode)),
        ])
    }

    /// Called on the 250 ms host heartbeat; detects permission loss/tap disable.
    func heartbeatSnapshot(sessionUnlocked: Bool) -> [String: Any] {
        let listen = CGPreflightListenEventAccess()
        lock.lock()
        let currentTap = tap
        let failed = startError != nil || stopping
        let separable = !verifiedAgentPIDs.isEmpty
        let previousFault = lastFaultReported
        lock.unlock()
        let tapAlive = currentTap != nil && CGEvent.tapIsEnabled(tap: currentTap!)
        var healthy = currentTap != nil && !failed && tapAlive && listen
        if !listen {
            if previousFault != "permission_lost" {
                lock.lock(); lastFaultReported = "permission_lost"; lock.unlock()
                onPriorityStop?("permission_lost")
                onEvent?(["type": "permission_lost", "origin": "system",
                          "verified_origin": false, "priority_stop": true,
                          "input_ns": Int(DispatchTime.now().uptimeNanoseconds)])
            }
            healthy = false
        } else if currentTap != nil && !tapAlive && !failed {
            if previousFault != "tap_disabled" {
                lock.lock(); lastFaultReported = "tap_disabled"; lock.unlock()
                onPriorityStop?("tap_disabled")
                onEvent?(["type": "tap_disabled", "origin": "system",
                          "verified_origin": false, "priority_stop": true,
                          "input_ns": Int(DispatchTime.now().uptimeNanoseconds)])
            }
            healthy = false
        }
        return [
            "healthy": healthy,
            "enabled": tapAlive,
            "listen_access": listen,
            "session_unlocked": sessionUnlocked,
            "injection_separable": separable,
            "verified_agent_pid_count": 0,
        ]
    }
}

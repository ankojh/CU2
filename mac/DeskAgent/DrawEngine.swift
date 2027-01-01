import AppKit
import ApplicationServices
import CoreGraphics
import Darwin
import Foundation

/// Fixed tag put on every pointer event DeskAgent posts for drawing, so the
/// app (and later tickets) can tell them apart from the owner's own input.
enum DrawPointerTag {
    static let value: Int64 = 0x4452_4157 // "DRAW"
}

/// Quiet Accessibility check for DeskAgent itself. Never prompts.
enum DrawAccess {
    static func isTrusted() -> Bool {
        let key = kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String
        return AXIsProcessTrustedWithOptions([key: false] as CFDictionary)
    }
}

/// The live state of a target window.
struct DrawWindowSnapshot: Equatable {
    let bounds: CGRect
    let onScreen: Bool
}

// MARK: - Pointer writers

/// Where pointer events go: real tagged CGEvent posts, or a recorder file used
/// when Accessibility is not available yet or for tests.
protocol PointerEventWriter: AnyObject {
    /// Move the pointer with no button down.
    func moveCursor(to point: CGPoint) -> Bool
    func press(at point: CGPoint) -> Bool
    func drag(to point: CGPoint, delta: CGPoint) -> Bool
    func release(at point: CGPoint)
}

#if DESKAGENT_DEV_HARNESS
enum DrawRecorder {
    static let environmentKey = "DESKAGENT_DRAW_RECORD"
}
#endif

/// Appends one JSON line per pointer event. Used instead of posting events when
/// `DESKAGENT_DRAW_RECORD` names a file, and by tests.
final class RecordingPointerWriter: PointerEventWriter {
    let path: String
    let source: String
    private let fd: Int32
    private let lock = NSLock()

    init?(path: String, source: String) {
        self.path = path
        self.source = source
        fd = Darwin.open(path, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0o600)
        guard fd >= 0 else { return nil }
        _ = fchmod(fd, 0o600)
    }

    deinit {
        if fd >= 0 { _ = Darwin.close(fd) }
    }

    private func write(kind: String, point: CGPoint, delta: CGPoint? = nil) {
        var entry: [String: Any] = [
            "kind": kind,
            "x": (Double(point.x) * 1000).rounded() / 1000,
            "y": (Double(point.y) * 1000).rounded() / 1000,
            "t": ProcessInfo.processInfo.systemUptime,
            "pid": Int(getpid()),
            "source": source,
            "tag": Int(DrawPointerTag.value),
        ]
        if let delta {
            entry["dx"] = (Double(delta.x) * 1000).rounded() / 1000
            entry["dy"] = (Double(delta.y) * 1000).rounded() / 1000
        }
        guard let data = try? JSONSerialization.data(withJSONObject: entry, options: [.sortedKeys]) else { return }
        var line = data
        line.append(0x0A)
        lock.lock()
        defer { lock.unlock() }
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

    func moveCursor(to point: CGPoint) -> Bool {
        write(kind: "cursor", point: point)
        return true
    }

    func press(at point: CGPoint) -> Bool {
        write(kind: "down", point: point)
        return true
    }

    func drag(to point: CGPoint, delta: CGPoint) -> Bool {
        write(kind: "drag", point: point, delta: delta)
        return true
    }

    func release(at point: CGPoint) {
        write(kind: "up", point: point)
    }
}

/// Posts real CGEvent mouse events at the HID tap, tagged with `DrawPointerTag`.
/// Refuses to post when DeskAgent is not trusted for Accessibility.
final class CGPointerWriter: PointerEventWriter {
    let sourceName: String
    private let source: CGEventSource?
    private var residualX: CGFloat = 0
    private var residualY: CGFloat = 0

    init(sourceName: String) {
        self.sourceName = sourceName
        let created = CGEventSource(stateID: .hidSystemState)
        if let created { created.userData = DrawPointerTag.value }
        source = created
    }

    private func make(_ type: CGEventType, at point: CGPoint) -> CGEvent? {
        guard let event = CGEvent(mouseEventSource: source, mouseType: type,
                                  mouseCursorPosition: point, mouseButton: .left) else { return nil }
        event.setIntegerValueField(.eventSourceUserData, value: DrawPointerTag.value)
        event.setIntegerValueField(.mouseEventButtonNumber, value: 0)
        return event
    }

    func moveCursor(to point: CGPoint) -> Bool {
        guard DrawAccess.isTrusted(), let event = make(.mouseMoved, at: point) else { return false }
        event.post(tap: .cghidEventTap)
        residualX = 0
        residualY = 0
        return true
    }

    func press(at point: CGPoint) -> Bool {
        guard DrawAccess.isTrusted(), let event = make(.leftMouseDown, at: point) else { return false }
        event.setIntegerValueField(.mouseEventClickState, value: 1)
        event.setIntegerValueField(.mouseEventDeltaX, value: 0)
        event.setIntegerValueField(.mouseEventDeltaY, value: 0)
        event.post(tap: .cghidEventTap)
        residualX = 0
        residualY = 0
        return true
    }

    func drag(to point: CGPoint, delta: CGPoint) -> Bool {
        guard DrawAccess.isTrusted(), let event = make(.leftMouseDragged, at: point) else { return false }
        residualX += delta.x
        residualY += delta.y
        let dx = Int64(residualX.rounded(.towardZero))
        let dy = Int64(residualY.rounded(.towardZero))
        residualX -= CGFloat(dx)
        residualY -= CGFloat(dy)
        event.setIntegerValueField(.mouseEventClickState, value: 1)
        event.setIntegerValueField(.mouseEventDeltaX, value: dx)
        event.setIntegerValueField(.mouseEventDeltaY, value: dy)
        event.post(tap: .cghidEventTap)
        return true
    }

    func release(at point: CGPoint) {
        guard let event = make(.leftMouseUp, at: point) else { return }
        event.setIntegerValueField(.mouseEventClickState, value: 1)
        event.setIntegerValueField(.mouseEventDeltaX, value: 0)
        event.setIntegerValueField(.mouseEventDeltaY, value: 0)
        event.post(tap: .cghidEventTap)
    }
}

// MARK: - Guard process

/// The app's helper child that owns the mouse button for one draw call.
///
/// The guard posts `down`, every `drag` and `up` itself, so it knows exactly
/// whether it has a button down. If the app dies (even SIGKILL), the pipe hits
/// EOF while `down` is true and the guard posts the mouse-up at the last point
/// it drew. It never releases a button it did not press.
final class DrawGuardProcess {
    private let process = Process()
    private let inputPipe = Pipe()
    private let outputPipe = Pipe()
    private var readBuffer = Data()
    private var didClose = false
    let executablePath: String
    let recorderPath: String?
    private let extraEnvironment: [String: String]
    private(set) var lastError: String?

    init(executablePath: String, recorderPath: String?, extraEnvironment: [String: String] = [:]) {
        self.executablePath = executablePath
        self.recorderPath = recorderPath
        self.extraEnvironment = extraEnvironment
    }

    func start() throws {
        process.executableURL = URL(fileURLWithPath: executablePath)
        process.arguments = ["--draw-guard"]
        var env = ProcessInfo.processInfo.environment
        #if DESKAGENT_DEV_HARNESS
        env.removeValue(forKey: DrawRecorder.environmentKey)
        if let recorderPath, !recorderPath.isEmpty {
            env[DrawRecorder.environmentKey] = recorderPath
        }
        #endif
        for (key, value) in extraEnvironment { env[key] = value }
        process.environment = env
        process.standardInput = inputPipe
        process.standardOutput = outputPipe
        process.standardError = FileHandle.nullDevice
        try process.run()
    }

    var isRunning: Bool { process.isRunning }

    /// Writes one command line and waits for the guard's `ok` line.
    func send(_ line: String, timeout: TimeInterval = 0.5) -> Bool {
        lastError = nil
        guard process.isRunning else {
            lastError = "helper_not_running"
            return false
        }
        do {
            try inputPipe.fileHandleForWriting.write(contentsOf: Data((line + "\n").utf8))
        } catch {
            lastError = "helper_write_failed"
            return false
        }
        return waitForOK(timeout: timeout)
    }

    private func waitForOK(timeout: TimeInterval) -> Bool {
        let fd = outputPipe.fileHandleForReading.fileDescriptor
        let deadline = Date().addingTimeInterval(max(0.01, timeout))
        while true {
            if let newline = readBuffer.firstIndex(of: 0x0A) {
                let lineData = readBuffer.subdata(in: readBuffer.startIndex..<newline)
                readBuffer.removeSubrange(readBuffer.startIndex...newline)
                let text = String(decoding: lineData, as: UTF8.self)
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                if text == "ok" { return true }
                if text.hasPrefix("err") {
                    lastError = text
                    return false
                }
                continue
            }
            let remaining = deadline.timeIntervalSinceNow
            if remaining <= 0 {
                lastError = "helper_timeout"
                return false
            }
            var descriptor = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
            let ready = poll(&descriptor, 1, Int32(max(1, min(50, remaining * 1000))))
            if ready < 0 {
                if errno == EINTR { continue }
                lastError = "helper_poll_failed"
                return false
            }
            if ready == 0 { continue }
            if descriptor.revents & Int16(POLLIN) != 0 {
                var buffer = [UInt8](repeating: 0, count: 256)
                let count = Darwin.read(fd, &buffer, buffer.count)
                if count > 0 {
                    readBuffer.append(contentsOf: buffer[0..<count])
                } else if count == 0 {
                    lastError = "helper_eof"
                    return false
                } else if errno != EINTR && errno != EAGAIN {
                    lastError = "helper_read_failed"
                    return false
                }
            } else if descriptor.revents & Int16(POLLHUP | POLLERR | POLLNVAL) != 0 {
                lastError = "helper_closed"
                return false
            }
        }
    }

    /// Closes the helper's input (EOF) and makes sure the process is gone.
    func close() {
        guard !didClose else { return }
        didClose = true
        try? inputPipe.fileHandleForWriting.close()
        if process.isRunning && process.processIdentifier > 0 {
            let pid = process.processIdentifier
            let deadline = Date().addingTimeInterval(0.25)
            while process.isRunning && Date() < deadline {
                usleep(2_000)
            }
            if process.isRunning {
                process.terminate()
                let killDeadline = Date().addingTimeInterval(0.2)
                while process.isRunning && Date() < killDeadline {
                    usleep(2_000)
                }
                if process.isRunning { kill(pid, SIGKILL) }
                let goneDeadline = Date().addingTimeInterval(0.3)
                while process.isRunning && Date() < goneDeadline {
                    usleep(2_000)
                }
            }
        }
        try? outputPipe.fileHandleForReading.close()
    }
}

/// `DeskAgent --draw-guard`: reads commands from stdin and posts tagged events.
/// Exits when stdin closes, releasing the button first if it is down.
enum DrawGuard {
    /// Returns true when this process was started as the guard.
    static func runIfRequested() -> Bool {
        guard CommandLine.arguments.contains("--draw-guard") else { return false }
        signal(SIGPIPE, SIG_IGN)
        // Stray SIGTERM must not kill the guard while it still owns the button;
        // it exits when its stdin closes (parent gone) or the app sends U/Q.
        signal(SIGTERM, SIG_IGN)
        let env = ProcessInfo.processInfo.environment
        let writer: PointerEventWriter
        #if DESKAGENT_DEV_HARNESS
        let recorderPath = env[DrawRecorder.environmentKey]?.trimmingCharacters(in: .whitespacesAndNewlines)
        if let recorderPath, !recorderPath.isEmpty {
            guard let recording = RecordingPointerWriter(path: recorderPath, source: "guard") else {
                exit(2)
            }
            writer = recording
        } else {
            writer = CGPointerWriter(sourceName: "guard")
        }
        #else
        writer = CGPointerWriter(sourceName: "guard")
        #endif
        var down = false
        var last = CGPoint.zero
        let stdout = FileHandle.standardOutput
        func reply(_ text: String) {
            try? stdout.write(contentsOf: Data((text + "\n").utf8))
        }
        while let line = readLine(strippingNewline: true) {
            let parts = line.split(whereSeparator: { $0 == " " || $0 == "\t" })
            guard let command = parts.first.map(String.init) else {
                reply("err bad_command")
                continue
            }
            switch command {
            case "D":
                guard parts.count == 3, let x = Double(parts[1]), let y = Double(parts[2]) else {
                    reply("err bad_down")
                    continue
                }
                let point = CGPoint(x: x, y: y)
                if writer.press(at: point) {
                    down = true
                    last = point
                    #if DESKAGENT_DEV_HARNESS
                    if env["DESKAGENT_TEST_GUARD_EXIT_AFTER_PRESS"] == "1" {
                        // Dev-harness fault injection: die like SIGKILL right after
                        // posting the press and before acknowledging it.
                        exit(3)
                    }
                    #endif
                    reply("ok")
                } else {
                    reply("err no_access")
                }
            case "C":
                guard parts.count == 3, let x = Double(parts[1]), let y = Double(parts[2]) else {
                    reply("err bad_cursor")
                    continue
                }
                let point = CGPoint(x: x, y: y)
                if writer.moveCursor(to: point) {
                    if !down { last = point }
                    reply("ok")
                } else {
                    reply("err no_access")
                }
            case "M":
                guard down else {
                    reply("err not_down")
                    continue
                }
                guard parts.count == 3, let x = Double(parts[1]), let y = Double(parts[2]) else {
                    reply("err bad_move")
                    continue
                }
                let point = CGPoint(x: x, y: y)
                let delta = CGPoint(x: point.x - last.x, y: point.y - last.y)
                if writer.drag(to: point, delta: delta) {
                    last = point
                    reply("ok")
                } else {
                    reply("err no_access")
                }
            case "U":
                if down {
                    writer.release(at: last)
                    down = false
                }
                reply("ok")
            case "Q":
                if down {
                    writer.release(at: last)
                    down = false
                }
                reply("ok")
                exit(0)
            default:
                reply("err unknown_command")
            }
        }
        if down {
            writer.release(at: last)
        }
        exit(0)
    }
}

// MARK: - Owner input monitoring

/// Watches for the owner taking over the mouse during a stroke: a click, or
/// moving the pointer more than 40 points. Our own events (tagged) are ignored.
protocol DrawOwnerMonitoring: AnyObject {
    func start()
    func stop()
    func beginStroke(at expected: CGPoint)
    func updateExpected(_ point: CGPoint)
    func endStroke()
    /// Non-nil when the owner clicked or moved the pointer too far.
    func interruption(actualPointer: CGPoint?) -> String?
    /// True if a physical button press was seen during the call.
    func ownerPressSeen() -> Bool
}

extension DrawOwnerMonitoring {
    func ownerPressSeen() -> Bool { false }
}

/// Watches for the owner taking over the mouse during a whole draw call: a
/// click, or moving the pointer more than 40 points (summing each owner
/// event's own deltas). Our own tagged events are ignored. Kept for the whole
/// call, across all strokes, so many short strokes cannot reset it.
final class OwnerInputMonitor: DrawOwnerMonitoring {
    static let movementLimit: CGFloat = 40.0

    private let lock = NSLock()
    private var tap: CFMachPort?
    private var source: CFRunLoopSource?
    private var runLoop: CFRunLoop?
    private var thread: Thread?
    private let ready = DispatchSemaphore(value: 0)
    private var callActive = false
    private var hasExpected = false
    private var expected = CGPoint.zero
    private var strokeBeganAt: TimeInterval = 0
    private var ownerClicked = false
    private var ownerMoved: CGFloat = 0
    private(set) var tapInstalled = false

    func start() {
        lock.lock()
        callActive = true
        hasExpected = false
        ownerClicked = false
        ownerMoved = 0
        lock.unlock()
        let created = Thread { [weak self] in self?.runTap() }
        created.name = "local.deskagent.draw-monitor"
        created.qualityOfService = .userInteractive
        lock.lock()
        thread = created
        lock.unlock()
        created.start()
        _ = ready.wait(timeout: .now() + 0.4)
    }

    private func runTap() {
        let mask: CGEventMask = (CGEventMask(1) << CGEventMask(CGEventType.leftMouseDown.rawValue))
            | (CGEventMask(1) << CGEventMask(CGEventType.rightMouseDown.rawValue))
            | (CGEventMask(1) << CGEventMask(CGEventType.otherMouseDown.rawValue))
            | (CGEventMask(1) << CGEventMask(CGEventType.mouseMoved.rawValue))
            | (CGEventMask(1) << CGEventMask(CGEventType.leftMouseDragged.rawValue))
            | (CGEventMask(1) << CGEventMask(CGEventType.rightMouseDragged.rawValue))
            | (CGEventMask(1) << CGEventMask(CGEventType.otherMouseDragged.rawValue))
        let callback: CGEventTapCallBack = { _, type, event, refcon in
            if let refcon {
                let monitor = Unmanaged<OwnerInputMonitor>.fromOpaque(refcon).takeUnretainedValue()
                monitor.handleTap(type: type, event: event)
            }
            return Unmanaged.passUnretained(event)
        }
        guard let created = CGEvent.tapCreate(tap: .cgSessionEventTap, place: .headInsertEventTap,
                                              options: .listenOnly, eventsOfInterest: mask,
                                              callback: callback,
                                              userInfo: Unmanaged.passUnretained(self).toOpaque()) else {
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
        tapInstalled = true
        lock.unlock()
        ready.signal()
        CFRunLoopRun()
        CGEvent.tapEnable(tap: created, enable: false)
        CFRunLoopRemoveSource(loop, runLoopSource, .commonModes)
        lock.lock()
        tap = nil
        source = nil
        runLoop = nil
        lock.unlock()
    }

    private func isTrustedDriverEvent(_ event: CGEvent) -> Bool {
        let sourcePID = pid_t(event.getIntegerValueField(.eventSourceUnixProcessID))
        guard sourcePID > 0 else { return false }
        var buffer = [CChar](repeating: 0, count: 4096)
        let count = proc_pidpath(sourcePID, &buffer, UInt32(buffer.count))
        guard count > 0 else { return false }
        let path = URL(fileURLWithPath: String(cString: buffer)).resolvingSymlinksInPath().path
        return path == Self.driverPath
    }

    private static let driverPath: String = {
        let raw = "/Applications/CuaDriver.app/Contents/MacOS/cua-driver"
        return URL(fileURLWithPath: raw).resolvingSymlinksInPath().path
    }()

    private func handleTap(type: CGEventType, event: CGEvent) {
        if type == .tapDisabledByTimeout || type == .tapDisabledByUserInput {
            lock.lock()
            if let tap { CGEvent.tapEnable(tap: tap, enable: true) }
            lock.unlock()
            return
        }
        if event.getIntegerValueField(.eventSourceUserData) == DrawPointerTag.value { return }
        // Events from the pinned Cua Driver executable are our own automation,
        // never the owner; physical/unknown origins still count as owner input.
        if isTrustedDriverEvent(event) { return }
        lock.lock()
        defer { lock.unlock() }
        guard callActive else { return }
        switch type {
        case .leftMouseDown, .rightMouseDown, .otherMouseDown:
            ownerClicked = true
        case .mouseMoved, .leftMouseDragged, .rightMouseDragged, .otherMouseDragged:
            // Each owner event carries its own pointer delta; add those, not
            // the distance between successive positions (our drawing moves the
            // pointer in between).
            let dx = event.getIntegerValueField(.mouseEventDeltaX)
            let dy = event.getIntegerValueField(.mouseEventDeltaY)
            ownerMoved += hypot(CGFloat(dx), CGFloat(dy))
        default:
            break
        }
    }

    func stop() {
        lock.lock()
        callActive = false
        let currentTap = tap
        let loop = runLoop
        lock.unlock()
        if let currentTap { CGEvent.tapEnable(tap: currentTap, enable: false) }
        if let loop {
            CFRunLoopStop(loop)
            CFRunLoopWakeUp(loop)
        }
    }

    func beginStroke(at expected: CGPoint) {
        lock.lock()
        self.expected = expected
        hasExpected = true
        strokeBeganAt = ProcessInfo.processInfo.systemUptime
        lock.unlock()
    }

    func updateExpected(_ point: CGPoint) {
        lock.lock()
        expected = point
        hasExpected = true
        lock.unlock()
    }

    func endStroke() {
        // The click flag and movement total are deliberately kept for the
        // whole call across strokes.
    }

    func interruption(actualPointer: CGPoint?) -> String? {
        lock.lock()
        defer { lock.unlock() }
        guard callActive else { return nil }
        if ownerClicked { return "owner_clicked" }
        if ownerMoved > Self.movementLimit { return "owner_moved_pointer" }
        // Give the posted cursor move/down a moment to land before comparing
        // the system pointer position with the first sample.
        if let actualPointer, hasExpected,
           ProcessInfo.processInfo.systemUptime - strokeBeganAt > 0.22,
           DrawGeometry.distance(actualPointer, expected) > Self.movementLimit {
            return "owner_moved_pointer"
        }
        if CGEventSource.buttonState(.combinedSessionState, button: .right)
            || CGEventSource.buttonState(.combinedSessionState, button: .center) {
            return "owner_clicked"
        }
        return nil
    }

    func ownerPressSeen() -> Bool {
        lock.lock()
        defer { lock.unlock() }
        return ownerClicked
    }
}

// MARK: - Executor

enum DrawStatus: String {
    case completed
    case interruptedByOwner = "interrupted_by_owner"
    case cancelled
    case accessibilityMissing = "accessibility_missing"
    case windowLost = "window_lost"
    case windowChanged = "window_changed"
    case targetNotFront = "target_not_front"
    case occluded = "occluded"
    case helperFailed = "helper_failed"
    case timeout
}

struct DrawOutcome {
    let status: DrawStatus
    let strokesCompleted: Int
    let eventsSent: Int
    let duration: TimeInterval
    let message: String?
}

/// One running draw, cancellable from any thread (Stop, socket closed, MCP cancel).
final class DrawCall {
    private let lock = NSLock()
    private var cancelledFlag = false

    var isCancelled: Bool {
        lock.lock()
        defer { lock.unlock() }
        return cancelledFlag
    }

    func cancel() {
        lock.lock()
        cancelledFlag = true
        lock.unlock()
    }
}

/// Topmost normal window (layer 0, on screen) under a global screen point,
/// skipping DeskAgent's own windows (its panel). Returns its window id, or nil
/// when no normal window covers the point.
enum DrawWindowHitTest {
    static func topWindowID(at point: CGPoint) -> Int? {
        let options: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
        guard let raw = CGWindowListCopyWindowInfo(options, kCGNullWindowID) as? [[String: Any]] else {
            return nil
        }
        let own = getpid()
        let driverPIDs = Set(NSRunningApplication
            .runningApplications(withBundleIdentifier: "com.trycua.driver")
            .map(\.processIdentifier))
        for entry in raw {
            let layer = (entry[kCGWindowLayer as String] as? NSNumber)?.intValue ?? 0
            guard layer == 0 else { continue }
            let pid = (entry[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value ?? 0
            if pid == own { continue }
            // Cua Driver's full-screen layer-0 helper/overlay window is not an app window.
            if driverPIDs.contains(pid) { continue }
            let owner = entry[kCGWindowOwnerName as String] as? String ?? ""
            if owner == "Cua Driver" { continue }
            let onScreen = (entry[kCGWindowIsOnscreen as String] as? NSNumber)?.boolValue ?? true
            guard onScreen else { continue }
            guard let dictionary = entry[kCGWindowBounds as String] as? NSDictionary,
                  let bounds = CGRect(dictionaryRepresentation: dictionary) else { continue }
            if bounds.contains(point) {
                let number = (entry[kCGWindowNumber as String] as? NSNumber)?.intValue ?? 0
                if number > 0 { return number }
            }
        }
        return nil
    }
}

/// Reads the page content frame (AXWebArea) of a browser window, in
/// window-local screen points. This lets draw keep every stroke below the
/// browser's tabs, address bar and page chrome. Never prompts or changes UI.
enum DrawWebArea {
    private static func attribute(_ element: AXUIElement, _ name: String) -> CFTypeRef? {
        var value: CFTypeRef?
        return AXUIElementCopyAttributeValue(element, name as CFString, &value) == .success ? value : nil
    }

    private static func frame(_ element: AXUIElement) -> CGRect? {
        guard let position = attribute(element, kAXPositionAttribute),
              let size = attribute(element, kAXSizeAttribute),
              CFGetTypeID(position) == AXValueGetTypeID(),
              CFGetTypeID(size) == AXValueGetTypeID() else { return nil }
        var point = CGPoint.zero
        var sizeValue = CGSize.zero
        AXValueGetValue(unsafeBitCast(position, to: AXValue.self), .cgPoint, &point)
        AXValueGetValue(unsafeBitCast(size, to: AXValue.self), .cgSize, &sizeValue)
        guard point.x.isFinite, point.y.isFinite, sizeValue.width.isFinite, sizeValue.height.isFinite else { return nil }
        return CGRect(origin: point, size: sizeValue)
    }

    static func contentFrame(pid: pid_t, windowID: Int, windowFrame: CGRect) -> CGRect? {
        _ = windowID
        let app = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(app, 0.15)
        // Chromium exposes AXWebArea only after an assistive client asks for
        // its manual accessibility tree.
        _ = AXUIElementSetAttributeValue(app, "AXManualAccessibility" as CFString, kCFBooleanTrue)
        _ = AXUIElementSetAttributeValue(app, "AXEnhancedUserInterface" as CFString, kCFBooleanTrue)
        usleep(150_000)
        guard let windows = attribute(app, kAXWindowsAttribute) as? [AXUIElement], !windows.isEmpty else { return nil }
        let deadline = ProcessInfo.processInfo.systemUptime + 0.6
        var target: AXUIElement?
        for window in windows {
            guard let rect = frame(window) else { continue }
            if abs(rect.minX - windowFrame.minX) <= 8 && abs(rect.minY - windowFrame.minY) <= 8
                && abs(rect.width - windowFrame.width) <= 10 && abs(rect.height - windowFrame.height) <= 10 {
                target = window
                break
            }
        }
        guard let target else { return nil }
        let windowLocal = CGRect(origin: .zero, size: windowFrame.size)
        var pending: [(AXUIElement, Int)] = [(target, 0)]
        var visited = 0
        while let (element, depth) = pending.first, !pending.isEmpty,
              visited < 800, ProcessInfo.processInfo.systemUptime < deadline {
            pending.removeFirst()
            visited += 1
            let role = attribute(element, kAXRoleAttribute) as? String ?? ""
            let children = (attribute(element, kAXChildrenAttribute) as? [AXUIElement]) ?? []
            if role == "AXWebArea" {
                guard let rect = frame(element) else { continue }
                let local = CGRect(x: rect.minX - windowFrame.minX, y: rect.minY - windowFrame.minY,
                                   width: rect.width, height: rect.height).intersection(windowLocal)
                if local.width >= 50 && local.height >= 50 { return local }
                continue
            }
            guard depth < 12 else { continue }
            for child in children.prefix(80) { pending.append((child, depth + 1)) }
        }
        return nil
    }
}

/// Everything the executor touches outside the draw geometry, injectable for tests.
struct DrawRuntime {
    var executablePath: String
    var recorderPath: String?
    var isTrusted: () -> Bool = { DrawAccess.isTrusted() }
    var windowLookup: (pid_t, Int) -> DrawWindowSnapshot? = { _, _ in nil }
    var frontmostPid: () -> pid_t? = { NSWorkspace.shared.frontmostApplication?.processIdentifier }
    var pointerLocation: () -> CGPoint? = { CGEvent(source: nil)?.location }
    /// Topmost normal window under a point (skipping DeskAgent's own panel).
    var windowAtPoint: (CGPoint) -> Int? = { DrawWindowHitTest.topWindowID(at: $0) }
    /// Window-local screen points of the page's web content (AXWebArea), when
    /// the target is a browser page. Used only as a safety boundary/clamp.
    var webContentFrame: (pid_t, Int, CGRect) -> CGRect? = { _, _, _ in nil }
    /// Bundle identifier of the target process, used to require the web-area
    /// boundary for browser apps instead of silently skipping it.
    var appBundleID: (pid_t) -> String? = { NSRunningApplication(processIdentifier: $0)?.bundleIdentifier }
    var makeMonitor: () -> DrawOwnerMonitoring = { OwnerInputMonitor() }
    var now: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }
    /// Reports the system left button state (used if a press may have landed).
    var systemLeftButtonDown: () -> Bool = {
        CGEventSource.buttonState(.combinedSessionState, button: .left)
    }
    /// Extra environment for the guard child (dev-harness fault injection).
    var guardEnvironment: [String: String] = [:]
    /// Called immediately after a pointer event is posted (button down, move, up, or release).
    var onEventPosted: ((TimeInterval) -> Void)? = nil
    var recordsEvents: Bool { recorderPath != nil && !(recorderPath ?? "").isEmpty }
}

/// Runs a validated plan: one press, paced moves and one release per continuous
/// subpath, through a guard child that owns the button. Releases on cancel,
/// Stop, owner interruption, lost/changed window, errors, and guard death.
final class DrawExecutor {
    static let windowTolerance: CGFloat = 0.75
    static let windowCheckEvery = 6

    let runtime: DrawRuntime

    init(runtime: DrawRuntime) {
        self.runtime = runtime
    }

    private func emergencyWriter() -> PointerEventWriter {
        if let path = runtime.recorderPath, !path.isEmpty,
           let recording = RecordingPointerWriter(path: path, source: "app") {
            return recording
        }
        return CGPointerWriter(sourceName: "app")
    }

    func execute(plan: DrawPlan, call: DrawCall) -> DrawOutcome {
        let startedAt = runtime.now()
        let records = runtime.recordsEvents
        if !records && !runtime.isTrusted() {
            return DrawOutcome(status: .accessibilityMissing, strokesCompleted: 0, eventsSent: 0,
                               duration: 0, message: DrawEngineText.accessibilityMessage)
        }
        // Verify the live window before touching the pointer.
        guard let snapshot = runtime.windowLookup(plan.pid, plan.windowID), snapshot.onScreen else {
            return DrawOutcome(status: .windowLost, strokesCompleted: 0, eventsSent: 0, duration: 0,
                               message: DrawEngineText.windowLostMessage)
        }
        if !Self.sameFrame(snapshot.bounds, plan.mapping.windowFrame) {
            return DrawOutcome(status: .windowChanged, strokesCompleted: 0, eventsSent: 0, duration: 0,
                               message: DrawEngineText.windowChangedMessage)
        }
        if let front = runtime.frontmostPid(), front != plan.pid {
            return DrawOutcome(status: .targetNotFront, strokesCompleted: 0, eventsSent: 0, duration: 0,
                               message: DrawEngineText.notFrontMessage)
        }

        let monitor = runtime.makeMonitor()
        monitor.start()
        defer { monitor.stop() }

        let guardProcess = DrawGuardProcess(executablePath: runtime.executablePath,
                                            recorderPath: runtime.recorderPath,
                                            extraEnvironment: runtime.guardEnvironment)
        do {
            try guardProcess.start()
        } catch {
            return DrawOutcome(status: .helperFailed, strokesCompleted: 0, eventsSent: 0, duration: 0,
                               message: DrawEngineText.helperMessage)
        }
        defer { guardProcess.close() }
        let emergency = emergencyWriter()

        var strokesCompleted = 0
        var eventsSent = 0
        var buttonDown = false
        var lastPosted = CGPoint.zero
        var finished: DrawStatus?
        var finishedMessage: String?
        let deadline = startedAt + DrawTool.maxDuration

        // In recorder mode no pointer events are posted, so the real cursor
        // stays wherever the owner left it and must not be compared to the path.
        func livePointer() -> CGPoint? {
            records ? nil : runtime.pointerLocation()
        }

        func emergencyRelease(fallback: CGPoint) {
            guard buttonDown else { return }
            let point = livePointer() ?? fallback
            emergency.release(at: point)
            buttonDown = false
            runtime.onEventPosted?(runtime.now())
        }

        func windowFailure() -> DrawStatus? {
            guard let live = runtime.windowLookup(plan.pid, plan.windowID) else {
                finishedMessage = DrawEngineText.windowLostMessage
                return .windowLost
            }
            guard live.onScreen else {
                finishedMessage = DrawEngineText.windowLostMessage
                return .windowLost
            }
            if !Self.sameFrame(live.bounds, plan.mapping.windowFrame) {
                finishedMessage = DrawEngineText.windowChangedMessage
                return .windowChanged
            }
            return nil
        }

        func frontFailure() -> DrawStatus? {
            if let front = runtime.frontmostPid(), front != plan.pid {
                finishedMessage = DrawEngineText.ownerSwitchedMessage
                return .interruptedByOwner
            }
            return nil
        }

        func occlusionFailure(at point: CGPoint) -> DrawStatus? {
            if runtime.windowAtPoint(point) != plan.windowID {
                finishedMessage = DrawEngineText.occludedMessage
                return .occluded
            }
            return nil
        }

        func ownerFailure() -> DrawStatus? {
            if let reason = monitor.interruption(actualPointer: livePointer()) {
                finishedMessage = reason == "owner_clicked"
                    ? DrawEngineText.ownerClickedMessage : DrawEngineText.ownerMovedMessage
                return .interruptedByOwner
            }
            return nil
        }

        func sendUp() -> Bool {
            guard buttonDown else { return true }
            if guardProcess.send("U", timeout: 0.4) {
                buttonDown = false
                eventsSent += 1
                runtime.onEventPosted?(runtime.now())
                return true
            }
            emergencyRelease(fallback: lastPosted)
            return false
        }

        outer: for points in plan.subpaths {
            guard let first = points.first else { continue }
            // Between strokes: check cancellation, owner takeover and window.
            if call.isCancelled { finished = .cancelled; finishedMessage = DrawEngineText.cancelledMessage; break }
            monitor.endStroke()
            if let status = ownerFailure() { finished = status; break }
            if let status = windowFailure() { finished = status; break }
            if let status = frontFailure() { finished = status; break }
            // Another window (including a second window of the same app) on
            // top of the first point means the stroke would land there.
            if let status = occlusionFailure(at: first) { finished = status; break }
            if runtime.now() > deadline { finished = .timeout; finishedMessage = DrawEngineText.timeoutMessage; break }

            if !guardProcess.send("C \(first.x) \(first.y)", timeout: 0.4) {
                finished = .helperFailed
                finishedMessage = DrawEngineText.helperMessage
                break
            }
            runtime.onEventPosted?(runtime.now())
            if call.isCancelled { finished = .cancelled; finishedMessage = DrawEngineText.cancelledMessage; break }
            if !guardProcess.send("D \(first.x) \(first.y)", timeout: 0.4) {
                // The guard may have posted the press before dying or timing
                // out. Once it is gone, release only if the left button is down
                // and the owner did not press it.
                guardProcess.close()
                if runtime.systemLeftButtonDown() && !monitor.ownerPressSeen() {
                    emergency.release(at: livePointer() ?? first)
                    runtime.onEventPosted?(runtime.now())
                }
                finished = .helperFailed
                finishedMessage = DrawEngineText.helperMessage
                break
            }
            buttonDown = true
            lastPosted = first
            eventsSent += 1
            runtime.onEventPosted?(runtime.now())
            monitor.beginStroke(at: first)

            let interval = plan.speed.interval
            // Pause one extra move interval after the press before the first drag,
            // so a busy page never merges the first drag into the press.
            let strokeStart = runtime.now() + interval
            var lastSentAt = strokeStart
            var nextLivenessCheck = strokeStart + 0.2
            var interrupted: DrawStatus?
            if points.count > 1 {
                for index in 1..<points.count {
                    let point = points[index]
                    var target = strokeStart + Double(index) * interval
                    // A slow liveness check must not produce a burst of moves
                    // that the system or the page could merge. After a late
                    // move, resume at the normal interval instead of catching up.
                    if target < lastSentAt + interval * 0.75 {
                        target = lastSentAt + interval
                    }
                    var stopWait = false
                    while true {
                        let now = runtime.now()
                        if call.isCancelled {
                            finished = .cancelled; finishedMessage = DrawEngineText.cancelledMessage
                            stopWait = true; break
                        }
                        if now > deadline {
                            finished = .timeout; finishedMessage = DrawEngineText.timeoutMessage
                            stopWait = true; break
                        }
                        if let status = ownerFailure() { finished = status; stopWait = true; break }
                        if now >= nextLivenessCheck {
                            nextLivenessCheck = now + 0.2
                            if let status = windowFailure() { finished = status; stopWait = true; break }
                            if let status = frontFailure() { finished = status; stopWait = true; break }
                        }
                        if now >= target { break }
                        usleep(useconds_t(min(0.004, target - now) * 1_000_000))
                    }
                    if stopWait { interrupted = finished; break }
                    if !guardProcess.send("M \(point.x) \(point.y)", timeout: 0.4) {
                        // The guard died (or stopped answering) mid-stroke. Release now,
                        // at the actual pointer if we can read it (the guard may have
                        // posted this move before dying), else at the move we sent.
                        emergencyRelease(fallback: point)
                        finished = .helperFailed
                        finishedMessage = DrawEngineText.helperMessage
                        interrupted = .helperFailed
                        break
                    }
                    lastPosted = point
                    lastSentAt = runtime.now()
                    eventsSent += 1
                    runtime.onEventPosted?(lastSentAt)
                    monitor.updateExpected(point)
                }
            }
            // Let the page process the last drag before mouse-up; otherwise
            // the final point can be coalesced away, leaving a visible gap on
            // closed shapes at the start point. Keep cancellation and owner
            // checks live during this short settle.
            if interrupted == nil, points.count > 1 {
                let settleUntil = runtime.now() + interval * 1.5
                while runtime.now() < settleUntil {
                    if call.isCancelled {
                        finished = .cancelled; finishedMessage = DrawEngineText.cancelledMessage
                        interrupted = .cancelled; break
                    }
                    if let status = ownerFailure() { finished = status; interrupted = status; break }
                    let remaining = settleUntil - runtime.now()
                    if remaining <= 0 { break }
                    usleep(useconds_t(min(0.004, remaining) * 1_000_000))
                }
            }
            if interrupted != nil {
                _ = sendUp()
                break outer
            }
            // End of stroke.
            if call.isCancelled && points.count == 1 {
                finished = .cancelled; finishedMessage = DrawEngineText.cancelledMessage
                _ = sendUp()
                break
            }
            if !sendUp() {
                finished = .helperFailed
                finishedMessage = DrawEngineText.helperMessage
                break
            }
            monitor.endStroke()
            strokesCompleted += 1
        }

        if buttonDown && finished == nil {
            _ = sendUp()
        }
        if buttonDown { emergencyRelease(fallback: lastPosted) }
        let duration = max(0, runtime.now() - startedAt)
        if let finished {
            return DrawOutcome(status: finished, strokesCompleted: strokesCompleted,
                               eventsSent: eventsSent, duration: duration,
                               message: finishedMessage ?? DrawEngineText.message(for: finished))
        }
        return DrawOutcome(status: .completed, strokesCompleted: strokesCompleted,
                           eventsSent: eventsSent, duration: duration, message: nil)
    }

    static func sameFrame(_ a: CGRect, _ b: CGRect) -> Bool {
        abs(a.minX - b.minX) <= windowTolerance && abs(a.minY - b.minY) <= windowTolerance
            && abs(a.width - b.width) <= windowTolerance && abs(a.height - b.height) <= windowTolerance
    }
}

enum DrawEngineText {
    static let accessibilityMessage = "DeskAgent needs Accessibility permission to draw. Turn it on in System Settings, then retry."
    static let windowLostMessage = "Target window closed; button released."
    static let windowChangedMessage = "Target window moved or resized; button released."
    static let notFrontMessage = "Target window is not in front. Call bring_to_front for its pid and window_id, then retry."
    static let ownerClickedMessage = "Owner clicked: drawing stopped and button released. Stop; wait until the owner says carry on."
    static let ownerMovedMessage = "Owner moved pointer: drawing stopped and button released. Stop; wait until the owner says carry on."
    static let ownerSwitchedMessage = "Owner switched apps: drawing stopped and button released. Stop; wait until the owner says carry on."
    static let occludedMessage = "Another window covers this point. Call bring_to_front with pid and window_id, then retry."
    static let cancelledMessage = "Drawing cancelled; button released."
    static let helperMessage = "Drawing helper stopped; button released."
    static let timeoutMessage = "Drawing hit the 60 s limit; button released."

    static func message(for status: DrawStatus) -> String {
        switch status {
        case .completed: return ""
        case .interruptedByOwner: return ownerMovedMessage
        case .cancelled: return cancelledMessage
        case .accessibilityMissing: return accessibilityMessage
        case .windowLost: return windowLostMessage
        case .windowChanged: return windowChangedMessage
        case .targetNotFront: return notFrontMessage
        case .occluded: return occludedMessage
        case .helperFailed: return helperMessage
        case .timeout: return timeoutMessage
        }
    }
}

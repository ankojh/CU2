import AppKit
import Darwin
import Foundation

/// Owns the private draw socket in the running app: authenticates the caller
/// (same user, same executable + signature, per-instance token), builds the
/// plan against the live window, and runs at most one drawing at a time.
final class DrawService {
    let runtime: DrawRuntime
    /// Gates hand out one permit per allowed draw; a request must consume one.
    let permits: DrawPermitStore
    let token: String
    let socketPath: String
    /// Called on the main queue when a draw is refused because DeskAgent lacks
    /// Accessibility, and when access is later seen.
    var onAccessMissing: (() -> Void)?
    var onAccessRestored: (() -> Void)?
    /// Validates a permit's bound lease (epoch, owner, process start, window)
    /// immediately before `DrawExecutor` posts pointer events.
    var validatePermitLease: ((_ epoch: UInt64, _ owner: String, _ pid: pid_t, _ windowID: Int, _ processStartNs: Int?) -> Bool)?
    /// Acquires and releases a lease for standalone/scripted draws without a CLI hook.
    var acquireStandaloneLease: ((_ pid: pid_t, _ windowID: Int) -> UInt64?)?
    var releaseStandaloneLease: ((_ epoch: UInt64, _ outcome: LeaseEndOutcome) -> Void)?

    private var listenFD: Int32 = -1
    private var acceptSource: DispatchSourceRead?
    private let listenerQueue = DispatchQueue(label: "local.deskagent.draw.listener", qos: .userInitiated)
    private let jobQueue = DispatchQueue(label: "local.deskagent.draw.jobs", qos: .userInteractive)
    private let lock = NSLock()
    private var processTokens: [String: String] = [:]
    private var activeCall: DrawCall?
    private var activeCallOwner: String?
    private var activeCallLeaseEpoch: UInt64?
    private var activeFD: Int32 = -1
    private var reportedMissing = false
    private var lastPostedEventAt: TimeInterval?
    private var lastPostedEventAtByOwner: [String: TimeInterval] = [:]

    /// Timestamp of the last pointer event posted by `DrawExecutor` (overall or for one owner).
    func lastEventTime(owner: String? = nil) -> TimeInterval? {
        lock.lock()
        defer { lock.unlock() }
        if let owner { return lastPostedEventAtByOwner[owner] }
        return lastPostedEventAt
    }

    private func recordEventPosted(at time: TimeInterval, owner: String?) {
        lock.lock()
        lastPostedEventAt = max(lastPostedEventAt ?? time, time)
        if let owner {
            lastPostedEventAtByOwner[owner] = max(lastPostedEventAtByOwner[owner] ?? time, time)
        }
        lock.unlock()
    }

    init(runtime: DrawRuntime, permits: DrawPermitStore, directory: URL? = nil) throws {
        self.runtime = runtime
        self.permits = permits
        token = DrawWire.makeToken()
        let fileManager = FileManager.default
        let directoryURL: URL
        if let directory {
            directoryURL = directory
        } else {
            let base: URL
            if let support = try? ApplicationSupportDirectory.ensure() {
                base = support
            } else {
                base = URL(fileURLWithPath: NSHomeDirectory())
                    .appendingPathComponent("Library/Application Support/DeskAgent", isDirectory: true)
            }
            directoryURL = base.appendingPathComponent("run", isDirectory: true)
        }
        try fileManager.createDirectory(at: directoryURL, withIntermediateDirectories: true,
                                        attributes: [.posixPermissions: 0o700])
        try? fileManager.setAttributes([.posixPermissions: 0o700], ofItemAtPath: directoryURL.path)
        let suffix = String(UUID().uuidString.prefix(8)).lowercased()
        var candidate = directoryURL.appendingPathComponent("draw-\(getpid())-\(suffix).sock").path
        if candidate.utf8.count > 100 {
            candidate = "/tmp/deskagent-draw-\(getuid())-\(getpid()).sock"
        }
        socketPath = candidate
    }

    deinit {
        stop()
    }

    /// Environment variables for the Claude CLI (and its `--mcp-tools` child).
    /// The token only ever travels through the environment, never argv.
    func environment() -> [String: String] {
        [
            "DESKAGENT_DRAW_SOCKET": socketPath,
            "DESKAGENT_DRAW_TOKEN": token,
        ]
    }

    /// Socket credentials for one CLI process, so that permits and cancellation
    /// stay with it.
    func environment(forOwner owner: String) -> [String: String] {
        let ownerToken = lock.withLock { () -> String in
            if let existing = processTokens.first(where: { $0.value == owner })?.key {
                return existing
            }
            let fresh = DrawWire.makeToken()
            processTokens[fresh] = owner
            return fresh
        }
        return [
            "DESKAGENT_DRAW_SOCKET": socketPath,
            "DESKAGENT_DRAW_TOKEN": ownerToken,
        ]
    }

    /// A process has ended: its credentials stop working.
    func forget(owner: String) {
        lock.withLock {
            processTokens = processTokens.filter { $0.value != owner }
            lastPostedEventAtByOwner[owner] = nil
        }
    }

    var isListening: Bool { listenFD >= 0 }

    func start() throws {
        guard listenFD < 0 else { return }
        let fd = DrawWire.listen(path: socketPath)
        guard fd >= 0 else {
            throw DrawError("draw_socket", "Could not open the drawing channel.")
        }
        listenFD = fd
        let source = DispatchSource.makeReadSource(fileDescriptor: fd, queue: listenerQueue)
        source.setEventHandler { [weak self] in self?.acceptPending() }
        source.setCancelHandler { Darwin.close(fd) }
        acceptSource = source
        source.resume()
    }

    /// Stops accepting requests and removes the socket file. The caller should
    /// have cancelled any active drawing first (or use `shutdown`).
    func stop() {
        cancelAll()
        if let source = acceptSource {
            acceptSource = nil
            source.cancel()
        }
        if listenFD >= 0 {
            listenFD = -1
            _ = unlink(socketPath)
        }
    }

    /// Cancels the active draw right now (Stop, shutdown, run reset).
    func cancelAll() {
        lock.lock()
        let call = activeCall
        lock.unlock()
        call?.cancel()
    }

    /// Cancels the active draw only if it belongs to `owner`.
    func cancelAll(owner: String) {
        lock.lock()
        let call = activeCallOwner == owner ? activeCall : nil
        lock.unlock()
        call?.cancel()
    }

    /// Cancels the active draw only if it is bound to `epoch`.
    func cancelAll(epoch: UInt64) {
        lock.lock()
        let call = activeCallLeaseEpoch == epoch ? activeCall : nil
        lock.unlock()
        call?.cancel()
    }

    /// Runs one draw request directly on this service (not over the socket).
    /// Used by the test seam `DESKAGENT_DRAW_SCRIPT` for recorded runs; the
    /// optional `stopAfter` calls `cancelAll()` exactly like Stop does.
    func performScripted(arguments: [String: Any], stopAfter: TimeInterval?,
                         completion: @escaping ([String: Any]) -> Void) {
        let call = DrawCall()
        lock.lock()
        if activeCall != nil {
            lock.unlock()
            completion(DrawTool.errorDictionary(code: "busy", message: "A drawing is already running; wait for it to finish."))
            return
        }
        activeCall = call
        lock.unlock()
        if let stopAfter, stopAfter >= 0 {
            DispatchQueue.global(qos: .userInitiated).asyncAfter(deadline: .now() + stopAfter) { [weak self] in
                self?.cancelAll()
            }
        }
        // The script seam is what stands in for the gate check during recorded
        // acceptance runs; it still goes through the same permit consumption.
        if let permit = DrawPermit.from(arguments: arguments) { permits.issue(permit) }
        jobQueue.async { [weak self] in
            guard let self else { return }
            let response = self.performRequest(arguments, call: call)
            self.lock.lock()
            if self.activeCall === call {
                self.activeCall = nil
                self.activeCallLeaseEpoch = nil
            }
            self.lock.unlock()
            completion(response)
        }
    }

    private func acceptPending() {
        while true {
            let client = accept(listenFD, nil, nil)
            if client < 0 { break }
            DrawWire.setCloseOnExec(client)
            DrawWire.setNoSigPipe(client)
            DispatchQueue.global(qos: .userInitiated).async { [weak self] in
                self?.handleConnection(client)
            }
        }
    }

    private func closeClient(_ fd: Int32) {
        _ = Darwin.shutdown(fd, SHUT_RDWR)
        _ = Darwin.close(fd)
    }

    private func reject(_ fd: Int32, code: String, message: String, status: String? = nil) {
        var object = DrawTool.errorDictionary(code: code, message: message)
        if let status { object["status"] = status }
        _ = DrawWire.writeJSONLine(fd: fd, object: object)
        closeClient(fd)
    }

    private func handleConnection(_ fd: Int32) {
        guard DrawWire.peerIsSameExecutable(fd: fd) else {
            // Not one of our own processes (or not the same executable): refuse silently.
            _ = Darwin.close(fd)
            return
        }
        var buffer = Data()
        guard let tokenLine = DrawWire.readLine(fd: fd, buffer: &buffer, timeout: 1.5) else {
            _ = Darwin.close(fd)
            return
        }
        let presented = tokenLine.trimmingCharacters(in: .whitespacesAndNewlines)
        let authResult: (authorized: Bool, owner: String?, allowAnyOwner: Bool) = lock.withLock {
            let hasOwned = !processTokens.isEmpty
            for (candidateToken, owner) in processTokens {
                if DrawWire.constantTimeEquals(presented, candidateToken) {
                    return (true, owner, false)
                }
            }
            if DrawWire.constantTimeEquals(presented, token) {
                return (true, nil, !hasOwned)
            }
            return (false, nil, false)
        }
        guard authResult.authorized else {
            reject(fd, code: "unauthorized", message: "Not allowed to draw for this DeskAgent.")
            return
        }
        guard let requestLine = DrawWire.readLine(fd: fd, buffer: &buffer, timeout: 2.0),
              let data = requestLine.data(using: .utf8),
              let arguments = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
            reject(fd, code: "bad_request", message: "The drawing request could not be read.")
            return
        }

        let call = DrawCall()
        lock.lock()
        if activeCall != nil {
            lock.unlock()
            reject(fd, code: "busy", message: "A drawing is already running; wait for it to finish.")
            return
        }
        activeCall = call
        activeCallOwner = authResult.owner
        activeFD = fd
        lock.unlock()

        // Watch for the client going away (MCP cancellation or the CLI dying) and
        // cancel the stroke immediately. The client sends nothing more after the request.
        let monitorQueue = DispatchQueue(label: "local.deskagent.draw.connection", qos: .userInitiated)
        let source = DispatchSource.makeReadSource(fileDescriptor: fd, queue: monitorQueue)
        source.setEventHandler { [weak call] in
            var byte: UInt8 = 0
            let count = Darwin.read(fd, &byte, 1)
            if count == 0 || (count < 0 && errno != EINTR && errno != EAGAIN && errno != EWOULDBLOCK) {
                call?.cancel()
            }
        }
        source.setCancelHandler {
            _ = Darwin.shutdown(fd, SHUT_RDWR)
            _ = Darwin.close(fd)
        }
        source.resume()

        jobQueue.async { [weak self] in
            guard let self else {
                source.cancel()
                return
            }
            let response = self.performRequest(
                arguments, call: call,
                owner: authResult.owner,
                allowAnyOwner: authResult.allowAnyOwner
            )
            self.lock.lock()
            let stillActive = self.activeCall === call
            if stillActive {
                self.activeCall = nil
                self.activeCallOwner = nil
                self.activeCallLeaseEpoch = nil
                self.activeFD = -1
            }
            self.lock.unlock()
            _ = DrawWire.writeJSONLine(fd: fd, object: response)
            source.cancel()
        }
    }

    /// Runs one draw call. Also usable directly by tests with a custom call.
    func performRequest(_ arguments: [String: Any], call: DrawCall,
                        owner: String? = nil, allowAnyOwner: Bool = true) -> [String: Any] {
        let trusted = runtime.isTrusted()
        if !runtime.recordsEvents && !trusted {
            let shouldReport = lock.withLock { () -> Bool in
                if reportedMissing { return false }
                reportedMissing = true
                return true
            }
            if shouldReport {
                DispatchQueue.main.async { [weak self] in self?.onAccessMissing?() }
            }
            return DrawTool.errorDictionary(code: "accessibility_missing",
                                            message: DrawEngineText.accessibilityMessage)
        }
        if trusted && !runtime.recordsEvents {
            let wasMissing = lock.withLock { () -> Bool in
                let old = reportedMissing
                reportedMissing = false
                return old
            }
            if wasMissing {
                DispatchQueue.main.async { [weak self] in self?.onAccessRestored?() }
            }
        }
        do {
            let target = try DrawTool.target(arguments)
            guard let snapshot = runtime.windowLookup(target.pid, target.windowID), snapshot.onScreen else {
                return DrawTool.errorDictionary(code: "window_lost", message: DrawEngineText.windowLostMessage)
            }
            let webFrame = runtime.webContentFrame(target.pid, target.windowID, snapshot.bounds)
            if webFrame == nil,
               Self.isBrowserBundle(runtime.appBundleID(target.pid)) {
                return DrawTool.errorDictionary(
                    code: "web_area_unavailable",
                    message: "Browser page area isn't available yet. Try draw again in a moment.")
            }
            let request = try DrawTool.parse(arguments, windowFrame: snapshot.bounds,
                                             webContentFrame: webFrame)
            // Nothing is drawn without a permit issued by the action gates for
            // this target and the resolved canvas in the live turn. Each permit
            // is one use. Missing geometry is resolved the same way on both sides.
            guard let permit = permits.consumeWithPermit(for: request, windowFrame: snapshot.bounds,
                                                         webContentFrame: webFrame,
                                                         owner: owner, allowAnyOwner: allowAnyOwner) else {
                return DrawTool.errorDictionary(
                    code: "draw_not_authorized",
                    message: "Drawing wasn't approved for this target and canvas. Ask again in this request.")
            }
            var standaloneLeaseEpoch: UInt64?
            if let leaseEpoch = permit.leaseEpoch, let leaseOwner = permit.leaseOwner {
                if let validatePermitLease,
                   !validatePermitLease(leaseEpoch, leaseOwner, target.pid, target.windowID, permit.processStartNs) {
                    return DrawTool.errorDictionary(
                        code: "draw_not_authorized",
                        message: ActionLeases.lostLeaseReason())
                }
                lock.lock()
                if activeCall === call { activeCallLeaseEpoch = leaseEpoch }
                lock.unlock()
            } else if let acquireStandaloneLease {
                guard let acquired = acquireStandaloneLease(target.pid, target.windowID) else {
                    return DrawTool.errorDictionary(
                        code: "busy",
                        message: ActionLeases.busyReason(for: nil))
                }
                standaloneLeaseEpoch = acquired
                lock.lock()
                if activeCall === call { activeCallLeaseEpoch = acquired }
                lock.unlock()
            }
            var standaloneOutcome: LeaseEndOutcome = .unknown
            defer {
                if let standaloneLeaseEpoch {
                    releaseStandaloneLease?(standaloneLeaseEpoch, standaloneOutcome)
                }
            }
            let plan = try DrawTool.buildPlan(request, windowFrame: snapshot.bounds)
            var trackedRuntime = runtime
            let previousPosted = trackedRuntime.onEventPosted
            trackedRuntime.onEventPosted = { [weak self] at in
                previousPosted?(at)
                self?.recordEventPosted(at: at, owner: owner)
            }
            let executor = DrawExecutor(runtime: trackedRuntime)
            let outcome = executor.execute(plan: plan, call: call)
            var response: [String: Any]
            if outcome.status == .completed {
                standaloneOutcome = .normal
                response = DrawTool.resultDictionary(status: "completed", plan: plan,
                                                     strokesCompleted: outcome.strokesCompleted,
                                                     events: outcome.eventsSent,
                                                     duration: outcome.duration)
                response["ok"] = true
            } else {
                standaloneOutcome = outcome.eventsSent > 0 ? .unknown : .refused
                var message = outcome.message ?? DrawEngineText.message(for: outcome.status)
                if outcome.status == .occluded {
                    message = "Another window covers this point. Call bring_to_front with pid \(plan.pid), window_id \(plan.windowID), then retry."
                } else if outcome.status == .targetNotFront {
                    message = "Target window is not in front. Call bring_to_front with pid \(plan.pid), window_id \(plan.windowID), then retry."
                }
                response = DrawTool.resultDictionary(status: outcome.status.rawValue, plan: plan,
                                                     strokesCompleted: outcome.strokesCompleted,
                                                     events: outcome.eventsSent,
                                                     duration: outcome.duration,
                                                     message: message,
                                                     code: outcome.status.rawValue)
                response["ok"] = false
                response["error"] = message
                if let partial = Self.partialBBox(plan: plan, completed: outcome.strokesCompleted) {
                    response["bbox"] = [DrawTool.rounded(partial.minX), DrawTool.rounded(partial.minY),
                                        DrawTool.rounded(partial.width), DrawTool.rounded(partial.height)]
                }
            }
            return response
        } catch let error as DrawError {
            return DrawTool.errorDictionary(code: error.code, message: error.message)
        } catch {
            return DrawTool.errorDictionary(code: "draw_failed", message: "The drawing could not be made.")
        }
    }

    private static let browserBundleIDs: Set<String> = [
        "com.google.chrome", "com.google.chrome.beta", "com.google.chrome.canary", "com.google.chrome.dev",
        "com.apple.safari", "com.apple.safaritechnologypreview",
        "com.microsoft.edgemac", "com.microsoft.edgemac.beta", "com.microsoft.edgemac.dev",
        "com.microsoft.edgemac.canary",
        "com.brave.browser", "com.brave.browser.beta", "com.brave.browser.nightly",
        "company.thebrowser.browser",
        "org.mozilla.firefox", "org.mozilla.firefoxdeveloperedition", "org.mozilla.nightly",
        "org.chromium.chromium",
    ]

    static func isBrowserBundle(_ identifier: String?) -> Bool {
        guard let identifier = identifier?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() else {
            return false
        }
        return browserBundleIDs.contains(identifier)
    }

    static func partialBBox(plan: DrawPlan, completed: Int) -> CGRect? {
        guard completed > 0 else { return nil }
        let count = min(completed, plan.subpaths.count)
        var minX = CGFloat.greatestFiniteMagnitude, minY = CGFloat.greatestFiniteMagnitude
        var maxX = -CGFloat.greatestFiniteMagnitude, maxY = -CGFloat.greatestFiniteMagnitude
        var any = false
        for points in plan.subpaths.prefix(count) {
            for point in points {
                let pixel = plan.mapping.pixel(screen: point)
                minX = min(minX, pixel.x); minY = min(minY, pixel.y)
                maxX = max(maxX, pixel.x); maxY = max(maxY, pixel.y)
                any = true
            }
        }
        guard any else { return nil }
        return CGRect(x: minX, y: minY, width: maxX - minX, height: maxY - minY)
    }
}

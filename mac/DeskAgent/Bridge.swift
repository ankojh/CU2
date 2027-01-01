import CryptoKit
import Darwin
import Foundation
import Security

enum DeskAgentHostConstants {
    static let bundleID = "local.deskagent.host"
    static let protocolVersion = 1
    static let maxLineBytes = 64 * 1024
    static let nonceBytes = 32
    static let heartbeatInterval: TimeInterval = 0.25
    static let controlFrameIntent: UInt8 = 0x49
    static let maxControlIntentBytes = 8192
    static let allowedKinds: Set<String> = [
        "hello", "task", "heartbeat", "front_window", "event", "approve",
        "cancel", "stopped", "status", "shutdown",
    ]
}

enum BridgeError: Error, CustomStringConvertible {
    case configuration(String)
    case protocolViolation(String)
    case notConnected
    case lineTooLong
    case invalidUTF8
    case invalidJSON
    case handshakeFailed
    case timeout

    var description: String {
        switch self {
        case .configuration(let message): return "configuration: \(message)"
        case .protocolViolation(let message): return "protocol: \(message)"
        case .notConnected: return "not connected"
        case .lineTooLong: return "line exceeds 64 KiB"
        case .invalidUTF8: return "line is not strict UTF-8"
        case .invalidJSON: return "line is not valid JSON"
        case .handshakeFailed: return "nonce handshake failed"
        case .timeout: return "request timed out"
        }
    }
}

struct BridgeMessage {
    let v: Int
    let id: String
    let kind: String
    let epoch: Int
    let body: [String: Any]
}

final class StrictBridge {
    private let stateLock = NSLock()
    private let readQueue = DispatchQueue(label: "local.deskagent.host.bridge.read")
    private let writeQueue = DispatchQueue(label: "local.deskagent.host.bridge.write")
    private let timerQueue = DispatchQueue(label: "local.deskagent.host.bridge.timer")

    private var process: Process?
    private var childInput: FileHandle?
    private var childOutput: FileHandle?
    private var controlWrite: FileHandle?
    private var controlRead: FileHandle?
    private var lineBuffer = Data()
    private var pending: [String: (kind: String, completion: (Result<[String: Any], Error>) -> Void)] = [:]
    private var seenIncomingIds = Set<String>()
    private var usedOutgoingIds = Set<String>()
    private var outgoingCounter = 0
    private var lastEpoch = 0
    private var epoch = 0
    private var handshakeComplete = false
    private var fenced = true
    private var stopped = false
    private var shuttingDown = false
    private var heartbeatTimer: DispatchSourceTimer?
    private var heartbeatSeq = 0
    private var expectedNonceHash = ""
    private var helloReceived = false
    private var workerPath = ""
    private var pythonPath = ""
    private var sitePath = ""
    private var homePath = ""
    private var heartbeatProvider: (() -> [String: Any])?
    private var onReady: (() -> Void)?
    private var onStopped: ((String) -> Void)?
    private var onMessage: ((BridgeMessage) -> Void)?
    private var onRequest: ((BridgeMessage, @escaping ([String: Any]) -> Void) -> Void)?
    private var workerExitStatus: Int32?
    private let exitCondition = NSCondition()
    var handshakeTimeout: TimeInterval = 5.0
    var closeDescriptorsAtExecForSelfTest = false

    var isHandshakeComplete: Bool {
        stateLock.lock(); defer { stateLock.unlock() }
        return handshakeComplete
    }

    var isFenced: Bool {
        stateLock.lock(); defer { stateLock.unlock() }
        return fenced
    }

    var isStopped: Bool {
        stateLock.lock(); defer { stateLock.unlock() }
        return stopped
    }

    func configure(
        pythonPath: String,
        workerScript: String,
        sitePackages: String,
        homeDirectory: String,
        nonce: Data,
        heartbeatProvider: @escaping () -> [String: Any]
    ) throws {
        guard nonce.count == DeskAgentHostConstants.nonceBytes else {
            throw BridgeError.configuration("nonce must be 32 bytes")
        }
        guard FileManager.default.isExecutableFile(atPath: pythonPath) else {
            throw BridgeError.configuration("bundled arm64 Python 3.12 worker is missing")
        }
        guard FileManager.default.isReadableFile(atPath: workerScript) else {
            throw BridgeError.configuration("worker entry script is missing")
        }
        stateLock.lock()
        self.pythonPath = pythonPath
        self.workerPath = workerScript
        self.sitePath = sitePackages
        self.homePath = homeDirectory
        self.expectedNonceHash = Self.sha256Hex(nonce)
        self.heartbeatProvider = heartbeatProvider
        stateLock.unlock()
    }

    static func sha256Hex(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    private static func safeId(_ value: String) -> Bool {
        guard !value.isEmpty, value.utf8.count <= 128 else { return false }
        let allowed = CharacterSet(charactersIn: "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.:-")
        return value.unicodeScalars.allSatisfy { allowed.contains($0) }
    }

    private static func isBoolean(_ value: Any) -> Bool {
        guard let number = value as? NSNumber else { return false }
        return CFGetTypeID(number) == CFBooleanGetTypeID()
    }

    private static func strictInt(_ value: Any) -> Int? {
        if Self.isBoolean(value) { return nil }
        guard let number = value as? NSNumber else { return nil }
        let d = number.doubleValue
        if !d.isFinite || d != floor(d) || abs(d) > Double(Int32.max) { return nil }
        return number.intValue
    }

    static func validateIncoming(_ object: Any, lastEpoch: Int) throws -> BridgeMessage {
        guard let dict = object as? [String: Any] else {
            throw BridgeError.protocolViolation("message must be an object")
        }
        let keys = Set(dict.keys)
        guard keys == Set(["v", "id", "kind", "epoch", "body"]) else {
            throw BridgeError.protocolViolation("message shape must be exactly {v,id,kind,epoch,body}")
        }
        guard let version = strictInt(dict["v"] ?? NSNull()), version == DeskAgentHostConstants.protocolVersion else {
            throw BridgeError.protocolViolation("unsupported protocol version")
        }
        guard let id = dict["id"] as? String, safeId(id) else {
            throw BridgeError.protocolViolation("invalid message id")
        }
        guard let kind = dict["kind"] as? String, DeskAgentHostConstants.allowedKinds.contains(kind) else {
            throw BridgeError.protocolViolation("kind is not allowed")
        }
        guard let epoch = strictInt(dict["epoch"] ?? NSNull()), epoch >= 0, epoch >= lastEpoch else {
            throw BridgeError.protocolViolation("epoch is invalid or replayed")
        }
        guard let body = dict["body"] as? [String: Any] else {
            throw BridgeError.protocolViolation("body must be an object")
        }
        return BridgeMessage(v: version, id: id, kind: kind, epoch: epoch, body: body)
    }

    static func encode(kind: String, id: String, epoch: Int, body: [String: Any]) throws -> Data {
        guard DeskAgentHostConstants.allowedKinds.contains(kind), safeId(id), epoch >= 0 else {
            throw BridgeError.protocolViolation("refusing to encode invalid message")
        }
        guard JSONSerialization.isValidJSONObject(body) else {
            throw BridgeError.protocolViolation("body is not JSON serialisable")
        }
        let payload: [String: Any] = [
            "v": DeskAgentHostConstants.protocolVersion,
            "id": id,
            "kind": kind,
            "epoch": epoch,
            "body": body,
        ]
        let data = try JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys])
        if data.contains(0x0A) || data.contains(0x0D) {
            throw BridgeError.protocolViolation("encoded message contains a raw line break")
        }
        if data.count + 1 > DeskAgentHostConstants.maxLineBytes {
            throw BridgeError.lineTooLong
        }
        return data + Data([0x0A])
    }

    private func writeLine(_ data: Data) throws {
        try writeQueue.sync {
            guard !self.isStoppedForWrite(), let handle = self.childInput else {
                throw BridgeError.notConnected
            }
            do {
                try handle.write(contentsOf: data)
            } catch {
                throw BridgeError.notConnected
            }
        }
    }

    private func isStoppedForWrite() -> Bool {
        stateLock.lock(); defer { stateLock.unlock() }
        return stopped || shuttingDown
    }

    func sendNotification(_ kind: String, body: [String: Any]) {
        sendNotification(kind, body: body, id: nil)
    }

    private func sendNotification(_ kind: String, body: [String: Any], id: String?) {
        stateLock.lock()
        outgoingCounter += 1
        let counter = outgoingCounter
        let messageId = id ?? "h-\(counter)-\(getpid())"
        if usedOutgoingIds.contains(messageId) || seenIncomingIds.contains(messageId) {
            stateLock.unlock()
            return
        }
        usedOutgoingIds.insert(messageId)
        let currentEpoch = epoch
        let blocked = stopped || shuttingDown
        stateLock.unlock()
        if blocked { return }
        guard let data = try? Self.encode(kind: kind, id: messageId, epoch: currentEpoch, body: body) else {
            return
        }
        try? writeLine(data)
    }

    func request(
        _ kind: String,
        body: [String: Any],
        timeout: TimeInterval = 2.0,
        completion: @escaping (Result<[String: Any], Error>) -> Void
    ) {
        stateLock.lock()
        if stopped || shuttingDown || !handshakeComplete {
            stateLock.unlock()
            completion(.failure(BridgeError.notConnected))
            return
        }
        outgoingCounter += 1
        let messageId = "h-\(outgoingCounter)-\(getpid())"
        usedOutgoingIds.insert(messageId)
        pending[messageId] = (kind: kind, completion: completion)
        let currentEpoch = epoch
        stateLock.unlock()
        guard let data = try? Self.encode(kind: kind, id: messageId, epoch: currentEpoch, body: body) else {
            stateLock.lock()
            pending.removeValue(forKey: messageId)
            stateLock.unlock()
            completion(.failure(BridgeError.protocolViolation("could not encode request")))
            return
        }
        do {
            try writeLine(data)
        } catch {
            stateLock.lock()
            pending.removeValue(forKey: messageId)
            stateLock.unlock()
            completion(.failure(error))
            return
        }
        timerQueue.asyncAfter(deadline: .now() + timeout) { [weak self] in
            guard let self else { return }
            self.stateLock.lock()
            let waiter = self.pending.removeValue(forKey: messageId)
            self.stateLock.unlock()
            if let waiter {
                waiter.completion(.failure(BridgeError.timeout))
                // A timed-out host request means the worker is stale; revoke
                // and kill the session rather than leaving orphan work.
                self.stop(reason: "request_timeout", terminateAfter: 0.25)
            }
        }
    }

    func respond(to message: BridgeMessage, body: [String: Any]) {
        guard let data = try? Self.encode(kind: message.kind, id: message.id, epoch: max(message.epoch, currentEpoch()), body: body) else {
            return
        }
        try? writeLine(data)
    }

    private func currentEpoch() -> Int {
        stateLock.lock(); defer { stateLock.unlock() }
        return epoch
    }

    func sendTask(_ body: [String: Any], completion: @escaping (Result<[String: Any], Error>) -> Void) {
        request("task", body: body, timeout: 5.0, completion: completion)
    }

    func releaseCredential(keyId: String, secret: String) throws {
        guard isHandshakeComplete else { throw BridgeError.notConnected }
        let payload: [String: Any] = ["key_id": keyId, "value": secret]
        let data = try JSONSerialization.data(withJSONObject: payload, options: [])
        guard data.count <= 8192 else {
            throw BridgeError.configuration("credential exceeds descriptor limit")
        }
        guard writeControlFrame(type: 0x43, payload: data) else {
            throw BridgeError.configuration("credential private control pipe is unavailable")
        }
    }

    /// Supply trusted operator intent on the private fd2 control channel (`I` frame).
    /// Refuses while stopped/fenced or if the intent exceeds the bounded frame size.
    func sendTrustedIntent(_ intent: [String: Any]) throws {
        guard isHandshakeComplete else { throw BridgeError.notConnected }
        guard JSONSerialization.isValidJSONObject(intent) else {
            throw BridgeError.protocolViolation("trusted intent is not JSON serialisable")
        }
        stateLock.lock()
        let blocked = stopped || shuttingDown || fenced
        stateLock.unlock()
        guard !blocked else {
            throw BridgeError.protocolViolation("session is fenced or stopped")
        }
        let data = try JSONSerialization.data(withJSONObject: intent, options: [.sortedKeys])
        guard data.count <= DeskAgentHostConstants.maxControlIntentBytes else {
            throw BridgeError.configuration("trusted intent exceeds private control frame limit")
        }
        guard writeControlFrame(type: DeskAgentHostConstants.controlFrameIntent, payload: data) else {
            throw BridgeError.configuration("trusted intent private control pipe is unavailable")
        }
    }

    private func writeControlFrame(type: UInt8, payload: Data) -> Bool {
        guard payload.count <= 8192 else { return false }
        stateLock.lock()
        let handle = controlWrite
        stateLock.unlock()
        guard let handle else { return false }
        var frame = Data([type])
        var length = UInt32(payload.count).bigEndian
        frame.append(Data(bytes: &length, count: 4))
        frame.append(payload)
        do {
            try writeQueue.sync {
                try handle.write(contentsOf: frame)
            }
            return true
        } catch {
            return false
        }
    }

    func launch() throws {
        signal(SIGPIPE, SIG_IGN)
        stateLock.lock()
        guard !stopped else {
            stateLock.unlock()
            throw BridgeError.notConnected
        }
        let py = pythonPath
        let script = workerPath
        let site = sitePath
        let home = homePath
        stateLock.unlock()

        let stdinPipe = Pipe()
        let stdoutPipe = Pipe()
        let controlPipe = Pipe()
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: py)
        proc.arguments = [script]
        proc.standardInput = stdinPipe
        proc.standardOutput = stdoutPipe
        // The child receives the anonymous control pipe's read end as fd 2 so
        // the host can send framed nonce/credential/priority-stop messages over
        // a Foundation Process stdio pipe without relying on extra-fd inheritance.
        proc.standardError = controlPipe.fileHandleForReading
        let pythonDirectory = URL(fileURLWithPath: py).deletingLastPathComponent().path
        let resourcesDirectory = URL(fileURLWithPath: py)
            .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent().path
        var env: [String: String] = [
            "HOME": home,
            "TMPDIR": NSTemporaryDirectory(),
            "LANG": "en_US.UTF-8",
            "LC_ALL": "en_US.UTF-8",
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": site,
            "PLAYWRIGHT_BROWSERS_PATH": "\(resourcesDirectory)/browser",
            "DESKAGENT_HOST_IN_FD": "0",
            "DESKAGENT_HOST_OUT_FD": "1",
            "DESKAGENT_CONTROL_FD": "2",
        ]
        env["PATH"] = "\(pythonDirectory):/usr/bin:/bin:/usr/sbin:/sbin"
        proc.environment = env
        proc.terminationHandler = { [weak self] process in
            self?.handleProcessExit(status: process.terminationStatus)
        }
        do {
            try proc.run()
        } catch {
            throw BridgeError.configuration("could not launch worker")
        }
        stateLock.lock()
        self.process = proc
        self.childInput = stdinPipe.fileHandleForWriting
        self.childOutput = stdoutPipe.fileHandleForReading
        self.controlRead = controlPipe.fileHandleForReading
        self.controlWrite = self.closeDescriptorsAtExecForSelfTest ? nil : controlPipe.fileHandleForWriting
        self.fenced = true
        self.handshakeComplete = false
        self.lineBuffer = Data()
        self.seenIncomingIds = Set<String>()
        self.usedOutgoingIds = Set<String>()
        self.lastEpoch = 0
        self.heartbeatSeq = 0
        let chosenNonce: Data
        if self.closeDescriptorsAtExecForSelfTest {
            chosenNonce = Data(repeating: 0, count: DeskAgentHostConstants.nonceBytes)
        } else {
            var secure = Data(count: DeskAgentHostConstants.nonceBytes)
            let status = secure.withUnsafeMutableBytes { buffer -> Int32 in
                guard let base = buffer.baseAddress else { return errSecParam }
                return SecRandomCopyBytes(kSecRandomDefault, DeskAgentHostConstants.nonceBytes, base)
            }
            let fallback = Data((0..<DeskAgentHostConstants.nonceBytes).map { _ in UInt8.random(in: 0...255) })
            chosenNonce = status == errSecSuccess ? secure : fallback
        }
        self.expectedNonceHash = Self.sha256Hex(chosenNonce)
        stateLock.unlock()

        if closeDescriptorsAtExecForSelfTest {
            // Deliberately close the private control descriptor without writing
            // a nonce: avoids SIGPIPE/EPIPE and proves the worker fails closed
            // with a controlled handshake-failure exit.
            try? controlPipe.fileHandleForWriting.close()
        } else {
            guard writeControlFrame(type: 0x4E, payload: chosenNonce) else {
                stop(reason: "nonce_write_failed", terminateAfter: 0.05)
                throw BridgeError.configuration("could not write private nonce frame")
            }
        }

        stdoutPipe.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            if data.isEmpty {
                handle.readabilityHandler = nil
                return
            }
            self?.ingest(data)
        }
        startHeartbeat()
        timerQueue.asyncAfter(deadline: .now() + handshakeTimeout) { [weak self] in
            guard let self else { return }
            self.stateLock.lock()
            let complete = self.handshakeComplete
            self.stateLock.unlock()
            if !complete { self.stop(reason: "handshake_timeout") }
        }
    }

    func waitForWorkerExitStatus(timeout: TimeInterval) -> Int32? {
        let deadline = Date().addingTimeInterval(timeout)
        exitCondition.lock()
        defer { exitCondition.unlock() }
        while workerExitStatus == nil {
            if !exitCondition.wait(until: deadline) {
                return workerExitStatus
            }
        }
        return workerExitStatus
    }

    func waitForWorkerExit(timeout: TimeInterval) -> Bool {
        waitForWorkerExitStatus(timeout: timeout) != nil
    }

    private func ingest(_ data: Data) {
        stateLock.lock()
        lineBuffer.append(data)
        let overlong = lineBuffer.count > DeskAgentHostConstants.maxLineBytes && !lineBuffer.contains(0x0A)
        stateLock.unlock()
        if overlong {
            failBridge("bridge line exceeded 64 KiB")
            return
        }
        while true {
            stateLock.lock()
            guard let newline = lineBuffer.firstIndex(of: 0x0A) else {
                stateLock.unlock()
                return
            }
            let line = lineBuffer.subdata(in: lineBuffer.startIndex..<newline)
            lineBuffer.removeSubrange(lineBuffer.startIndex...newline)
            stateLock.unlock()
            if line.count + 1 > DeskAgentHostConstants.maxLineBytes {
                failBridge("bridge line exceeded 64 KiB")
                return
            }
            if line.contains(0x0D) {
                failBridge("bridge line contained raw CR")
                return
            }
            guard let text = String(data: line, encoding: .utf8) else {
                failBridge("bridge line is not strict UTF-8")
                return
            }
            guard let jsonData = text.data(using: .utf8),
                  let object = try? JSONSerialization.jsonObject(with: jsonData, options: []) else {
                failBridge("bridge line is not valid JSON")
                return
            }
            stateLock.lock()
            let priorEpoch = lastEpoch
            stateLock.unlock()
            do {
                let message = try Self.validateIncoming(object, lastEpoch: priorEpoch)
                handleIncoming(message)
            } catch {
                failBridge("\(error)")
                return
            }
        }
    }

    private func handleIncoming(_ message: BridgeMessage) {
        stateLock.lock()
        if seenIncomingIds.contains(message.id) {
            stateLock.unlock()
            failBridge("duplicate or replayed bridge message id")
            return
        }
        seenIncomingIds.insert(message.id)
        lastEpoch = max(lastEpoch, message.epoch)
        epoch = max(epoch, message.epoch)
        let complete = handshakeComplete
        let expected = expectedNonceHash
        stateLock.unlock()

        if !complete {
            guard message.kind == "hello", message.id == "hello",
                  let protocolValue = Self.strictInt(message.body["protocol"] ?? NSNull()),
                  protocolValue == 1,
                  message.body["role"] as? String == "worker",
                  message.body["nonce_sha256"] as? String == expected else {
                failBridge("invalid nonce handshake")
                return
            }
            stateLock.lock()
            handshakeComplete = true
            fenced = false
            stateLock.unlock()
            let answer: [String: Any] = [
                "ok": true,
                "role": "host",
                "bundle_id": DeskAgentHostConstants.bundleID,
                "host_pid": getpid(),
                "nonce_sha256": expected,
                "protocol": 1,
            ]
            respond(to: message, body: answer)
            onReady?()
            return
        }

        stateLock.lock()
        if let waiter = pending.removeValue(forKey: message.id) {
            stateLock.unlock()
            if waiter.kind != message.kind {
                let error = BridgeError.protocolViolation("response kind mismatch")
                waiter.completion(.failure(error))
                failBridge("response kind mismatch")
                return
            }
            waiter.completion(.success(message.body))
            return
        }
        stateLock.unlock()

        switch message.kind {
        case "hello":
            failBridge("duplicate hello handshake")
        case "status", "front_window", "approve", "cancel", "shutdown", "task":
            guard let handler = onRequest else {
                respond(to: message, body: ["ok": false, "error": "handler_unavailable"])
                return
            }
            handler(message) { [weak self] reply in
                self?.respond(to: message, body: reply)
            }
        case "event", "stopped", "heartbeat":
            onMessage?(message)
        default:
            failBridge("unexpected bridge message kind")
        }
    }

    private func startHeartbeat() {
        let timer = DispatchSource.makeTimerSource(queue: timerQueue)
        timer.schedule(deadline: .now() + DeskAgentHostConstants.heartbeatInterval,
                       repeating: DeskAgentHostConstants.heartbeatInterval)
        timer.setEventHandler { [weak self] in
            guard let self else { return }
            self.stateLock.lock()
            let ready = self.handshakeComplete && !self.stopped && !self.fenced
            let provider = self.heartbeatProvider
            self.heartbeatSeq += 1
            let seq = self.heartbeatSeq
            self.stateLock.unlock()
            guard ready, let provider else { return }
            var body = provider()
            body["seq"] = seq
            body["monotonic_ns"] = Int(DispatchTime.now().uptimeNanoseconds)
            self.sendNotification("heartbeat", body: body)
        }
        timer.resume()
        stateLock.lock()
        heartbeatTimer?.cancel()
        heartbeatTimer = timer
        stateLock.unlock()
    }

    func setOnReady(_ callback: @escaping () -> Void) { stateLock.lock(); onReady = callback; stateLock.unlock() }
    func setOnStopped(_ callback: @escaping (String) -> Void) { stateLock.lock(); onStopped = callback; stateLock.unlock() }
    func setOnMessage(_ callback: @escaping (BridgeMessage) -> Void) { stateLock.lock(); onMessage = callback; stateLock.unlock() }
    func setOnRequest(_ callback: @escaping (BridgeMessage, @escaping ([String: Any]) -> Void) -> Void) {
        stateLock.lock(); onRequest = callback; stateLock.unlock()
    }

    func sendEvent(_ body: [String: Any]) {
        sendNotification("event", body: body)
    }

    /// Signal the private priority stop control frame before any UI update and fence dispatch.
    func signalPriorityStop(reason: String) {
        stateLock.lock()
        fenced = true
        stateLock.unlock()
        let bytes = Array(reason.lowercased().utf8.prefix(16))
        if bytes.isEmpty { return }
        _ = writeControlFrame(type: 0x53, payload: Data(bytes))
    }

    func stop(reason: String, terminateAfter: TimeInterval = 0.75) {
        stateLock.lock()
        if stopped {
            stateLock.unlock()
            return
        }
        stopped = true
        fenced = true
        epoch += 1
        let proc = process
        let watchers = pending
        pending.removeAll()
        stateLock.unlock()

        signalPriorityStop(reason: reason)
        for (_, waiter) in watchers {
            waiter.completion(.failure(BridgeError.notConnected))
        }
        // UI/status notification happens after the priority pipe signal.
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            self.onStopped?(reason)
        }
        timerQueue.asyncAfter(deadline: .now() + terminateAfter) {
            if proc?.isRunning == true {
                proc?.terminate()
            }
        }
    }

    func shutdown() {
        stateLock.lock()
        shuttingDown = true
        stopped = true
        fenced = true
        let proc = process
        let input = childInput
        let control = controlWrite
        controlWrite = nil
        let controlInput = controlRead
        controlRead = nil
        stateLock.unlock()
        signalPriorityStop(reason: "shutdown")
        try? control?.close()
        try? controlInput?.close()
        try? input?.close()
        if proc?.isRunning == true {
            proc?.terminate()
        }
        if let timer = heartbeatTimer { timer.cancel() }
        childOutput?.readabilityHandler = nil
        try? childOutput?.close()
        process = nil
    }

    private func handleProcessExit(status: Int32) {
        stateLock.lock()
        let wasStopping = stopped
        stopped = true
        fenced = true
        let callbacks = pending
        pending.removeAll()
        stateLock.unlock()
        exitCondition.lock()
        workerExitStatus = status
        exitCondition.broadcast()
        exitCondition.unlock()
        for (_, waiter) in callbacks {
            waiter.completion(.failure(BridgeError.notConnected))
        }
        if !wasStopping {
            DispatchQueue.main.async { [weak self] in self?.onStopped?("worker_exited") }
        }
    }

    private func failBridge(_ reason: String) {
        stop(reason: reason, terminateAfter: 0.05)
    }
}

/// Workspace capability probe for APFS hardening. The whole probe fails closed:
/// if any guarantee is absent, drafts stay disabled on that volume.
struct WorkspaceCapabilityReport {
    let volumeID: String
    let apfs: Bool
    let caseSensitive: Bool
    let unicodeNormalizationInsensitive: Bool
    let createOnlyLinks: Bool
    let directorySync: Bool
    let aliasDetection: Bool

    var dictionary: [String: Any] {
        [
            "volume_id": volumeID,
            "apfs": apfs,
            "case_sensitive": caseSensitive,
            "unicode_normalization_insensitive": unicodeNormalizationInsensitive,
            "create_only_links": createOnlyLinks,
            "directory_sync": directorySync,
            "alias_detection": aliasDetection,
        ]
    }
}

enum WorkspaceCapabilities {
    static func inspect(path: String) -> WorkspaceCapabilityReport? {
        let url = URL(fileURLWithPath: path)
        guard url.isFileURL, path.hasPrefix("/") else { return nil }
        var volumeID = ""
        if let values = try? url.resourceValues(forKeys: [.volumeUUIDStringKey, .volumeSupportsCaseSensitiveNamesKey, .isAliasFileKey]) {
            volumeID = values.volumeUUIDString ?? ""
        }
        var statInfo = statfs()
        let ok = path.withCString { statfs($0, &statInfo) == 0 }
        let fstype = ok ? withUnsafeBytes(of: statInfo.f_fstypename) { raw -> String in
            let bytes = raw.bindMemory(to: CChar.self)
            return String(cString: bytes.baseAddress!)
        } : ""
        let apfs = fstype.lowercased() == "apfs" && !volumeID.isEmpty
        let caseSensitive = (try? url.resourceValues(forKeys: [.volumeSupportsCaseSensitiveNamesKey]).volumeSupportsCaseSensitiveNames) ?? false
        var aliasDetection = false
        if let values = try? url.resourceValues(forKeys: [.isAliasFileKey]) {
            aliasDetection = values.isAliasFile != nil
        }
        let createOnly = probeCreateOnlyLinks(directory: url)
        let sync = probeDirectorySync(directory: url)
        return WorkspaceCapabilityReport(
            volumeID: volumeID,
            apfs: apfs,
            caseSensitive: caseSensitive,
            unicodeNormalizationInsensitive: !caseSensitive,
            createOnlyLinks: createOnly,
            directorySync: sync,
            aliasDetection: aliasDetection
        )
    }

    private static func probeCreateOnlyLinks(directory: URL) -> Bool {
        guard directory.isFileURL, FileManager.default.fileExists(atPath: directory.path) else { return false }
        let base = directory.appendingPathComponent(".deskagent-probe-\(UUID().uuidString)")
        let src = base.appendingPathExtension("src")
        let dst = base.appendingPathExtension("dst")
        defer {
            try? FileManager.default.removeItem(at: src)
            try? FileManager.default.removeItem(at: dst)
        }
        guard FileManager.default.createFile(atPath: src.path, contents: Data("x".utf8), attributes: [.posixPermissions: 0o600]) else {
            return false
        }
        guard link(src.path, dst.path) == 0 else { return false }
        if link(src.path, dst.path) == 0 {
            unlink(dst.path)
            return false
        }
        return errno == EEXIST
    }

    private static func probeDirectorySync(directory: URL) -> Bool {
        let fd = open(directory.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard fd >= 0 else { return false }
        defer { close(fd) }
        return fsync(fd) == 0
    }
}


enum BridgeSelfTest {
    static func run(pythonPath: String, workerScript: String, sitePackages: String) -> Int32 {
        signal(SIGPIPE, SIG_IGN)
        let fileManager = FileManager.default
        let root = fileManager.temporaryDirectory.appendingPathComponent("deskagent-bridge-selftest-\(UUID().uuidString)")
        do {
            try fileManager.createDirectory(at: root, withIntermediateDirectories: false,
                                            attributes: [.posixPermissions: 0o700])
        } catch {
            print("{\"selftest\":\"failed\",\"error\":\"temp_dir\"}")
            return 2
        }
        defer { try? fileManager.removeItem(at: root) }
        let normal = runNormal(pythonPath: pythonPath, workerScript: workerScript,
                               sitePackages: sitePackages, home: root.appendingPathComponent("normal").path)
        if normal != 0 {
            print("{\"selftest\":\"failed\",\"phase\":\"normal\",\"code\":\(normal)}")
            return normal
        }
        let closed = runClosedDescriptors(pythonPath: pythonPath, workerScript: workerScript,
                                          sitePackages: sitePackages, home: root.appendingPathComponent("closed").path)
        if closed != 0 {
            print("{\"selftest\":\"failed\",\"phase\":\"closed_descriptors\",\"code\":\(closed)}")
            return closed
        }
        guard ApprovalController.canonicalVectorSelfTest() else {
            print("{\"selftest\":\"failed\",\"phase\":\"approval_canonical_vector\",\"code\":2}")
            return 2
        }
        print("{\"selftest\":\"ok\",\"nonce\":true,\"task_ack\":true,\"stop_pipe\":true,\"closed_descriptor_failure\":true,\"approval_canonical_vector\":true}")
        return 0
    }

    private static func configure(_ bridge: StrictBridge, pythonPath: String, workerScript: String,
                                  sitePackages: String, home: String) throws {
        try FileManager.default.createDirectory(atPath: home, withIntermediateDirectories: true,
                                               attributes: [.posixPermissions: 0o700])
        let nonce = Data((0..<DeskAgentHostConstants.nonceBytes).map { _ in UInt8.random(in: 0...255) })
        try bridge.configure(
            pythonPath: pythonPath,
            workerScript: workerScript,
            sitePackages: sitePackages,
            homeDirectory: home,
            nonce: nonce,
            heartbeatProvider: {
                ["tap_healthy": true, "tap_enabled": true, "listen_access": true,
                 "session_unlocked": true, "injection_separable": false]
            }
        )
    }

    private static func runNormal(pythonPath: String, workerScript: String,
                                  sitePackages: String, home: String) -> Int32 {
        let bridge = StrictBridge()
        do {
            try configure(bridge, pythonPath: pythonPath, workerScript: workerScript,
                          sitePackages: sitePackages, home: home)
        } catch {
            return 2
        }
        let ready = DispatchSemaphore(value: 0)
        let priorityAck = DispatchSemaphore(value: 0)
        var priorityAckSeen = false
        bridge.setOnReady { ready.signal() }
        bridge.setOnMessage { message in
            if message.kind == "event", message.body["type"] as? String == "priority_stop_ack" {
                priorityAckSeen = true
                priorityAck.signal()
            }
        }
        bridge.handshakeTimeout = 4.0
        do {
            try bridge.launch()
        } catch {
            return 3
        }
        guard ready.wait(timeout: .now() + 5.0) == .success else {
            bridge.shutdown()
            return 4
        }
        let taskSem = DispatchSemaphore(value: 0)
        var taskAck = false
        bridge.sendTask(["action": "selftest"]) { result in
            if case .success = result { taskAck = true }
            taskSem.signal()
        }
        guard taskSem.wait(timeout: .now() + 4.0) == .success, taskAck else {
            bridge.shutdown()
            return 5
        }
        // Prove the priority stop via distinct worker evidence (ack + clean exit
        // status 0), not merely through a crash or heartbeat timeout.
        bridge.signalPriorityStop(reason: "escape")
        guard priorityAck.wait(timeout: .now() + 2.0) == .success, priorityAckSeen,
              bridge.waitForWorkerExitStatus(timeout: 3.0) == 0 else {
            bridge.shutdown()
            return 6
        }
        bridge.shutdown()
        return 0
    }

    private static func runClosedDescriptors(pythonPath: String, workerScript: String,
                                             sitePackages: String, home: String) -> Int32 {
        let bridge = StrictBridge()
        do {
            try configure(bridge, pythonPath: pythonPath, workerScript: workerScript,
                          sitePackages: sitePackages, home: home)
        } catch {
            return 2
        }
        bridge.closeDescriptorsAtExecForSelfTest = true
        bridge.handshakeTimeout = 0.8
        let ready = DispatchSemaphore(value: 0)
        var handshakeSucceeded = false
        bridge.setOnReady {
            handshakeSucceeded = true
            ready.signal()
        }
        do {
            try bridge.launch()
        } catch {
            return 3
        }
        // The negative worker closes the private control descriptor and must
        // exit 2 (controlled handshake failure); host must survive with no SIGPIPE.
        let status = bridge.waitForWorkerExitStatus(timeout: 4.0)
        bridge.shutdown()
        if handshakeSucceeded { return 7 }
        guard let status else { return 8 }
        return status == 2 ? 0 : 9
    }
}

/// Validated viewport or window rectangle reported by an isolated browser worker (CU-24).
struct BrowserRect: Equatable {
    let x: Double
    let y: Double
    let width: Double
    let height: Double
}

/// Validated viewport size in CSS pixels reported by a headed browser worker (CU-25).
struct BrowserSize: Equatable {
    let width: Double
    let height: Double
}

/// Latest validated target bounds reported by one active browser worker (CU-24/CU-25).
/// Stores geometry and opaque identifiers only — never page text, labels, URLs or queries.
/// In headed mode, `windowRect`, `browserPID` and `viewportSize` are all present together;
/// in headless mode, all three are nil.
struct BrowserTargetBounds: Equatable {
    let worker: String
    let tabID: String
    let seq: Int64
    let viewportRect: BrowserRect
    let windowRect: BrowserRect?
    let browserPID: pid_t?
    let viewportSize: BrowserSize?
}

/// Observer notified outside the store lock when browser workers start, report bounds,
/// end, stop, or when the session resets (CU-25).
protocol BrowserTargetBoundsObserver: AnyObject {
    func browserWorkerDidStart(_ worker: String)
    func browserWorkerDidUpdateBounds(_ bounds: BrowserTargetBounds)
    func browserWorkerDidEnd(_ worker: String)
    func browserWorkersDidStop()
    func browserWorkersDidReset()
}

/// Strict validator and per-worker store for `browser_target_bounds` events (CU-24/CU-25).
/// Invalid events are dropped without breaking the bridge.
final class BrowserTargetBoundsStore {
    static let maxWorkers = 2
    static let maxCoordinate: Double = 100_000.0
    static let maxDimension: Double = 100_000.0
    static let maxExactIntDouble: Double = 9_007_199_254_740_991.0
    static let eventTypeBounds = "browser_target_bounds"
    static let eventTypeWorkerStarted = "browser_worker_started"
    static let eventTypeWorkerEnded = "browser_worker_ended"

    private static let baseKeys: Set<String> = ["type", "worker", "tab_id", "seq", "viewport_rect"]
    private static let extendedKeys: Set<String> = [
        "type", "worker", "tab_id", "seq", "viewport_rect",
        "window_rect", "browser_pid", "viewport_size",
    ]
    private static let rectKeys: Set<String> = ["x", "y", "width", "height"]
    private static let sizeKeys: Set<String> = ["width", "height"]
    private static let workerKeys: Set<String> = ["type", "worker"]

    private let lock = NSLock()
    private var activeWorkers = Set<String>()
    private var latest: [String: BrowserTargetBounds] = [:]
    private weak var observer: BrowserTargetBoundsObserver?

    func setObserver(_ observer: BrowserTargetBoundsObserver?) {
        lock.lock()
        self.observer = observer
        lock.unlock()
    }

    private static func isBoolean(_ value: Any) -> Bool {
        guard let number = value as? NSNumber else { return false }
        return CFGetTypeID(number) == CFBooleanGetTypeID()
    }

    private static func isValidWorkerLabel(_ value: String) -> Bool {
        guard !value.isEmpty, value.utf8.count <= 32 else { return false }
        let scalars = Array(value.unicodeScalars)
        guard let first = scalars.first else { return false }
        let startAllowed = CharacterSet(charactersIn: "abcdefghijklmnopqrstuvwxyz0123456789")
        let bodyAllowed = CharacterSet(charactersIn: "abcdefghijklmnopqrstuvwxyz0123456789_-")
        guard startAllowed.contains(first) else { return false }
        return scalars.allSatisfy { bodyAllowed.contains($0) }
    }

    private static func isSafeOpaqueID(_ value: String) -> Bool {
        guard !value.isEmpty, value.utf8.count <= 128 else { return false }
        let allowed = CharacterSet(charactersIn: "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.:-")
        return value.unicodeScalars.allSatisfy { allowed.contains($0) }
    }

    private static func strictFiniteDouble(_ value: Any) -> Double? {
        if isBoolean(value) { return nil }
        guard let number = value as? NSNumber else { return nil }
        let d = number.doubleValue
        guard d.isFinite else { return nil }
        return d
    }

    private static func strictPositiveSeq(_ value: Any) -> Int64? {
        if isBoolean(value) { return nil }
        guard let number = value as? NSNumber else { return nil }
        let d = number.doubleValue
        guard d.isFinite, d == floor(d), d >= 1.0, d <= maxExactIntDouble else { return nil }
        return Int64(exactly: d)
    }

    private static func strictBrowserPID(_ value: Any) -> pid_t? {
        if isBoolean(value) { return nil }
        guard let number = value as? NSNumber else { return nil }
        let d = number.doubleValue
        guard d.isFinite, d == floor(d), d >= 1.0, d <= Double(Int32.max) else { return nil }
        guard let pid = pid_t(exactly: d), pid > 0, pid != getpid() else { return nil }
        return pid
    }

    private static func parseRect(_ value: Any) -> BrowserRect? {
        guard let dict = value as? [String: Any], Set(dict.keys) == rectKeys else { return nil }
        guard let rawX = dict["x"], let rawY = dict["y"],
              let rawW = dict["width"], let rawH = dict["height"],
              let x = strictFiniteDouble(rawX),
              let y = strictFiniteDouble(rawY),
              let width = strictFiniteDouble(rawW),
              let height = strictFiniteDouble(rawH) else {
            return nil
        }
        guard abs(x) <= maxCoordinate,
              abs(y) <= maxCoordinate,
              width > 0.0, width <= maxDimension,
              height > 0.0, height <= maxDimension else {
            return nil
        }
        return BrowserRect(x: x, y: y, width: width, height: height)
    }

    private static func parseSize(_ value: Any) -> BrowserSize? {
        guard let dict = value as? [String: Any], Set(dict.keys) == sizeKeys else { return nil }
        guard let rawW = dict["width"], let rawH = dict["height"],
              let width = strictFiniteDouble(rawW),
              let height = strictFiniteDouble(rawH) else {
            return nil
        }
        guard width > 0.0, width <= maxDimension,
              height > 0.0, height <= maxDimension else {
            return nil
        }
        return BrowserSize(width: width, height: height)
    }

    @discardableResult
    func registerWorker(_ worker: String) -> Bool {
        guard Self.isValidWorkerLabel(worker) else { return false }
        lock.lock()
        if !activeWorkers.contains(worker) && activeWorkers.count >= Self.maxWorkers {
            lock.unlock()
            return false
        }
        activeWorkers.insert(worker)
        latest.removeValue(forKey: worker)
        let currentObserver = observer
        lock.unlock()
        currentObserver?.browserWorkerDidStart(worker)
        return true
    }

    func endWorker(_ worker: String) {
        lock.lock()
        activeWorkers.remove(worker)
        latest.removeValue(forKey: worker)
        let currentObserver = observer
        lock.unlock()
        currentObserver?.browserWorkerDidEnd(worker)
    }

    /// Ends every worker after a stop. Events still on their way are then ignored.
    func stop() {
        lock.lock()
        activeWorkers.removeAll()
        latest.removeAll()
        let currentObserver = observer
        lock.unlock()
        currentObserver?.browserWorkersDidStop()
    }

    func reset() {
        lock.lock()
        activeWorkers.removeAll()
        latest.removeAll()
        let currentObserver = observer
        lock.unlock()
        currentObserver?.browserWorkersDidReset()
    }

    @discardableResult
    func ingest(_ body: [String: Any]) -> Bool {
        guard let eventType = body["type"] as? String, eventType == Self.eventTypeBounds else {
            return false
        }
        let keys = Set(body.keys)
        guard keys == Self.baseKeys || keys == Self.extendedKeys else {
            return false
        }
        guard let worker = body["worker"] as? String, Self.isValidWorkerLabel(worker) else {
            return false
        }
        guard let tabID = body["tab_id"] as? String, Self.isSafeOpaqueID(tabID) else {
            return false
        }
        guard let rawSeq = body["seq"], let seq = Self.strictPositiveSeq(rawSeq) else {
            return false
        }
        guard let rawViewport = body["viewport_rect"], let viewportRect = Self.parseRect(rawViewport) else {
            return false
        }
        let windowRect: BrowserRect?
        let browserPID: pid_t?
        let viewportSize: BrowserSize?
        if keys == Self.extendedKeys {
            guard let rawWindow = body["window_rect"], let parsedWindow = Self.parseRect(rawWindow),
                  let rawPID = body["browser_pid"], let parsedPID = Self.strictBrowserPID(rawPID),
                  let rawSize = body["viewport_size"], let parsedSize = Self.parseSize(rawSize) else {
                return false
            }
            windowRect = parsedWindow
            browserPID = parsedPID
            viewportSize = parsedSize
        } else {
            windowRect = nil
            browserPID = nil
            viewportSize = nil
        }
        let entry = BrowserTargetBounds(
            worker: worker,
            tabID: tabID,
            seq: seq,
            viewportRect: viewportRect,
            windowRect: windowRect,
            browserPID: browserPID,
            viewportSize: viewportSize
        )
        lock.lock()
        guard activeWorkers.contains(worker) else {
            lock.unlock()
            return false
        }
        if let existing = latest[worker], seq <= existing.seq {
            lock.unlock()
            return false
        }
        latest[worker] = entry
        let currentObserver = observer
        lock.unlock()
        currentObserver?.browserWorkerDidUpdateBounds(entry)
        return true
    }

    /// The worker named by a started or ended event, or nil when the event is not exact.
    private static func workerLabel(in body: [String: Any], type: String) -> String? {
        guard body["type"] as? String == type, Set(body.keys) == workerKeys,
              let worker = body["worker"] as? String, isValidWorkerLabel(worker) else {
            return nil
        }
        return worker
    }

    @discardableResult
    func handleStartedEvent(_ body: [String: Any]) -> Bool {
        guard let worker = Self.workerLabel(in: body, type: Self.eventTypeWorkerStarted) else {
            return false
        }
        return registerWorker(worker)
    }

    @discardableResult
    func handleEndedEvent(_ body: [String: Any]) -> Bool {
        guard let worker = Self.workerLabel(in: body, type: Self.eventTypeWorkerEnded) else {
            return false
        }
        endWorker(worker)
        return true
    }

    func bounds(for worker: String) -> BrowserTargetBounds? {
        lock.lock(); defer { lock.unlock() }
        return latest[worker]
    }

    func allBounds() -> [String: BrowserTargetBounds] {
        lock.lock(); defer { lock.unlock() }
        return latest
    }

    func isWorkerActive(_ worker: String) -> Bool {
        lock.lock(); defer { lock.unlock() }
        return activeWorkers.contains(worker)
    }
}

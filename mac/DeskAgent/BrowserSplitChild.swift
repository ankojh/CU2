import Darwin
import Foundation

// MARK: - Browser child protocol & lifecycle events (CU-30, no AppKit)

enum BrowserChildEvent: Equatable {
    case started
    case waiting(reason: String)
    case paused
    case finished(outcome: TaskSplitChildOutcome)
}

struct BrowserChildLaunchConfig {
    static let protocolVersion: Int64 = 1
    static let maxLineBytes = 16_384
    static let maxJSONDepth = 8
    static let maxQueryBytes = 256
    static let defaultStopTimeout: TimeInterval = 2.0
    static let defaultExitTimeout: TimeInterval = 5.0
    static let defaultKillGrace: TimeInterval = 0.5
    /// Longest a helper may run, pauses included. The helper has its own shorter
    /// deadline; this one ends a helper that hangs.
    static let defaultRunTimeout: TimeInterval = 60.0

    let executableURL: URL
    let arguments: [String]
    let environment: [String: String]?
    let currentDirectoryURL: URL?
    let maxLineBytes: Int
    let stopTimeout: TimeInterval
    let exitTimeout: TimeInterval
    let killGrace: TimeInterval
    let runTimeout: TimeInterval

    init(
        executableURL: URL,
        arguments: [String] = [],
        environment: [String: String]? = nil,
        currentDirectoryURL: URL? = nil,
        maxLineBytes: Int = BrowserChildLaunchConfig.maxLineBytes,
        stopTimeout: TimeInterval = BrowserChildLaunchConfig.defaultStopTimeout,
        exitTimeout: TimeInterval = BrowserChildLaunchConfig.defaultExitTimeout,
        killGrace: TimeInterval = BrowserChildLaunchConfig.defaultKillGrace,
        runTimeout: TimeInterval = BrowserChildLaunchConfig.defaultRunTimeout
    ) {
        self.executableURL = executableURL
        self.arguments = arguments
        self.environment = environment
        self.currentDirectoryURL = currentDirectoryURL
        self.maxLineBytes = max(128, maxLineBytes)
        self.stopTimeout = max(0.05, stopTimeout)
        self.exitTimeout = max(0.05, exitTimeout)
        self.killGrace = max(0.05, killGrace)
        self.runTimeout = max(0.05, runTimeout)
    }
}

/// Runs exactly one Python `browser_child` helper process for a split goal.
///
/// Main-thread only for all public calls and callbacks.  Stdout/stderr reading
/// and bounded process teardown happen on private background queues.  Page
/// text, titles, and URLs with query strings are never logged; stderr is read
/// and discarded.
final class BrowserSplitChild: TaskSplitChild {
    let childID: String
    private let config: BrowserChildLaunchConfig
    private let queryProvider: (TaskSplitGoal, String) -> String
    var onLifecycleEvent: ((BrowserChildEvent) -> Void)?

    private(set) var isPaused = false
    private(set) var startedNs: UInt64?
    private(set) var endedNs: UInt64?
    private(set) var helperPID: pid_t?
    private(set) var lastProfileClean: Bool?

    private let ioQueue = DispatchQueue(label: "local.deskagent.browser-split-child.io")
    private let teardownQueue = DispatchQueue(label: "local.deskagent.browser-split-child.teardown")

    private var activeGoal: TaskSplitGoal?
    private var activeRunID = ""
    private var primaryOrigin = ""
    private var allowedOrigins: [String] = []
    private var onFinishedCallback: ((TaskSplitChildOutcome) -> Void)?

    private var process: Process?
    private var stdinWriteHandle: FileHandle?
    private var stdoutBuffer = Data()
    private var stdoutLimitExceeded = false
    private var sawFinishedEvent = false
    private var finishing = false
    private var pendingOutcome: TaskSplitChildOutcome?
    private var hasReportedFinish = false
    private var stopRequested = false
    private var stopReason = "Stopped."
    private var stopTimer: DispatchWorkItem?
    private var runTimer: DispatchWorkItem?
    /// Held from launch until the outcome is reported, so that nobody letting go
    /// of the child cuts off the helper's own cleanup. Every run ends by a timer.
    private var keepAlive: BrowserSplitChild?
    private var startedRun = false

    private static let allowedEventKeysStarted: Set<String> = ["version", "type", "goal_id"]
    private static let allowedEventKeysWaiting: Set<String> = ["version", "type", "goal_id", "reason"]
    private static let allowedEventKeysPaused: Set<String> = ["version", "type", "goal_id"]
    private static let allowedEventKeysFinished: Set<String> = [
        "version", "type", "goal_id", "status", "error_code", "profile_clean", "facts",
    ]
    private static let allowedFactKeys: Set<String> = [
        "name", "type", "value", "source", "check_id", "evidence_ref", "observed_ns",
    ]
    private static let allowedStatuses: Set<String> = ["verified", "failed", "cancelled", "blocked"]

    init(
        childID: String = "browser-\(UUID().uuidString.lowercased())",
        config: BrowserChildLaunchConfig,
        queryProvider: @escaping (TaskSplitGoal, String) -> String = { _, text in text }
    ) {
        self.childID = childID
        self.config = config
        self.queryProvider = queryProvider
    }

    deinit {
        stopTimer?.cancel()
        runTimer?.cancel()
        if let proc = process, proc.isRunning {
            let pid = proc.processIdentifier
            proc.terminate()
            if pid > 0 {
                kill(pid, SIGKILL)
            }
        }
    }

    static func monotonicNowNs() -> UInt64 {
        DispatchTime.now().uptimeNanoseconds
    }

    // MARK: - TaskSplitChild

    func start(
        goal: TaskSplitGoal,
        requestText: String,
        budget: TaskSplitChildBudget?,
        onFinished: @escaping (TaskSplitChildOutcome) -> Void
    ) {
        _ = budget
        guard !startedRun else {
            onFinished(TaskSplitChildOutcome(state: .failed(code: "already_started")))
            return
        }
        startedRun = true
        activeGoal = goal
        activeRunID = "browser-\(goal.id)-\(UUID().uuidString.lowercased())"
        onFinishedCallback = onFinished
        isPaused = false
        startedNs = nil
        endedNs = nil
        helperPID = nil
        lastProfileClean = nil
        sawFinishedEvent = false
        finishing = false
        pendingOutcome = nil
        hasReportedFinish = false
        stopRequested = false
        stdoutLimitExceeded = false

        // Require explicit, normalized http(s) origins only.
        var origins: [String] = []
        for target in goal.targets {
            guard let raw = target.origin, let norm = TaskSplitValidator.normalizedOrigin(raw) else {
                finishOnce(outcome: TaskSplitChildOutcome(state: .failed(code: "invalid_origin")))
                return
            }
            if !origins.contains(norm) {
                origins.append(norm)
            }
        }
        guard let firstOrigin = origins.first, origins.count == 1 else {
            finishOnce(outcome: TaskSplitChildOutcome(state: .failed(code: "invalid_origin")))
            return
        }
        primaryOrigin = firstOrigin
        allowedOrigins = origins

        let query = queryProvider(goal, requestText).trimmingCharacters(in: .whitespacesAndNewlines)
        guard !query.isEmpty,
              query.utf8.count <= BrowserChildLaunchConfig.maxQueryBytes,
              !TaskSplitValidator.containsControlChars(query) else {
            finishOnce(outcome: TaskSplitChildOutcome(state: .failed(code: "invalid_query")))
            return
        }

        let jobPayload: [String: Any] = [
            "version": Int(BrowserChildLaunchConfig.protocolVersion),
            "type": "job",
            "goal_id": goal.id,
            "origin": firstOrigin,
            "query": query,
            "facts": goal.produces.map { ["name": $0.name, "type": $0.type.rawValue] },
        ]
        guard let jobLine = encodeJSONLine(jobPayload), jobLine.count <= config.maxLineBytes else {
            finishOnce(outcome: TaskSplitChildOutcome(state: .failed(code: "invalid_job")))
            return
        }

        let proc = Process()
        proc.executableURL = config.executableURL
        proc.arguments = config.arguments
        if let env = config.environment {
            proc.environment = env
        }
        if let cwd = config.currentDirectoryURL {
            proc.currentDirectoryURL = cwd
        }
        let stdinPipe = Pipe()
        let stdoutPipe = Pipe()
        let stderrPipe = Pipe()
        proc.standardInput = stdinPipe
        proc.standardOutput = stdoutPipe
        proc.standardError = stderrPipe

        do {
            try proc.run()
        } catch {
            try? stdinPipe.fileHandleForReading.close()
            try? stdinPipe.fileHandleForWriting.close()
            try? stdoutPipe.fileHandleForReading.close()
            try? stdoutPipe.fileHandleForWriting.close()
            try? stderrPipe.fileHandleForReading.close()
            try? stderrPipe.fileHandleForWriting.close()
            finishOnce(outcome: TaskSplitChildOutcome(state: .failed(code: "start_failed")))
            return
        }

        self.process = proc
        keepAlive = self
        startRunTimer()
        self.helperPID = proc.processIdentifier
        self.stdinWriteHandle = stdinPipe.fileHandleForWriting
        #if os(macOS)
        _ = fcntl(stdinPipe.fileHandleForWriting.fileDescriptor, F_SETNOSIGPIPE, 1)
        #endif

        // Close unused pipe ends in the parent so EOF fires cleanly.
        try? stdinPipe.fileHandleForReading.close()
        try? stdoutPipe.fileHandleForWriting.close()
        try? stderrPipe.fileHandleForWriting.close()

        startStdoutReader(handle: stdoutPipe.fileHandleForReading)
        startStderrDrainer(handle: stderrPipe.fileHandleForReading)

        if !writeRawLine(jobLine) {
            terminateAndFinish(
                outcome: TaskSplitChildOutcome(state: .failed(code: "write_failed")),
                immediateKill: false
            )
            return
        }
    }

    func stop(reason: String) {
        guard startedRun, !hasReportedFinish else { return }
        if stopRequested { return }
        stopRequested = true
        stopReason = reason
        isPaused = false
        if let goal = activeGoal {
            let cmd: [String: Any] = [
                "version": Int(BrowserChildLaunchConfig.protocolVersion),
                "type": "command",
                "command": "stop",
                "goal_id": goal.id,
            ]
            if let line = encodeJSONLine(cmd) {
                _ = writeRawLine(line)
            }
        }
        closeStdin()

        guard let proc = process else {
            finishOnce(outcome: TaskSplitChildOutcome(state: .stopped(reason: reason)))
            return
        }
        if !proc.isRunning {
            // Wait briefly for stdout EOF to arrive if the helper wrote finished right before exit.
            let item = DispatchWorkItem { [weak self] in
                guard let self, !self.hasReportedFinish else { return }
                self.finishOnce(outcome: TaskSplitChildOutcome(state: .stopped(reason: self.stopReason)))
            }
            stopTimer?.cancel()
            stopTimer = item
            DispatchQueue.main.asyncAfter(deadline: .now() + min(0.25, config.stopTimeout), execute: item)
            return
        }

        let timer = DispatchWorkItem { [weak self] in
            guard let self, !self.hasReportedFinish else { return }
            self.terminateAndFinish(
                outcome: TaskSplitChildOutcome(state: .stopped(reason: self.stopReason)),
                immediateKill: false
            )
        }
        stopTimer?.cancel()
        stopTimer = timer
        DispatchQueue.main.asyncAfter(deadline: .now() + config.stopTimeout, execute: timer)
    }

    func pause() {
        guard startedRun, !hasReportedFinish, !stopRequested, let goal = activeGoal else { return }
        let cmd: [String: Any] = [
            "version": Int(BrowserChildLaunchConfig.protocolVersion),
            "type": "command",
            "command": "pause",
            "goal_id": goal.id,
        ]
        if let line = encodeJSONLine(cmd) {
            _ = writeRawLine(line)
        }
    }

    func resume() {
        guard startedRun, !hasReportedFinish, !stopRequested, let goal = activeGoal else { return }
        let cmd: [String: Any] = [
            "version": Int(BrowserChildLaunchConfig.protocolVersion),
            "type": "command",
            "command": "resume",
            "goal_id": goal.id,
        ]
        if let line = encodeJSONLine(cmd) {
            _ = writeRawLine(line)
        }
    }

    private func startRunTimer() {
        let timer = DispatchWorkItem { [weak self] in
            guard let self, !self.hasReportedFinish, !self.finishing, !self.stopRequested else { return }
            // Closing stdin asks the helper to clean up; it is killed if it does not.
            self.terminateAndFinish(
                outcome: TaskSplitChildOutcome(state: .failed(code: "timeout")),
                immediateKill: false,
                waitForExitOnly: true
            )
        }
        runTimer = timer
        DispatchQueue.main.asyncAfter(deadline: .now() + config.runTimeout, execute: timer)
    }

    // MARK: - Pipe reading (private queues)

    private func startStdoutReader(handle: FileHandle) {
        let reader = DispatchQueue(label: "local.deskagent.browser-split-child.stdout")
        reader.async { [weak self] in
            let fd = handle.fileDescriptor
            var buf = [UInt8](repeating: 0, count: 4096)
            while true {
                let n = Darwin.read(fd, &buf, buf.count)
                if n > 0 {
                    let chunk = Data(buf[0..<n])
                    self?.ioQueue.async {
                        self?.handleStdoutChunk(chunk)
                    }
                } else if n < 0 && errno == EINTR {
                    continue
                } else {
                    break
                }
            }
            try? handle.close()
            self?.ioQueue.async {
                self?.handleStdoutEOF()
            }
        }
    }

    private func startStderrDrainer(handle: FileHandle) {
        let drainer = DispatchQueue(label: "local.deskagent.browser-split-child.stderr")
        drainer.async {
            let fd = handle.fileDescriptor
            var buf = [UInt8](repeating: 0, count: 4096)
            while true {
                let n = Darwin.read(fd, &buf, buf.count)
                if n > 0 {
                    // Intentionally dropped: never store or log helper stderr.
                    continue
                } else if n < 0 && errno == EINTR {
                    continue
                } else {
                    break
                }
            }
            try? handle.close()
        }
    }

    private func handleStdoutChunk(_ chunk: Data) {
        guard !stdoutLimitExceeded else { return }
        let limit = config.maxLineBytes
        var remaining = chunk
        while !remaining.isEmpty {
            if let newlineIdx = remaining.firstIndex(of: 0x0A) {
                let part = remaining[remaining.startIndex..<newlineIdx]
                if stdoutBuffer.count + part.count > limit {
                    stdoutLimitExceeded = true
                    stdoutBuffer.removeAll(keepingCapacity: false)
                    DispatchQueue.main.async { [weak self] in
                        self?.protocolFail(code: "line_too_long")
                    }
                    return
                }
                stdoutBuffer.append(part)
                var line = stdoutBuffer
                stdoutBuffer.removeAll(keepingCapacity: true)
                if line.last == 0x0D {
                    line.removeLast()
                }
                let captured = line
                DispatchQueue.main.async { [weak self] in
                    self?.handleProtocolLine(captured)
                }
                let nextIdx = remaining.index(after: newlineIdx)
                remaining = remaining[nextIdx...]
            } else {
                if stdoutBuffer.count + remaining.count > limit {
                    stdoutLimitExceeded = true
                    stdoutBuffer.removeAll(keepingCapacity: false)
                    DispatchQueue.main.async { [weak self] in
                        self?.protocolFail(code: "line_too_long")
                    }
                    return
                }
                stdoutBuffer.append(remaining)
                return
            }
        }
    }

    private func handleStdoutEOF() {
        guard !stdoutLimitExceeded else { return }
        let leftover = stdoutBuffer
        stdoutBuffer.removeAll(keepingCapacity: false)
        DispatchQueue.main.async { [weak self] in
            guard let self, !self.hasReportedFinish else { return }
            if !leftover.isEmpty && !self.sawFinishedEvent {
                self.terminateAndFinish(
                    outcome: TaskSplitChildOutcome(state: .failed(code: "helper_eof")),
                    immediateKill: false
                )
                return
            }
            if !self.sawFinishedEvent {
                let outcome: TaskSplitChildOutcome
                if self.stopRequested {
                    outcome = TaskSplitChildOutcome(state: .stopped(reason: self.stopReason))
                } else if let proc = self.process, !proc.isRunning, proc.terminationStatus != 0 {
                    outcome = TaskSplitChildOutcome(state: .failed(code: "helper_exited"))
                } else {
                    outcome = TaskSplitChildOutcome(state: .failed(code: "helper_eof"))
                }
                self.terminateAndFinish(outcome: outcome, immediateKill: false)
            }
        }
    }

    // MARK: - Strict event parsing (main thread only)

    private func handleProtocolLine(_ rawLine: Data) {
        guard !hasReportedFinish, let goal = activeGoal else { return }
        // The part has already failed or been ended: later lines change nothing.
        if finishing && !sawFinishedEvent { return }
        guard !rawLine.isEmpty else {
            protocolFail(code: "invalid_json")
            return
        }
        guard rawLine.count <= config.maxLineBytes else {
            protocolFail(code: "line_too_long")
            return
        }
        let parsed: JSONValue
        do {
            parsed = try StrictJSON.parse(
                rawLine,
                maxBytes: config.maxLineBytes,
                maxDepth: BrowserChildLaunchConfig.maxJSONDepth,
                maxStringBytes: 1_024
            )
        } catch {
            protocolFail(code: "invalid_json")
            return
        }
        guard case .object(let obj) = parsed else {
            protocolFail(code: "invalid_json")
            return
        }
        guard let rawVersion = obj["version"], case .int(let version) = rawVersion else {
            protocolFail(code: "unknown_version")
            return
        }
        guard version == BrowserChildLaunchConfig.protocolVersion else {
            protocolFail(code: "unknown_version")
            return
        }
        guard case .string(let eventType)? = obj["type"] else {
            protocolFail(code: "protocol_error")
            return
        }
        guard case .string(let goalID)? = obj["goal_id"] else {
            protocolFail(code: "protocol_error")
            return
        }
        guard goalID == goal.id else {
            protocolFail(code: "goal_id_mismatch")
            return
        }

        let keys = Set(obj.keys)
        switch eventType {
        case "started":
            guard keys == Self.allowedEventKeysStarted else {
                protocolFail(code: "unknown_key")
                return
            }
            if sawFinishedEvent {
                protocolFail(code: "protocol_error")
                return
            }
            if startedNs == nil {
                startedNs = Self.monotonicNowNs()
            }
            isPaused = false
            onLifecycleEvent?(.started)

        case "waiting":
            guard keys == Self.allowedEventKeysWaiting,
                  case .string(let rawReason)? = obj["reason"],
                  !rawReason.isEmpty,
                  rawReason.utf8.count <= 64,
                  !TaskSplitValidator.containsControlChars(rawReason) else {
                protocolFail(code: "protocol_error")
                return
            }
            if sawFinishedEvent {
                protocolFail(code: "protocol_error")
                return
            }
            onLifecycleEvent?(.waiting(reason: rawReason))

        case "paused":
            guard keys == Self.allowedEventKeysPaused else {
                protocolFail(code: "unknown_key")
                return
            }
            if sawFinishedEvent {
                protocolFail(code: "protocol_error")
                return
            }
            isPaused = true
            onLifecycleEvent?(.paused)

        case "finished":
            if sawFinishedEvent {
                if finishing && !hasReportedFinish {
                    pendingOutcome = TaskSplitChildOutcome(state: .failed(code: "duplicate_finished"))
                    if let proc = process, proc.isRunning {
                        let pid = proc.processIdentifier
                        proc.terminate()
                        if pid > 0 { kill(pid, SIGKILL) }
                    }
                    return
                }
                protocolFail(code: "duplicate_finished")
                return
            }
            guard keys == Self.allowedEventKeysFinished else {
                protocolFail(code: "unknown_key")
                return
            }
            guard let outcome = parseFinishedOutcome(obj, goal: goal) else {
                return
            }
            sawFinishedEvent = true
            isPaused = false
            // Take the end timestamp before waiting for helper teardown.
            if endedNs == nil {
                endedNs = Self.monotonicNowNs()
            }
            closeStdin()
            terminateAndFinish(outcome: outcome, immediateKill: false, waitForExitOnly: true)

        default:
            protocolFail(code: "protocol_error")
        }
    }

    private func parseFinishedOutcome(
        _ obj: [String: JSONValue],
        goal: TaskSplitGoal
    ) -> TaskSplitChildOutcome? {
        guard case .string(let status)? = obj["status"],
              Self.allowedStatuses.contains(status) else {
            protocolFail(code: "protocol_error")
            return nil
        }
        let errorCode: String?
        switch obj["error_code"] {
        case .some(.null):
            errorCode = nil
        case .some(.string(let code)):
            guard !code.isEmpty,
                  code.utf8.count <= 64,
                  !TaskSplitValidator.containsControlChars(code) else {
                protocolFail(code: "protocol_error")
                return nil
            }
            errorCode = code
        default:
            protocolFail(code: "protocol_error")
            return nil
        }
        guard case .bool(let profileClean)? = obj["profile_clean"] else {
            protocolFail(code: "protocol_error")
            return nil
        }
        lastProfileClean = profileClean
        guard case .array(let rawFacts)? = obj["facts"] else {
            protocolFail(code: "protocol_error")
            return nil
        }

        if status != "verified" {
            guard rawFacts.isEmpty else {
                protocolFail(code: "unexpected_facts")
                return nil
            }
            switch status {
            case "cancelled":
                return TaskSplitChildOutcome(state: .stopped(reason: errorCode ?? "stopped"))
            case "blocked":
                return TaskSplitChildOutcome(state: .failed(code: errorCode ?? "blocked"))
            default:
                return TaskSplitChildOutcome(state: .failed(code: errorCode ?? "failed"))
            }
        }

        let nowNs = Self.monotonicNowNs()
        var wantedByName: [String: TaskSplitFactType] = [:]
        for spec in goal.produces {
            wantedByName[spec.name] = spec.type
        }
        var validatedFacts: [TaskSplitFact] = []
        var seenNames = Set<String>()
        for rawItem in rawFacts {
            guard case .object(let fObj) = rawItem,
                  Set(fObj.keys) == Self.allowedFactKeys,
                  case .string(let name)? = fObj["name"],
                  case .string(let typeRaw)? = fObj["type"],
                  let factType = TaskSplitFactType(rawValue: typeRaw),
                  case .string(let rawValue)? = fObj["value"],
                  case .string(let source)? = fObj["source"],
                  case .string(let checkID)? = fObj["check_id"],
                  case .string(let evidenceRef)? = fObj["evidence_ref"],
                  case .int(let rawObservedNs)? = fObj["observed_ns"],
                  rawObservedNs >= 0,
                  let observedNs = UInt64(exactly: rawObservedNs) else {
                return TaskSplitChildOutcome(state: .failed(code: "invalid_facts"))
            }
            guard wantedByName[name] == factType, seenNames.insert(name).inserted else {
                return TaskSplitChildOutcome(state: .failed(code: "invalid_facts"))
            }
            // The helper's monotonic clock may use another origin; it can only
            // make the observation older, never newer than our own clock.
            let clampedObservedNs = min(observedNs, nowNs)
            let evidence = TaskSplitFactEvidence(
                checkID: checkID,
                evidenceRef: evidenceRef,
                runID: activeRunID,
                childID: goal.id,
                targetID: primaryOrigin,
                observedNs: clampedObservedNs,
                lastChangeNs: 0
            )
            guard let validated = TaskSplitFactValidator.validate(
                name: name,
                type: factType,
                rawValue: rawValue,
                source: source,
                evidence: evidence,
                expectedRunID: activeRunID,
                expectedChildID: goal.id,
                allowedTargets: allowedOrigins
            ) else {
                return TaskSplitChildOutcome(state: .failed(code: "invalid_facts"))
            }
            validatedFacts.append(validated)
        }

        let requiredNames = Set(goal.produces.map(\.name))
        guard requiredNames.isSubset(of: seenNames) else {
            return TaskSplitChildOutcome(state: .failed(code: "missing_fact"))
        }
        return TaskSplitChildOutcome(
            state: .verified,
            verifiedFacts: validatedFacts,
            independentlyVerified: true
        )
    }

    private func protocolFail(code: String) {
        guard !hasReportedFinish else { return }
        terminateAndFinish(
            outcome: TaskSplitChildOutcome(state: .failed(code: code)),
            immediateKill: false
        )
    }

    // MARK: - Single termination & cleanup path

    private func terminateAndFinish(
        outcome: TaskSplitChildOutcome,
        immediateKill: Bool,
        waitForExitOnly: Bool = false
    ) {
        guard !hasReportedFinish else { return }
        if finishing {
            // The first ending stands; only a result that is still good can turn bad.
            guard pendingOutcome?.state == .verified else { return }
            pendingOutcome = outcome
            if let proc = process, proc.isRunning {
                let pid = proc.processIdentifier
                proc.terminate()
                if pid > 0 { kill(pid, SIGKILL) }
            }
            return
        }
        finishing = true
        pendingOutcome = outcome
        stopTimer?.cancel()
        stopTimer = nil
        closeStdin()
        if endedNs == nil {
            endedNs = Self.monotonicNowNs()
        }
        guard let proc = process else {
            finishOnce(outcome: pendingOutcome ?? outcome)
            return
        }
        let exitTimeout = config.exitTimeout
        let killGrace = config.killGrace
        teardownQueue.async { [weak self] in
            Self.reapProcess(
                proc,
                waitForExitOnly: waitForExitOnly,
                immediateKill: immediateKill,
                exitTimeout: exitTimeout,
                killGrace: killGrace
            )
            DispatchQueue.main.async {
                guard let self else { return }
                self.finishOnce(outcome: self.pendingOutcome ?? outcome)
            }
        }
    }

    private static func reapProcess(
        _ proc: Process,
        waitForExitOnly: Bool,
        immediateKill: Bool,
        exitTimeout: TimeInterval,
        killGrace: TimeInterval
    ) {
        let pid = proc.processIdentifier
        if waitForExitOnly {
            let deadline = Date().addingTimeInterval(exitTimeout)
            while proc.isRunning && Date() < deadline {
                usleep(10_000)
            }
        }
        if proc.isRunning {
            if immediateKill {
                if pid > 0 { kill(pid, SIGKILL) }
            } else {
                proc.terminate()
                let graceDeadline = Date().addingTimeInterval(killGrace)
                while proc.isRunning && Date() < graceDeadline {
                    usleep(10_000)
                }
                if proc.isRunning && pid > 0 {
                    kill(pid, SIGKILL)
                }
            }
            let finalDeadline = Date().addingTimeInterval(0.5)
            while proc.isRunning && Date() < finalDeadline {
                usleep(10_000)
            }
        }
    }

    private func finishOnce(outcome: TaskSplitChildOutcome) {
        guard !hasReportedFinish else { return }
        hasReportedFinish = true
        finishing = false
        var finalOutcome = pendingOutcome ?? outcome
        if stopRequested {
            // A stopped part never counts as verified, whatever the helper still sent.
            if case .stopped = finalOutcome.state {} else {
                finalOutcome = TaskSplitChildOutcome(state: .stopped(reason: stopReason))
            }
        }
        pendingOutcome = nil
        stopTimer?.cancel()
        stopTimer = nil
        runTimer?.cancel()
        runTimer = nil
        closeStdin()
        if endedNs == nil {
            endedNs = Self.monotonicNowNs()
        }
        isPaused = false
        let callback = onFinishedCallback
        onFinishedCallback = nil
        process = nil
        onLifecycleEvent?(.finished(outcome: finalOutcome))
        callback?(finalOutcome)
        keepAlive = nil
    }

    // MARK: - Stdin encoding helpers

    private func encodeJSONLine(_ payload: [String: Any]) -> Data? {
        guard var data = try? JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys]) else {
            return nil
        }
        data.append(0x0A)
        return data
    }

    private func writeRawLine(_ line: Data) -> Bool {
        guard let handle = stdinWriteHandle else { return false }
        let fd = handle.fileDescriptor
        guard fd >= 0 else { return false }
        return line.withUnsafeBytes { raw -> Bool in
            guard let base = raw.bindMemory(to: UInt8.self).baseAddress else { return false }
            var offset = 0
            while offset < raw.count {
                let wrote = Darwin.write(fd, base + offset, raw.count - offset)
                if wrote > 0 {
                    offset += wrote
                } else if wrote < 0 && errno == EINTR {
                    continue
                } else {
                    return false
                }
            }
            return true
        }
    }

    private func closeStdin() {
        guard let handle = stdinWriteHandle else { return }
        stdinWriteHandle = nil
        try? handle.close()
    }
}

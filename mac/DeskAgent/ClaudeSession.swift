import Foundation

/// One Claude Code CLI process speaking the stream-json control protocol:
/// launch, line parsing, control requests with ids and timeouts, hook replies.
/// Main-thread only, except the stdout reader.
final class ClaudeSession {
    /// Seconds the CLI waits for a PreToolUse hook reply before refusing the
    /// action. Sent in the initialize request. Every ActionGate check must
    /// finish below this.
    static let hookTimeout: TimeInterval = 10.0
    /// How long setting up the hook (initialize) may take.
    static let initializeTimeout: TimeInterval = 4.0
    /// Timeout for ordinary control requests such as set_model.
    static let controlTimeout: TimeInterval = 2.0
    /// How long Stop waits for the CLI to acknowledge the interrupt before
    /// falling back to killing the process.
    static let interruptTimeout: TimeInterval = 0.7

    struct HookCallback {
        let requestId: String
        let toolName: String
        let toolUseID: String?
        let input: [String: Any]
        /// "PreToolUse" (the default) or "PostToolUse".
        let eventName: String
        /// The CLI's tool_response on PostToolUse.
        let toolResponse: Any?
    }

    enum ControlResult {
        case success([String: Any])
        case failure(String)
        case timeout
    }

    /// Every non-control event line from the CLI, in order.
    var onEvent: (([String: Any]) -> Void)?
    /// A PreToolUse hook waiting for our decision.
    var onHook: ((HookCallback) -> Void)?
    /// The process ended on its own (or its stdout closed).
    var onEnded: (() -> Void)?

    private var process: Process?
    private var input: FileHandle?
    private var generation = 0
    private var nextControl = 0
    private var pending: [String: (ControlResult) -> Void] = [:]
    private var timeouts: [String: DispatchWorkItem] = [:]

    var isRunning: Bool { process?.isRunning == true }

    func launch(path: String, arguments: [String], environment: [String: String],
                directory: URL) throws {
        let child = Process()
        child.executableURL = URL(fileURLWithPath: path)
        child.arguments = arguments
        child.currentDirectoryURL = directory
        child.environment = environment
        let stdin = Pipe(), stdout = Pipe()
        child.standardInput = stdin
        child.standardOutput = stdout
        child.standardError = FileHandle.nullDevice

        generation += 1
        let current = generation
        let lines = LineBuffer()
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
        try child.run()
        process = child
        input = stdin.fileHandleForWriting
    }

    /// Writes one user message, tagged with a uuid the CLI echoes back when it
    /// delivers the message to the model (`--replay-user-messages`).
    func sendUser(text: String, uuid: String) throws {
        guard let input else { throw ClaudeSessionError.notRunning }
        let body: [String: Any] = [
            "type": "user", "uuid": uuid,
            "message": ["role": "user", "content": text],
        ]
        let data = try JSONSerialization.data(withJSONObject: body)
        try input.write(contentsOf: data + Data([0x0A]))
    }

    /// Sends a control request and waits up to `timeout` for its response.
    func request(_ subtype: String, fields: [String: Any] = [:], timeout: TimeInterval,
                 completion: @escaping (ControlResult) -> Void) {
        guard let input, process?.isRunning == true else {
            completion(.failure("Claude Code isn't running."))
            return
        }
        nextControl += 1
        let id = "desk-\(nextControl)"
        var request = fields
        request["subtype"] = subtype
        let body: [String: Any] = ["type": "control_request", "request_id": id, "request": request]
        guard let data = try? JSONSerialization.data(withJSONObject: body) else {
            completion(.failure("The request could not be sent."))
            return
        }
        pending[id] = completion
        let item = DispatchWorkItem { [weak self] in
            guard let self, let waiting = self.pending.removeValue(forKey: id) else { return }
            self.timeouts.removeValue(forKey: id)
            waiting(.timeout)
        }
        timeouts[id] = item
        DispatchQueue.main.asyncAfter(deadline: .now() + max(0, timeout), execute: item)
        do {
            try input.write(contentsOf: data + Data([0x0A]))
        } catch {
            pending.removeValue(forKey: id)
            timeouts.removeValue(forKey: id)?.cancel()
            completion(.failure("The request could not be sent."))
        }
    }

    /// Sets up the PreToolUse hook (the gate) and PostToolUse hook (results
    /// used to remember element tokens and raise the window opened by
    /// launch_app) for every tool. Without the PreToolUse handshake no action is
    /// allowed to run.
    func initialize(completion: @escaping (ControlResult) -> Void) {
        let hooks: [String: Any] = [
            "PreToolUse": [[
                "matcher": ".*",
                "hookCallbackIds": ["pre"],
                "timeout": Self.hookTimeout,
            ]],
            "PostToolUse": [[
                "matcher": ".*",
                "hookCallbackIds": ["post"],
                "timeout": Self.hookTimeout,
            ]],
        ]
        request("initialize", fields: ["hooks": hooks], timeout: Self.initializeTimeout,
                completion: completion)
    }

    /// Asks the CLI to stop the current turn. The process and conversation stay.
    func interrupt(completion: @escaping (ControlResult) -> Void) {
        // Longer than interruptTimeout so the caller's kill timer decides first.
        request("interrupt", timeout: Self.interruptTimeout + 1.3, completion: completion)
    }

    /// Switches the model between turns, keeping the conversation.
    func setModel(_ model: String, completion: @escaping (ControlResult) -> Void) {
        request("set_model", fields: ["model": model], timeout: Self.controlTimeout,
                completion: completion)
    }

    /// Answers a PreToolUse hook callback: allow (with the arguments to run) or
    /// deny with a plain reason.
    func replyHook(requestId: String, decision: String, updatedInput: [String: Any]? = nil,
                   reason: String? = nil) {
        var output: [String: Any] = [
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
        ]
        if let updatedInput { output["updatedInput"] = updatedInput }
        if let reason { output["permissionDecisionReason"] = reason }
        let body: [String: Any] = [
            "type": "control_response",
            "response": [
                "subtype": "success",
                "request_id": requestId,
                "response": ["hookSpecificOutput": output],
            ],
        ]
        guard let data = try? JSONSerialization.data(withJSONObject: body) else { return }
        try? input?.write(contentsOf: data + Data([0x0A]))
    }

    /// Acknowledges a PostToolUse hook, optionally appending guidance for the
    /// model next to the tool result via hookSpecificOutput.additionalContext.
    func replyPostHook(requestId: String, additionalContext: String? = nil) {
        var output: [String: Any] = ["hookEventName": "PostToolUse"]
        if let additionalContext, !additionalContext.isEmpty {
            output["additionalContext"] = additionalContext
        }
        let body: [String: Any] = [
            "type": "control_response",
            "response": [
                "subtype": "success",
                "request_id": requestId,
                "response": ["hookSpecificOutput": output],
            ],
        ]
        guard let data = try? JSONSerialization.data(withJSONObject: body) else { return }
        try? input?.write(contentsOf: data + Data([0x0A]))
    }

    /// Ends the process. Later output from it is ignored.
    func terminate() {
        generation += 1
        try? input?.close()
        input = nil
        failPending("Stopped.")
        guard let child = process else { return }
        process = nil
        guard child.isRunning else { return }
        child.terminate()
        let pid = child.processIdentifier
        DispatchQueue.global().asyncAfter(deadline: .now() + 1.5) {
            if child.isRunning { kill(pid, SIGKILL) }
        }
    }

    // MARK: - Incoming

    private func receive(_ object: [String: Any], generation current: Int) {
        guard current == generation else { return }
        switch object["type"] as? String {
        case "control_response":
            guard let response = object["response"] as? [String: Any],
                  let id = response["request_id"] as? String,
                  let completion = pending.removeValue(forKey: id) else { return }
            timeouts.removeValue(forKey: id)?.cancel()
            if response["subtype"] as? String == "success" {
                completion(.success(response["response"] as? [String: Any] ?? [:]))
            } else {
                completion(.failure(response["error"] as? String ?? "The request was refused."))
            }
        case "control_request":
            guard let request = object["request"] as? [String: Any],
                  request["subtype"] as? String == "hook_callback",
                  let requestId = object["request_id"] as? String else { return }
            let payload = request["input"] as? [String: Any] ?? [:]
            let eventName = payload["hook_event_name"] as? String
                ?? (payload["tool_response"] != nil ? "PostToolUse" : "PreToolUse")
            onHook?(HookCallback(
                requestId: requestId,
                toolName: payload["tool_name"] as? String ?? "",
                toolUseID: payload["tool_use_id"] as? String,
                input: payload["tool_input"] as? [String: Any] ?? [:],
                eventName: eventName,
                toolResponse: payload["tool_response"]))
        default:
            onEvent?(object)
        }
    }

    private func ended(_ current: Int) {
        guard current == generation else { return }
        generation += 1
        process = nil
        try? input?.close()
        input = nil
        failPending("Claude Code stopped.")
        onEnded?()
    }

    private func failPending(_ reason: String) {
        let waiting = pending
        pending.removeAll()
        for item in timeouts.values { item.cancel() }
        timeouts.removeAll()
        for (_, completion) in waiting { completion(.failure(reason)) }
    }
}

enum ClaudeSessionError: Error {
    case notRunning
}

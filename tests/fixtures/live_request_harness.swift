// Standalone test host for mac/DeskAgent/LiveRequest.swift and SpeakingGate.swift,
// driven by tests/desktop/test_live_request.py.
// Reads one JSON command per stdin line and answers each with one JSON line.
import Foundation

private final class Clock {
    var now: TimeInterval = 0
}

private struct HarnessError: Error, CustomStringConvertible {
    let description: String
    init(_ description: String) { self.description = description }
}

private func number(_ value: Any?, _ fallback: Double = 0) -> Double {
    (value as? NSNumber)?.doubleValue ?? fallback
}

private func encodeCommand(_ command: LiveRequest.Command) -> [String: Any] {
    switch command {
    case .warm: return ["type": "warm"]
    case .inspectFront: return ["type": "inspectFront"]
    case .openApp(let name): return ["type": "openApp", "app": name]
    case .send(let text): return ["type": "send", "text": text]
    case .interrupt: return ["type": "interrupt"]
    case .stop: return ["type": "stop"]
    case .speaking(let on): return ["type": "speaking", "on": on]
    case .dropped: return ["type": "dropped"]
    }
}

private func decodeEvent(_ raw: Any?) throws -> SpeechEvent {
    guard let object = raw as? [String: Any], let kind = object["kind"] as? String else {
        throw HarnessError("event must be an object with a kind")
    }
    switch kind {
    case "started":
        return .started
    case "partial":
        return .partial(
            text: object["text"] as? String ?? "",
            start: number(object["start"]),
            end: number(object["end"], number(object["start"]) + 0.4))
    case "final":
        return .final(
            text: object["text"] as? String ?? "",
            start: number(object["start"]),
            end: number(object["end"], number(object["start"]) + 0.4))
    case "level":
        return .level(Float(number(object["level"])))
    case "ended":
        let raw = object["reason"] as? String ?? "stopped"
        guard let reason = SpeechEndReason(rawValue: raw) else {
            throw HarnessError("unknown SpeechEndReason: \(raw)")
        }
        return .ended(reason: reason)
    default:
        throw HarnessError("unknown event kind: \(kind)")
    }
}

/// Fake speech source implementing the production SpeechSource protocol; the
/// table feeds the same events through it as a recognizer would deliver.
private final class ScriptedSpeechSource: SpeechSource {
    var isListening = false
    var onEvent: ((SpeechEvent) -> Void)?
    func start() { isListening = true }
    func stop() { isListening = false }
    func emit(_ event: SpeechEvent) { onEvent?(event) }
}

private final class LiveBox {
    var live: LiveRequest
    var last: [LiveRequest.Command] = []
    init(_ live: LiveRequest) { self.live = live }
    func receive(_ event: SpeechEvent) -> [LiveRequest.Command] {
        last = live.receive(event)
        return last
    }
}

private func runLive(_ request: [String: Any]) throws -> [String: Any] {
    let apps = request["apps"] as? [String] ?? []
    let clock = Clock()
    if let startTime = request["t"] {
        clock.now = number(startTime)
    } else if let first = (request["steps"] as? [[String: Any]])?.first, let t = first["t"] {
        clock.now = number(t)
    }
    let box = LiveBox(LiveRequest(installedApps: apps, now: { clock.now }))
    if let awaiting = request["awaitingAnswer"] as? Bool { box.live.awaitingAnswer = awaiting }
    if let active = request["taskActive"] as? Bool { box.live.taskActive = active }
    if let followingUp = request["followUpPending"] as? Bool { box.live.followUpPending = followingUp }
    let source = ScriptedSpeechSource()
    source.onEvent = { event in _ = box.receive(event) }
    var outputs: [[String: Any]] = []
    for rawStep in request["steps"] as? [[String: Any]] ?? [] {
        if let t = rawStep["t"] { clock.now = number(t) }
        let op = rawStep["op"] as? String ?? ""
        var commands: [LiveRequest.Command] = []
        var extra: [String: Any] = [:]
        switch op {
        case "receive":
            let event = try decodeEvent(rawStep["event"])
            if case .started = event { source.start() }
            box.last = []
            source.emit(event)
            if case .ended = event { source.stop() }
            commands = box.last
        case "tick":
            commands = box.live.tick()
        case "setAwaitingAnswer":
            box.live.awaitingAnswer = rawStep["value"] as? Bool ?? false
        case "setTaskActive":
            box.live.taskActive = rawStep["value"] as? Bool ?? false
        case "setFollowUpPending":
            box.live.followUpPending = rawStep["value"] as? Bool ?? false
        case "cancelUtterance":
            box.live.cancelUtterance()
        default:
            throw HarnessError("unknown live op: \(op)")
        }
        extra["commands"] = commands.map(encodeCommand)
        extra["awaitingAnswer"] = box.live.awaitingAnswerActive
        extra["followUpPending"] = box.live.followUpPending
        extra["listening"] = source.isListening
        extra["needsTimer"] = box.live.needsTimer
        outputs.append(extra)
    }
    return ["steps": outputs, "awaitingAnswer": box.live.awaitingAnswerActive, "followUpPending": box.live.followUpPending]
}

private func jsonValue(_ value: Any) -> Any {
    if JSONSerialization.isValidJSONObject(value) {
        return value
    }
    if let array = value as? [Any] {
        return array.map(jsonValue)
    }
    return "\(value)"
}

private func encodeDecision(_ decision: GateDecision) -> [String: Any] {
    switch decision {
    case .allow:
        return ["kind": "allow"]
    case .allowWithChanges(let arguments):
        return ["kind": "allowWithChanges", "arguments": jsonValue(arguments)]
    case .wait(let seconds):
        return ["kind": "wait", "seconds": seconds]
    case .deny(let reason):
        return ["kind": "deny", "reason": reason]
    case .denyWithCode(let reason, let code):
        return ["kind": "denyWithCode", "reason": reason, "code": code]
    }
}

private func runGate(_ request: [String: Any]) throws -> [String: Any] {
    let clock = Clock()
    let gate = SpeakingGate(now: { clock.now })
    if let speaking = request["isSpeaking"] as? Bool { gate.isSpeaking = speaking }
    let rawDocumentPids = (request["documentPids"] as? [Any])
        ?? (request["documentPid"] as? [Any])
        ?? (request["documentPid"].map { [$0] } ?? [])
    if !rawDocumentPids.isEmpty {
        let documentPids = Set(rawDocumentPids.compactMap { ($0 as? NSNumber)?.intValue })
        gate.isDocumentTarget = { args in
            guard let pid = (args["pid"] as? NSNumber)?.intValue else { return false }
            return documentPids.contains(pid)
        }
    } else if request["documentTarget"] as? Bool == true {
        gate.isDocumentTarget = { _ in true }
    }
    var outputs: [[String: Any]] = []
    for rawStep in request["steps"] as? [[String: Any]] ?? [] {
        if let t = rawStep["t"] { clock.now = number(t) }
        let op = rawStep["op"] as? String ?? ""
        var output: [String: Any] = [:]
        switch op {
        case "at":
            break
        case "speaking":
            gate.isSpeaking = rawStep["value"] as? Bool ?? false
        case "wordsChanged":
            gate.wordsChanged()
        case "observe":
            let tool = rawStep["tool"] as? String ?? ""
            let input = rawStep["input"] as? [String: Any] ?? [:]
            gate.observe(tool: tool, input: input, response: rawStep["response"])
        case "check":
            let tool = rawStep["tool"] as? String ?? ""
            let arguments = rawStep["arguments"] as? [String: Any] ?? [:]
            let stopped = rawStep["stopped"] as? Bool ?? false
            let startedAt = rawStep["startedAt"].map { number($0) } ?? clock.now
            var answer: GateDecision?
            gate.check(
                tool: tool, arguments: arguments,
                state: ActionState(stopped: stopped, toolUseID: nil, startedAt: startedAt)
            ) { decision in answer = decision }
            guard let answer else { throw HarnessError("gate did not answer synchronously") }
            output["decision"] = encodeDecision(answer)
        default:
            throw HarnessError("unknown gate op: \(op)")
        }
        output["isSpeaking"] = gate.isSpeaking
        outputs.append(output)
    }
    return [
        "steps": outputs,
        "holdReason": SpeakingGate.holdReason,
    ]
}

private func emit(_ object: [String: Any]) {
    let data = try! JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data([0x0a]))
}

@main
private struct LiveRequestHarness {
    static func main() {
        while let line = readLine() {
            let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
            if trimmed.isEmpty { continue }
            do {
                guard let data = trimmed.data(using: .utf8),
                      let raw = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                    throw HarnessError("input must be a JSON object")
                }
                let kind = raw["kind"] as? String ?? ""
                switch kind {
                case "live":
                    emit(try runLive(raw))
                case "gate":
                    emit(try runGate(raw))
                case "classify":
                    let text = raw["text"] as? String ?? ""
                    let awaiting = raw["awaitingAnswer"] as? Bool ?? false
                    let active = raw["taskActive"] as? Bool ?? false
                    let followingUp = raw["followUpPending"] as? Bool ?? false
                    emit([
                        "worthSending": LiveRequest.worthSending(
                            text, awaitingAnswer: awaiting, taskActive: active,
                            followUpPending: followingUp),
                        "looksLikeRequest": LiveRequest.looksLikeRequest(text),
                        "isQuestion": LiveRequest.isQuestion(text),
                    ])
                default:
                    throw HarnessError("unknown command kind: \(kind)")
                }
            } catch {
                emit(["error": "\(error)"])
            }
        }
    }
}

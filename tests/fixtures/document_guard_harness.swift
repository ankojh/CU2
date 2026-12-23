// Standalone test host for mac/DeskAgent/DocumentGuard.swift.
// Replaces FrontWindowInfo and the AppKit probes with scripted values; no
// window, screen, accessibility call or app is touched.
import AppKit
import ApplicationServices
import CoreGraphics
import Foundation

struct FrontWindowInfo {
    let windowID: Int
    let pid: pid_t
    let bounds: CGRect
    var layer: Int { 0 }
    static func list(optionOnScreenOnly: Bool) -> [FrontWindowInfo] { [] }
}

private func frontMap(_ value: Any?) -> [String: [Int]] {
    var result: [String: [Int]] = [:]
    guard let raw = value as? [String: Any] else { return result }
    for (key, item) in raw {
        let pair = (item as? [Any] ?? []).compactMap { ($0 as? NSNumber)?.intValue }
        if pair.count == 2 { result[key.lowercased()] = pair }
    }
    return result
}

private func number(_ value: Any?) -> Double? {
    (value as? NSNumber)?.doubleValue
}

private func ints(_ value: Any?) -> Set<Int> {
    Set((value as? [Any] ?? []).compactMap { ($0 as? NSNumber)?.intValue })
}

private func encodeDecision(_ decision: GateDecision) -> [String: Any] {
    switch decision {
    case .allow:
        return ["kind": "allow"]
    case .allowWithChanges:
        return ["kind": "allowWithChanges"]
    case .wait(let seconds):
        return ["kind": "wait", "seconds": seconds]
    case .deny(let reason):
        return ["kind": "deny", "reason": reason]
    case .denyWithCode(let reason, let code):
        return ["kind": "denyWithCode", "reason": reason, "code": code]
    }
}

private func runScenario(_ request: [String: Any]) throws -> [String: Any] {
    var windows = ints(request["windows"])
    var pids: [Int: Int] = [:]
    if let raw = request["pids"] as? [String: Any] {
        for (key, value) in raw {
            if let window = Int(key), let pid = (value as? NSNumber)?.intValue { pids[window] = pid }
        }
    }
    let docWindows = ints(request["docWindows"])
    let docApps = Set((request["docApps"] as? [Any] ?? []).compactMap { $0 as? String })
    let docPids = ints(request["docPids"])
    var frontDocuments = frontMap(request["frontDocuments"])
    let text = request["text"] as? [String: Any] ?? [:]
    let guardObject = DocumentGuard()
    guardObject.windows = { windows }
    guardObject.pidForWindow = { pids[$0] }
    guardObject.frontDocument = { args in
        let key: String
        if let app = (args["app"] ?? args["bundle_id"]) as? String {
            key = app.lowercased()
        } else if let pid = (args["pid"] as? NSNumber)?.intValue {
            key = "pid:\(pid)"
        } else {
            key = "unknown-document-app"
        }
        guard let pair = frontDocuments[key], pair.count == 2 else { return nil }
        return (pid: pair[0], window: pair[1])
    }
    guardObject.isDocument = { args in
        if let window = (args["window_id"] as? NSNumber)?.intValue, docWindows.contains(window) {
            return true
        }
        if let pid = (args["pid"] as? NSNumber)?.intValue, docPids.contains(pid) {
            return true
        }
        if let app = args["app"] as? String, docApps.contains(app) { return true }
        return false
    }
    guardObject.hasText = { _, window in
        guard let value = text[String(window)], !(value is NSNull) else { return nil }
        return value as? Bool
    }
    var outputs: [[String: Any]] = []
    for rawStep in request["steps"] as? [[String: Any]] ?? [] {
        let op = rawStep["op"] as? String ?? ""
        var output: [String: Any] = [:]
        switch op {
        case "setWindows":
            windows = ints(rawStep["windows"])
        case "setFrontDocuments":
            frontDocuments = frontMap(rawStep["frontDocuments"])
        case "beginRun":
            guardObject.beginRun()
        case "newConversation":
            guardObject.newConversation()
        case "observe":
            guardObject.observe(
                tool: rawStep["tool"] as? String ?? "",
                input: rawStep["input"] as? [String: Any] ?? [:],
                response: rawStep["response"])
        case "check":
            var answer: GateDecision?
            guardObject.check(
                tool: rawStep["tool"] as? String ?? "",
                arguments: rawStep["arguments"] as? [String: Any] ?? [:],
                state: ActionState(
                    stopped: rawStep["stopped"] as? Bool ?? false,
                    toolUseID: nil,
                    startedAt: number(rawStep["startedAt"]) ?? 0)
            ) { decision in answer = decision }
            guard let answer else { throw NSError(domain: "harness", code: 1) }
            output["decision"] = encodeDecision(answer)
        default:
            throw NSError(domain: "harness", code: 2, userInfo: ["op": op])
        }
        outputs.append(output)
    }
    return ["steps": outputs, "reason": DocumentGuard.reason]
}

private func emit(_ object: [String: Any]) {
    let data = try! JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data([0x0a]))
}

@main
struct DocumentGuardHarness {
    static func main() {
        while let line = readLine() {
            let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
            if trimmed.isEmpty { continue }
            do {
                guard let data = trimmed.data(using: .utf8),
                      let raw = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                    throw NSError(domain: "harness", code: 3)
                }
                emit(try runScenario(raw))
            } catch {
                emit(["error": "\(error)"])
            }
        }
    }
}

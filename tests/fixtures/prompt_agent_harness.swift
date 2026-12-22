// Test host for mac/DeskAgent/PromptAgent.swift, driven by tests/desktop/test_prompt_bar.py.
// Reads one JSON command per stdin line and answers each with one JSON line. No window, no app.
import AppKit
import Foundation

private let environment = ProcessInfo.processInfo.environment

enum CuaPin { static let appPath = CommandLine.arguments[1] }
enum ApplicationSupportDirectory {
    static func ensure() throws -> URL { URL(fileURLWithPath: environment["DA_SUPPORT"]!) }
}
struct StubVerification {
    let signatureValid = environment["DA_BAD_DRIVER"] == nil
    let releaseIdentity = true
}
enum PermissionsController { static func verifyCuaInstallation() -> StubVerification { StubVerification() } }

/// Scripted gate for tests. The spec comes from a JSON command.
final class ConfiguredGate: ActionGate {
    private let spec: [String: Any]
    private let recorder: (String, [String: Any], ActionState) -> Void
    private var checks = 0

    init(spec: [String: Any], recorder: @escaping (String, [String: Any], ActionState) -> Void) {
        self.spec = spec
        self.recorder = recorder
    }

    private func afterWait(_ completion: @escaping (GateDecision) -> Void) {
        let then = spec["then"] as? String ?? "allow"
        switch then {
        case "allowWithChanges":
            completion(.allowWithChanges(spec["changes"] as? [String: Any] ?? [:]))
        case "deny":
            completion(.deny(spec["reason"] as? String ?? "Not allowed."))
        default:
            completion(.allow)
        }
    }

    func check(tool: String, arguments: [String: Any], state: ActionState,
               completion: @escaping (GateDecision) -> Void) throws {
        recorder(tool, arguments, state)
        checks += 1
        let kind = spec["kind"] as? String ?? "allow"
        switch kind {
        case "allow":
            completion(.allow)
        case "allowWithChanges":
            completion(.allowWithChanges(spec["changes"] as? [String: Any] ?? [:]))
        case "deny":
            completion(.deny(spec["reason"] as? String ?? "Not allowed."))
        case "throw":
            throw NSError(domain: "harness", code: 1, userInfo: nil)
        case "never":
            break
        case "late":
            let delay = spec["delay"] as? Double ?? 0.2
            DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
                guard let self else { return }
                self.afterWait(completion)
            }
        case "wait":
            let seconds = spec["seconds"] as? Double ?? 0.05
            let times = spec["times"] as? Int ?? 1
            if checks <= times {
                completion(.wait(seconds))
            } else {
                afterWait(completion)
            }
        default:
            completion(.allow)
        }
    }
}

@main
enum Harness {
    static func main() {
        signal(SIGPIPE, SIG_IGN)  // as DeskAgentHost does
        // Each test harness starts from the default model; the test process
        // otherwise shares its own preference domain across harness runs.
        UserDefaults.standard.removeObject(forKey: "promptModel")
        // Never fall through to a real Claude Code install.
        let home = environment["CFFIXED_USER_HOME"]!
        // Foundation drops the /private prefix, so compare resolved paths.
        func resolved(_ path: String) -> String { (path as NSString).resolvingSymlinksInPath }
        guard resolved(NSHomeDirectory()) == resolved(home),
              PromptAgent.claudePath() == "\(NSHomeDirectory())/.local/bin/claude" else {
            FileHandle.standardError.write(Data("fake claude is not the one that would run\n".utf8))
            exit(3)
        }

        let agent = PromptAgent()
        var phases: [String] = []
        var onSteps: [String] = []
        agent.onPhaseChanged = { phases.append("\($0)") }
        agent.onStep = { onSteps.append($0) }
        var fakeNow = 1000.0
        var testLog: RunLog?
        var gateCalls: [[String: Any]] = []

        func installGates(_ specs: [[String: Any]]) {
            gateCalls = []
            guard !specs.isEmpty else {
                agent.gates = [PassThroughGate()]
                return
            }
            agent.gates = specs.map { spec in
                ConfiguredGate(spec: spec) { tool, arguments, state in
                    gateCalls.append([
                        "tool": tool, "arguments": arguments, "stopped": state.stopped,
                        "toolUseID": state.toolUseID.map { $0 as Any } ?? NSNull(),
                        "startedAt": state.startedAt,
                    ])
                }
            }
        }

        func mirrorBool(_ name: String) -> Bool {
            Mirror(reflecting: agent).children.contains { child in
                child.label == name && (child.value as? Bool) == true
            }
        }

        func state() -> [String: Any] {
            [
                "phase": "\(agent.phase)", "steps": agent.steps.map(\.text), "message": agent.message,
                "prompt": agent.prompt, "hasAccess": agent.hasAccess as Any? ?? NSNull(),
                "phases": phases, "onSteps": onSteps, "model": agent.model,
                "sessionReady": mirrorBool("sessionReady"), "driverReady": mirrorBool("driverReady"),
            ]
        }

        func perform(_ command: [String: Any]) -> [String: Any] {
            func logDirectory(_ command: [String: Any]) -> URL {
                (command["dir"] as? String).map { URL(fileURLWithPath: $0) }
                    ?? testLog?.directory ?? RunLog.defaultDirectory
            }
            switch command["cmd"] as! String {
            case "prepare": agent.prepare()
            case "refreshAccess": agent.refreshAccess()
            case "run": agent.run(command["text"] as! String, context: command["context"] as? String ?? "")
            case "add": agent.add(command["text"] as! String, context: command["context"] as? String ?? "")
            case "stop": agent.stop()
            case "new": agent.newConversation()
            case "shutdown": agent.shutdown()
            case "model": agent.model = command["value"] as! String
            case "seams":
                if let value = command["receiptTimeout"] as? Double { agent.receiptTimeout = value }
                if let value = command["answerTimeout"] as? Double { agent.answerTimeout = value }
                if let value = command["gateLimit"] as? Double { agent.gateLimit = value }
            case "gates":
                installGates(command["specs"] as? [[String: Any]] ?? [])
            case "gateCalls":
                return ["calls": gateCalls]
            case "state": break
            case "describe":
                return ["labels": PromptAgent.describe(command["tool"] as! String,
                                                       command["input"] as! [String: Any])]
            case "lines":
                let buffer = LineBuffer()
                let out = (command["chunks"] as! [String]).map { chunk in
                    buffer.append(Data(chunk.utf8)).map { String(decoding: $0, as: UTF8.self) }
                }
                return ["lines": out]
            case "sanitize":
                return ["text": RunLog.sanitize(command["text"] as! String)]
            case "appName":
                let name = RunLog.appName(tool: command["tool"] as! String,
                                          input: command["input"] as? [String: Any] ?? [:])
                return ["name": name.map { $0 as Any } ?? NSNull()]
            case "runningApp":
                let app = NSWorkspace.shared.frontmostApplication
                    ?? NSWorkspace.shared.runningApplications.first(where: { $0.localizedName != nil })
                if let app {
                    return ["pid": Int(app.processIdentifier),
                            "name": app.localizedName.map { $0 as Any } ?? NSNull()]
                }
                return ["pid": 0, "name": NSNull()]
            case "runlogNew":
                fakeNow = command["now"] as? Double ?? 1000
                let dir = (command["dir"] as? String).map { URL(fileURLWithPath: $0) }
                testLog = RunLog(directory: dir, clock: { fakeNow })
                return ["ok": true]
            case "runlogClock":
                fakeNow = command["at"] as! Double
                return ["at": fakeNow]
            case "runlogStart":
                testLog?.startRun(input: command["input"] as? String ?? "typed",
                                  chars: command["chars"] as? Int ?? 0,
                                  model: command["model"] as? String ?? "haiku",
                                  text: command["text"] as? String)
                return ["ok": true]
            case "runlogMessage":
                testLog?.messageSent(chars: command["chars"] as? Int ?? 0,
                                     text: command["text"] as? String)
                return ["ok": true]
            case "runlogModelOutput":
                testLog?.modelOutput(messageID: command["messageID"] as? String,
                                     toolCalls: command["tools"] as? Int ?? 0)
                return ["ok": true]
            case "runlogModelChanged":
                testLog?.modelChanged(command["model"] as! String)
                return ["ok": true]
            case "runlogActionStart":
                let id = testLog?.actionStart(id: command["id"] as? String,
                                              tool: command["tool"] as? String ?? "click",
                                              app: command["app"] as? String)
                return ["id": id ?? ""]
            case "runlogActionEnd":
                testLog?.actionEnd(id: command["id"] as! String,
                                   ok: command["ok"] as? Bool ?? true,
                                   errorChars: command["errorChars"] as? Int ?? 0)
                return ["ok": true]
            case "runlogInterrupt":
                testLog?.interrupt(at: command["at"] as? Double)
                return ["ok": true]
            case "runlogEnd":
                testLog?.endRun(outcome: command["outcome"] as! String,
                                ok: command["ok"] as? Bool ?? true,
                                messageChars: command["messageChars"] as? Int ?? 0,
                                message: command["message"] as? String)
                return ["ok": true]
            case "runlogFlush":
                testLog?.flush()
                return ["ok": true]
            case "runlogLatest":
                return ["file": RunLog.latestRunFile(in: logDirectory(command))?.lastPathComponent ?? NSNull()]
            case "runlogTable":
                return ["table": RunLog.lastRunTable(in: logDirectory(command))]
            case "runlogSummary":
                let dir = logDirectory(command)
                guard let file = RunLog.latestRunFile(in: dir),
                      let summary = RunLog.summarize(file: file) else {
                    return ["found": false]
                }
                let steps: [[String: Any]] = summary.steps.map { step in
                    [
                        "index": step.index, "tool": step.tool,
                        "app": step.app.map { $0 as Any } ?? NSNull(),
                        "start": step.start, "duration": step.duration,
                    ]
                }
                return [
                    "found": true, "file": summary.file, "runID": summary.runID,
                    "outcome": summary.outcome.map { $0 as Any } ?? NSNull(),
                    "total": summary.total,
                    "firstAction": summary.firstAction.map { $0 as Any } ?? NSNull(),
                    "steps": steps, "modelTime": summary.modelTime,
                    "actionTime": summary.actionTime, "roundTrips": summary.roundTrips,
                ]
            default: fatalError("unknown command")
            }
            return state()
        }

        DispatchQueue.global().async {
            while let line = readLine() {
                let command = try! JSONSerialization.jsonObject(with: Data(line.utf8)) as! [String: Any]
                DispatchQueue.main.sync {
                    let data = try! JSONSerialization.data(withJSONObject: perform(command))
                    print(String(decoding: data, as: UTF8.self))
                    fflush(stdout)
                }
            }
            DispatchQueue.main.sync {
                agent.shutdown()
                UserDefaults.standard.removeObject(forKey: "promptModel")
                exit(0)
            }
        }
        RunLoop.main.run()
    }
}

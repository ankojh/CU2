// Test host for mac/DeskAgent/PromptAgent.swift, driven by tests/desktop/test_prompt_bar.py.
// Reads one JSON command per stdin line and answers each with one JSON line. No window, no app.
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

@main
enum Harness {
    static func main() {
        signal(SIGPIPE, SIG_IGN)  // as DeskAgentHost does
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

        func state() -> [String: Any] {
            [
                "phase": "\(agent.phase)", "steps": agent.steps.map(\.text), "message": agent.message,
                "prompt": agent.prompt, "hasAccess": agent.hasAccess as Any? ?? NSNull(),
                "phases": phases, "onSteps": onSteps,
            ]
        }

        func perform(_ command: [String: Any]) -> [String: Any] {
            switch command["cmd"] as! String {
            case "prepare": agent.prepare()
            case "refreshAccess": agent.refreshAccess()
            case "run": agent.run(command["text"] as! String, context: command["context"] as? String ?? "")
            case "stop": agent.stop()
            case "new": agent.newConversation()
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
                exit(0)
            }
        }
        RunLoop.main.run()
    }
}

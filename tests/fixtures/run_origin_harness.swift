// Run-origin host, driven by tests/desktop/test_prompt_bar.py. Compiled WITHOUT
// DESKAGENT_DEV_HARNESS: that flag records every run as `test`, so only a regular
// build can show `user`, `command` and split inheritance.
// Reads one JSON command per stdin line and answers each with one JSON line. No window, no app.
import AppKit
import Foundation

private let environment = ProcessInfo.processInfo.environment

enum CuaPin { static let appPath = CommandLine.arguments[1] }
enum ApplicationSupportDirectory {
    static func ensure() throws -> URL { URL(fileURLWithPath: environment["DA_SUPPORT"]!) }
}
struct StubVerification {
    let signatureValid = true
    let releaseIdentity = true
}
enum PermissionsController { static func verifyCuaInstallation() -> StubVerification { StubVerification() } }

private final class FixedSplitPlanner: TaskSplitPlanner {
    var requests: [String: String] = ["a": "nothing a", "b": "nothing b"]
    func plan(for request: String, completion: @escaping (Result<Data, TaskSplitPlanError>) -> Void) {
        let goals: [[String: Any]] = ["a", "b"].map { id in
            ["id": id, "request": requests[id] ?? "nothing \(id)", "effect": "read",
             "targets": [["app": "App\(id.uppercased())"]], "produces": [], "needs": []]
        }
        completion(.success(try! JSONSerialization.data(withJSONObject: ["version": 1, "goals": goals])))
    }
}

private final class IdleEventSource: OwnerTakeoverEventSource {
    var onEvent: ((OwnerTakeoverEvent) -> Void)?
    var onFault: ((OwnerTakeoverSourceFault) -> Void)?
    var isRunning = false
    func start() -> Bool { isRunning = true; return true }
    func stop() { isRunning = false }
    func retryEnableOnce() -> Bool { true }
    func hasListenAccess() -> Bool { true }
    func isSecureEventInputEnabled() -> Bool { false }
}

@main
enum Harness {
    static func main() {
        signal(SIGPIPE, SIG_IGN)
        _ = DrawGuard.runIfRequested()
        UserDefaults.standard.removeObject(forKey: "promptModel")
        // Never fall through to a real Claude Code install.
        let home = environment["CFFIXED_USER_HOME"]!
        func resolved(_ path: String) -> String { (path as NSString).resolvingSymlinksInPath }
        guard resolved(NSHomeDirectory()) == resolved(home),
              PromptAgent.claudePath() == "\(NSHomeDirectory())/.local/bin/claude" else {
            FileHandle.standardError.write(Data("fake claude is not the one that would run\n".utf8))
            exit(3)
        }

        let agent = PromptAgent(gates: [PassThroughGate()])
        agent.changeSignalSource = nil
        var coordinator: TaskCoordinator?
        var parent: PromptAgent?
        var second: PromptAgent?
        let planner = FixedSplitPlanner()

        func perform(_ command: [String: Any]) -> [String: Any] {
            let text = command["text"] as? String ?? ""
            switch command["cmd"] as! String {
            case "resolve":
                let dir = URL(fileURLWithPath: command["dir"] as! String, isDirectory: true)
                let origin = RunLog.resolveOrigin(
                    base: RunLog.Origin(rawValue: command["base"] as! String)!,
                    isDevHarness: command["dev"] as? Bool ?? false,
                    environment: command["env"] as? [String: String] ?? [:],
                    supportDir: dir,
                    now: command["now"] as! Double)
                return ["origin": origin.rawValue, "devBuild": RunLog.isDevHarnessBuild]
            case "addLive": agent.addLiveMessage(text)
            case "typedOpen":
                agent.liveRequestDriver = LiveRequestDriver(
                    agent: agent, installedApps: ["Calculator"],
                    openAppAsync: { _, done in done(true) })
                agent.run(text)
            case "split":
                let coord = TaskCoordinator(maxWorkers: 2, driverSessionsProven: true)
                coord.makeOwnerTakeoverSource = { IdleEventSource() }
                if let reqs = command["requests"] as? [String: String] {
                    planner.requests = reqs
                } else {
                    planner.requests = ["a": "nothing a", "b": "nothing b"]
                }
                coord.splitPlanner = planner
                coord.splitTargetResolver = { target in
                    let app = target.app ?? ""
                    return TaskSplitTargetResolution(processKey: app, isKnown: true, writeKey: app)
                }
                coordinator = coord
                let origin = RunLog.Origin(rawValue: command["origin"] as! String)!
                parent = try! coord.createWorker(gates: [PassThroughGate()], origin: origin)
                parent!.changeSignalSource = nil
                if command["idle"] as! Bool {
                    second = try! coord.createWorker(gates: [PassThroughGate()])
                    second!.changeSignalSource = nil
                }
                coord.setFocusedWorker(parent!)
                parent!.run(text)
            case "runSecond":
                let target = second ?? coordinator?.activeWorkers().first(where: { $0 !== parent })
                target?.run(text)
            case "state": break
            default: fatalError("unknown command")
            }
            let other = second ?? coordinator?.activeWorkers().first(where: { $0 !== parent })
            return [
                "phase": "\(agent.phase)",
                "splitActive": coordinator?.activeSplitRunner?.isActive ?? false,
                "parentRunning": parent?.phase == .running,
                "secondRunning": other?.phase == .running,
                "secondPresent": other != nil,
                "secondOrigin": other?.resolveRunOrigin().rawValue as Any? ?? NSNull(),
            ]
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
                coordinator?.shutdown()
                agent.shutdown()
                UserDefaults.standard.removeObject(forKey: "promptModel")
                exit(0)
            }
        }
        RunLoop.main.run()
    }
}

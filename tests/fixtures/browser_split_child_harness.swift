// Standalone Swift test harness for mac/DeskAgent/BrowserSplitChild.swift (CU-30).
// Covers every protocol ending against cu30_fake_browser_helper.py and optionally
// runs against the real Python helper + real headless Chromium (--real-python).
import Darwin
import Foundation

// Minimal stand-ins so CommandEnvelope.swift / CloudSpendLedger.swift compile standalone.
enum ApplicationSupportDirectory {
    static func ensure() throws -> URL {
        FileManager.default.temporaryDirectory.appendingPathComponent("deskagent-browser-child-test", isDirectory: true)
    }
}

final class RunLog {
    func plannerAttempt(
        route: String, costBasis: String, timings: CloudPlannerTimings, usage: CloudPlannerUsage,
        outcome: String, attempts: Int, planningTurn: Int
    ) {}
}

enum FrontWindowGate {
    static let batchStepTools: Set<String> = ["click", "type_text", "set_value"]
    static let batchReadTools: Set<String> = ["get_window_state"]
    static func shortTool(_ name: String) -> String {
        name.components(separatedBy: "__").last ?? name
    }
}

private var failures: [String] = []
private var passed = 0

private func check(_ condition: Bool, _ msg: String) {
    if condition {
        passed += 1
    } else {
        failures.append(msg)
    }
}

private func runCase(
    python: String,
    helper: String,
    mode: String,
    goal: TaskSplitGoal,
    query: String = "widget-pro",
    stopTimeout: TimeInterval = 0.4,
    exitTimeout: TimeInterval = 2.0,
    killGrace: TimeInterval = 0.2,
    runTimeout: TimeInterval = 20.0,
    onEvent: ((BrowserSplitChild, BrowserChildEvent) -> Void)? = nil
) -> (outcomes: [TaskSplitChildOutcome], events: [BrowserChildEvent], child: BrowserSplitChild) {
    let config = BrowserChildLaunchConfig(
        executableURL: URL(fileURLWithPath: python),
        arguments: [helper, mode],
        stopTimeout: stopTimeout,
        exitTimeout: exitTimeout,
        killGrace: killGrace,
        runTimeout: runTimeout
    )
    let child = BrowserSplitChild(config: config) { _, _ in query }
    var outcomes: [TaskSplitChildOutcome] = []
    var events: [BrowserChildEvent] = []
    let done = DispatchSemaphore(value: 0)
    child.onLifecycleEvent = { ev in
        events.append(ev)
        onEvent?(child, ev)
    }
    child.start(goal: goal, requestText: query, budget: nil) { outcome in
        outcomes.append(outcome)
        done.signal()
    }
    let deadline = Date().addingTimeInterval(15.0)
    while done.wait(timeout: .now() + 0.01) == .timedOut {
        RunLoop.main.run(until: Date().addingTimeInterval(0.01))
        if Date() > deadline {
            failures.append("timeout in mode \(mode)")
            break
        }
    }
    // Pump briefly to catch any illegal second callback.
    RunLoop.main.run(until: Date().addingTimeInterval(0.05))
    return (outcomes, events, child)
}

private func makeGoal(
    id: String = "a",
    origin: String = "http://127.0.0.1:41234",
    produces: [TaskSplitFactSpec] = []
) -> TaskSplitGoal {
    TaskSplitGoal(
        id: id,
        request: "widget-pro",
        effect: .read,
        targets: [TaskSplitTarget(app: nil, origin: origin, document: nil, window: nil)],
        produces: produces,
        needs: []
    )
}

@main
enum BrowserSplitChildHarness {
    static func main() {
        let args = CommandLine.arguments
        if let realIdx = args.firstIndex(of: "--real-python"), realIdx + 1 < args.count {
            runRealIntegration(args: args)
            return
        }
        guard args.count >= 3 else {
            fputs("usage: harness <python> <fake_helper>\n", stderr)
            exit(2)
        }
        let python = args[1]
        let helper = args[2]

        // 1. Happy verified with typed fact.
        let r1 = runCase(
            python: python, helper: helper, mode: "verified",
            goal: makeGoal(produces: [TaskSplitFactSpec(name: "total", type: .shortText)])
        )
        check(r1.outcomes.count == 1, "verified called once")
        check(r1.outcomes.first?.state == .verified, "verified state")
        check(r1.outcomes.first?.verifiedFacts.first?.value == "USD 29.00", "verified fact value")
        check(r1.child.startedNs != nil && r1.child.endedNs != nil && r1.child.endedNs! >= r1.child.startedNs!, "single clock timestamps")
        check(r1.child.lastProfileClean == true, "profile clean")

        // 2. Chunked multi-byte UTF-8 line cut in the middle.
        let r2 = runCase(
            python: python, helper: helper, mode: "chunked_utf8",
            goal: makeGoal(produces: [TaskSplitFactSpec(name: "note", type: .shortText)])
        )
        check(r2.outcomes.count == 1 && r2.outcomes[0].state == .verified, "chunked_utf8 verified")
        check(r2.outcomes[0].verifiedFacts.first?.value == "café €29", "chunked_utf8 decoded")

        // 3. Stderr flood dropped without blocking.
        let r3 = runCase(python: python, helper: helper, mode: "stderr_flood", goal: makeGoal())
        check(r3.outcomes.count == 1 && r3.outcomes[0].state == .verified, "stderr_flood verified")

        // 4. Pause and resume.
        var sentPause = false
        var sentResume = false
        let r4 = runCase(
            python: python, helper: helper, mode: "pause_resume",
            goal: makeGoal(produces: [TaskSplitFactSpec(name: "total", type: .shortText)]),
            onEvent: { child, ev in
                if case .started = ev, !sentPause {
                    sentPause = true
                    child.pause()
                } else if case .paused = ev, !sentResume {
                    sentResume = true
                    child.resume()
                }
            }
        )
        check(r4.outcomes.count == 1 && r4.outcomes[0].state == .verified, "pause_resume verified")
        check(r4.events.contains(.paused), "pause event seen")

        // 5. Slow helper stopped cleanly.
        let r5 = runCase(
            python: python, helper: helper, mode: "slow_stop", goal: makeGoal(),
            onEvent: { child, ev in
                if case .started = ev { child.stop(reason: "owner_stop") }
            }
        )
        check(r5.outcomes.count == 1, "slow_stop once")
        if case .stopped = r5.outcomes[0].state { passed += 1 } else { failures.append("slow_stop state") }

        // 6. Helper ignoring SIGTERM is killed by its own handle after stopTimeout.
        var spawnedPID: pid_t?
        let r6 = runCase(
            python: python, helper: helper, mode: "ignore_stop", goal: makeGoal(),
            stopTimeout: 0.25, killGrace: 0.15,
            onEvent: { child, ev in
                if case .started = ev {
                    spawnedPID = child.helperPID
                    child.stop(reason: "force_stop")
                }
            }
        )
        check(r6.outcomes.count == 1, "ignore_stop once")
        if case .stopped = r6.outcomes[0].state { passed += 1 } else { failures.append("ignore_stop state") }
        if let pid = spawnedPID, pid > 0 {
            check(kill(pid, 0) != 0, "ignore_stop helper pid terminated")
        } else {
            failures.append("missing helperPID in ignore_stop")
        }

        // 6b. A hung helper ends by the run limit and is gone afterwards.
        var hungPID: pid_t?
        let r6b = runCase(
            python: python, helper: helper, mode: "ignore_stop", goal: makeGoal(),
            exitTimeout: 0.2, killGrace: 0.15, runTimeout: 0.5,
            onEvent: { child, ev in if case .started = ev { hungPID = child.helperPID } }
        )
        check(r6b.outcomes.count == 1, "hung once")
        check(r6b.outcomes.first?.state == .failed(code: "timeout"), "hung helper times out")
        check(hungPID.map { kill($0, 0) != 0 } == true, "hung helper gone")

        // 6c. The helper answers a stop with a verified result: still stopped.
        let r6c = runCase(
            python: python, helper: helper, mode: "verified_after_stop",
            goal: makeGoal(produces: [TaskSplitFactSpec(name: "total", type: .shortText)]),
            onEvent: { child, ev in if case .started = ev { child.stop(reason: "owner_stop") } }
        )
        check(r6c.outcomes.count == 1, "verified_after_stop once")
        check(r6c.outcomes.first?.state == .stopped(reason: "owner_stop"), "stop beats verified")
        check(r6c.outcomes.first?.verifiedFacts.isEmpty == true, "stopped part has no facts")

        // 6d. Letting go of a stopped child does not cut off the helper's cleanup.
        let marker = NSTemporaryDirectory() + "cu30-cleanup-\(UUID().uuidString)"
        var loose: BrowserSplitChild? = BrowserSplitChild(
            config: BrowserChildLaunchConfig(
                executableURL: URL(fileURLWithPath: python),
                arguments: [helper, "slow_cleanup", marker]
            )
        )
        loose?.onLifecycleEvent = { ev in
            if case .started = ev {
                loose?.stop(reason: "owner_stop")
                loose = nil
            }
        }
        loose?.start(goal: makeGoal(), requestText: "widget-pro", budget: nil) { _ in }
        let cleanupLimit = Date().addingTimeInterval(5.0)
        while !FileManager.default.fileExists(atPath: marker) && Date() < cleanupLimit {
            RunLoop.main.run(until: Date().addingTimeInterval(0.02))
        }
        check(FileManager.default.fileExists(atPath: marker), "helper finished its cleanup")
        try? FileManager.default.removeItem(atPath: marker)

        // 7. Protocol & failure endings (each exactly once, never verified).
        let failureCases: [(String, String, [TaskSplitFactSpec])] = [
            ("eof_before_finished", "helper_eof", []),
            ("crash", "helper_eof", []),
            ("invalid_json", "invalid_json", []),
            ("duplicate_key", "invalid_json", []),
            ("line_too_long", "line_too_long", []),
            ("unknown_version", "unknown_version", []),
            ("unknown_key", "unknown_key", []),
            ("wrong_goal_id", "goal_id_mismatch", []),
            ("duplicate_finished", "duplicate_finished", []),
            ("bad_fact", "invalid_facts", [TaskSplitFactSpec(name: "total", type: .number)]),
            ("missing_fact", "missing_fact", [TaskSplitFactSpec(name: "total", type: .shortText)]),
            ("unexpected_facts_on_fail", "unexpected_facts", []),
            ("bad_line_then_verified", "unknown_key", []),
        ]
        for (mode, expectedCode, produces) in failureCases {
            let res = runCase(python: python, helper: helper, mode: mode, goal: makeGoal(produces: produces))
            check(res.outcomes.count == 1, "\(mode) once")
            if case .failed(let code) = res.outcomes[0].state {
                // On crash, exit status may race EOF so accept helper_eof or helper_exited.
                let ok = (mode == "crash") ? (code == "helper_eof" || code == "helper_exited") : (code == expectedCode)
                check(ok, "\(mode) code got \(code) expected \(expectedCode)")
            } else {
                failures.append("\(mode) expected failed got \(res.outcomes[0].state)")
            }
            check(res.outcomes[0].verifiedFacts.isEmpty, "\(mode) emits zero facts")
        }

        // 8. Spawn failure.
        let badConfig = BrowserChildLaunchConfig(executableURL: URL(fileURLWithPath: "/nonexistent/deskagent-python"))
        let badChild = BrowserSplitChild(config: badConfig)
        var spawnOutcomes: [TaskSplitChildOutcome] = []
        badChild.start(goal: makeGoal(), requestText: "widget-pro", budget: nil) { spawnOutcomes.append($0) }
        check(spawnOutcomes.count == 1 && spawnOutcomes[0].state == .failed(code: "start_failed"), "spawn failure")

        // 9. Invalid origin rejected without spawning.
        let badOriginGoal = TaskSplitGoal(
            id: "a", request: "widget-pro", effect: .read,
            targets: [TaskSplitTarget(app: nil, origin: "file:///etc/passwd", document: nil, window: nil)],
            produces: [], needs: []
        )
        let badOriginChild = BrowserSplitChild(config: BrowserChildLaunchConfig(executableURL: URL(fileURLWithPath: python), arguments: [helper, "verified"]))
        var originOutcomes: [TaskSplitChildOutcome] = []
        badOriginChild.start(goal: badOriginGoal, requestText: "widget-pro", budget: nil) { originOutcomes.append($0) }
        check(originOutcomes.count == 1 && originOutcomes[0].state == .failed(code: "invalid_origin"), "invalid origin")

        let report: [String: Any] = [
            "ok": failures.isEmpty,
            "passed": passed,
            "failures": failures,
        ]
        let data = try! JSONSerialization.data(withJSONObject: report, options: [.sortedKeys])
        print(String(data: data, encoding: .utf8)!)
        exit(failures.isEmpty ? 0 : 1)
    }

    private static func runRealIntegration(args: [String]) {
        func flag(_ name: String) -> String {
            guard let idx = args.firstIndex(of: name), idx + 1 < args.count else {
                fputs("missing \(name)\n", stderr)
                exit(2)
            }
            return args[idx + 1]
        }
        let python = flag("--real-python")
        let helper = flag("--helper")
        let origin = flag("--origin")
        let shopID = flag("--shop-id")
        let config = BrowserChildLaunchConfig(
            executableURL: URL(fileURLWithPath: python),
            arguments: [helper, "--origin", origin, "--shop-id", shopID],
            stopTimeout: 2.0,
            exitTimeout: 5.0
        )
        let child = BrowserSplitChild(config: config) { _, _ in "widget-pro" }
        let goal = makeGoal(
            id: "a",
            origin: origin,
            produces: [TaskSplitFactSpec(name: "total", type: .shortText)]
        )
        var outcomes: [TaskSplitChildOutcome] = []
        let done = DispatchSemaphore(value: 0)
        child.start(goal: goal, requestText: "widget-pro", budget: nil) { outcome in
            outcomes.append(outcome)
            done.signal()
        }
        let deadline = Date().addingTimeInterval(25.0)
        while done.wait(timeout: .now() + 0.02) == .timedOut {
            RunLoop.main.run(until: Date().addingTimeInterval(0.02))
            if Date() > deadline {
                failures.append("real browser child timed out")
                break
            }
        }
        let total = outcomes.first?.verifiedFacts.first?.value ?? ""
        check(outcomes.count == 1, "real child finished once")
        check(outcomes.first?.state == .verified, "real child verified")
        check(total == "USD 29.00", "real total USD 29.00 got \(total)")
        check(child.lastProfileClean == true, "real profile clean")
        let report: [String: Any] = [
            "ok": failures.isEmpty,
            "passed": passed,
            "failures": failures,
            "real_total": total,
            "profile_clean": child.lastProfileClean ?? false,
        ]
        let data = try! JSONSerialization.data(withJSONObject: report, options: [.sortedKeys])
        print(String(data: data, encoding: .utf8)!)
        exit(failures.isEmpty ? 0 : 1)
    }
}

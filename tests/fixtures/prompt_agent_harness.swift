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

final class FakeWindowRaiser: WindowRaising {
    private(set) var brings: [[String: Any]] = []
    private(set) var listCalls: [[String: Any]] = []
    var windowList: () -> [FrontWindowInfo] = { [] }
    var bringHandler: ((Int, Int) -> Bool)?

    func bringToFront(pid: Int, windowID: Int, completion: @escaping (Bool) -> Void) {
        brings.append(["pid": pid, "window_id": windowID])
        completion(bringHandler?(pid, windowID) ?? false)
    }

    func listWindows(pid: Int?, completion: @escaping ([FrontWindowInfo]) -> Void) {
        var call: [String: Any] = [:]
        if let pid { call["pid"] = pid }
        listCalls.append(call)
        let list = windowList()
        completion(pid.map { target in list.filter { Int($0.pid) == target } } ?? list)
    }
}

final class FakePanelKeyboard: PanelKeyboardState {
    var hasKeyboard: Bool
    var lastKey: TimeInterval?
    let releaseOnHandBack: Bool
    private(set) var handBacks = 0

    init(hasKeyboard: Bool, lastKey: TimeInterval?, releaseOnHandBack: Bool) {
        self.hasKeyboard = hasKeyboard
        self.lastKey = lastKey
        self.releaseOnHandBack = releaseOnHandBack
    }

    func secondsSinceLastKey() -> TimeInterval? { lastKey }

    func handBackKeyboard() {
        handBacks += 1
        if releaseOnHandBack { hasKeyboard = false }
    }
}

final class FakePanelMouseShield: PanelMouseShield {
    var panelFrameInScreenPoints: CGRect
    var isPanelVisible: Bool
    private(set) var ignoresMouseEvents = false
    private(set) var pointerActionActive = false
    private(set) var ignoresHistory: [Bool] = []
    private(set) var pointerHistory: [Bool] = []

    init(frame: CGRect, isPanelVisible: Bool = true) {
        self.panelFrameInScreenPoints = frame
        self.isPanelVisible = isPanelVisible
    }

    func setIgnoresMouseEvents(_ ignores: Bool) {
        ignoresMouseEvents = ignores
        ignoresHistory.append(ignores)
    }

    func setPointerActionActive(_ active: Bool) {
        pointerActionActive = active
        pointerHistory.append(active)
    }

    func snapshot() -> [String: Any] {
        [
            "frame": [
                "x": panelFrameInScreenPoints.origin.x, "y": panelFrameInScreenPoints.origin.y,
                "width": panelFrameInScreenPoints.size.width,
                "height": panelFrameInScreenPoints.size.height,
            ],
            "visible": isPanelVisible,
            "ignoresMouseEvents": ignoresMouseEvents,
            "pointerActionActive": pointerActionActive,
            "ignoresHistory": ignoresHistory,
            "pointerHistory": pointerHistory,
        ]
    }
}

private func fixtureInt(_ value: Any?) -> Int? {
    if let number = value as? NSNumber { return number.intValue }
    if let value = value as? Int { return value }
    if let text = value as? String { return Int(text) }
    return nil
}

private func fixtureDouble(_ value: Any?) -> Double? {
    if let number = value as? NSNumber { return number.doubleValue }
    if let value = value as? Double { return value }
    if let value = value as? Int { return Double(value) }
    return nil
}

private func fixtureWindow(_ raw: [String: Any]) -> FrontWindowInfo? {
    guard let wid = fixtureInt(raw["window_id"]), let pid = fixtureInt(raw["pid"]) else {
        return nil
    }
    return FrontWindowInfo(
        windowID: wid, pid: pid_t(pid), layer: fixtureInt(raw["layer"]) ?? 0,
        bounds: CGRect(x: fixtureDouble(raw["x"]) ?? 0, y: fixtureDouble(raw["y"]) ?? 0,
                       width: fixtureDouble(raw["width"]) ?? 0,
                       height: fixtureDouble(raw["height"]) ?? 0),
        isOnScreen: (raw["is_on_screen"] as? Bool) ?? true,
        ownerName: raw["owner"] as? String, title: raw["title"] as? String,
        zIndex: fixtureInt(raw["z_index"]))
}

private func fixtureRect(_ raw: [String: Any]) -> CGRect? {
    guard let width = fixtureDouble(raw["width"]), let height = fixtureDouble(raw["height"]) else {
        return nil
    }
    return CGRect(x: fixtureDouble(raw["x"]) ?? 0, y: fixtureDouble(raw["y"]) ?? 0,
                  width: width, height: height)
}

private func fixtureSize(_ raw: [String: Any]) -> CGSize? {
    guard let width = fixtureDouble(raw["width"] ?? raw["w"]),
          let height = fixtureDouble(raw["height"] ?? raw["h"]) else { return nil }
    return CGSize(width: width, height: height)
}

private func fixturePoint(_ raw: [String: Any]) -> CGPoint? {
    guard let x = fixtureDouble(raw["x"]), let y = fixtureDouble(raw["y"]) else { return nil }
    return CGPoint(x: x, y: y)
}

private func fixturePlacementInput(_ raw: [String: Any]) -> PanelPlacementInput? {
    guard let rawDisplays = raw["displays"] as? [[String: Any]] else { return nil }
    var displays: [PanelDisplay] = []
    for item in rawDisplays {
        guard let frame = (item["frame"] as? [String: Any]).flatMap(fixtureRect),
              let visible = (item["visibleFrame"] as? [String: Any]).flatMap(fixtureRect) else {
            return nil
        }
        displays.append(PanelDisplay(frame: frame, visibleFrame: visible,
                                     scale: fixtureDouble(item["scale"]) ?? 1))
    }
    guard let panelSize = (raw["panelSize"] as? [String: Any]).flatMap(fixtureSize) else { return nil }
    let collapsedSize = (raw["collapsedSize"] as? [String: Any]).flatMap(fixtureSize)
        ?? CGSize(width: 50, height: 46)
    return PanelPlacementInput(
        displays: displays,
        targetWindow: (raw["targetWindow"] as? [String: Any]).flatMap(fixtureRect),
        panelSize: panelSize,
        collapsedSize: collapsedSize,
        currentFrame: (raw["currentFrame"] as? [String: Any]).flatMap(fixtureRect),
        isCollapsed: (raw["isCollapsed"] as? Bool) ?? false,
        isHovered: (raw["isHovered"] as? Bool) ?? false,
        isHoverExpanded: (raw["isHoverExpanded"] as? Bool) ?? false,
        pointer: (raw["pointer"] as? [String: Any]).flatMap(fixturePoint),
        ownerTyping: (raw["ownerTyping"] as? Bool) ?? false,
        lastMoveAt: fixtureDouble(raw["lastMoveAt"]),
        now: fixtureDouble(raw["now"]) ?? 0,
        dragOverride: (raw["dragOverride"] as? Bool) ?? false,
        holdExpanded: (raw["holdExpanded"] as? Bool) ?? false)
}

private func fixturePlanJSON(_ plan: PanelPlacementPlan) -> [String: Any] {
    let frame: Any = plan.frame.map { rect in
        [
            "x": rect.origin.x, "y": rect.origin.y,
            "width": rect.size.width, "height": rect.size.height,
        ] as [String: Any]
    } ?? NSNull()
    return [
        "frame": frame,
        "collapsed": plan.collapsed,
        "side": plan.side.map { $0.rawValue as Any } ?? NSNull(),
        "displayIndex": plan.displayIndex.map { $0 as Any } ?? NSNull(),
    ]
}

private func fixtureApp(_ raw: [String: Any]) -> FrontRunningApp? {
    guard let pid = fixtureInt(raw["pid"]) else { return nil }
    return FrontRunningApp(pid: pid_t(pid), name: raw["name"] as? String ?? "",
                           bundleID: raw["bundle"] as? String)
}

private func fixtureWindowJSON(_ window: FrontWindowInfo) -> [String: Any] {
    return [
        "window_id": window.windowID, "pid": Int(window.pid), "layer": window.layer,
        "x": window.bounds.origin.x, "y": window.bounds.origin.y,
        "width": window.bounds.width, "height": window.bounds.height,
        "is_on_screen": window.isOnScreen,
        "owner": window.ownerName.map { $0 as Any } ?? NSNull(),
        "title": window.title.map { $0 as Any } ?? NSNull(),
    ]
}

/// Fake window world for a real FrontWindowGate: no real windows, no driver.
final class FakeFrontWorld {
    let gate: FrontWindowGate
    let raiser = FakeWindowRaiser()
    var frontPid: pid_t
    var windows: [FrontWindowInfo]
    var screens: [CGRect]
    var runningApps: [FrontRunningApp]
    var panel: FakePanelKeyboard?
    let raiseBehavior: String

    init(frontPid: pid_t, windows: [FrontWindowInfo], screens: [CGRect],
         runningApps: [FrontRunningApp], panel: FakePanelKeyboard?, bringLimit: TimeInterval?,
         raiseBehavior: String = "none") {
        self.frontPid = frontPid
        self.windows = windows
        self.screens = screens
        self.runningApps = runningApps
        self.panel = panel
        self.raiseBehavior = raiseBehavior
        let gate = FrontWindowGate()
        self.gate = gate
        raiser.windowList = { [weak self] in self?.windows ?? [] }
        raiser.bringHandler = { [weak self] pid, windowID in
            guard let self, self.raiseBehavior != "none" else { return false }
            guard let index = self.windows.firstIndex(where: {
                $0.pid == pid_t(pid) && $0.windowID == windowID
            }) else { return false }
            let window = self.windows.remove(at: index)
            // "front" puts the target first; "sheet" models a sheet staying above it.
            let position = self.raiseBehavior == "sheet" ? min(1, self.windows.count) : 0
            self.windows.insert(window, at: position)
            return true
        }
        if let bringLimit { gate.bringLimit = bringLimit }
        gate.frontmostPid = { [weak self] in self?.frontPid }
        gate.windows = { [weak self] in self?.windows ?? [] }
        gate.allWindows = { [weak self] in self?.windows ?? [] }
        gate.screens = { [weak self] in self?.screens ?? [] }
        gate.runningApps = { [weak self] in self?.runningApps ?? [] }
        gate.raiser = raiser
        gate.panel = { [weak self] in self?.panel }
        gate.isPaused = { false }
        gate.onPause = {}
        gate.appNameForPid = { [weak self] pid in
            self?.runningApps.first(where: { $0.pid == pid })?.name
        }
    }

    func snapshot() -> [String: Any] {
        return [
            "frontPid": Int(frontPid),
            "windows": windows.map(fixtureWindowJSON),
            "brings": raiser.brings,
            "listCalls": raiser.listCalls,
            "handBacks": panel?.handBacks ?? 0,
            "panelHasKeyboard": panel?.hasKeyboard ?? false,
        ]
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

        // Existing behaviour tests use their own ConfiguredGate specs or pass everything
        // through; window-gate tests install a FrontWindowGate with fakes.
        let agent = PromptAgent(gates: [PassThroughGate()])
        var phases: [String] = []
        var onSteps: [String] = []
        agent.onPhaseChanged = { phases.append("\($0)") }
        agent.onStep = { onSteps.append($0) }
        var fakeNow = 1000.0
        var testLog: RunLog?
        var frontWorld: FakeFrontWorld?
        var panelShield: FakePanelMouseShield?
        var clickGate: PanelClickGate?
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
            case "frontGate":
                let windows = (command["windows"] as? [[String: Any]] ?? [])
                    .compactMap(fixtureWindow)
                let screens = (command["screens"] as? [[String: Any]] ?? [])
                    .compactMap(fixtureRect)
                let apps = (command["runningApps"] as? [[String: Any]] ?? [])
                    .compactMap(fixtureApp)
                let panel = (command["panel"] as? [String: Any]).map { spec in
                    FakePanelKeyboard(
                        hasKeyboard: (spec["hasKeyboard"] as? Bool) ?? false,
                        lastKey: fixtureDouble(spec["lastKey"]),
                        releaseOnHandBack: (spec["releaseOnHandBack"] as? Bool) ?? false)
                }
                let world = FakeFrontWorld(
                    frontPid: pid_t(fixtureInt(command["frontPid"]) ?? 0),
                    windows: windows, screens: screens, runningApps: apps, panel: panel,
                    bringLimit: fixtureDouble(command["bringLimit"]),
                    raiseBehavior: command["raise"] as? String ?? "none")
                frontWorld = world
                world.gate.onInterruptBatch = { [weak agent] in agent?.batchWasInterrupted() }
                world.gate.log = Mirror(reflecting: agent).children
                    .first(where: { $0.label == "log" })?.value as? RunLog
                let shieldField = command["panelShield"] as? [String: Any]
                let shieldFrame = shieldField.flatMap(fixtureRect)
                panelShield = shieldFrame.map {
                    FakePanelMouseShield(
                        frame: $0,
                        isPanelVisible: (shieldField?["visible"] as? Bool) ?? true)
                }
                let click = PanelClickGate()
                click.panel = { panelShield }
                click.windows = { [weak world] in world?.windows ?? [] }
                click.allWindows = { [weak world] in world?.windows ?? [] }
                if let limit = fixtureDouble(command["clickIgnoreTimeLimit"]) {
                    click.ignoreTimeLimit = limit
                }
                let afterSpecs = command["afterGate"] as? [[String: Any]] ?? []
                let afterGates: [ActionGate] = afterSpecs.map { spec in
                    ConfiguredGate(spec: spec) { _, _, _ in }
                }
                agent.gates = [world.gate, click] + afterGates
                clickGate = click
                return ["ok": true]
            case "frontSwap":
                guard let world = frontWorld else { return ["ok": false] }
                if let raw = command["windows"] as? [[String: Any]] {
                    world.windows = raw.compactMap(fixtureWindow)
                }
                if let pid = fixtureInt(command["frontPid"]) {
                    world.frontPid = pid_t(pid)
                }
                return ["ok": true]
            case "frontSnapshot":
                guard let world = frontWorld else { return ["ok": false] }
                let input = command["input"] as? [String: Any] ?? [:]
                let response = command["response"] as? [String: Any]
                world.gate.postToolUse(
                    tool: "get_window_state", toolUseID: nil,
                    input: input,
                    response: response,
                    completion: {})
                clickGate?.postToolUse(
                    tool: "get_window_state", toolUseID: nil,
                    input: input,
                    response: response,
                    completion: {})
                return ["ok": true]
            case "frontState":
                return frontWorld?.snapshot() ?? [:]
            case "panelState":
                var out = panelShield?.snapshot() ?? [:]
                out["installed"] = clickGate != nil
                out["clickActiveCount"] = clickGate?.activeCount ?? 0
                out["clickIgnoringMouse"] = clickGate?.isIgnoringMouse ?? false
                return out
            case "placement":
                guard let rawInput = command["input"] as? [String: Any],
                      let input = fixturePlacementInput(rawInput) else {
                    return ["ok": false, "error": "bad placement input"]
                }
                return ["ok": true, "plan": fixturePlanJSON(PanelPlacement.plan(input))]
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

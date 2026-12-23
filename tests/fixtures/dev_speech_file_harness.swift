// Dev-only test host for mac/DeskAgent/DevSpeechFile.swift.
// Compile with -D DESKAGENT_DEV_HARNESS and the stubs below; no microphone,
// no speech recognizer and no window are touched.
import CoreGraphics
import Foundation

struct FrontWindowInfo {
    let windowID: Int
    let pid: pid_t
    let bounds: CGRect
    let layer: Int
    let ownerName: String?
    static var world: [(window: Int, pid: Int, ownerName: String?)] = []
    static var identities: [pid_t: (name: String?, bundleID: String?)] = [:]
    static var appBundles: [String: String] = [:]
    static var bundleNames: [String: String] = [:]
    static func list(optionOnScreenOnly: Bool) -> [FrontWindowInfo] {
        world.map {
            FrontWindowInfo(
                windowID: $0.window,
                pid: pid_t($0.pid),
                bounds: .zero,
                layer: 0,
                ownerName: $0.ownerName
            )
        }
    }
}

enum SpeechInput {
    static var localeIdentifier: String { "en-US" }
    static func contextWords() -> [String] { ["Notes"] }
}

final class OnDeviceSpeechInput {
    static var micStarts = 0
    static var transcribeCalls = 0
    static var stopCalls = 0
    static var lastPath = ""
    static var lastLocale = ""
    static var feedClock: TimeInterval = 1000.0
    var onEvent: ((SpeechEvent) -> Void)?
    var onFileClock: ((TimeInterval) -> Void)?

    func start() { Self.micStarts += 1 }
    func stop() { Self.stopCalls += 1 }

    func transcribe(file: URL, locale: String, context: [String]) async throws {
        Self.transcribeCalls += 1
        Self.lastPath = file.path
        Self.lastLocale = locale
        onFileClock?(Self.feedClock)
        onEvent?(.started)
        onEvent?(.partial(text: "hel", start: 0.0, end: 0.5))
        onEvent?(.final(text: "hello world", start: 0.0, end: 1.0))
        onEvent?(.ended(reason: .stopped))
    }
}

final class PromptAgent {
    static let readOnlyTools: Set<String> = [
        "list_windows", "list_apps", "get_window_state", "get_desktop_state", "get_browser_state",
        "list_sessions", "get_session", "get_cursor_position", "get_screen_size", "get_config",
        "check_permissions", "get_recording_state", "get_agent_cursor_state", "health_report",
        "get_guide",
    ]
    enum Phase: CustomStringConvertible {
        case idle, done
        var description: String { self == .idle ? "idle" : "done" }
    }
    var phase: Phase = .done
    var message = ""
    var gates: [ActionGate] = [PassThroughGate(), PassThroughGate()]
    var onDevToolEvent: (([String: Any]) -> Void)?
    var newConversationCount = 0
    var stopCount = 0
    var prepareCount = 0
    var events: [[String: Any]] = []

    private func record(_ name: String) {
        events.append(["name": name, "at": ProcessInfo.processInfo.systemUptime])
    }
    func newConversation() {
        newConversationCount += 1
        record("newConversation")
    }
    func prepare(_ completion: @escaping () -> Void) {
        prepareCount += 1
        record("prepare")
        completion()
    }
    func stop() {
        stopCount += 1
        record("stop")
    }
}

final class PanelVoice {
    var startCount = 0
    var stopCount = 0
    var events: [[String: Any]] = []

    private func record(_ name: String) {
        events.append(["name": name, "at": ProcessInfo.processInfo.systemUptime])
    }
    func startListening() {
        startCount += 1
        record("startListening")
    }
    func stopListening() {
        stopCount += 1
        record("stopListening")
    }
}

private func number(_ value: Any?, _ fallback: Double = 0) -> Double {
    (value as? NSNumber)?.doubleValue ?? fallback
}

private func describe(_ event: SpeechEvent) -> String {
    switch event {
    case .started: return "started"
    case .partial(let text, let start, let end): return "partial:\(text):\(start):\(end)"
    case .final(let text, let start, let end): return "final:\(text):\(start):\(end)"
    case .level(let level): return "level:\(level)"
    case .ended(let reason): return "ended:\(reason.rawValue)"
    }
}

private func readEvents(_ url: URL?) -> [[String: Any]] {
    guard let url, let text = try? String(contentsOf: url, encoding: .utf8) else { return [] }
    return text.split(whereSeparator: \.isNewline).compactMap { line in
        guard let data = line.data(using: .utf8) else { return nil }
        return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
    }
}

final class Harness {
    private var source: DevSpeechFile?
    private var agent: PromptAgent?
    private var voice: PanelVoice?
    private var eventsURL: URL?
    private var forwarded: [String] = []

    private func attach(_ file: DevSpeechFile, events: URL) {
        source = file
        eventsURL = events
        forwarded = []
        file.onEvent = { [weak self] event in self?.forwarded.append(describe(event)) }
    }

    private func snapshot() -> [String: Any] {
        [
            "ok": true,
            "sourceListening": source?.isListening ?? false,
            "forwarded": forwarded,
            "events": readEvents(eventsURL),
            "eventsPath": eventsURL?.path ?? "",
            "stub": [
                "micStarts": OnDeviceSpeechInput.micStarts,
                "transcribeCalls": OnDeviceSpeechInput.transcribeCalls,
                "stopCalls": OnDeviceSpeechInput.stopCalls,
                "lastPath": OnDeviceSpeechInput.lastPath,
                "lastLocale": OnDeviceSpeechInput.lastLocale,
            ],
            "agent": [
                "newConversationCount": agent?.newConversationCount ?? 0,
                "stopCount": agent?.stopCount ?? 0,
                "prepareCount": agent?.prepareCount ?? 0,
                "gateCount": agent?.gates.count ?? 0,
                "devToolHooked": agent?.onDevToolEvent != nil,
                "events": agent?.events ?? [],
            ],
            "voice": [
                "startCount": voice?.startCount ?? 0,
                "stopCount": voice?.stopCount ?? 0,
                "events": voice?.events ?? [],
            ],
        ]
    }

    private func perform(_ command: [String: Any]) -> [String: Any] {
        switch command["cmd"] as? String {
        case "requested":
            return ["ok": true, "requested": DevSpeechFile.requested() != nil]
        case "bounds":
            let url = URL(fileURLWithPath: command["audio"] as! String)
            do {
                let bounds = try DevSpeechFile.voicedBounds(url)
                return [
                    "ok": true, "first": bounds.first, "last": bounds.last, "duration": bounds.duration,
                ]
            } catch {
                return ["ok": false, "error": error.localizedDescription]
            }
        case "start":
            let audio = URL(fileURLWithPath: command["audio"] as! String)
            let events = URL(fileURLWithPath: command["events"] as! String)
            if let clock = command["feedClock"] { OnDeviceSpeechInput.feedClock = number(clock) }
            OnDeviceSpeechInput.micStarts = 0
            OnDeviceSpeechInput.transcribeCalls = 0
            OnDeviceSpeechInput.stopCalls = 0
            OnDeviceSpeechInput.lastPath = ""
            let file = DevSpeechFile(audio: audio, control: nil, events: events)
            attach(file, events: events)
            file.start()
            return ["ok": true]
        case "startRequested":
            guard let file = DevSpeechFile.requested() else {
                return ["ok": true, "requested": false]
            }
            let events = URL(fileURLWithPath: command["events"] as? String ?? "/dev/null")
            OnDeviceSpeechInput.micStarts = 0
            OnDeviceSpeechInput.transcribeCalls = 0
            attach(file, events: events)
            file.start()
            return ["ok": true, "requested": true]
        case "install":
            let audio = URL(fileURLWithPath: command["audio"] as! String)
            let control = URL(fileURLWithPath: command["control"] as! String)
            let events = URL(fileURLWithPath: command["events"] as! String)
            let stubAgent = PromptAgent()
            let stubVoice = PanelVoice()
            agent = stubAgent
            voice = stubVoice
            let file = DevSpeechFile(audio: audio, control: control, events: events)
            attach(file, events: events)
            file.install(agent: stubAgent, voice: stubVoice)
            return snapshot()
        case "state":
            return snapshot()
        case "setWorld":
            let rows = command["windows"] as? [[String: Any]] ?? []
            FrontWindowInfo.world = rows.compactMap { row in
                guard let window = (row["window"] as? NSNumber)?.intValue,
                      let pid = (row["pid"] as? NSNumber)?.intValue else { return nil }
                return (window: window, pid: pid, ownerName: row["ownerName"] as? String)
            }
            if let ids = command["identities"] as? [String: [String: String]] {
                var parsed: [pid_t: (name: String?, bundleID: String?)] = [:]
                for (key, value) in ids {
                    if let pid = Int32(key) {
                        parsed[pid] = (name: value["name"], bundleID: value["bundleID"])
                    }
                }
                FrontWindowInfo.identities = parsed
            }
            if let bundles = command["appBundles"] as? [String: String] {
                FrontWindowInfo.appBundles = Dictionary(
                    uniqueKeysWithValues: bundles.map { ($0.key.lowercased(), $0.value.lowercased()) }
                )
            }
            if let names = command["bundleNames"] as? [String: String] {
                FrontWindowInfo.bundleNames = Dictionary(
                    uniqueKeysWithValues: names.map { ($0.key.lowercased(), $0.value.lowercased()) }
                )
            }
            DevOwnedWindowGate.appIdentityLookup = { pid in
                FrontWindowInfo.identities[pid] ?? (nil, nil)
            }
            DevOwnedWindowGate.bundleLookupForAppName = { name in
                FrontWindowInfo.appBundles[name.lowercased()]
            }
            DevOwnedWindowGate.nameLookupForBundleID = { bundleID in
                FrontWindowInfo.bundleNames[bundleID.lowercased()]
            }
            return ["ok": true]
        case "devEvent":
            if let row = command["row"] as? [String: Any] { agent?.onDevToolEvent?(row) }
            return snapshot()
        case "gateCheck":
            guard let agent else { return ["ok": false, "error": "no agent"] }
            let index = (command["index"] as? NSNumber)?.intValue ?? 0
            guard agent.gates.indices.contains(index) else {
                return ["ok": false, "error": "no gate at index \(index)"]
            }
            let tool = command["tool"] as? String ?? ""
            let arguments = command["arguments"] as? [String: Any] ?? [:]
            var answer: GateDecision?
            try? agent.gates[index].check(
                tool: tool, arguments: arguments,
                state: ActionState(stopped: false, toolUseID: nil, startedAt: 0)
            ) { decision in answer = decision }
            guard let answer else { return ["ok": false, "error": "gate did not answer"] }
            let decision: [String: Any]
            switch answer {
            case .allow: decision = ["kind": "allow"]
            case .allowWithChanges: decision = ["kind": "allowWithChanges"]
            case .wait(let seconds): decision = ["kind": "wait", "seconds": seconds]
            case .deny(let reason): decision = ["kind": "deny", "reason": reason]
            case .denyWithCode(let reason, let code):
                decision = ["kind": "denyWithCode", "reason": reason, "code": code]
            }
            return ["ok": true, "decision": decision]
        default:
            return ["ok": false, "error": "unknown command"]
        }
    }

    func run() {
        DispatchQueue.global().async {
            while let line = readLine() {
                guard let data = line.data(using: .utf8),
                      let command = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
                    print("{\"ok\":false,\"error\":\"bad command\"}")
                    fflush(stdout)
                    continue
                }
                DispatchQueue.main.sync {
                    let reply = self.perform(command)
                    let encoded = try! JSONSerialization.data(withJSONObject: reply, options: [.sortedKeys])
                    print(String(decoding: encoded, as: UTF8.self))
                    fflush(stdout)
                }
            }
            exit(0)
        }
        RunLoop.main.run()
    }
}

@main
struct DevSpeechFileHarness {
    static func main() {
        Harness().run()
    }
}

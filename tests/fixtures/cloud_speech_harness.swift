// Standalone Swift test harness for CU-19 cloud speech.
// Compiles WITHOUT `import Speech` to prove cloud and typed-only paths
// never link or touch Apple's on-device Speech framework.
import Foundation

// Minimal stubs only for symbols owned by unrelated host files so the real
// CloudSpendLedger, CommandEnvelope, CloudPlanner, LiveRequest, and all
// CloudSpeech* production files compile together unchanged.
enum ApplicationSupportDirectory {
    static func ensure() throws -> URL {
        FileManager.default.temporaryDirectory.appendingPathComponent("deskagent-cloud-speech-test", isDirectory: true)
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

// MARK: - Fakes (socket, mic, on-device spy)

private final class FakeSocket: CloudSpeechSocket {
    var onOpen: (() -> Void)?
    var onMessage: ((Data) -> Void)?
    var onClose: ((Int?, Bool) -> Void)?
    var onError: ((String) -> Void)?
    let request: URLRequest
    let allowedHost: String
    private(set) var openCalls = 0
    private(set) var closeCalls = 0
    private(set) var sentTexts: [String] = []

    init(request: URLRequest, allowedHost: String) {
        self.request = request
        self.allowedHost = allowedHost
    }

    func open() { openCalls += 1 }
    func send(data: Data) {
        sentTexts.append(String(decoding: data, as: UTF8.self))
    }
    func close(code: Int) {
        _ = code
        closeCalls += 1
    }
    func emitOpen() { onOpen?() }
    func emitMessage(_ data: Data) { onMessage?(data) }
    func emitClose(code: Int?, clean: Bool) { onClose?(code, clean) }
    func emitError(_ code: String) { onError?(code) }
}

private final class FakeSocketFactory: CloudSpeechSocketFactory {
    private(set) var created: [FakeSocket] = []
    func makeSocket(request: URLRequest, allowedHost: String) -> CloudSpeechSocket? {
        let sock = FakeSocket(request: request, allowedHost: allowedHost)
        created.append(sock)
        return sock
    }
}

private final class FakeMic: CloudSpeechMic {
    var onPCM: ((Data, Float) -> Void)?
    var onDeviceLost: (() -> Void)?
    var onDenied: (() -> Void)?
    var onFailed: (() -> Void)?
    private(set) var startCalls = 0
    private(set) var stopCalls = 0
    private(set) var lastSampleRateHz: Int?

    func start(sampleRateHz: Int) {
        startCalls += 1
        lastSampleRateHz = sampleRateHz
    }
    func stop() { stopCalls += 1 }
    func emitPCM(bytes: Int, energy: Float) {
        onPCM?(Data(repeating: 0x01, count: bytes), energy)
    }
}

private final class SpyOnDeviceSource: SpeechSource {
    var isListening = false
    var onEvent: ((SpeechEvent) -> Void)?
    func start() { isListening = true; onEvent?(.started) }
    func stop() { isListening = false; onEvent?(.ended(reason: .stopped)) }
}

// MARK: - Encoders (NSJSONSerialization-safe values only)

private func encodeCloudEvent(_ event: CloudSpeechEvent) -> [String: Any] {
    switch event {
    case .sessionReady:
        return ["type": "sessionReady"]
    case .speechStarted(let audioMs):
        return ["type": "speechStarted", "audioMs": audioMs]
    case .partial(let text, let itemID, let startMs, let endMs):
        return ["type": "partial", "text": text, "itemID": itemID, "startMs": startMs, "endMs": endMs]
    case .final(let text, let itemID, let startMs, let endMs):
        return ["type": "final", "text": text, "itemID": itemID, "startMs": startMs, "endMs": endMs]
    case .speechEnded(let audioMs):
        return ["type": "speechEnded", "audioMs": audioMs]
    case .usage(let u):
        return [
            "type": "usage",
            "provider": u.provider.rawValue,
            "known": u.known,
            "costMicroUSD": u.costMicroUSD.map { $0 as Any } ?? NSNull(),
            "inputAudioTokens": u.inputAudioTokens,
            "outputTextTokens": u.outputTextTokens,
        ]
    case .error(let code, let retryable):
        return ["type": "error", "code": code, "retryable": retryable]
    case .closed(let code, let clean):
        return ["type": "closed", "code": code.map { $0 as Any } ?? NSNull(), "clean": clean]
    }
}

private func encodeSpeechEvent(_ event: SpeechEvent) -> [String: Any] {
    switch event {
    case .started: return ["type": "started"]
    case .partial(let text, let start, let end):
        return ["type": "partial", "text": text, "start": start, "end": end]
    case .final(let text, let start, let end):
        return ["type": "final", "text": text, "start": start, "end": end]
    case .level(let v): return ["type": "level", "value": Double(v)]
    case .ended(let r): return ["type": "ended", "reason": r.rawValue]
    }
}

private func encodeCommand(_ command: LiveRequest.Command) -> [String: Any] {
    switch command {
    case .warm: return ["type": "warm"]
    case .inspectFront: return ["type": "inspectFront"]
    case .openApp(let app): return ["type": "openApp", "app": app]
    case .send(let text): return ["type": "send", "text": text]
    case .interrupt: return ["type": "interrupt"]
    case .stop: return ["type": "stop"]
    case .speaking(let on): return ["type": "speaking", "on": on]
    case .dropped: return ["type": "dropped"]
    }
}

// MARK: - Command Dispatch

private func perform(_ cmd: [String: Any]) -> [String: Any] {
    switch cmd["cmd"] as? String ?? "" {
    case "parseFixture":
        guard let providerRaw = cmd["provider"] as? String,
              let provider = CloudSpeechProvider(rawValue: providerRaw),
              let rawItems = cmd["messages"] as? [String] else {
            return ["ok": false, "error": "bad_args"]
        }
        let adapter = CloudSpeechAdapterFactory.make(for: provider)
        var events: [[String: Any]] = []
        for raw in rawItems {
            let data = Data(raw.utf8)
            for ev in adapter.parseServerMessage(data) {
                events.append(encodeCloudEvent(ev))
            }
        }
        return [
            "ok": true,
            "events": events,
            "droppedOutputCount": adapter.droppedOutputCount,
        ]

    case "connectRequest":
        guard let providerRaw = cmd["provider"] as? String,
              let provider = CloudSpeechProvider(rawValue: providerRaw),
              let apiKey = cmd["apiKey"] as? String else {
            return ["ok": false, "error": "bad_args"]
        }
        let adapter = CloudSpeechAdapterFactory.make(for: provider)
        guard let req = adapter.makeConnectRequest(apiKey: apiKey), let url = req.url else {
            return ["ok": true, "valid": false]
        }
        return [
            "ok": true,
            "valid": true,
            "scheme": url.scheme ?? "",
            "host": url.host ?? "",
            "query": url.query.map { $0 as Any } ?? NSNull(),
            "headerKeys": Array((req.allHTTPHeaderFields ?? [:]).keys).sorted(),
            "urlContainsKey": url.absoluteString.contains(apiKey),
        ]

    case "factoryCheck":
        guard let modeRaw = cmd["mode"] as? String,
              let mode = SpeechInputMode(rawValue: modeRaw) else {
            return ["ok": false, "error": "bad_mode"]
        }
        var onDeviceCalls = 0
        var cloudCalls = 0
        let source = SpeechModeFactory.make(
            mode: mode,
            onDeviceFactory: { onDeviceCalls += 1; return SpyOnDeviceSource() },
            cloudFactory: { cloudCalls += 1; return TypedOnlySpeechSource() }
        )
        _ = source
        return ["ok": true, "onDeviceCalls": onDeviceCalls, "cloudCalls": cloudCalls]

    case "consentCheck":
        let suiteName = "deskagent.test.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suiteName)!
        defer { defaults.removePersistentDomain(forName: suiteName) }
        let initialMode = CloudSpeechSettings.mode(in: defaults).rawValue
        let initialOpenAI = CloudSpeechSettings.hasConsent(for: .openai, in: defaults)
        CloudSpeechSettings.grantConsent(for: .openai, in: defaults)
        let afterGrantOpenAI = CloudSpeechSettings.hasConsent(for: .openai, in: defaults)
        let afterGrantGemini = CloudSpeechSettings.hasConsent(for: .gemini, in: defaults)
        CloudSpeechSettings.setProvider(.gemini, in: defaults)
        let afterSwitchOpenAI = CloudSpeechSettings.hasConsent(for: .openai, in: defaults)
        let afterSwitchGemini = CloudSpeechSettings.hasConsent(for: .gemini, in: defaults)
        CloudSpeechSettings.grantConsent(for: .gemini, in: defaults)
        CloudSpeechSettings.setMode(.onDevice, in: defaults)
        let afterOffGemini = CloudSpeechSettings.hasConsent(for: .gemini, in: defaults)
        defaults.set("corrupt_mode", forKey: CloudSpeechSettings.modeKey)
        let malformedMode = CloudSpeechSettings.mode(in: defaults).rawValue
        return [
            "ok": true,
            "initialMode": initialMode,
            "initialOpenAI": initialOpenAI,
            "afterGrantOpenAI": afterGrantOpenAI,
            "afterGrantGemini": afterGrantGemini,
            "afterSwitchOpenAI": afterSwitchOpenAI,
            "afterSwitchGemini": afterSwitchGemini,
            "afterOffGemini": afterOffGemini,
            "malformedMode": malformedMode,
        ]

    case "pricing":
        let vectors = cmd["vectors"] as? [[String: Any]] ?? []
        var results: [[String: Any]] = []
        for v in vectors {
            guard let providerRaw = v["provider"] as? String,
                  let provider = CloudSpeechProvider(rawValue: providerRaw) else {
                continue
            }
            let cost = CloudSpeechPricing.computeCostMicroUSD(
                provider: provider,
                audioInputSeconds: (v["audio_input_seconds"] as? NSNumber)?.doubleValue ?? 0,
                inputAudioTokens: (v["input_audio_tokens"] as? NSNumber)?.intValue ?? 0,
                inputTextTokens: (v["input_text_tokens"] as? NSNumber)?.intValue ?? 0,
                outputAudioTokens: (v["output_audio_tokens"] as? NSNumber)?.intValue ?? 0,
                outputTextTokens: (v["output_text_tokens"] as? NSNumber)?.intValue ?? 0,
                thinkingTokens: (v["thinking_tokens"] as? NSNumber)?.intValue ?? 0
            )
            let resv = CloudSpeechPricing.worstCaseReservationMicroUSD(
                provider: provider,
                durationSeconds: (v["duration_seconds"] as? NSNumber)?.intValue ?? 60
            )
            results.append([
                "cost_micro_usd": cost.map { $0 as Any } ?? NSNull(),
                "reservation_micro_usd": resv.map { $0 as Any } ?? NSNull(),
            ])
        }
        return [
            "ok": true,
            "pricing_date": CloudSpeechPricing.pricingDate,
            "openai_model": CloudSpeechPricing.openAIModel,
            "gemini_model": CloudSpeechPricing.geminiModel,
            "results": results,
        ]

    case "runScenario":
        return runScenario(cmd)

    case "livePartials":
        let prepareOnly = (cmd["prepareOnly"] as? Bool) ?? false
        let apps = (cmd["apps"] as? [String]) ?? ["Notes", "Mail"]
        let steps = (cmd["steps"] as? [[String: Any]]) ?? []
        var now: TimeInterval = 0
        var req = LiveRequest(installedApps: apps, now: { now })
        req.partialsPrepareOnly = prepareOnly
        var out: [[[String: Any]]] = []
        for step in steps {
            now = (step["t"] as? NSNumber)?.doubleValue ?? now
            switch step["op"] as? String ?? "" {
            case "started":
                out.append(req.receive(.started).map(encodeCommand))
            case "partial":
                let text = step["text"] as? String ?? ""
                let s = (step["start"] as? NSNumber)?.doubleValue ?? 0
                let e = (step["end"] as? NSNumber)?.doubleValue ?? 0.5
                out.append(req.receive(.partial(text: text, start: s, end: e)).map(encodeCommand))
            case "final":
                let text = step["text"] as? String ?? ""
                let s = (step["start"] as? NSNumber)?.doubleValue ?? 0
                let e = (step["end"] as? NSNumber)?.doubleValue ?? 0.5
                out.append(req.receive(.final(text: text, start: s, end: e)).map(encodeCommand))
            case "tick":
                out.append(req.tick().map(encodeCommand))
            case "cancel":
                req.cancelUtterance()
                out.append([])
            default:
                out.append([])
            }
        }
        return ["ok": true, "steps": out]

    default:
        return ["ok": false, "error": "unknown_cmd"]
    }
}

private func runScenario(_ cmd: [String: Any]) -> [String: Any] {
    let providerRaw = (cmd["provider"] as? String) ?? "openai"
    guard let provider = CloudSpeechProvider(rawValue: providerRaw) else {
        return ["ok": false, "error": "bad_provider"]
    }
    let consented = (cmd["consented"] as? Bool) ?? true
    let apiKey = cmd["apiKey"] as? String
    let runCap = (cmd["runCapMicroUSD"] as? NSNumber)?.intValue ?? 50_000
    let dailyCap = (cmd["dailyCapMicroUSD"] as? NSNumber)?.intValue ?? 500_000
    // Like the app, each listening session gets its own run unless a test inspects one.
    let runID: String? = (cmd["ownRuns"] as? Bool) == true ? nil : "speech-test-run"
    var now: TimeInterval = 100.0

    let limits = CloudSpendLimits(runCapMicroUSD: runCap, dailyCapMicroUSD: dailyCap)
    let ledger = CloudSpendLedger(limits: limits, clock: { now })
    let sockets = FakeSocketFactory()
    let mic = FakeMic()
    var speechEvents: [[String: Any]] = []
    var states: [String] = []
    var statuses: [String] = []
    var logs: [[String: Any]] = []

    let source = CloudSpeechSource(
        provider: provider,
        socketFactory: sockets,
        mic: mic,
        credentialProvider: { apiKey },
        consentChecker: { consented },
        ledger: ledger,
        runID: runID,
        isScreenLocked: { false },
        clock: { now }
    )
    // The same consumer as in the app: what it returns is what DeskAgent would do.
    var live = LiveRequest(installedApps: ["Notes", "Mail", "Calendar", "Safari"], now: { now })
    live.partialsPrepareOnly = true
    var commands: [[String: Any]] = []
    source.onEvent = { event in
        speechEvents.append(encodeSpeechEvent(event))
        commands += live.receive(event).map(encodeCommand)
    }
    source.onState = { states.append($0.rawValue) }
    source.onStatus = { if let s = $0 { statuses.append(s) } }
    source.onLog = { logs.append($0.dictionary()) }

    let ops = (cmd["ops"] as? [[String: Any]]) ?? []
    for op in ops {
        switch op["op"] as? String ?? "" {
        case "start":
            source.start()
        case "stop":
            source.stop()
        case "advance":
            now += (op["seconds"] as? NSNumber)?.doubleValue ?? 0
            commands += live.tick().map(encodeCommand)
        case "checkTimeouts":
            source.checkTimeouts()
        case "socketOpen":
            sockets.created.last?.emitOpen()
        case "socketMessage":
            if let text = op["json"] as? String {
                sockets.created.last?.emitMessage(Data(text.utf8))
            }
        case "socketError":
            sockets.created.last?.emitError((op["code"] as? String) ?? "socket_error")
        case "socketClose":
            sockets.created.last?.emitClose(
                code: (op["code"] as? NSNumber)?.intValue,
                clean: (op["clean"] as? Bool) ?? false
            )
        case "micPCM":
            let bytes = (op["bytes"] as? NSNumber)?.intValue ?? 3_200
            let energy = Float((op["energy"] as? NSNumber)?.doubleValue ?? 0.05)
            mic.emitPCM(bytes: bytes, energy: energy)
        case "micDeviceLost":
            mic.onDeviceLost?()
        default:
            break
        }
    }

    let slotsWhileOpen = ledger.callsInFlight
    let snap = ledger.snapshot(runID: runID)
    let control = (sockets.created.first?.sentTexts ?? []).filter {
        !$0.contains("input_audio_buffer.append") && !$0.contains("audio\\/pcm;rate") && !$0.contains("audio/pcm;rate")
    }
    return [
        "ok": true,
        "socketCount": sockets.created.count,
        "micStartCalls": mic.startCalls,
        "micStopCalls": mic.stopCalls,
        "isListening": source.isListening,
        "state": source.state.rawValue,
        "states": states,
        "statuses": statuses,
        "events": speechEvents,
        "commands": commands,
        "controlMessages": control,
        "callsInFlight": slotsWhileOpen,
        "logs": logs,
        "bufferedBytes": source.currentBufferedBytes,
        "failureCount": source.currentFailureCount,
        "sentSocketMessages": sockets.created.first?.sentTexts.count ?? 0,
        "ledger": [
            "run_actual_micro_usd": snap.runActualMicroUSD,
            "run_unknown_micro_usd": snap.runUnknownMicroUSD,
            "run_committed_micro_usd": snap.runCommittedMicroUSD,
            "day_committed_micro_usd": snap.dayCommittedMicroUSD,
            "open_reservation_count": snap.openReservationCount,
        ],
    ]
}

@main
enum CloudSpeechHarness {
    static func main() {
        while let line = readLine() {
            guard let data = line.data(using: .utf8),
                  let cmd = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
                continue
            }
            let reply = perform(cmd)
            let out = try! JSONSerialization.data(withJSONObject: reply, options: [.sortedKeys])
            print(String(decoding: out, as: UTF8.self))
            fflush(stdout)
        }
    }
}

// Test host for mac/DeskAgent/LocalSpeechInput.swift, driven by tests/desktop/test_local_speech.py.
// Runs one named scenario and prints one JSON object. A fake microphone and a fake model:
// no audio hardware, no download, no window. Times are simulated from the audio itself.
import AVFoundation
import Foundation

// Stubs for names the cloud files mention; nothing here uses them.
enum ApplicationSupportDirectory {
    static func ensure() throws -> URL { FileManager.default.temporaryDirectory }
}
final class RunLog {
    func plannerAttempt(
        route: String, costBasis: String, timings: CloudPlannerTimings, usage: CloudPlannerUsage,
        outcome: String, attempts: Int, planningTurn: Int
    ) {}
}
enum FrontWindowGate {
    static let batchStepTools: Set<String> = []
    static let batchReadTools: Set<String> = []
    static func shortTool(_ name: String) -> String { name }
}

private final class FakeMic: CloudSpeechMic {
    var onPCM: ((Data, Float) -> Void)?
    var onDeviceLost: (() -> Void)?
    var onDenied: (() -> Void)?
    var onFailed: (() -> Void)?
    var starts = 0, stops = 0
    func start(sampleRateHz: Int) { starts += 1 }
    func stop() { stops += 1 }
    /// 50 ms of sound at this level.
    func say(_ level: Float) {
        let samples = [Int16](repeating: Int16(level * 32767), count: 800)
        onPCM?(samples.withUnsafeBytes { Data($0) }, level)
    }
}
/// Returns the scripted texts in order, and the length of audio it was given.
private final class FakeModel: LocalTranscribing, @unchecked Sendable {
    private let lock = NSLock()
    private var script: [String]
    private(set) var seconds: [Double] = []
    var delay = 0.0
    var fails = false
    init(_ script: [String]) { self.script = script }
    func beginUtterance() async {}
    func transcribe(_ samples: [Float]) async throws -> String {
        if delay > 0 { try await Task.sleep(for: .seconds(delay)) }
        if fails { throw CocoaError(.featureUnsupported) }
        return lock.withLock {
            seconds.append(Double(samples.count) / 16_000)
            return script.count > 1 ? script.removeFirst() : script.first ?? ""
        }
    }
}
private final class FakeFallback: SpeechSource {
    var isListening = false
    var onEvent: ((SpeechEvent) -> Void)?
    var starts = 0
    func start() { starts += 1; isListening = true; onEvent?(.started); onEvent?(.final(text: "from apple", start: 0, end: 1)) }
    func stop() { isListening = false; onEvent?(.ended(reason: .stopped)) }
}
private func drain(_ seconds: Double = 0.03) { RunLoop.main.run(until: Date().addingTimeInterval(seconds)) }

private func reads(_ levels: [(Float, Double)]) -> [[String: Any]] {
    var tracker = LocalUtteranceTracker()
    var out: [[String: Any]] = [], clock = 0.0
    for (level, seconds) in levels {
        for _ in 0..<Int((seconds / 0.05).rounded()) {
            clock += 0.05
            if let read = tracker.add([Float](repeating: level, count: 800), level: level) {
                out.append(["at": clock, "start": read.start, "end": read.end, "final": read.final,
                            "audio": Double(read.audio.count) / 16_000])
            }
        }
    }
    return out
}

@main struct Main {
    static func main() {
        let name = CommandLine.arguments[1]
        var result: [String: Any] = [:]
        if name == "fillers" {
            result["texts"] = CommandLine.arguments.dropFirst(2).map { LocalSpeechInput.withoutFillers($0) }
        } else if name.hasPrefix("track:") {
            let levels = name.dropFirst(6).split(separator: ",").map { part -> (Float, Double) in
                let pair = part.split(separator: "x"); return (Float(pair[0])!, Double(pair[1])!)
            }
            result["reads"] = reads(levels)
        } else {
            let mic = FakeMic(), fallback = FakeFallback()
            let model = FakeModel(name == "stop_word" ? ["Stop.", "Stop.", "Open Notes."] : ["open", "open notes", "Open Notes."])
            var locked = false
            let source = LocalSpeechInput(transcriber: { name == "fallback" ? nil : model }, mic: mic,
                                          isScreenLocked: { locked }, fallback: { fallback })
            var events: [[String: Any]] = []
            source.onEvent = { event in
                switch event {
                case .started: events.append(["type": "started"])
                case let .partial(text, start, end): events.append(["type": "partial", "text": text, "start": start, "end": end])
                case let .final(text, start, end): events.append(["type": "final", "text": text, "start": start, "end": end])
                case .ended(let reason): events.append(["type": "ended", "reason": reason.rawValue])
                case .level: break
                }
            }
            func play(_ level: Float, _ seconds: Double) {
                for _ in 0..<Int((seconds / 0.05).rounded()) { mic.say(level); drain(0.005) }
                drain()
            }
            switch name {
            case "fallback": source.start(); source.stop()
            case "locked": locked = true; source.start()
            case "denied": source.start(); mic.onDenied?()
            case "model_fails": model.fails = true; source.start(); play(0, 0.5); play(0.1, 0.6)
            case "utterance", "stop_word":
                source.start(); play(0, 0.5); play(0.1, name == "stop_word" ? 0.25 : 0.8); play(0, 0.5)
                if name == "stop_word" { play(0.1, 0.5); play(0, 0.5) }
                source.stop()
            case "stop_early":
                source.start(); play(0, 0.5); play(0.1, 0.25); source.stop()
            case "slow_model":
                // Two utterances end while the first read still runs: neither may be lost.
                model.delay = 0.3; source.start()
                for _ in 0..<2 { for _ in 0..<12 { mic.say(0.1) }; for _ in 0..<30 { mic.say(0) } }
                drain(1.6); source.stop()
            case "device_change":
                source.start(); mic.onDeviceLost?(); drain(0.3)
                result["startsAfterOne"] = mic.starts
                for _ in 0..<6 { mic.onDeviceLost?() }
            default: fatalError("unknown scenario")
            }
            result["events"] = events
            result["micStarts"] = mic.starts; result["micStops"] = mic.stops
            result["fallbackStarts"] = fallback.starts; result["listening"] = source.isListening
            result["heardSeconds"] = model.seconds
        }
        let data = try! JSONSerialization.data(withJSONObject: result, options: [.sortedKeys])
        print(String(data: data, encoding: .utf8)!)
    }
}

#if DESKAGENT_DEV_HARNESS
import AppKit
import ApplicationServices
import AVFoundation
import Foundation

/// Dev builds only. No call to OnDeviceSpeechInput.start or AVAudioEngine:
/// the recognizer receives paced file buffers through its existing file path.
final class DevSpeechFile: SpeechSource {
    var onEvent: ((SpeechEvent) -> Void)?
    private(set) var isListening = false
    private var audio: URL
    private var recognition: Task<Void, Never>?
    private var stopRecognition: (() -> Void)?
    private var controlTimer: Timer?
    private let control: URL?
    private let events: URL
    private var identifier = "initial"
    private var lastPhase = ""
    private var generation = 0
    private var pendingStart: DispatchWorkItem?

    static func option(_ name: String) -> String? {
        let args = CommandLine.arguments
        guard let index = args.firstIndex(of: name), args.indices.contains(index + 1) else { return nil }
        return args[index + 1]
    }
    static func requested() -> DevSpeechFile? {
        guard CommandLine.arguments.contains("--speak-file") else { return nil }
        // Invalid input fails inside this source, never falls back to the mic.
        return DevSpeechFile(audio: URL(fileURLWithPath: option("--speak-file") ?? "/"),
            control: option("--speech-control").map { URL(fileURLWithPath: $0) },
            events: URL(fileURLWithPath: option("--speech-events") ?? NSTemporaryDirectory() + "desk-speech-\(getpid()).jsonl"))
    }
    init(audio: URL, control: URL?, events: URL) {
        self.audio = audio; self.control = control; self.events = events
    }
    deinit { controlTimer?.invalidate(); pendingStart?.cancel(); recognition?.cancel() }
    func record(_ data: [String: Any]) {
        var row = data; row["id"] = identifier; row["at"] = ProcessInfo.processInfo.systemUptime
        guard let encoded = try? JSONSerialization.data(withJSONObject: row, options: [.sortedKeys]) else { return }
        if !FileManager.default.fileExists(atPath: events.path) { FileManager.default.createFile(atPath: events.path, contents: nil) }
        guard let handle = try? FileHandle(forWritingTo: events) else { return }
        defer { try? handle.close() }
        do { try handle.seekToEnd(); try handle.write(contentsOf: encoded + Data([10])) } catch { }
    }
    /// Voiced sample bounds, not recognition-result timestamps. Silent files fail.
    static func voicedBounds(_ url: URL) throws -> (first: Double, last: Double, duration: Double) {
        let file = try AVAudioFile(forReading: url)
        guard let buffer = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: 4096),
              file.processingFormat.commonFormat == .pcmFormatFloat32 else { throw CocoaError(.fileReadCorruptFile) }
        var first: Int64?, last: Int64?
        while file.framePosition < file.length {
            let offset = file.framePosition
            try file.read(into: buffer)
            guard let channels = buffer.floatChannelData else { throw CocoaError(.fileReadCorruptFile) }
            for frame in 0..<Int(buffer.frameLength) {
                let voiced = (0..<Int(buffer.format.channelCount)).contains { abs(channels[$0][frame * buffer.stride]) >= 0.008 }
                if voiced { if first == nil { first = offset + Int64(frame) }; last = offset + Int64(frame) }
            }
        }
        guard let first, let last else { throw CocoaError(.fileReadCorruptFile) }
        let rate = file.processingFormat.sampleRate
        return (Double(first) / rate, Double(last + 1) / rate, Double(file.length) / rate)
    }
    func start() {
        guard !isListening else { return }
        guard #available(macOS 26, *) else { onEvent?(.ended(reason: .unavailable)); return }
        isListening = true; generation += 1
        let current = generation, file = audio
        recognition = Task { @MainActor [weak self] in
            guard let self else { return }
            do {
                let bounds = try Self.voicedBounds(file)
                let source = OnDeviceSpeechInput()
                self.stopRecognition = { source.stop() }
                source.onEvent = { [weak self] event in
                    guard let self, self.generation == current else { return }
                    switch event {
                    case .partial(let text, let start, let end), .final(let text, let start, let end):
                        self.record(["event": "transcript", "text": text, "audio_start": start, "audio_end": end])
                    case .ended(let reason): self.isListening = false; self.record(["event": "ended", "reason": reason.rawValue])
                    default: break
                    }
                    self.onEvent?(event)
                }
                source.onFileClock = { [weak self] clock in
                    self?.record(["event": "audio", "path": file.path, "feed_start": clock,
                        "speech_start": clock + bounds.first, "speech_end": clock + bounds.last, "duration": bounds.duration])
                }
                try await source.transcribe(file: file, locale: SpeechInput.localeIdentifier, context: SpeechInput.contextWords())
                self.stopRecognition = nil
            } catch {
                guard self.generation == current else { return }
                self.isListening = false; self.record(["event": "failed", "error": error.localizedDescription])
                self.onEvent?(.ended(reason: .failed))
            }
        }
    }
    func stop() {
        generation += 1; pendingStart?.cancel(); pendingStart = nil
        recognition?.cancel(); recognition = nil
        stopRecognition?(); stopRecognition = nil
        let active = isListening; isListening = false
        if active { onEvent?(.ended(reason: .stopped)) }
    }
    /// Atomic control file: {"id":"02", "audio":"/absolute/02.aiff"}.
    /// Owner/test runner resets its own fixture before writing the next command.
    func install(agent: PromptAgent, voice: PanelVoice) {
        if let owned = Self.option("--speech-owned-windows") {
            let allow = Set(owned.split(separator: ",").compactMap { Int($0) })
            let safety = DevOwnedWindowGate(allowed: allow)
            agent.gates.insert(safety, at: min(1, agent.gates.count))
            record(["event": "owned_windows", "allowed": Array(allow)])
        }
        agent.onDevToolEvent = { [weak self] row in self?.record(row) }
        let launch = { [weak self, weak agent, weak voice] in
            guard let self, let agent, let voice else { return }
            agent.newConversation()
            agent.prepare {
                let item = DispatchWorkItem { [weak voice] in voice?.startListening() }
                self.pendingStart = item
                DispatchQueue.main.asyncAfter(deadline: .now() + 1, execute: item)
            }
        }
        controlTimer = Timer.scheduledTimer(withTimeInterval: 0.25, repeats: true) { [weak self, weak agent, weak voice] _ in
            guard let self, let agent, let voice else { return }
            let phase = String(describing: agent.phase)
            if phase != self.lastPhase {
                self.lastPhase = phase; self.record(["event": "phase", "phase": phase, "message": agent.message])
            }
            guard let control = self.control, let data = try? Data(contentsOf: control),
                  let row = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
                  let id = row["id"] as? String, id != self.identifier else { return }
            if row["stop"] as? Bool == true {
                voice.stopListening(); agent.stop(); self.stop(); self.identifier = id
                self.record(["event": "stopped"])
                if row["quit"] as? Bool == true { NSApplication.shared.terminate(nil) }
                return
            }
            guard let audio = row["audio"] as? String, audio.hasPrefix("/") else { return }
            voice.stopListening(); agent.stop(); self.identifier = id; self.audio = URL(fileURLWithPath: audio)
            self.record(["event": "reset"]); launch()
        }
        record(["event": "ready", "events": events.path, "ax_self_trusted": AXIsProcessTrusted(),
                "pid": Int(getpid()), "bundle_id": Bundle.main.bundleIdentifier ?? "", "executable": Bundle.main.executablePath ?? ""])
        launch()
    }
}
/// Benchmark guard: only windows explicitly made by the runner may be edited.
/// Reads and app activation remain available; missing mutation targets fail closed.
private final class DevOwnedWindowGate: ActionGate {
    let allowed: Set<Int>
    private let preexisting: Set<Int>
    private let ownedPIDs: Set<Int>
    init(allowed: Set<Int>) {
        self.allowed = allowed
        let windows = FrontWindowInfo.list(optionOnScreenOnly: false)
        preexisting = Set(windows.map(\.windowID))
        ownedPIDs = Set(windows.filter { allowed.contains($0.windowID) }.map { Int($0.pid) })
    }
    private func owns(_ window: Int) -> Bool {
        if allowed.contains(window) { return true }
        // The runner stops on physical owner input. Only newly created windows
        // of an explicitly owned app may join the fixture, never old windows.
        guard !preexisting.contains(window), let info = FrontWindowInfo.list(optionOnScreenOnly: false).first(where: { $0.windowID == window }) else { return false }
        return ownedPIDs.contains(Int(info.pid))
    }
    func check(tool: String, arguments: [String: Any], state: ActionState,
               completion: @escaping (GateDecision) -> Void) {
        let tool = tool.components(separatedBy: "__").last ?? tool
        if PromptAgent.readOnlyTools.contains(tool) || ["launch_app", "bring_to_front"].contains(tool) { completion(.allow); return }
        if tool == "run_steps" {
            guard let steps = arguments["steps"] as? [[String: Any]], !steps.isEmpty else {
                completion(.deny("The benchmark could not resolve this batch's owned window.")); return
            }
            for step in steps {
                if step.keys.allSatisfy({ ["wait_for", "expect", "timeout_ms"].contains($0) }) { continue }
                var effective = arguments; effective.removeValue(forKey: "steps")
                if let nested = (step["args"] ?? step["arguments"]) as? [String: Any] { effective.merge(nested) { _, new in new } }
                else if step["tool"] != nil || step["action"] != nil { effective.merge(step) { _, new in new } }
                else {
                    let nested = step.filter { !["wait_for", "expect", "timeout_ms"].contains($0.key) }
                    guard nested.count == 1, let args = nested.first?.value as? [String: Any] else {
                        completion(.deny("The benchmark could not resolve this batch's owned window.")); return
                    }
                    effective.merge(args) { _, new in new }
                }
                guard let target = (effective["window_id"] as? NSNumber)?.intValue, owns(target) else {
                    completion(.deny("Batch step targets a window outside the owned fixture.")); return
                }
            }
            completion(.allow); return
        }
        guard let window = (arguments["window_id"] as? NSNumber)?.intValue, owns(window) else {
            completion(.deny("This benchmark may only change owned fixture window_id(s) \(allowed.sorted()). Read that window and include its window_id; do not edit any other window.")); return
        }
        if tool == "run_script" { completion(.deny("Scripts cannot be checked against the benchmark window.")); return }
        completion(.allow)
    }
}
#endif

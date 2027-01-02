import AppKit
import AVFoundation
import CoreMedia
import Speech

enum SpeechInput {
    static var isSupported: Bool { if #available(macOS 26, *) { return true }; return false }
    /// Read-only: never prompts; reports DeskAgent's own microphone authorization.
    static func microphoneAuthorizationStatus() -> String {
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized: return "authorized"
        case .denied: return "denied"
        case .notDetermined: return "not_determined"
        case .restricted: return "restricted"
        @unknown default: return "unknown"
        }
    }
    /// Set at launch: wraps Apple's recogniser with the local model.
    static var makeLocal: ((_ fallback: @escaping () -> SpeechSource) -> SpeechSource)?
    static func make() -> SpeechSource {
        guard isSupported, let makeLocal else { return makeApple() }
        return makeLocal { makeApple() }
    }
    static func makeApple() -> SpeechSource {
        if #available(macOS 26, *) { return OnDeviceSpeechInput() }
        return UnavailableSpeechInput()
    }
    static var localeIdentifier: String {
        get { UserDefaults.standard.string(forKey: "speechLocale") ?? Locale.current.identifier }
        set { UserDefaults.standard.set(newValue, forKey: "speechLocale") }
    }
    /// Read locally only; these hints never enter the run log or a remote service.
    static func contextWords() -> [String] {
        let running = NSWorkspace.shared.runningApplications.compactMap(\.localizedName)
        let folders = ["/Applications", "/System/Applications", NSHomeDirectory() + "/Applications"]
        let installed = folders.flatMap { (try? FileManager.default.contentsOfDirectory(atPath: $0)) ?? [] }
            .filter { $0.hasSuffix(".app") }.map { String($0.dropLast(4)) }
        let pid = NSWorkspace.shared.frontmostApplication?.processIdentifier
        let windows = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] ?? []
        let title = windows.first { ($0[kCGWindowOwnerPID as String] as? Int32) == pid }?[kCGWindowName as String] as? String
        return Array(Set(running + installed + [title].compactMap { $0 })).sorted()
    }
}
private final class UnavailableSpeechInput: SpeechSource {
    var isListening = false
    var onEvent: ((SpeechEvent) -> Void)?
    func start() { onEvent?(.ended(reason: .unavailable)) }
    func stop() {}
}

/// AVAudioConverter fallback is needed on 26: Apple's AnalyzerInputConverter arrived in 27.
@available(macOS 26, *)
final class SpeechPCMConverter {
    private let format: AVAudioFormat
    private var converter: AVAudioConverter?
    private var sourceFormat: AVAudioFormat?
    init(format: AVAudioFormat) { self.format = format }
    func convert(_ buffer: AVAudioPCMBuffer) throws -> [AnalyzerInput] {
        // The version check keeps this building with the macOS 26 SDK, which lacks the type.
        #if canImport(Speech, _version: 3600)
        if #available(macOS 27, *) {
            if native == nil { native = AnalyzerInputConverter(analyzerFormat: format) }
            return try (native as! AnalyzerInputConverter).convert(buffer, at: nil)
        }
        #endif
        if buffer.format == format { return [AnalyzerInput(buffer: buffer)] }
        if sourceFormat != buffer.format {
            converter = AVAudioConverter(from: buffer.format, to: format)
            sourceFormat = buffer.format
        }
        guard let converter else { throw SpeechFailure.format }
        let capacity = AVAudioFrameCount(ceil(Double(buffer.frameLength) * format.sampleRate / buffer.format.sampleRate) + 32)
        guard let output = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: capacity) else { throw SpeechFailure.format }
        var supplied = false
        var error: NSError?
        converter.convert(to: output, error: &error) { _, status in
            if supplied { status.pointee = .noDataNow; return nil }
            supplied = true; status.pointee = .haveData; return buffer
        }
        if let error { throw error }
        return output.frameLength > 0 ? [AnalyzerInput(buffer: output)] : []
    }
    private var native: AnyObject?
    func flush() throws -> [AnalyzerInput] {
        #if canImport(Speech, _version: 3600)
        if #available(macOS 27, *), let native = native as? AnalyzerInputConverter { return try native.flush() }
        #endif
        guard let converter, let output = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 4096) else { return [] }
        var error: NSError?
        converter.convert(to: output, error: &error) { _, status in status.pointee = .endOfStream; return nil }
        if let error { throw error }
        return output.frameLength > 0 ? [AnalyzerInput(buffer: output)] : []
    }
}
private enum SpeechFailure: Error { case format, unsupported }

// Mutable state is confined to the main thread by SpeechSource's contract.
// Sendable notification/tap closures only enqueue work back onto that thread.
@available(macOS 26, *)
final class OnDeviceSpeechInput: SpeechSource, SpeechStatusSource, @unchecked Sendable {
    private(set) var isListening = false
    var onEvent: ((SpeechEvent) -> Void)?
    var onStatus: ((String?) -> Void)?
    private var engine: AVAudioEngine?
    #if DESKAGENT_DEV_HARNESS
    private var stoppedCheckEngine: AVAudioEngine?
    func captureCheckState() -> [String: Any] {
        let active = engine ?? stoppedCheckEngine
        var running: UInt32 = 0
        var size = UInt32(MemoryLayout<UInt32>.size)
        let result = active?.inputNode.audioUnit.map {
            AudioUnitGetProperty($0, kAudioOutputUnitProperty_IsRunning, kAudioUnitScope_Global, 0, &running, &size)
        }
        return ["engine_running": active?.isRunning ?? false, "tap_installed": tapInstalled,
                "audio_unit_running": result == noErr ? (running != 0) as Any : NSNull()]
    }
    #endif
    private var tapInstalled = false
    private var analyzer: SpeechAnalyzer?
    private var continuation: AsyncStream<AnalyzerInput>.Continuation?
    private var captureContinuation: AsyncStream<AVAudioPCMBuffer>.Continuation?
    private var task: Task<Void, Never>?
    private var resultTask: Task<Void, Never>?
    private var generation = UUID()
    private var deviceObserver: NSObjectProtocol?
    private var readyNotice: Task<Void, Never>?
    private var activityGate = SpeechActivityGate()
    private var lastVoiceTime = 0.0
    private var audioTime = 0.0
    private var finalizedTime = 0.0
    private var finalizing = false
    private var finalizeTask: Task<Void, Never>?
    private var finalizeTimeout: Task<Void, Never>?
    private var finalizeID = UUID()
    private var deviceChangeWork: DispatchWorkItem?
    private var captureFormat: AVAudioFormat?

    func start() {
        guard task == nil else { return }
        let session = CGSessionCopyCurrentDictionary() as? [String: Any]
        guard session?["CGSSessionScreenIsLocked"] as? Bool != true else {
            onEvent?(.ended(reason: .locked)); return
        }
        generation = UUID()
        let id = generation
        task = Task { @MainActor [weak self] in
            guard let self else { return }
            let permission: Bool
            switch AVCaptureDevice.authorizationStatus(for: .audio) {
            case .authorized: permission = true
            case .notDetermined: permission = await AVCaptureDevice.requestAccess(for: .audio)
            default: permission = false
            }
            guard self.generation == id, !Task.isCancelled else { return }
            guard permission else { self.finish(.denied); return }
            do { try await self.run(id: id, file: nil, locale: SpeechInput.localeIdentifier, context: SpeechInput.contextWords()) }
            catch { if self.generation == id { self.finish(.failed) } }
        }
    }
    func stop() { finish(.stopped) }
    private func finish(_ reason: SpeechEndReason) {
        generation = UUID()
        finalizeTask?.cancel(); finalizeTask = nil
        finalizeTimeout?.cancel(); finalizeTimeout = nil
        deviceChangeWork?.cancel(); deviceChangeWork = nil
        #if DESKAGENT_DEV_HARNESS
        if let engine { stoppedCheckEngine = engine }
        #endif
        // Tear hardware down before emitting ended or waiting on analyzer work.
        engine?.stop()
        if tapInstalled { engine?.inputNode.removeTap(onBus: 0); tapInstalled = false }
        engine = nil
        if let deviceObserver { NotificationCenter.default.removeObserver(deviceObserver) }
        deviceObserver = nil
        captureContinuation?.finish(); captureContinuation = nil
        continuation?.finish(); continuation = nil
        readyNotice?.cancel(); readyNotice = nil
        resultTask?.cancel(); resultTask = nil
        task?.cancel(); task = nil
        if let analyzer { Task { await analyzer.cancelAndFinishNow() } }
        analyzer = nil
        isListening = false
        onStatus?(nil)
        onEvent?(.ended(reason: reason))
    }
    /// CLI uses precisely the same preparation, conversion, pause finalization and results path.
    #if DESKAGENT_DEV_HARNESS
    var onFileClock: ((TimeInterval) -> Void)?
    #endif
    func transcribe(file: URL, locale: String, context: [String]) async throws {
        generation = UUID()
        try await run(id: generation, file: file, locale: locale, context: context)
    }
    @MainActor private func run(id: UUID, file: URL?, locale: String, context: [String]) async throws {
        readyNotice = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .milliseconds(150))
            if !Task.isCancelled, self?.generation == id { self?.onStatus?("Getting speech ready…") }
        }
        let supported = await SpeechTranscriber.supportedLocale(equivalentTo: Locale(identifier: locale))
        guard generation == id, !Task.isCancelled else { return }
        guard let locale = supported else { finish(.unavailable); throw SpeechFailure.unsupported }
        let transcriber = SpeechTranscriber(locale: locale, transcriptionOptions: [],
            reportingOptions: [.volatileResults, .fastResults], attributeOptions: [.audioTimeRange])
        // status may say supported even when assets are installed. Always ask.
        if let request = try await AssetInventory.assetInstallationRequest(supporting: [transcriber]) {
            try await request.downloadAndInstall()
        }
        guard generation == id, !Task.isCancelled else { return }
        guard let format = await SpeechAnalyzer.bestAvailableAudioFormat(compatibleWith: [transcriber]) else { throw SpeechFailure.format }
        guard generation == id, !Task.isCancelled else { return }
        let converter = SpeechPCMConverter(format: format)
        let analyzer = SpeechAnalyzer(modules: [transcriber], options: .init(priority: .userInitiated, modelRetention: .processLifetime))
        self.analyzer = analyzer
        let hints = AnalysisContext()
        hints.contextualStrings[.general] = context
        try await analyzer.setContext(hints)
        try await analyzer.prepareToAnalyze(in: format)
        guard generation == id, !Task.isCancelled else { return }
        let (inputs, continuation) = AsyncStream<AnalyzerInput>.makeStream()
        self.continuation = continuation
        resultTask = Task { @MainActor [weak self] in
            do {
                for try await result in transcriber.results {
                    guard let self, self.generation == id, !Task.isCancelled else { return }
                    let text = String(result.text.characters)
                    let start = result.range.start.seconds, end = result.range.end.seconds
                    self.onEvent?(result.isFinal ? .final(text: text, start: start, end: end) : .partial(text: text, start: start, end: end))
                }
            } catch { if let self, self.generation == id, !Task.isCancelled { self.finish(.failed) } }
        }
        try await analyzer.start(inputSequence: inputs)
        guard generation == id, !Task.isCancelled else { return }
        activityGate = SpeechActivityGate()
        audioTime = 0; lastVoiceTime = 0; finalizedTime = 0; finalizing = false
        readyNotice?.cancel(); readyNotice = nil; onStatus?(nil)
        if let file {
            isListening = true; onEvent?(.started)
            let audio = try AVAudioFile(forReading: file)
            let start = ProcessInfo.processInfo.systemUptime
            #if DESKAGENT_DEV_HARNESS
            onFileClock?(start)
            #endif
            let count = AVAudioFrameCount(audio.processingFormat.sampleRate * 0.05)
            while audio.framePosition < audio.length {
                try Task.checkCancellation()
                guard let buffer = AVAudioPCMBuffer(pcmFormat: audio.processingFormat, frameCapacity: count) else { throw SpeechFailure.format }
                try audio.read(into: buffer, frameCount: count)
                try feed(buffer, converter: converter, analyzer: analyzer, id: id)
                let wait = audioTime - (ProcessInfo.processInfo.systemUptime - start)
                if wait > 0 { try await Task.sleep(for: .seconds(wait)) }
            }
            for input in try converter.flush() { continuation.yield(input) }
            continuation.finish()
            try await analyzer.finalizeAndFinishThroughEndOfInput()
            await resultTask?.value
            isListening = false; self.analyzer = nil; onEvent?(.ended(reason: .stopped))
        } else {
            let engine = AVAudioEngine()
            self.engine = engine
            let input = engine.inputNode
            let hardware = input.outputFormat(forBus: 0)
            guard hardware.sampleRate > 0, hardware.channelCount > 0 else { throw SpeechFailure.format }
            let (buffers, capture) = AsyncStream<AVAudioPCMBuffer>.makeStream(bufferingPolicy: .bufferingNewest(32))
            captureContinuation = capture
            installCapture(engine: engine, format: hardware, capture: capture, id: id)
            engine.prepare(); try engine.start()
            deviceObserver = NotificationCenter.default.addObserver(forName: .AVAudioEngineConfigurationChange, object: engine, queue: .main) { [weak self] _ in
                DispatchQueue.main.async { self?.scheduleCaptureRestart(id: id) }
            }
            isListening = true; onEvent?(.started)
            for await buffer in buffers {
                guard generation == id, !Task.isCancelled else { return }
                try feed(buffer, converter: converter, analyzer: analyzer, id: id)
            }
        }
    }
    private func installCapture(engine: AVAudioEngine, format: AVAudioFormat,
                                capture: AsyncStream<AVAudioPCMBuffer>.Continuation, id: UUID) {
        captureFormat = format
        engine.inputNode.installTap(onBus: 0, bufferSize: AVAudioFrameCount(format.sampleRate * 0.05), format: format) { [weak self] buffer, _ in
            // The tap buffer is reused by AVAudioEngine. Copy only into bounded memory.
            guard let copy = AVAudioPCMBuffer(pcmFormat: buffer.format, frameCapacity: buffer.frameLength) else { return }
            copy.frameLength = buffer.frameLength
            let src = UnsafeMutableAudioBufferListPointer(buffer.mutableAudioBufferList)
            let dst = UnsafeMutableAudioBufferListPointer(copy.mutableAudioBufferList)
            for (s, d) in zip(src, dst) { if let sp = s.mData, let dp = d.mData { memcpy(dp, sp, Int(s.mDataByteSize)) } }
            if case .dropped = capture.yield(copy) {
                DispatchQueue.main.async { if self?.generation == id { self?.finish(.failed) } }
            }
        }
        tapInstalled = true
    }
    private func scheduleCaptureRestart(id: UUID) {
        guard generation == id else { return }
        deviceChangeWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            guard let self, self.generation == id, let engine = self.engine,
                  let capture = self.captureContinuation else { return }
            let format = engine.inputNode.outputFormat(forBus: 0)
            guard format.sampleRate > 0, format.channelCount > 0 else { self.finish(.deviceLost); return }
            if engine.isRunning && self.captureFormat == format { return }
            engine.stop()
            if self.tapInstalled { engine.inputNode.removeTap(onBus: 0); self.tapInstalled = false }
            self.installCapture(engine: engine, format: format, capture: capture, id: id)
            do { engine.prepare(); try engine.start() }
            catch { self.finish(.failed) }
        }
        deviceChangeWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.15, execute: work)
    }
    private func feed(_ buffer: AVAudioPCMBuffer, converter: SpeechPCMConverter, analyzer: SpeechAnalyzer, id: UUID) throws {
        let duration = Double(buffer.frameLength) / buffer.format.sampleRate
        audioTime += duration
        var energy: Float = 0
        if let samples = buffer.floatChannelData?[0], buffer.frameLength > 0 {
            for i in 0..<Int(buffer.frameLength) { energy += samples[i] * samples[i] }
            energy = sqrt(energy / Float(buffer.frameLength))
        }
        onEvent?(.level(energy))
        for input in try converter.convert(buffer) { continuation?.yield(input) }
        if activityGate.isVoice(energy, at: audioTime) { lastVoiceTime = audioTime }
        if lastVoiceTime > finalizedTime, audioTime - lastVoiceTime >= 0.35, !finalizing {
            finalizing = true
            finalizedTime = lastVoiceTime
            let boundary = CMTime(seconds: lastVoiceTime, preferredTimescale: 48000)
            let requestID = UUID()
            finalizeID = requestID
            finalizeTask = Task { @MainActor [weak self] in
                do { try await analyzer.finalize(through: boundary) }
                catch { if self?.generation == id, !Task.isCancelled { self?.finish(.failed) } }
                if self?.generation == id, self?.finalizeID == requestID {
                    self?.finalizing = false
                    self?.finalizeTimeout?.cancel()
                }
            }
            finalizeTimeout?.cancel()
            finalizeTimeout = Task { @MainActor [weak self] in
                try? await Task.sleep(for: .milliseconds(800))
                guard !Task.isCancelled, let self, self.generation == id, self.finalizeID == requestID else { return }
                self.finalizeTask?.cancel()
                self.finalizing = false
                // Permit the next pause to retry instead of wedging phrase finalization.
                self.finalizedTime = 0
            }
        }
    }
}

enum SpeechTranscribeCommand {
    /// One JSON line per event; levels are left out.
    static func printer() -> (SpeechEvent) -> Void {
        let start = ProcessInfo.processInfo.systemUptime
        return { event in
            var row: [String: Any] = ["time": ProcessInfo.processInfo.systemUptime - start]
            switch event {
            case .started: row["event"] = "started"
            case let .partial(text, start, end): row.merge(["event": "partial", "text": text, "start": start, "end": end]) { _, new in new }
            case let .final(text, start, end): row.merge(["event": "final", "text": text, "start": start, "end": end]) { _, new in new }
            case .ended(let reason): row["event"] = "ended"; row["reason"] = reason.rawValue
            case .level: return
            }
            if let data = try? JSONSerialization.data(withJSONObject: row, options: [.sortedKeys]), let line = String(data: data, encoding: .utf8) { print(line); fflush(stdout) }
        }
    }
    static func run(_ arguments: [String]) -> Never {
        guard let path = arguments.first, #available(macOS 26, *) else {
            fputs("Usage: DeskAgent --transcribe <file> [--engine apple] [--locale en_IN] [--context TextEdit,Notes]\nRequires macOS 26.\n", stderr); exit(2)
        }
        func option(_ key: String) -> String? {
            guard let i = arguments.firstIndex(of: key), i + 1 < arguments.count else { return nil }
            return arguments[i + 1]
        }
        let source = OnDeviceSpeechInput()
        source.onEvent = printer()
        Task { @MainActor in
            do {
                try await source.transcribe(file: URL(fileURLWithPath: path), locale: option("--locale") ?? SpeechInput.localeIdentifier,
                    context: option("--context")?.split(separator: ",").map(String.init) ?? [])
                exit(0)
            } catch { fputs("Transcription failed.\n", stderr); exit(1) }
        }
        RunLoop.main.run(); exit(0)
    }
}

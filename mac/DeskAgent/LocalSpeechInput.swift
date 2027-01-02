import AppKit
import AVFoundation
import Foundation
#if canImport(LocalSpeech)
import LocalSpeech
#endif

/// Cuts the microphone stream into utterances and says when to read one.
/// An utterance survives short pauses and is read again as a whole, because the
/// model hears names and grammar better with the full sentence. Pure: no clock,
/// no audio hardware, no model. Times are seconds of audio since listening began.
struct LocalUtteranceTracker {
    struct Read: Equatable { var start: Double; var end: Double; var final: Bool; var audio: [Float] }
    static let rate = 16_000.0
    static let preRoll = 0.3
    static let previewEvery = 0.3
    /// Matches the pause after which Apple's recogniser is asked to settle.
    static let pause = 0.35
    /// Shorter than LiveRequest's end-of-request wait, so a resumed sentence is
    /// a longer version of the same phrase, not a correction of a finished one.
    static let close = 1.2
    static let longest = 60.0
    /// A click or a tap on the desk is shorter than any spoken word.
    static let shortestVoice = 0.15

    private(set) var samples: [Float] = []
    private(set) var start: Double?
    private(set) var unreadVoice = false
    private var time = 0.0, samplesStart = 0.0, lastVoice = 0.0, lastRead = 0.0
    private var voiced = 0.0
    private var peak: Float = 0
    /// More sensitive than the shared gate: here a missed quiet word is lost.
    private var gate = SpeechActivityGate(minimum: 0.003)

    /// Returns the read that is due now, if any.
    mutating func add(_ chunk: [Float], level: Float) -> Read? {
        let duration = Double(chunk.count) / Self.rate
        time += duration
        samples += chunk
        // In the first second there may be no quiet yet to compare with: the owner
        // can already be speaking when the microphone comes on.
        let voice = (gate.isVoice(level, at: time) && level > min(peak * 0.06, 0.012)) || (time < 1 && level > 0.01)
        guard let start else {
            if voice {
                begin(at: max(samplesStart, time - duration - Self.preRoll))
                noteVoice(level, duration)
            } else { trim(to: time - Self.preRoll - 0.2) }
            return nil
        }
        if voice { noteVoice(level, duration) }
        let quiet = time - lastVoice
        if quiet >= Self.close { finish(); return nil }
        guard unreadVoice, voiced >= Self.shortestVoice else { return nil }
        if time - start >= Self.longest {
            let read = Read(start: start, end: time, final: true, audio: samples)
            finish()
            return read
        }
        if quiet >= Self.pause {
            unreadVoice = false
            lastRead = time
            return Read(start: start, end: lastVoice, final: true, audio: samples)
        }
        guard time - lastRead >= Self.previewEvery else { return nil }
        lastRead = time
        return Read(start: start, end: time, final: false, audio: samples)
    }
    /// The words still unread when the microphone is switched off.
    mutating func remainder() -> Read? {
        guard let start, unreadVoice, voiced >= Self.shortestVoice else { return nil }
        unreadVoice = false
        return Read(start: start, end: time, final: false, audio: samples)
    }
    /// Words after `end` belong to a new utterance, also those already heard.
    mutating func split(after end: Double) {
        guard unreadVoice else { finish(); return }
        trim(to: end)
        start = samplesStart
    }
    /// The next words start a new utterance.
    mutating func finish() {
        start = nil; unreadVoice = false; voiced = 0; peak = 0
        trim(to: max(lastVoice, time - Self.preRoll - 0.2))
    }
    private mutating func begin(at begin: Double) {
        trim(to: begin)
        start = samplesStart; lastRead = time; voiced = 0; peak = 0
    }
    private mutating func noteVoice(_ level: Float, _ duration: Double) {
        lastVoice = time; unreadVoice = true; voiced += duration; peak = max(peak, level)
    }
    private mutating func trim(to begin: Double) {
        let drop = min(samples.count, max(0, Int((begin - samplesStart) * Self.rate)))
        guard drop > 0 else { return }
        samples.removeFirst(drop)
        samplesStart += Double(drop) / Self.rate
    }
}

/// Turns 16 kHz mono audio into text on this Mac.
protocol LocalTranscribing: Sendable {
    func beginUtterance() async
    func transcribe(_ samples: [Float]) async throws -> String
}

/// The one loaded model, shared by every listening session. Main thread only.
final class LocalSpeechEngine {
    enum State: Equatable { case idle, downloading(percent: Int), loading, ready, failed }
    static let shared = LocalSpeechEngine()
    private(set) var state = State.idle { didSet { if state != oldValue { onChange?() } } }
    var onChange: (() -> Void)?
    private(set) var transcriber: LocalTranscribing?

    static var isBuiltIn: Bool {
        #if canImport(LocalSpeech)
        return true
        #else
        return false
        #endif
    }
    /// Loads the model in the background, downloading it the first time.
    /// Until it is ready, listening uses Apple's recogniser.
    func prepare() {
        #if canImport(LocalSpeech)
        guard state == .idle || state == .failed else { return }
        let downloaded = ParakeetTranscriber.isDownloaded
        state = downloaded ? .loading : .downloading(percent: 0)
        let model = ParakeetTranscriber()
        Task { @MainActor [weak self] in
            do {
                try await model.load { fraction in
                    guard !downloaded else { return }
                    DispatchQueue.main.async {
                        guard let self, case .downloading = self.state else { return }
                        self.state = .downloading(percent: Int(fraction * 100))
                    }
                }
                self?.transcriber = model
                self?.state = .ready
            } catch { self?.state = .failed }
        }
        #endif
    }
}
#if canImport(LocalSpeech)
extension ParakeetTranscriber: LocalTranscribing {}
#endif

/// Speech input from the local model. All state is confined to the main thread;
/// only the model itself runs elsewhere.
final class LocalSpeechInput: SpeechSource, SpeechStatusSource, @unchecked Sendable {
    private(set) var isListening = false
    var onEvent: ((SpeechEvent) -> Void)?
    var onStatus: ((String?) -> Void)?
    private let transcriber: () -> LocalTranscribing?
    private let makeFallback: () -> SpeechSource
    private let mic: CloudSpeechMic
    private let isScreenLocked: () -> Bool
    private var fallback: SpeechSource?
    private var model: LocalTranscribing?
    private var tracker = LocalUtteranceTracker()
    private var generation = UUID()
    private var reading = false
    private var waiting: [LocalUtteranceTracker.Read] = []
    private var shownStart: Double?
    private var restarts: [TimeInterval] = []

    init(transcriber: @escaping () -> LocalTranscribing? = { LocalSpeechEngine.shared.transcriber },
         mic: CloudSpeechMic = AVAudioEngineCloudMic(),
         isScreenLocked: @escaping () -> Bool = {
             (CGSessionCopyCurrentDictionary() as? [String: Any])?["CGSSessionScreenIsLocked"] as? Bool == true
         },
         fallback: @escaping () -> SpeechSource) {
        self.transcriber = transcriber
        self.mic = mic
        self.isScreenLocked = isScreenLocked
        makeFallback = fallback
        mic.onPCM = { [weak self] data, level in self?.receive(pcm: data, level: level) }
        mic.onDenied = { [weak self] in self?.end(.denied) }
        mic.onFailed = { [weak self] in self?.end(.failed) }
        mic.onDeviceLost = { [weak self] in self?.restartMic() }
    }
    func start() {
        guard !isListening, fallback == nil else { return }
        guard let model = transcriber() else {
            let source = makeFallback()
            fallback = source
            source.onEvent = { [weak self] event in
                guard let self else { return }
                if case .ended = event { self.fallback = nil; self.isListening = false }
                if case .started = event { self.isListening = true }
                self.onEvent?(event)
            }
            (source as? SpeechStatusSource)?.onStatus = { [weak self] in self?.onStatus?($0) }
            source.start()
            return
        }
        guard !isScreenLocked() else { onEvent?(.ended(reason: .locked)); return }
        begin(model)
        mic.start(sampleRateHz: Int(LocalUtteranceTracker.rate))
    }
    private func begin(_ model: LocalTranscribing) {
        self.model = model
        generation = UUID()
        tracker = LocalUtteranceTracker()
        reading = false; waiting = []; shownStart = nil; restarts = []
        isListening = true
        onEvent?(.started)
    }
    func stop() {
        if let fallback { fallback.stop(); return }
        guard isListening else { return }
        mic.stop()
        readRemainder()
        end(.stopped)
    }
    private func end(_ reason: SpeechEndReason) {
        guard isListening else { return }
        mic.stop()
        generation = UUID()
        tracker = LocalUtteranceTracker()
        waiting = []; model = nil
        isListening = false
        onEvent?(.ended(reason: reason))
    }
    /// Headphones connecting or a new input device: carry on with the new one.
    private func restartMic() {
        let now = ProcessInfo.processInfo.systemUptime
        restarts = restarts.filter { now - $0 < 5 } + [now]
        guard restarts.count <= 5 else { end(.deviceLost); return }
        let id = generation
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.15) { [weak self] in
            guard let self, self.generation == id, self.isListening else { return }
            self.mic.start(sampleRateHz: Int(LocalUtteranceTracker.rate))
        }
    }
    private func receive(pcm: Data, level: Float) {
        let chunk = pcm.withUnsafeBytes { raw in raw.bindMemory(to: Int16.self).map { Float($0) / 32768 } }
        receive(chunk, level: level)
    }
    private func receive(_ chunk: [Float], level: Float) {
        guard isListening else { return }
        onEvent?(.level(level))
        guard let read = tracker.add(chunk, level: level) else { return }
        guard reading else { run(read); return }
        // One read at a time. A newer one of the same utterance covers more of it.
        if waiting.last?.start == read.start { waiting.removeLast() }
        waiting.append(read)
    }
    private func run(_ read: LocalUtteranceTracker.Read) {
        guard let model else { return }
        reading = true
        let id = generation, fresh = shownStart != read.start
        Task { @MainActor [weak self] in
            if fresh { await model.beginUtterance() }
            let text = try? await model.transcribe(read.audio)
            guard let self, self.generation == id else { return }
            self.reading = false
            guard let text else { self.end(.failed); return }
            self.show(text, read)
            if !self.waiting.isEmpty { self.run(self.waiting.removeFirst()) }
        }
    }
    private func show(_ heard: String, _ read: LocalUtteranceTracker.Read) {
        let text = Self.withoutFillers(heard)
        guard !text.isEmpty || shownStart == read.start else { return }
        shownStart = read.start
        // The model ends every read with a full stop, also in the middle of a sentence.
        onEvent?(read.final ? .final(text: text, start: read.start, end: read.end)
                            : .partial(text: text.hasSuffix(".") ? String(text.dropLast()) : text,
                                       start: read.start, end: read.end))
        // "Stop" ends what it stops: the next words are a new request.
        if read.final, tracker.start == read.start,
           ["stop", "cancel", "wait stop"].contains(Self.plain(text)) { tracker.split(after: read.end) }
    }
    /// Drops "um" and "uh", which the model writes down faithfully.
    static func withoutFillers(_ text: String) -> String {
        let clean = text.replacingOccurrences(
            of: #"(?<![\w'-])(?:[Uu]m+|[Uu]h+|[Uu]hm+|[Ee]rm)(?![\w'-])[,.]?\s*"#, with: "", options: .regularExpression)
        guard clean != text else { return text }
        let tidy = clean.trimmingCharacters(in: CharacterSet.whitespaces.union(CharacterSet(charactersIn: ",")))
        guard text.first?.isUppercase == true, let first = tidy.first else { return tidy }
        return first.uppercased() + tidy.dropFirst()
    }
    private static func plain(_ text: String) -> String {
        text.lowercased().components(separatedBy: CharacterSet.alphanumerics.inverted)
            .filter { !$0.isEmpty }.joined(separator: " ")
    }
    /// Switching the mic off right after speaking must not lose the last words,
    /// so this waits for them, briefly.
    private func readRemainder() {
        guard let model, !isScreenLocked(), let read = tracker.remainder() else { return }
        let box = ResultBox()
        let done = DispatchSemaphore(value: 0)
        Task.detached(priority: .userInitiated) {
            box.text = try? await model.transcribe(read.audio)
            done.signal()
        }
        guard done.wait(timeout: .now() + 0.5) == .success, let text = box.text, !text.isEmpty else { return }
        show(text, read)
    }
    private final class ResultBox: @unchecked Sendable { var text: String? }

    /// The CLI check: the same utterance, preview and final path, fed from a file in real time.
    @MainActor func transcribe(file: URL) async throws {
        guard let model = transcriber() else { throw CocoaError(.featureUnsupported) }
        let audio = try AVAudioFile(forReading: file)
        guard let format = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: LocalUtteranceTracker.rate,
                                         channels: 1, interleaved: false),
              let converter = AVAudioConverter(from: audio.processingFormat, to: format),
              let input = AVAudioPCMBuffer(pcmFormat: audio.processingFormat, frameCapacity: AVAudioFrameCount(audio.length)),
              let output = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(
                ceil(Double(audio.length) * format.sampleRate / audio.processingFormat.sampleRate)) + 64)
        else { throw CocoaError(.fileReadCorruptFile) }
        try audio.read(into: input)
        var supplied = false, failure: NSError?
        converter.convert(to: output, error: &failure) { _, status in
            if supplied { status.pointee = .endOfStream; return nil }
            supplied = true; status.pointee = .haveData; return input
        }
        if let failure { throw failure }
        let quiet = [Float](repeating: 0, count: Int(LocalUtteranceTracker.rate * (LocalUtteranceTracker.close + 0.2)))
        let samples = Array(UnsafeBufferPointer(start: output.floatChannelData![0], count: Int(output.frameLength))) + quiet
        begin(model)
        let began = ProcessInfo.processInfo.systemUptime, step = Int(LocalUtteranceTracker.rate * 0.05)
        for offset in stride(from: 0, to: samples.count, by: step) {
            let chunk = Array(samples[offset..<min(offset + step, samples.count)])
            receive(chunk, level: sqrt(chunk.reduce(0) { $0 + $1 * $1 } / Float(chunk.count)))
            let wait = Double(offset + step) / LocalUtteranceTracker.rate - (ProcessInfo.processInfo.systemUptime - began)
            if wait > 0 { try await Task.sleep(for: .seconds(wait)) }
        }
        while reading { try await Task.sleep(for: .milliseconds(10)) }
        end(.stopped)
    }
}

enum LocalTranscribeCommand {
    /// `--transcribe` with the local model. Returns to leave the file to Apple's recogniser.
    static func run(_ arguments: [String]) {
        guard LocalSpeechEngine.isBuiltIn, let path = arguments.first else { return }
        if let index = arguments.firstIndex(of: "--engine"), arguments.dropFirst(index + 1).first == "apple" { return }
        let engine = LocalSpeechEngine.shared
        let source = LocalSpeechInput(fallback: { SpeechInput.makeApple() })
        engine.onChange = {
            switch engine.state {
            case .downloading(let percent): fputs("Downloading the speech model: \(percent)%\n", stderr)
            case .failed: fputs("The speech model could not be loaded.\n", stderr); exit(1)
            case .ready:
                source.onEvent = SpeechTranscribeCommand.printer()
                Task { @MainActor in
                    do { try await source.transcribe(file: URL(fileURLWithPath: path)); exit(0) }
                    catch { fputs("Transcription failed.\n", stderr); exit(1) }
                }
            default: break
            }
        }
        engine.prepare()
        RunLoop.main.run(); exit(0)
    }
}

import Combine
import Foundation

/// Settled words (they will not change) followed by words that may still change.
struct SpeechTranscript: Equatable {
    var settled: String = ""
    var guess: String = ""
    var text: String { settled + guess }
    var isEmpty: Bool { settled.isEmpty && guess.isEmpty }
}

/// Small seam for ticket 06. The panel's mic button and transcript line only
/// use this protocol. `StubSpeechSource` is a silent stand-in that never asks
/// for microphone access; ticket 06 fills it with the on-device speech source.
protocol PanelSpeechSource: AnyObject {
    var isListening: Bool { get }
    var transcript: SpeechTranscript { get }
    /// Called on the main thread whenever listening or the transcript changes.
    var onChange: (() -> Void)? { get set }
    func startListening()
    func stopListening()
}

/// No microphone, no speech recognition: only toggles the listening flag so the
/// panel's mic button and listening states can be exercised until ticket 06.
final class StubSpeechSource: PanelSpeechSource {
    private(set) var isListening = false
    private(set) var transcript = SpeechTranscript()
    var onChange: (() -> Void)?

    func startListening() {
        guard !isListening else { return }
        isListening = true
        onChange?()
    }

    func stopListening() {
        guard isListening else { return }
        isListening = false
        onChange?()
    }
}

/// Observable mirror the SwiftUI panel reads.
final class PanelVoice: ObservableObject {
    @Published private(set) var isListening: Bool
    @Published private(set) var transcript: SpeechTranscript
    private let source: PanelSpeechSource

    init(source: PanelSpeechSource = StubSpeechSource()) {
        self.source = source
        isListening = source.isListening
        transcript = source.transcript
        source.onChange = { [weak self] in
            self?.refresh()
        }
        refresh()
    }

    func refresh() {
        let listening = source.isListening
        let words = source.transcript
        if isListening != listening { isListening = listening }
        if transcript != words { transcript = words }
    }

    func toggleListening() {
        if source.isListening {
            source.stopListening()
        } else {
            source.startListening()
        }
        refresh()
    }

    func startListening() {
        source.startListening()
        refresh()
    }

    func stopListening() {
        source.stopListening()
        refresh()
    }
}

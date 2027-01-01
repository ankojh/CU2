import Foundation

/// One event from speech recognition. Times are seconds of audio since listening started.
enum SpeechEvent: Equatable {
    case started
    case partial(text: String, start: TimeInterval, end: TimeInterval)
    case final(text: String, start: TimeInterval, end: TimeInterval)
    case level(Float)
    case ended(reason: SpeechEndReason)
}

enum SpeechEndReason: String, Equatable {
    case stopped, silence, locked, sleep, quit, denied, unavailable, deviceLost, failed
}

protocol SpeechStatusSource: AnyObject { var onStatus: ((String?) -> Void)? { get set } }

/// Optional state reporting for cloud speech sources so the panel can show
/// connecting, listening, sending, lost and stopped states distinctly without
/// linking cloud-only files into on-device test harnesses.
enum SpeechSourceState: String, Equatable {
    case idle, connecting, listening, sending, lost, stopped
}

protocol SpeechStateSource: AnyObject {
    var onState: ((SpeechSourceState) -> Void)? { get set }
    var providerDisplayName: String? { get }
}

/// Turns speech into events. All calls and callbacks are on the main thread.
protocol SpeechSource: AnyObject {
    var isListening: Bool { get }
    var onEvent: ((SpeechEvent) -> Void)? { get set }
    func start()
    func stop()
}

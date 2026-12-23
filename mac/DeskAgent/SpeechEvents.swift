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

/// Turns speech into events. All calls and callbacks are on the main thread.
protocol SpeechSource: AnyObject {
    var isListening: Bool { get }
    var onEvent: ((SpeechEvent) -> Void)? { get set }
    func start()
    func stop()
}

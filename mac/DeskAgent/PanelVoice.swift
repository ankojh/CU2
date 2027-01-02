import AppKit
import Combine
import Foundation

struct SpeechTranscript: Equatable {
    var settled: String = ""
    var guess: String = ""
    var text: String { settled + guess }
    var isEmpty: Bool { settled.isEmpty && guess.isEmpty }
}

/// Recognition ranges identify revisions, including a revision of a final result.
struct SpeechTranscriptAssembler {
    private struct Segment { var text: String; var start: Double; var end: Double; var final: Bool }
    private var segments: [Segment] = []
    var transcript: SpeechTranscript {
        let ordered = segments.sorted { $0.start < $1.start }
        let settled = ordered.filter(\.final).map(\.text).joined(separator: " ")
        let guess = ordered.filter { !$0.final }.map(\.text).joined(separator: " ")
        return SpeechTranscript(settled: settled + (!settled.isEmpty && !guess.isEmpty ? " " : ""), guess: guess)
    }
    mutating func consume(_ event: SpeechEvent) {
        switch event {
        case .started: segments = []
        case let .partial(text, start, end): replace(text, start, end, false)
        case let .final(text, start, end): replace(text, start, end, true)
        default: break
        }
    }
    private mutating func replace(_ text: String, _ start: Double, _ end: Double, _ final: Bool) {
        guard start.isFinite, end.isFinite, end >= start else { return }
        segments.removeAll { ($0.start < end && start < $0.end) || abs($0.start - start) < 0.001 }
        let clean = text.trimmingCharacters(in: .whitespacesAndNewlines)
        if !clean.isEmpty { segments.append(Segment(text: clean, start: start, end: end, final: final)) }
    }
}

/// Holds the panel expanded while recognised words arrive during listening,
/// and for a short tail after the last words so the transcript stays readable.
struct SpeechTranscriptHold {
    static let defaultDuration: TimeInterval = 4.0

    let duration: TimeInterval
    private let clock: () -> TimeInterval
    private(set) var expiresAt: TimeInterval?

    init(duration: TimeInterval = Self.defaultDuration,
         clock: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }) {
        self.duration = duration
        self.clock = clock
    }

    func isActive(now: TimeInterval? = nil) -> Bool {
        guard let expiresAt else { return false }
        return (now ?? clock()) < expiresAt
    }

    func remaining(now: TimeInterval? = nil) -> TimeInterval? {
        guard let expiresAt else { return nil }
        let left = expiresAt - (now ?? clock())
        return left > 0 ? left : nil
    }

    /// Consumes a speech event. Only `.partial` and `.final` events carrying
    /// non-blank text (after trimming) while listening and leaving a non-empty
    /// transcript start or extend the hold.
    /// Returns true only when the hold transitions from inactive to active.
    @discardableResult
    mutating func consume(_ event: SpeechEvent, isListening: Bool, transcriptHasText: Bool) -> Bool {
        let now = clock()
        switch event {
        case let .partial(text, _, _), let .final(text, _, _):
            let eventHasText = !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            guard isListening, transcriptHasText, eventHasText else { return false }
            let wasActive = isActive(now: now)
            expiresAt = now + duration
            return !wasActive
        case .ended:
            expiresAt = nil
            return false
        case .started, .level:
            return false
        }
    }

    mutating func reset() {
        expiresAt = nil
    }
}

/// Pure timer decision for speech-triggered unfolding so an idle expanded panel
/// never keeps a timer, while a panel unfolded by speech keeps re-checking at a
/// modest interval until it folds, a new hold starts, the owner takes over, or it hides.
enum SpeechHoldFollowUp {
    static let retryInterval: TimeInterval = 0.25

    static func nextUnfoldedBySpeech(
        current: Bool,
        planCollapsed: Bool,
        holding: Bool,
        hoverExpanded: Bool,
        ownerOrAsking: Bool,
        dragOverride: Bool,
        hasDraggedReturnOrigin: Bool
    ) -> Bool {
        if planCollapsed || ownerOrAsking || (dragOverride && !hasDraggedReturnOrigin) {
            return false
        }
        if holding && !hoverExpanded {
            return true
        }
        return current
    }

    static func nextCheckDelay(
        holdRemaining: TimeInterval?,
        unfoldedBySpeech: Bool,
        panelVisible: Bool,
        isCollapsed: Bool,
        ownerExpanded: Bool,
        asking: Bool,
        dragOverride: Bool,
        canFoldWhenDragged: Bool = false,
        fastTimerRunning: Bool
    ) -> TimeInterval? {
        guard panelVisible else { return nil }
        if let holdRemaining, holdRemaining > 0 {
            return holdRemaining
        }
        let allowedWhileDragged = !dragOverride || canFoldWhenDragged
        guard unfoldedBySpeech, !isCollapsed, !ownerExpanded, !asking, allowedWhileDragged, !fastTimerRunning else {
            return nil
        }
        return retryInterval
    }
}

// Kept for snapshot fixtures and callers that only mirror panel state.
protocol PanelSpeechSource: AnyObject {
    var isListening: Bool { get }
    var transcript: SpeechTranscript { get }
    var onChange: (() -> Void)? { get set }
    func startListening()
    func stopListening()
}
final class StubSpeechSource: PanelSpeechSource {
    private(set) var isListening = false
    private(set) var transcript = SpeechTranscript()
    var onChange: (() -> Void)?
    func startListening() { isListening = true; onChange?() }
    func stopListening() { isListening = false; onChange?() }
}

final class PanelVoice: ObservableObject {
    @Published private(set) var isListening = false
    @Published private(set) var transcript = SpeechTranscript()
    @Published private(set) var status: String?
    @Published private(set) var permissionDenied = false
    @Published private(set) var isAvailable: Bool
    @Published private(set) var sourceState: SpeechSourceState = .idle
    @Published private(set) var providerDisplayName: String?
    var onEvent: ((SpeechEvent) -> Void)?
    private var listeners: [UUID: (SpeechEvent) -> Void] = [:]
    private var source: SpeechSource?
    private var legacy: PanelSpeechSource?
    private var assembler = SpeechTranscriptAssembler()
    private var nextTranscriptAfter: TimeInterval?
    /// Listening continues, but the next utterance gets a fresh panel line.
    func beginNextTranscript(after audioEnd: TimeInterval) { nextTranscriptAfter = audioEnd }

    private var activityGate = SpeechActivityGate()
    private let clock: () -> TimeInterval
    private var silenceTimeout: TimeInterval
    private var lastActivity: TimeInterval = 0
    private var lastSourceStatus: String?
    private var stoppingReason: SpeechEndReason?
    private var ended = true
    private var timer: Timer?
    private var observers: [(NotificationCenter, NSObjectProtocol)] = []

    convenience init() { self.init(speechSource: SpeechInput.make()) }
    init(source: PanelSpeechSource) {
        legacy = source
        clock = { ProcessInfo.processInfo.systemUptime }
        silenceTimeout = 120
        isAvailable = true
        source.onChange = { [weak self] in self?.refresh() }
        refresh()
    }
    init(speechSource: SpeechSource, observeSystem: Bool = true,
         silenceTimeout: TimeInterval = 120,
         isAvailable available: Bool? = nil,
         clock: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }) {
        source = speechSource
        self.clock = clock
        self.silenceTimeout = silenceTimeout
        if let available {
            isAvailable = available
        } else if let stateSource = speechSource as? SpeechStateSource {
            isAvailable = stateSource.providerDisplayName != nil
        } else {
            isAvailable = SpeechInput.isSupported
        }
        providerDisplayName = (speechSource as? SpeechStateSource)?.providerDisplayName
        bindSourceCallbacks(speechSource)
        if observeSystem {
            observe(NSWorkspace.shared.notificationCenter, NSWorkspace.willSleepNotification, .sleep)
            observe(NSWorkspace.shared.notificationCenter, NSWorkspace.sessionDidResignActiveNotification, .locked)
            observe(DistributedNotificationCenter.default(), Notification.Name("com.apple.screenIsLocked"), .locked)
            observe(NotificationCenter.default, NSApplication.willTerminateNotification, .quit)
        }
    }
    private func bindSourceCallbacks(_ speechSource: SpeechSource) {
        speechSource.onEvent = { [weak self] in self?.receive($0) }
        (speechSource as? SpeechStatusSource)?.onStatus = { [weak self] text in
            guard let self else { return }
            self.lastSourceStatus = text
            self.status = text
        }
        (speechSource as? SpeechStateSource)?.onState = { [weak self] state in
            self?.sourceState = state
        }
    }
    /// Replaces the active speech source cleanly (e.g. on mode or provider switch).
    /// Always stops the previous source and clears prior transcript/state first.
    func replaceSource(_ newSource: SpeechSource, isAvailable available: Bool? = nil,
                       silenceTimeout: TimeInterval = 120) {
        stopListening(reason: .stopped)
        if let old = source {
            old.onEvent = nil
            (old as? SpeechStatusSource)?.onStatus = nil
            (old as? SpeechStateSource)?.onState = nil
        }
        legacy = nil
        source = newSource
        self.silenceTimeout = silenceTimeout
        if let available {
            isAvailable = available
        } else if let stateSource = newSource as? SpeechStateSource {
            isAvailable = stateSource.providerDisplayName != nil
        } else {
            isAvailable = SpeechInput.isSupported
        }
        providerDisplayName = (newSource as? SpeechStateSource)?.providerDisplayName
        status = nil
        lastSourceStatus = nil
        permissionDenied = false
        sourceState = .idle
        assembler = SpeechTranscriptAssembler()
        transcript = SpeechTranscript()
        nextTranscriptAfter = nil
        bindSourceCallbacks(newSource)
    }
    deinit {
        source?.onEvent = nil
        source?.stop()
        timer?.invalidate()
        for (center, token) in observers { center.removeObserver(token) }
    }
    private func observe(_ center: NotificationCenter, _ name: Notification.Name, _ reason: SpeechEndReason) {
        let token = center.addObserver(forName: name, object: nil, queue: .main) { [weak self] _ in
            self?.stopListening(reason: reason)
        }
        observers.append((center, token))
    }
    @discardableResult func addEventListener(_ listener: @escaping (SpeechEvent) -> Void) -> UUID {
        let id = UUID(); listeners[id] = listener; return id
    }
    func removeEventListener(_ id: UUID) { listeners.removeValue(forKey: id) }
    func refresh() {
        if let legacy { isListening = legacy.isListening; transcript = legacy.transcript }
    }
    var isActive: Bool { legacy?.isListening ?? !ended }
    func toggleListening() { isActive ? stopListening() : startListening() }
    func startListening() {
        if let legacy { legacy.startListening(); refresh(); return }
        guard ended else { return }
        ended = false
        permissionDenied = false
        status = nil
        lastSourceStatus = nil
        lastActivity = clock()
        source?.start()
        guard !ended else { return }
        let timer = Timer(timeInterval: 1, repeats: true) { [weak self] _ in self?.checkSilence() }
        RunLoop.main.add(timer, forMode: .common)
        self.timer = timer
    }
    func stopListening(reason: SpeechEndReason = .stopped) {
        if let legacy { legacy.stopListening(); refresh(); return }
        guard !ended else { return }
        stoppingReason = reason
        source?.stop() // synchronous hardware teardown, even during asset preparation
        if !ended { receive(.ended(reason: reason)) }
        stoppingReason = nil
    }
    func checkSilence() {
        if !ended && clock() - lastActivity >= silenceTimeout { stopListening(reason: .silence) }
    }
    private func receive(_ incoming: SpeechEvent) {
        var event = incoming
        if case .ended = incoming {
            guard !ended else { return }
            if let reason = stoppingReason { event = .ended(reason: reason) }
            ended = true
            isListening = false
            timer?.invalidate(); timer = nil
            let isCloudSource = source is SpeechStateSource
            if isCloudSource {
                if case .ended(reason: .denied) = event {
                    permissionDenied = true
                    status = lastSourceStatus ?? "Microphone access is off."
                } else if case .ended(reason: .unavailable) = event {
                    status = lastSourceStatus ?? "Cloud speech is unavailable. Typing still works."
                } else if case .ended(reason: .deviceLost) = event {
                    status = lastSourceStatus ?? "Microphone changed. Tap the mic to resume."
                } else if case .ended(reason: .failed) = event {
                    status = lastSourceStatus ?? "Speech stopped. Tap the mic to try again."
                } else if case .ended(reason: .silence) = event {
                    status = lastSourceStatus ?? "Stopped after silence."
                } else {
                    status = lastSourceStatus
                }
                if case .ended(reason: .stopped) = event, lastSourceStatus == nil {
                    sourceState = .stopped
                }
            } else {
                if case .ended(reason: .denied) = event {
                    permissionDenied = true; status = "Microphone access is off."
                } else if case .ended(reason: .unavailable) = event {
                    status = "Speech is unavailable for this language."
                } else if case .ended(reason: .deviceLost) = event {
                    status = "Microphone changed. Tap the mic to resume."
                } else if case .ended(reason: .failed) = event {
                    status = "Speech stopped. Tap the mic to try again."
                } else { status = nil }
            }
        } else {
            guard !ended else { return }
            switch event {
            case .started: isListening = true; status = nil; activityGate = SpeechActivityGate()
            case .partial, .final: lastActivity = clock()
            case .level(let level): if activityGate.isVoice(level, at: clock()) { lastActivity = clock() }
            default: break
            }
        }
        switch event {
        case .started: nextTranscriptAfter = nil
        case .partial(_, let start, let end), .final(_, let start, let end):
            if let boundary = nextTranscriptAfter, start + 0.001 >= boundary, end > boundary {
                assembler.consume(.started)
                nextTranscriptAfter = nil
            }
        default: break
        }
        assembler.consume(event)
        transcript = assembler.transcript
        onEvent?(event)
        for listener in Array(listeners.values) { listener(event) }
    }
}

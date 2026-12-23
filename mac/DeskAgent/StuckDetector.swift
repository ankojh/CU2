import Foundation

/// One model action, canonical enough that repeating it can be recognised.
struct StuckAction: Equatable {
    let tool: String
    let signature: String
    let isActing: Bool

    init(tool: String, signature: String, isActing: Bool = true) {
        self.tool = tool
        self.signature = signature
        self.isActing = isActing
    }

    /// Builds a stable signature from the tool name and its scalar arguments.
    /// Observation-only switches are ignored so the same action matches even
    /// when the caller asks for a screenshot or a wait differently.
    static func make(tool: String, input: [String: Any], isActing: Bool = true) -> StuckAction {
        let ignored: Set<String> = [
            "observe", "post_action_wait", "include_screenshot", "query", "fresh",
            "max_image_dimension", "tree_format",
        ]
        var parts: [String] = []
        for key in input.keys.sorted() where !ignored.contains(key) {
            guard let value = scalar(input[key]) else { continue }
            parts.append("\(key)=\(value)")
        }
        let signature = ([tool.lowercased()] + parts).joined(separator: " ")
        return StuckAction(tool: tool, signature: String(signature.prefix(200)), isActing: isActing)
    }

    private static func scalar(_ value: Any?) -> String? {
        switch value {
        case let text as String:
            let clean = text.split(whereSeparator: \.isWhitespace).joined(separator: " ")
            return clean.isEmpty ? nil : String(clean.lowercased().prefix(80))
        case let number as NSNumber:
            return number.stringValue
        case let flag as Bool:
            return flag ? "true" : "false"
        default:
            return nil
        }
    }
}

enum StuckOutcome: Equatable {
    case succeeded
    case failed
    /// Denied before running by one of our own gates: owner typing, still
    /// speaking, paused, or look again. Never a failure of the task.
    case deniedByOwnGate
    /// Waiting on a slow page or load, which must not count as stuck.
    case slow
}

enum StuckReason: Equatable {
    case sameActionFailedTwice(action: String)
    case noVisibleChange(actions: Int)
    case returnedToEarlierState(times: Int)

    /// Short plain description for the step-up summary and the final message.
    var plain: String {
        switch self {
        case .sameActionFailedTwice(let action):
            return "the same action failed twice (\(action))"
        case .noVisibleChange:
            return "three actions made no visible change"
        case .returnedToEarlierState:
            return "the window went back to an earlier state twice"
        }
    }
}

enum StuckVerdict: Equatable {
    case fine
    /// First stuck event in this task: interrupt, switch to Sonnet, retry.
    case stepUp(StuckReason)
    /// Already stepped up once: stop and say what is blocking it.
    case stop(StuckReason)
}

/// Pure stuck-detection state machine with an injected clock. Callers feed
/// completed actions; it knows nothing about windows, the CLI or the driver.
final class StuckDetector {
    typealias Clock = () -> TimeInterval

    /// An action that takes longer than this is waiting on a slow page or app,
    /// not failing, and does not count towards any stuck rule.
    let slowPageSeconds: TimeInterval
    private let clock: Clock

    private var open: [String: (action: StuckAction, startedAt: TimeInterval)] = [:]
    private var failures: [String: Int] = [:]
    private var noChange = 0
    private var returns = 0
    private var lastState: String?
    private var seenStates: Set<String> = []
    private var recent: [String] = []

    private(set) var steppedUp = false
    /// True once a failed action later succeeded, which makes the task a
    /// candidate for learning a note about the app.
    private(set) var retriedSucceeded = false

    init(clock: @escaping Clock = { ProcessInfo.processInfo.systemUptime },
         slowPageSeconds: TimeInterval = 8.0) {
        self.clock = clock
        self.slowPageSeconds = slowPageSeconds
    }

    /// Starts an action so its duration can be measured on completion.
    func begin(id: String, action: StuckAction) {
        open[id] = (action, clock())
    }

    /// Completes an action started with `begin(id:action:)`.
    @discardableResult
    func finish(id: String, outcome: StuckOutcome, state: String? = nil) -> StuckVerdict {
        guard let item = open.removeValue(forKey: id) else { return .fine }
        let duration = max(0, clock() - item.startedAt)
        return record(action: item.action, outcome: outcome, state: state, duration: duration)
    }

    /// Records one completed action directly. `duration` is how long the
    /// action or the page it waited for took; anything over `slowPageSeconds`
    /// is treated as a slow page and does not count.
    @discardableResult
    func record(action: StuckAction, outcome: StuckOutcome, state: String? = nil,
                duration: TimeInterval = 0) -> StuckVerdict {
        if outcome == .deniedByOwnGate { return .fine }
        if outcome == .slow || duration > slowPageSeconds {
            // A slow page is neither a failure nor a no-change action. Keep a
            // newly landed state as the baseline and give a fresh streak.
            noChange = 0
            if let state {
                lastState = state
                seenStates.insert(state)
            }
            return .fine
        }
        remember(action)
        switch outcome {
        case .succeeded:
            if failures[action.signature] != nil {
                failures.removeValue(forKey: action.signature)
                retriedSucceeded = true
            }
            if action.isActing { observe(state) }
        case .failed:
            failures[action.signature, default: 0] += 1
            if action.isActing {
                if let state { observe(state) } else { noChange += 1 }
            }
        case .deniedByOwnGate, .slow:
            return .fine
        }

        if let count = failures[action.signature], count >= 2 {
            return triggered(.sameActionFailedTwice(action: action.signature))
        }
        if noChange >= 3 {
            return triggered(.noVisibleChange(actions: noChange))
        }
        if returns >= 2 {
            return triggered(.returnedToEarlierState(times: returns))
        }
        return .fine
    }

    /// Forgets everything for a new task.
    func reset() {
        open.removeAll()
        failures.removeAll()
        noChange = 0
        returns = 0
        lastState = nil
        seenStates.removeAll()
        recent.removeAll()
        steppedUp = false
        retriedSucceeded = false
    }

    /// Short list of what was tried, for the step-up message.
    func triedSummary(limit: Int = 4) -> String {
        let items = recent.suffix(limit)
        return items.isEmpty ? "none yet" : items.joined(separator: ", ")
    }

    /// A reason from one of our own gates must not be counted as a failure.
    static func isOwnGateDenial(_ reason: String) -> Bool {
        let lower = reason.lowercased()
        for phrase in ["owner is typing", "typing in deskagent", "still speaking",
                       "speaking", "paused", "look again", "stopped"] {
            if lower.contains(phrase) { return true }
        }
        return false
    }

    /// Stable id for observed screen content returned with a tool result.
    static func stateFingerprint(_ content: Any?) -> String? {
        let text: String
        if let value = content as? String {
            text = value
        } else if let blocks = content as? [[String: Any]] {
            text = blocks.compactMap { $0["text"] as? String }.joined(separator: "\n")
        } else if let object = content as? [String: Any], let value = object["text"] as? String {
            text = value
        } else {
            return nil
        }
        let clean = text.split(whereSeparator: \.isWhitespace).joined(separator: " ")
        // Short acknowledgements ("ok", "clicked") are not an observed screen
        // state; counting them as identical states would call every good run
        // stuck. Only substantial tree/diff output is a state observation.
        guard clean.count >= 16 else { return nil }
        return String(clean.prefix(2000))
    }

    private func remember(_ action: StuckAction) {
        if recent.last != action.signature {
            recent.append(action.signature)
        }
        if recent.count > 8 { recent.removeFirst(recent.count - 8) }
    }

    private func observe(_ state: String?) {
        guard let state else { return }
        if state == lastState {
            noChange += 1
            return
        }
        noChange = 0
        if seenStates.contains(state) { returns += 1 }
        lastState = state
        seenStates.insert(state)
    }

    private func triggered(_ reason: StuckReason) -> StuckVerdict {
        if steppedUp { return .stop(reason) }
        steppedUp = true
        return .stepUp(reason)
    }
}

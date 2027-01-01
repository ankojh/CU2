import Foundation

/// One model action, canonical enough that repeating it can be recognised.
struct StuckAction: Equatable {
    let tool: String
    let signature: String
    let isActing: Bool
    /// Canvas drawing and x,y pointer actions do not change the accessibility
    /// tree, so they stay out of the no-change and earlier-state rules.
    let stateComparable: Bool

    init(tool: String, signature: String, isActing: Bool = true, stateComparable: Bool = true) {
        self.tool = tool
        self.signature = signature
        self.isActing = isActing
        self.stateComparable = stateComparable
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
        let name = tool.lowercased().replacingOccurrences(of: "mcp__cua__", with: "")
        let hasXY = input["x"] != nil && input["y"] != nil
        let comparable = name != "draw" && !hasXY
        return StuckAction(tool: tool, signature: String(signature.prefix(200)),
                           isActing: isActing, stateComparable: comparable)
    }

    private static func scalar(_ value: Any?) -> String? {
        switch value {
        case let text as String:
            let clean = text.split(whereSeparator: \.isWhitespace).joined(separator: " ")
            return clean.isEmpty ? nil : String(clean.lowercased().prefix(80))
        case let number as NSNumber:
            return number.stringValue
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
    /// Counts each time a previously failed action succeeds, so callers can
    /// tell which app the retry just happened in.
    private(set) var retriedCount = 0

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
    /// is treated as a slow page and does not count. `state` must be a real
    /// observation fingerprint (see `observationFingerprint`), never a tool
    /// acknowledgement; nil means unknown and counts neither way.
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
                retriedCount += 1
            }
            if action.stateComparable {
                observe(state, countsAsAction: action.isActing)
            }
        case .failed:
            failures[action.signature, default: 0] += 1
            if action.isActing && action.stateComparable {
                observe(state, countsAsAction: true)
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

    /// Marks that another escalation mechanism already escalated this task, so
    /// subsequent stuck triggers return `.stop` instead of `.stepUp`.
    func markSteppedUp() {
        steppedUp = true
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
        retriedCount = 0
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
                       "already has the owner's text", "speaking", "paused",
                       "look again", "stopped"] {
            if lower.contains(phrase) { return true }
        }
        return false
    }

    // MARK: - Real observation fingerprints

    private static let observationKeys: Set<String> = [
        "tree_markdown", "tree", "tree_text", "diff", "state_diff", "snapshot_diff",
        "new_state", "observed_state", "observed_tree", "elements_markdown", "text_tree",
        "ui_state", "accessibility_tree", "changeset",
    ]
    private static let observationContainers: Set<String> = [
        "observed", "observe", "observation", "observations", "result", "results",
        "steps", "state", "states", "diffs", "trees",
    ]
    private static let stateArrays: Set<String> = ["controls", "elements"]

    /// A fingerprint only for a real tree/diff observation from
    /// get_window_state or run_steps' observe. Acknowledgements, plain text
    /// and observations from other tools return nil ("unknown").
    static func observationFingerprint(tool: String, content: Any?) -> String? {
        let name = tool.lowercased().replacingOccurrences(of: "mcp__cua__", with: "")
        guard name == "get_window_state" || name == "run_steps" else { return nil }
        guard let raw = rawText(content), !raw.isEmpty else { return nil }
        if let data = raw.data(using: .utf8),
           let parsed = try? JSONSerialization.jsonObject(with: data),
           containsObservation(parsed) {
            let cleaned = canonicalJSON(parsed)
            if !cleaned.isEmpty { return String(cleaned.prefix(4000)) }
        }
        if let parsed = embeddedJSON(raw), containsObservation(parsed) {
            let cleaned = canonicalJSON(parsed)
            if !cleaned.isEmpty { return String(cleaned.prefix(4000)) }
        }
        guard isObservationText(raw) else { return nil }
        let clean = scrubTokens(raw.split(whereSeparator: \.isWhitespace).joined(separator: " "))
        guard !clean.isEmpty else { return nil }
        return String(clean.prefix(4000))
    }

    private static func rawText(_ content: Any?) -> String? {
        if let text = content as? String { return text }
        if let blocks = content as? [[String: Any]] {
            let text = blocks.compactMap { $0["text"] as? String }.joined(separator: "\n")
            return text.isEmpty ? nil : text
        }
        if let array = content as? [Any] {
            let text = array.compactMap { item -> String? in
                if let s = item as? String { return s }
                if let d = item as? [String: Any] { return d["text"] as? String }
                return nil
            }.joined(separator: "\n")
            return text.isEmpty ? nil : text
        }
        if let object = content as? [String: Any] {
            if let text = object["text"] as? String { return text }
            if let data = try? JSONSerialization.data(withJSONObject: object) {
                return String(data: data, encoding: .utf8)
            }
        }
        return nil
    }

    private static func containsObservation(_ value: Any) -> Bool {
        if let dict = value as? [String: Any] {
            for (key, item) in dict {
                let name = key.lowercased()
                if observationKeys.contains(name), hasContent(item) { return true }
                if stateArrays.contains(name), let array = item as? [Any], !array.isEmpty {
                    return true
                }
                if observationContainers.contains(name), containsObservation(item) { return true }
            }
            return false
        }
        if let array = value as? [Any] {
            return array.contains { containsObservation($0) }
        }
        return false
    }

    private static func hasContent(_ value: Any) -> Bool {
        if value is NSNull { return false }
        if let text = value as? String {
            return !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        }
        if let array = value as? [Any] { return !array.isEmpty }
        if let dict = value as? [String: Any] { return !dict.isEmpty }
        return true
    }

    private static func embeddedJSON(_ raw: String) -> Any? {
        guard let start = raw.firstIndex(where: { $0 == "{" || $0 == "[" }) else { return nil }
        let tail = String(raw[start...])
        func parse(_ text: String) -> Any? {
            guard let data = text.data(using: .utf8) else { return nil }
            return try? JSONSerialization.jsonObject(with: data)
        }
        if let parsed = parse(tail) { return parsed }
        if let end = tail.lastIndex(where: { $0 == "}" || $0 == "]" }),
           let parsed = parse(String(tail[...end])) {
            return parsed
        }
        return nil
    }

    private static func isObservationText(_ raw: String) -> Bool {
        let lower = raw.lowercased()
        if lower.contains("tree_markdown") || lower.contains("state_diff")
            || lower.contains("snapshot_diff") || lower.contains("observed_tree") {
            return true
        }
        if raw.range(of: #"snapshot_id\s*[=:]"#, options: [.regularExpression, .caseInsensitive]) != nil {
            return true
        }
        if raw.range(of: #"(?m)^\s*[-*]?\s*\[\d+\]\s+AX[A-Za-z]+"#, options: .regularExpression) != nil {
            return true
        }
        if lower.contains("\"diff\"") || lower.contains("\"tree\"") { return true }
        return false
    }

    private static func changingKey(_ key: String) -> Bool {
        let name = key.lowercased()
        if name == "id" || name == "ids" || name.hasSuffix("_id") { return true }
        return [
            "snapshot", "snapshots", "element_token", "element_tokens", "token", "tokens",
            "handle", "handles", "ref", "refs", "revision", "seq", "sequence",
            "request_id", "observation_id", "timestamp", "at", "now",
        ].contains(name)
    }

    private static func canonicalJSON(_ value: Any) -> String {
        if let dict = value as? [String: Any] {
            var parts: [String] = []
            for key in dict.keys.sorted() where !changingKey(key) {
                guard let item = dict[key], !(item is NSNull) else { continue }
                let child = canonicalJSON(item)
                if !child.isEmpty { parts.append("\(key.lowercased())=\(child)") }
            }
            return "{" + parts.joined(separator: ",") + "}"
        }
        if let array = value as? [Any] {
            let items = array.map(canonicalJSON).filter { !$0.isEmpty }
            return "[" + items.joined(separator: ",") + "]"
        }
        if let text = value as? String {
            return scrubTokens(text.split(whereSeparator: \.isWhitespace).joined(separator: " "))
        }
        if let number = value as? NSNumber { return number.stringValue }
        return ""
    }

    private static func scrubTokens(_ text: String) -> String {
        var result = text
        let passes: [(String, String)] = [
            (#"(?i)["']?(snapshot_id|element_token|token|handle|ref)["']?\s*[:=]\s*["']?[^"'\s,}\]]+["']?"#, "$1=*"),
            (#"\b(?:snap|s)[0-9A-Za-z_-]+:[0-9A-Za-z_-]+\b"#, "*"),
            (#"\bsnap[0-9A-Za-z_-]+\b"#, "*"),
            (#"\bs[0-9a-f]{4,}\b"#, "*"),
            (#"(?i)\b(?:id|ref)=[^\s,\]]+"#, "id=*"),
        ]
        for (pattern, replacement) in passes {
            result = result.replacingOccurrences(
                of: pattern, with: replacement, options: [.regularExpression, .caseInsensitive])
        }
        return result
    }

    // MARK: - State

    private func remember(_ action: StuckAction) {
        if recent.last != action.signature {
            recent.append(action.signature)
        }
        if recent.count > 8 { recent.removeFirst(recent.count - 8) }
    }

    /// Only real observations reach here. Equally observed states count as no
    /// change only for acting actions; a read refreshes the baseline without
    /// counting as an action.
    private func observe(_ state: String?, countsAsAction: Bool) {
        guard let state else { return }
        if state == lastState {
            if countsAsAction { noChange += 1 }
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

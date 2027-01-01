import Foundation

// MARK: - Task slot & row model (pure, no AppKit, no PromptAgent)

/// Stable task identity shown to the owner for up to two concurrent workers.
/// Matches `WorkerCursorSlot` ("A" / "B", circle / diamond badges) without
/// pulling AppKit or geometry files into this pure model.
enum TaskSlot: String, Equatable, CaseIterable, Comparable {
    case a = "A"
    case b = "B"

    static func < (lhs: TaskSlot, rhs: TaskSlot) -> Bool {
        lhs.sortOrder < rhs.sortOrder
    }

    private var sortOrder: Int {
        switch self {
        case .a: return 0
        case .b: return 1
        }
    }

    var displayName: String {
        switch self {
        case .a: return "Task A"
        case .b: return "Task B"
        }
    }

    var lowerLabel: String {
        switch self {
        case .a: return "task A"
        case .b: return "task B"
        }
    }

    /// Distinct non-color badge shape matching `WorkerCursorView`.
    var badgeShapeName: String {
        switch self {
        case .a: return "circle"
        case .b: return "diamond"
        }
    }

    var logReasonCode: String {
        switch self {
        case .a: return "slot_a"
        case .b: return "slot_b"
        }
    }
}

/// High-level state shown on one task row.
enum TaskRowState: String, Equatable {
    case idle
    case working
    case waiting
    case paused
    case waitingForApproval = "waiting_for_approval"
    case done
    case stopped
    case failed

    var isActive: Bool {
        switch self {
        case .working, .waiting, .paused, .waitingForApproval:
            return true
        case .idle, .done, .stopped, .failed:
            return false
        }
    }

    var displayLabel: String {
        switch self {
        case .idle: return "Idle"
        case .working: return "Working"
        case .waiting: return "Waiting"
        case .paused: return "Paused"
        case .waitingForApproval: return "Waiting for approval"
        case .done: return "Done"
        case .stopped: return "Stopped"
        case .failed: return "Failed"
        }
    }
}

/// Plain snapshot of one worker's already-published state.
/// Derived with no model call and no screen read.
struct TaskRowInput: Equatable {
    let slot: TaskSlot
    let targetName: String
    let isRunning: Bool
    let isPaused: Bool
    let hasPendingApproval: Bool
    let lastStep: String?
    let waitNotice: String?
    let pauseReason: String?
    let approvalReason: String?
    let message: String?
    let terminalState: TaskRowState?

    init(
        slot: TaskSlot,
        targetName: String,
        isRunning: Bool,
        isPaused: Bool,
        hasPendingApproval: Bool,
        lastStep: String? = nil,
        waitNotice: String? = nil,
        pauseReason: String? = nil,
        approvalReason: String? = nil,
        message: String? = nil,
        terminalState: TaskRowState? = nil
    ) {
        self.slot = slot
        self.targetName = targetName
        self.isRunning = isRunning
        self.isPaused = isPaused
        self.hasPendingApproval = hasPendingApproval
        self.lastStep = lastStep
        self.waitNotice = waitNotice
        self.pauseReason = pauseReason
        self.approvalReason = approvalReason
        self.message = message
        self.terminalState = terminalState
    }
}

/// Derived UI model for one task row in the panel.
struct TaskRowModel: Equatable, Identifiable {
    var id: String { slot.rawValue }
    let slot: TaskSlot
    let targetName: String
    let activity: String
    let waitReason: String?
    let state: TaskRowState
    let showPause: Bool
    let showResume: Bool
    let showStop: Bool

    var hasButtons: Bool {
        showPause || showResume || showStop
    }

    var badgeShapeName: String {
        slot.badgeShapeName
    }

    private var targetSuffix: String {
        targetName.isEmpty ? "" : ", \(targetName)"
    }

    var stopAccessibilityLabel: String {
        "Stop \(slot.lowerLabel)\(targetSuffix)"
    }

    var pauseAccessibilityLabel: String {
        "Pause \(slot.lowerLabel)\(targetSuffix)"
    }

    var resumeAccessibilityLabel: String {
        "Resume \(slot.lowerLabel)\(targetSuffix)"
    }

    var rowAccessibilityLabel: String {
        var parts: [String] = [slot.displayName]
        if !targetName.isEmpty { parts.append(targetName) }
        parts.append(state.displayLabel)
        if !activity.isEmpty { parts.append(activity) }
        if let waitReason, !waitReason.isEmpty { parts.append(waitReason) }
        return parts.joined(separator: ", ")
    }
}

/// Pure builder for task rows and panel control visibility.
enum TaskControlsBuilder {
    static func buildRow(_ input: TaskRowInput) -> TaskRowModel {
        let target = input.targetName.trimmingCharacters(in: .whitespacesAndNewlines)
        let waitNotice = nonEmpty(input.waitNotice)
        let pauseReason = nonEmpty(input.pauseReason)
        let approvalReason = nonEmpty(input.approvalReason)
        let lastStep = nonEmpty(input.lastStep)
        let message = nonEmpty(input.message)

        let state: TaskRowState
        let activity: String
        let waitReason: String?
        let showPause: Bool
        let showResume: Bool
        let showStop: Bool

        if input.isRunning && input.hasPendingApproval {
            state = .waitingForApproval
            activity = lastStep ?? "Waiting for your choice"
            waitReason = approvalReason ?? "Waiting for your approval"
            showPause = false
            // Generic Resume must never confirm or bypass an open approval card.
            showResume = false
            showStop = true
        } else if input.isRunning && input.isPaused {
            state = .paused
            activity = lastStep ?? "Paused"
            waitReason = pauseReason ?? "Paused. Press Resume to continue."
            showPause = false
            showResume = true
            showStop = true
        } else if input.isRunning && waitNotice != nil {
            state = .waiting
            activity = lastStep ?? "Waiting…"
            waitReason = waitNotice
            showPause = true
            showResume = false
            showStop = true
        } else if !input.isRunning && waitNotice != nil {
            state = .waiting
            activity = "Waiting…"
            waitReason = waitNotice
            showPause = false
            showResume = false
            showStop = true
        } else if input.isRunning {
            state = .working
            activity = lastStep ?? "Working…"
            waitReason = nil
            showPause = true
            showResume = false
            showStop = true
        } else if let terminal = input.terminalState {
            switch terminal {
            case .done:
                state = .done
                activity = message ?? "Done"
            case .stopped:
                state = .stopped
                activity = message ?? "Stopped"
            case .failed:
                state = .failed
                activity = message ?? "Failed"
            default:
                state = .idle
                activity = "Ready"
            }
            waitReason = nil
            showPause = false
            showResume = false
            showStop = false
        } else {
            state = .idle
            activity = "Ready"
            waitReason = nil
            showPause = false
            showResume = false
            showStop = false
        }

        return TaskRowModel(
            slot: input.slot,
            targetName: target,
            activity: activity,
            waitReason: waitReason,
            state: state,
            showPause: showPause,
            showResume: showResume,
            showStop: showStop
        )
    }

    static func buildRows(_ inputs: [TaskRowInput]) -> [TaskRowModel] {
        inputs.map(buildRow).sorted { $0.slot < $1.slot }
    }

    /// Shows rows only when two workers are registered and at least one is busy,
    /// paused, or waiting.
    static func shouldShowRows(inputs: [TaskRowInput]) -> Bool {
        guard inputs.count >= 2 else { return false }
        return inputs.contains { buildRow($0).state.isActive }
    }

    /// Stop All is always shown while anything runs, waits, is paused, or is
    /// being planned.
    static func shouldShowStopAll(inputs: [TaskRowInput], isPlanningSplit: Bool) -> Bool {
        if isPlanningSplit { return true }
        return inputs.contains { buildRow($0).state.isActive }
    }

    private static func nonEmpty(_ text: String?) -> String? {
        guard let trimmed = text?.trimmingCharacters(in: .whitespacesAndNewlines),
              !trimmed.isEmpty else {
            return nil
        }
        return trimmed
    }
}

// MARK: - Pure message router

/// Minimal live state of one worker passed into `TaskMessageRouter`.
struct TaskRouteTarget: Equatable {
    let slot: TaskSlot
    let targetName: String
    let isBusy: Bool
    let isPaused: Bool
    let hasPendingApproval: Bool

    init(
        slot: TaskSlot,
        targetName: String,
        isBusy: Bool,
        isPaused: Bool = false,
        hasPendingApproval: Bool = false
    ) {
        self.slot = slot
        self.targetName = targetName
        self.isBusy = isBusy
        self.isPaused = isPaused
        self.hasPendingApproval = hasPendingApproval
    }
}

/// Pure routing decision for typed text or finished speech.
enum TaskRouteDecision: Equatable {
    case task(slot: TaskSlot, text: String, hadExplicitName: Bool)
    case stopTask(slot: TaskSlot)
    case stopAll
    case ask(candidates: [TaskSlot], text: String, reason: String)
    case focused(text: String)
}

/// Deterministic router for typed text and finished speech across two workers.
/// Never guesses when ambiguous, never sends to both, and never treats letters
/// inside ordinary phrases or quoted text as task names.
enum TaskMessageRouter {
    private static let leadingFillers: Set<String> = [
        "hey", "hi", "hello", "deskagent", "please", "ok", "okay", "um", "uh",
        "well", "so", "actually", "wait", "no", "sorry", "nope",
    ]

    private static let directingPrefixes: [[String]] = [
        ["send", "to"],
        ["change"], ["update"], ["redirect"], ["switch"], ["move"], ["tell"],
        ["ask"], ["fix"], ["retry"], ["pause"], ["resume"], ["continue"],
        ["for"], ["in"], ["on"], ["to"],
    ]
    /// After these a bare letter is a name only when it stands apart ("in B, …"):
    /// "in B minor" and "for B vitamins" are ordinary words.
    private static let prepositions: Set<String> = ["for", "in", "on", "to"]
    /// After these a bare letter needs "to", "so", a separator or the end behind
    /// it: "change B to …" names a task, "change B flat" does not.
    private static let valueVerbs: Set<String> = ["change", "update", "switch", "move"]

    private static let stopPrefixes: [[String]] = [
        ["wait", "stop"],
        ["stop"],
        ["cancel"],
    ]

    private static let stopTrailingFillers: Set<String> = [
        "please", "now", "task", "tasks", "it", "that", "this", "the", "all", "both", "everything",
    ]
    /// Verbs that change something already under way. With two busy tasks and no
    /// name they are never a clearly new request.
    private static let ongoingVerbs: Set<String> = [
        "change", "update", "fix", "undo", "redo", "retry", "replace", "keep", "use", "try",
        "continue", "resume", "pause", "leave", "redirect", "stop", "cancel",
    ]

    private static let requestVerbs: Set<String> = [
        "open", "launch", "switch", "go", "write", "type", "draft", "draw",
        "make", "create", "find", "search", "show", "read", "email", "send",
        "click", "double", "tap", "press", "calculate", "compute", "play",
        "stop", "close", "delete", "remove", "erase", "buy", "set", "add",
        "put", "move", "resize", "drag", "turn", "change", "save", "look",
        "check", "start", "run", "tell", "explain", "summarize", "summarise",
        "translate", "copy", "paste", "cut", "rename", "scroll", "select",
        "bring", "fill", "count", "pause", "resume", "continue", "undo",
        "clear", "edit", "replace", "insert", "zoom", "navigate", "visit",
        "browse", "download", "upload", "print", "share", "reply", "forward",
        "call", "schedule", "cancel", "quit", "hide", "minimize", "maximize",
        "focus", "highlight", "format", "sort", "filter", "increase", "decrease",
        "ask", "give", "keep", "leave", "use", "try", "help", "update",
        "redirect", "pick", "choose", "compare", "list", "fetch", "pull",
        "push", "refresh", "reload", "get",
    ]

    private static let questionWords: Set<String> = [
        "what", "whats", "who", "whose", "when", "where", "which", "how", "why",
    ]

    private static let correctionStarts: [[String]] = [
        ["no"], ["nope"], ["wait"], ["actually"], ["instead"], ["sorry"],
        ["not", "that"], ["not", "this"], ["i", "mean"], ["wrong"],
        ["the", "other"], ["try", "again"], ["do", "it", "again"],
        ["fix", "it"], ["fix", "that"], ["undo"],
    ]

    private static let nonArticleASuccessors: Set<String> = [
        "to", "so", "instead", "and", "then", "now", "please", "or", "but",
    ]

    /// Routes `text` for the given workers. When `isPartial` is true, never
    /// stops a single task or commits a route beyond what today's speech path does.
    static func route(
        text rawText: String,
        workers: [TaskRouteTarget],
        isPartial: Bool = false
    ) -> TaskRouteDecision {
        let trimmed = rawText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            return .focused(text: "")
        }
        guard !isPartial else {
            return .focused(text: trimmed)
        }

        let ordered = workers.sorted { $0.slot < $1.slot }
        let busy = ordered.filter { $0.isBusy || $0.isPaused || $0.hasPendingApproval }

        // Mask quoted spans so quoted task names or "stop B" never trigger routing.
        let unquoted = maskQuotes(trimmed)
        let tokens = tokenize(unquoted)

        guard !tokens.isEmpty else {
            return routeFallback(trimmed: trimmed, unquoted: unquoted, tokens: tokens, busy: busy, ordered: ordered)
        }

        // 1. Stop / cancel commands (typed and finished speech).
        if let stopDecision = parseStopCommand(rawText: trimmed, unquoted: unquoted, tokens: tokens, workers: ordered) {
            return stopDecision
        }

        // 2. Explicit task slot or target name in an addressing position.
        if let addressed = parseAddressedTask(rawText: trimmed, unquoted: unquoted, tokens: tokens, workers: ordered) {
            return addressed
        }

        // 3. Fallback based on how many tasks are active.
        return routeFallback(trimmed: trimmed, unquoted: unquoted, tokens: tokens, busy: busy, ordered: ordered)
    }

    private struct WordToken {
        let raw: String
        let lower: String
        let start: String.Index
        let end: String.Index
        let trailingPunct: Character?
    }

    private static func isWordChar(_ ch: Character) -> Bool {
        ch.isLetter || ch.isNumber
    }

    /// Replaces characters inside quote pairs with spaces while preserving length/indices
    /// semantics for simple scanning. Apostrophes inside words (e.g. `don't`) are kept.
    static func maskQuotes(_ text: String) -> String {
        var chars = Array(text)
        var quoteChar: Character? = nil
        var i = 0
        while i < chars.count {
            let ch = chars[i]
            if let open = quoteChar {
                let isClose: Bool
                switch open {
                case "\"": isClose = ch == "\""
                case "“": isClose = ch == "”" || ch == "\""
                case "'":
                    if ch == "'" {
                        let nextIsWord = (i + 1 < chars.count) && isWordChar(chars[i + 1])
                        isClose = !nextIsWord
                    } else {
                        isClose = false
                    }
                case "‘":
                    isClose = ch == "’" || ch == "'"
                default:
                    isClose = false
                }
                chars[i] = " "
                if isClose { quoteChar = nil }
                i += 1
                continue
            }

            let isOpeningQuote: Bool
            if ch == "\"" || ch == "“" || ch == "‘" {
                isOpeningQuote = true
            } else if ch == "'" {
                let prevIsWord = (i > 0) && isWordChar(chars[i - 1])
                let nextIsWord = (i + 1 < chars.count) && isWordChar(chars[i + 1])
                // Treat single quote as opening quote only if not inside a contraction.
                isOpeningQuote = !prevIsWord && nextIsWord
            } else {
                isOpeningQuote = false
            }

            if isOpeningQuote {
                quoteChar = ch
                chars[i] = " "
            }
            i += 1
        }
        return String(chars)
    }

    private static func tokenize(_ text: String) -> [WordToken] {
        var tokens: [WordToken] = []
        var idx = text.startIndex
        while idx < text.endIndex {
            while idx < text.endIndex && !isWordChar(text[idx]) {
                idx = text.index(after: idx)
            }
            guard idx < text.endIndex else { break }
            let start = idx
            while idx < text.endIndex && isWordChar(text[idx]) {
                idx = text.index(after: idx)
            }
            let end = idx
            var trailing: Character? = nil
            var scan = end
            while scan < text.endIndex && text[scan].isWhitespace {
                scan = text.index(after: scan)
            }
            if scan < text.endIndex && !isWordChar(text[scan]) {
                trailing = text[scan]
            }
            let raw = String(text[start..<end])
            tokens.append(WordToken(
                raw: raw,
                lower: raw.lowercased(),
                start: start,
                end: end,
                trailingPunct: trailing
            ))
        }
        return tokens
    }

    private static func stripLeadingFillers(_ tokens: [WordToken], stopAtWait: Bool = false) -> Int {
        var i = 0
        while i < tokens.count {
            let word = tokens[i].lower
            if stopAtWait && word == "wait" {
                break
            }
            if leadingFillers.contains(word) {
                i += 1
                continue
            }
            break
        }
        return i
    }

    private static func matchPrefix(_ tokens: [WordToken], at start: Int, prefixes: [[String]]) -> Int? {
        for prefix in prefixes {
            guard start + prefix.count <= tokens.count else { continue }
            var matched = true
            for offset in 0..<prefix.count {
                if tokens[start + offset].lower != prefix[offset] {
                    matched = false
                    break
                }
            }
            if matched { return prefix.count }
        }
        return nil
    }

    private static func parseStopCommand(
        rawText: String,
        unquoted: String,
        tokens: [WordToken],
        workers: [TaskRouteTarget]
    ) -> TaskRouteDecision? {
        let start = stripLeadingFillers(tokens, stopAtWait: true)
        guard start < tokens.count else { return nil }
        guard let prefixLen = matchPrefix(tokens, at: start, prefixes: stopPrefixes) else {
            return nil
        }
        let after = start + prefixLen
        // "stop", "cancel", "wait stop" (with optional trailing "please"/"now"),
        // only when there is no masked quoted text after the verb.
        let afterVerbOffset = unquoted.distance(from: unquoted.startIndex, to: tokens[after - 1].end)
        let rawAfterVerb = afterVerbOffset <= rawText.count
            ? String(rawText[rawText.index(rawText.startIndex, offsetBy: afterVerbOffset)...])
            : ""
        let hasQuotedAfter = rawAfterVerb.contains { "\"“”‘’'".contains($0) }
        let remaining = tokens[after...]
        if !hasQuotedAfter && remaining.allSatisfy({ stopTrailingFillers.contains($0.lower) }) {
            return .stopAll
        }

        // Reject negated/unrelated phrases like "stop a timer".
        if let slotMatch = parseSlot(tokens: tokens, at: after, allowLowercaseBareA: remaining.count == 1, strictEnd: true) {
            let afterSlot = slotMatch.endIndex
            if afterSlot == tokens.count
                || tokens[afterSlot...].allSatisfy({ $0.lower == "please" || $0.lower == "now" }) {
                return .stopTask(slot: slotMatch.slot)
            }
        }

        // Target name match after "stop" / "cancel" / "wait stop".
        let targetMatches = matchTargetName(in: tokens, startingAt: after, workers: workers)
        if let targetMatch = targetMatches {
            let afterTarget = targetMatch.endIndex
            if afterTarget == tokens.count
                || tokens[afterTarget...].allSatisfy({ $0.lower == "please" || $0.lower == "now" }) {
                if targetMatch.slots.count == 1, let only = targetMatch.slots.first {
                    return .stopTask(slot: only)
                }
                let names = targetMatch.matchedName
                return .ask(
                    candidates: targetMatch.slots.sorted(),
                    text: rawText,
                    reason: "Both tasks are in \(names). Which one should stop?"
                )
            }
        }

        // "stop" with something else (e.g. "stop playing music", "stop plan B") is ordinary text.
        return nil
    }

    private struct SlotMatch {
        let slot: TaskSlot
        let endIndex: Int
        let explicitTaskWord: Bool
    }

    private static func parseSlot(
        tokens: [WordToken],
        at index: Int,
        allowLowercaseBareA: Bool,
        strictEnd: Bool = false
    ) -> SlotMatch? {
        guard index < tokens.count else { return nil }
        let tok = tokens[index]

        // "task A" / "task B" (any case).
        if tok.lower == "task", index + 1 < tokens.count {
            let next = tokens[index + 1]
            if next.lower == "a" { return SlotMatch(slot: .a, endIndex: index + 2, explicitTaskWord: true) }
            if next.lower == "b" { return SlotMatch(slot: .b, endIndex: index + 2, explicitTaskWord: true) }
        }

        // "the first one" / "first one" / "first task" / "the second one" / "second one" / "second task".
        if tok.lower == "the", index + 2 < tokens.count {
            let mid = tokens[index + 1].lower
            let end = tokens[index + 2].lower
            if mid == "first", (end == "one" || end == "task") {
                return SlotMatch(slot: .a, endIndex: index + 3, explicitTaskWord: true)
            }
            if mid == "second", (end == "one" || end == "task") {
                return SlotMatch(slot: .b, endIndex: index + 3, explicitTaskWord: true)
            }
        }
        if index + 1 < tokens.count {
            let first = tok.lower
            let second = tokens[index + 1].lower
            if first == "first", (second == "one" || second == "task") {
                return SlotMatch(slot: .a, endIndex: index + 2, explicitTaskWord: true)
            }
            if first == "second", (second == "one" || second == "task") {
                return SlotMatch(slot: .b, endIndex: index + 2, explicitTaskWord: true)
            }
        }

        // Bare "B" / "b".
        if tok.lower == "b" {
            return SlotMatch(slot: .b, endIndex: index + 1, explicitTaskWord: false)
        }

        // Bare "A" / "a": guard carefully against the English indefinite article "a".
        if tok.lower == "a" {
            if strictEnd {
                let isUpper = tok.raw == "A"
                if isUpper || allowLowercaseBareA {
                    return SlotMatch(slot: .a, endIndex: index + 1, explicitTaskWord: false)
                }
                return nil
            }
            let isUpper = tok.raw == "A"
            let hasSep = tok.trailingPunct == ":" || tok.trailingPunct == "," || tok.trailingPunct == ";"
            let nextLower = (index + 1 < tokens.count) ? tokens[index + 1].lower : nil
            let followedByNonArticle = nextLower == nil || nonArticleASuccessors.contains(nextLower!)
            if isUpper || hasSep || (allowLowercaseBareA && followedByNonArticle) {
                return SlotMatch(slot: .a, endIndex: index + 1, explicitTaskWord: false)
            }
        }

        return nil
    }

    private struct TargetMatch {
        let slots: [TaskSlot]
        let endIndex: Int
        let matchedName: String
    }

    /// Matches a worker's target name starting at `startingAt` as whole Unicode words.
    /// Prefers the longest target name so "Mail Archive" wins over "Mail".
    /// If multiple workers share the exact same longest name, returns all matching slots.
    private static func matchTargetName(
        in tokens: [WordToken],
        startingAt index: Int,
        workers: [TaskRouteTarget]
    ) -> TargetMatch? {
        guard index < tokens.count else { return nil }
        struct Candidate {
            let slot: TaskSlot
            let name: String
            let words: [String]
        }
        let candidates: [Candidate] = workers.compactMap { worker in
            let clean = worker.targetName.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !clean.isEmpty else { return nil }
            let words = tokenize(clean).map(\.lower)
            guard !words.isEmpty else { return nil }
            return Candidate(slot: worker.slot, name: clean, words: words)
        }
        let maxLen = candidates.compactMap { cand -> Int? in
            let count = cand.words.count
            guard index + count <= tokens.count else { return nil }
            for offset in 0..<count where tokens[index + offset].lower != cand.words[offset] {
                return nil
            }
            return count
        }.max()
        guard let bestLen = maxLen else { return nil }
        let matched = candidates.filter { cand in
            guard cand.words.count == bestLen, index + bestLen <= tokens.count else { return false }
            for offset in 0..<bestLen where tokens[index + offset].lower != cand.words[offset] {
                return false
            }
            return true
        }
        guard let first = matched.first else { return nil }
        let slots = Array(Set(matched.map(\.slot))).sorted()
        return TargetMatch(slots: slots, endIndex: index + bestLen, matchedName: first.name)
    }

    private static func parseAddressedTask(
        rawText: String,
        unquoted: String,
        tokens: [WordToken],
        workers: [TaskRouteTarget]
    ) -> TaskRouteDecision? {
        let start = stripLeadingFillers(tokens, stopAtWait: false)
        guard start < tokens.count else { return nil }

        // Both tasks named in one message: never send it to both, never pick one.
        let mentioned = mentionedTasks(tokens)
        if mentioned.count > 1 {
            return .ask(candidates: mentioned.sorted(), text: rawText, reason: "You named both tasks. Which one is this for?")
        }

        // Pattern A: Leading "task A ...", "task B ...", "the first one ...", "the second one ...",
        // or "A: ..." / "B: ..." / "A, ..." / "B, ...".
        if let direct = parseSlot(tokens: tokens, at: start, allowLowercaseBareA: false) {
            let sep = tokens[direct.endIndex - 1].trailingPunct
            let explicitSeparator = sep == ":" || sep == "," || sep == ";"
            if direct.explicitTaskWord || explicitSeparator {
                return addressed(
                    slot: direct.slot, rawText: rawText, unquoted: unquoted,
                    tokens: tokens, endIndex: direct.endIndex, stripLeadingTo: false
                )
            }
        }

        // Pattern B: Directing verb + slot or target name (e.g. "change B to ...", "in Mail Archive, ...").
        if let prefixLen = matchPrefix(tokens, at: start, prefixes: directingPrefixes) {
            let afterPrefix = start + prefixLen
            let isInOrFor = ["for", "in", "on", "to"].contains(tokens[start].lower)
            if let slotMatch = parseSlot(
                tokens: tokens,
                at: afterPrefix,
                allowLowercaseBareA: !isInOrFor
            ), slotMatch.explicitTaskWord
                || bareLetterIsName(tokens: tokens, letterAt: slotMatch.endIndex - 1, verb: tokens[start].lower) {
                return addressed(
                    slot: slotMatch.slot, rawText: rawText, unquoted: unquoted,
                    tokens: tokens, endIndex: slotMatch.endIndex, stripLeadingTo: true
                )
            }
            if let targetMatch = matchTargetName(in: tokens, startingAt: afterPrefix, workers: workers) {
                if targetMatch.slots.count == 1, let only = targetMatch.slots.first {
                    return addressed(
                        slot: only, rawText: rawText, unquoted: unquoted,
                        tokens: tokens, endIndex: targetMatch.endIndex, stripLeadingTo: true
                    )
                }
                return .ask(
                    candidates: targetMatch.slots,
                    text: rawText,
                    reason: "Both tasks are in \(targetMatch.matchedName). Which one?"
                )
            }
        }

        // Pattern C: Leading target name with ":" or "," separator (e.g. "Notes: add milk", "Mail Archive, search").
        if let targetMatch = matchTargetName(in: tokens, startingAt: start, workers: workers) {
            let sep = tokens[targetMatch.endIndex - 1].trailingPunct
            if sep == ":" || sep == "," || sep == ";" {
                if targetMatch.slots.count == 1, let only = targetMatch.slots.first {
                    return addressed(
                        slot: only, rawText: rawText, unquoted: unquoted,
                        tokens: tokens, endIndex: targetMatch.endIndex, stripLeadingTo: false
                    )
                }
                return .ask(
                    candidates: targetMatch.slots,
                    text: rawText,
                    reason: "Both tasks are in \(targetMatch.matchedName). Which one?"
                )
            }
        }

        // Pattern D: a busy task named anywhere else ("make the text bigger in task B").
        if let only = mentioned.first,
           workers.contains(where: { $0.slot == only && ($0.isBusy || $0.isPaused || $0.hasPendingApproval) }) {
            return .task(slot: only, text: rawText, hadExplicitName: true)
        }

        return nil
    }

    /// Tasks named with the word "task" anywhere outside quotes. "a task a friend
    /// can do" names none: a lowercase "a" counts only when nothing follows it.
    private static func mentionedTasks(_ tokens: [WordToken]) -> Set<TaskSlot> {
        var found: Set<TaskSlot> = []
        for index in tokens.indices.dropLast() where tokens[index].lower == "task" {
            let letter = tokens[index + 1]
            if letter.lower == "b" { found.insert(.b) }
            if letter.lower == "a", letter.raw == "A" || index + 2 == tokens.count || index == 0 {
                found.insert(.a)
            }
        }
        return found
    }

    private static func bareLetterIsName(tokens: [WordToken], letterAt index: Int, verb: String) -> Bool {
        let separated = tokens[index].trailingPunct.map { ":,;—–".contains($0) } ?? false
        if separated || index + 1 == tokens.count { return true }
        if prepositions.contains(verb) { return false }
        if valueVerbs.contains(verb) { return nonArticleASuccessors.contains(tokens[index + 1].lower) }
        return true
    }

    /// The decision for a message that names one task: a stop of that task, or
    /// its words without the name when the rest still is a complete request.
    private static func addressed(
        slot: TaskSlot,
        rawText: String,
        unquoted: String,
        tokens: [WordToken],
        endIndex: Int,
        stripLeadingTo: Bool
    ) -> TaskRouteDecision {
        let rest = tokens[endIndex...].map(\.lower).filter { !["please", "now", "to", "it"].contains($0) }
        if rest == ["stop"] || rest == ["cancel"] { return .stopTask(slot: slot) }
        let text = resolveRemainingText(
            rawText: rawText,
            unquoted: unquoted,
            afterToken: tokens[endIndex - 1],
            stripLeadingTo: stripLeadingTo
        )
        return .task(slot: slot, text: text, hadExplicitName: true)
    }

    /// Strips the addressing prefix only if the remaining words still form a
    /// complete request; if unsure, keeps all of the owner's words.
    private static func resolveRemainingText(
        rawText: String,
        unquoted: String,
        afterToken: WordToken,
        stripLeadingTo: Bool
    ) -> String {
        let offset = unquoted.distance(from: unquoted.startIndex, to: afterToken.end)
        guard offset <= rawText.count else { return rawText }
        var tail = String(rawText[rawText.index(rawText.startIndex, offsetBy: offset)...])
        let leadingPunct = CharacterSet.whitespacesAndNewlines.union(CharacterSet(charactersIn: ":,;—–-"))
        tail = tail.trimmingCharacters(in: leadingPunct)
        var checkTail = tail
        if stripLeadingTo {
            let lower = checkTail.lowercased()
            if lower.hasPrefix("to ") {
                checkTail = String(checkTail.dropFirst(3)).trimmingCharacters(in: .whitespacesAndNewlines)
                tail = checkTail
            }
        }
        guard !checkTail.isEmpty, looksLikeCompleteRequest(checkTail) else {
            return rawText
        }
        return tail
    }

    static func looksLikeCompleteRequest(_ text: String) -> Bool {
        let cleaned = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !cleaned.isEmpty else { return false }
        let words = tokenize(cleaned).map(\.lower)
        guard words.count >= 2 else { return false }
        var idx = 0
        while idx < words.count && ["please", "actually", "instead", "no", "wait", "just"].contains(words[idx]) {
            idx += 1
        }
        guard idx < words.count else { return false }
        let remainingCount = words.count - idx
        guard remainingCount >= 2 else { return false }
        let first = words[idx]
        if requestVerbs.contains(first) { return true }
        if ["can", "could", "would", "will"].contains(first), idx + 1 < words.count, words[idx + 1] == "you" {
            return true
        }
        if questionWords.contains(first), remainingCount >= 3 { return true }
        return false
    }

    private static func isClearlyNewRequest(_ tokens: [WordToken]) -> Bool {
        guard !tokens.isEmpty else { return false }
        let words = tokens.map(\.lower)
        if correctionStarts.contains(where: { words.starts(with: $0) }) { return false }
        // References to an unspecified ongoing item are corrections, not new requests.
        let lowerJoined = " " + words.joined(separator: " ") + " "
        if lowerJoined.contains(" the other ")
            || lowerJoined.contains(" that one ")
            || lowerJoined.contains(" this one ")
            || lowerJoined.contains(" instead ") {
            return false
        }
        let first = words[0]
        if ongoingVerbs.contains(first) { return false }
        if requestVerbs.contains(first) {
            // "change it to..." / "send that" / "make this blue" refer to an existing task.
            return !(words.count >= 2 && ["it", "that", "this", "them", "those", "these"].contains(words[1]))
        }
        if ["can", "could", "would", "will", "please"].contains(first) {
            return words.count >= 3
        }
        if questionWords.contains(first), words.count >= 3 {
            return true
        }
        return false
    }

    private static func routeFallback(
        trimmed: String,
        unquoted: String,
        tokens: [WordToken],
        busy: [TaskRouteTarget],
        ordered: [TaskRouteTarget]
    ) -> TaskRouteDecision {
        _ = unquoted
        // 0 busy workers: ordinary new request path.
        if busy.isEmpty {
            return .focused(text: trimmed)
        }
        // A clearly new request goes the ordinary way.
        if isClearlyNewRequest(tokens) {
            return .focused(text: trimmed)
        }
        // 1 busy worker and no task name: that worker gets the text, as today.
        if busy.count == 1, let only = busy.first {
            return .task(slot: only.slot, text: trimmed, hadExplicitName: false)
        }
        // 2 busy workers and nothing that says which one: hold the words and ask.
        let candidates = busy.map(\.slot).sorted()
        let reason = sharedTargetName(busy).map { "Both tasks are in \($0). Which one?" }
            ?? "Which task is this for?"
        return .ask(candidates: candidates, text: trimmed, reason: reason)
    }

    private static func sharedTargetName(_ workers: [TaskRouteTarget]) -> String? {
        guard workers.count >= 2 else { return nil }
        let names = workers.map { $0.targetName.trimmingCharacters(in: .whitespacesAndNewlines) }
        guard let first = names.first, !first.isEmpty else { return nil }
        let lowerFirst = first.lowercased()
        if names.allSatisfy({ $0.lowercased() == lowerFirst }) {
            return first
        }
        return nil
    }
}

// MARK: - Held route question state (pure, fake-clock friendly)

struct TaskRouteQuestion: Equatable, Identifiable {
    let id: String
    let candidates: [TaskSlot]
    let text: String
    let reason: String
    let createdAt: TimeInterval
    let expiresAt: TimeInterval
    let pendingSpeechInterrupt: Bool
}

enum TaskRouteQuestionResolution: Equatable {
    case sent(slot: TaskSlot, text: String, pendingSpeechInterrupt: Bool)
    case droppedEscape(notice: String)
    case droppedExpired(notice: String)
    case ignored
}

/// Holds an ambiguous message unsent for at most 30 seconds until the owner
/// picks a task, presses Escape, or lets it expire. Never guesses or auto-sends.
final class TaskRouteQuestionState {
    static let defaultTimeout: TimeInterval = 30.0
    static let droppedEscapeNotice = "Dropped unsent message."
    static let droppedExpiredNotice = "Message expired and was not sent."

    private let clock: () -> TimeInterval
    private let timeout: TimeInterval
    private(set) var current: TaskRouteQuestion?

    init(
        timeout: TimeInterval = TaskRouteQuestionState.defaultTimeout,
        clock: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }
    ) {
        self.timeout = max(0.01, timeout)
        self.clock = clock
    }

    @discardableResult
    func ask(
        candidates: [TaskSlot],
        text: String,
        reason: String,
        pendingSpeechInterrupt: Bool = false
    ) -> TaskRouteQuestion {
        let now = clock()
        let question = TaskRouteQuestion(
            id: UUID().uuidString.lowercased(),
            candidates: Array(Set(candidates)).sorted(),
            text: text,
            reason: reason,
            createdAt: now,
            expiresAt: now + timeout,
            pendingSpeechInterrupt: pendingSpeechInterrupt
        )
        current = question
        return question
    }

    func answer(questionID: String? = nil, slot: TaskSlot) -> TaskRouteQuestionResolution {
        if case .droppedExpired(let notice) = expireIfNeeded() {
            return .droppedExpired(notice: notice)
        }
        guard let question = current else { return .ignored }
        if let questionID, questionID != question.id { return .ignored }
        guard question.candidates.contains(slot) else { return .ignored }
        current = nil
        return .sent(slot: slot, text: question.text, pendingSpeechInterrupt: question.pendingSpeechInterrupt)
    }

    func cancelForEscape() -> TaskRouteQuestionResolution {
        guard current != nil else { return .ignored }
        current = nil
        return .droppedEscape(notice: Self.droppedEscapeNotice)
    }

    func clear() {
        current = nil
    }

    func expireIfNeeded() -> TaskRouteQuestionResolution {
        guard let question = current else { return .ignored }
        if clock() >= question.expiresAt {
            current = nil
            return .droppedExpired(notice: Self.droppedExpiredNotice)
        }
        return .ignored
    }
}

// MARK: - Serialized approval card queue (pure, fake-clock friendly)

enum ApprovalCardKind: String, Equatable {
    case foregroundOnce = "foreground_once"
    case guardedSession = "guarded_session"
}

struct ApprovalCardBinding: Equatable {
    let workerID: String
    let runID: Int
    let pid: pid_t
    let processStartNs: Int
    let windowID: Int
    let argumentsDigest: String?
}

struct ApprovalCard: Equatable, Identifiable {
    static let unknownRecipient = "None known"

    let id: String
    let kind: ApprovalCardKind
    let slot: TaskSlot?
    let target: String
    let recipient: String
    let preview: String
    let confirmTitle: String
    let declineTitle: String
    let lifetime: TimeInterval
    let binding: ApprovalCardBinding
    var shownAt: TimeInterval?
    var expiresAt: TimeInterval?

    init(
        id: String = UUID().uuidString.lowercased(),
        kind: ApprovalCardKind,
        slot: TaskSlot?,
        target: String,
        recipient: String?,
        preview: String,
        confirmTitle: String,
        declineTitle: String,
        lifetime: TimeInterval = TaskApprovalQueue.defaultLifetime,
        binding: ApprovalCardBinding
    ) {
        self.id = id
        self.kind = kind
        self.slot = slot
        let cleanTarget = target.trimmingCharacters(in: .whitespacesAndNewlines)
        self.target = cleanTarget.isEmpty ? "Unknown target" : cleanTarget
        let cleanRecipient = recipient?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        self.recipient = (cleanRecipient.isEmpty || cleanRecipient == "—") ? Self.unknownRecipient : cleanRecipient
        self.preview = preview.trimmingCharacters(in: .whitespacesAndNewlines)
        self.confirmTitle = confirmTitle
        self.declineTitle = declineTitle
        self.lifetime = max(0.01, lifetime)
        self.binding = binding
        self.shownAt = nil
        self.expiresAt = nil
    }

    func remainingSeconds(now: TimeInterval) -> TimeInterval {
        guard let expiresAt else { return lifetime }
        return max(0, expiresAt - now)
    }

    func isConfirmDelayElapsed(now: TimeInterval, minimumDelay: TimeInterval = TaskApprovalQueue.minimumConfirmDelay) -> Bool {
        guard let shownAt else { return false }
        return now - shownAt >= minimumDelay
    }
}

/// Only a click or key press directly on the visible card's own button can confirm.
/// Return in the text field, voice, typed text, or generic Resume have no case here.
enum ApprovalConfirmSource: Equatable {
    case buttonClick(pointerDownAt: TimeInterval)
    case buttonKeyPress(at: TimeInterval)
}

enum ApprovalRefusalReason: String, Equatable {
    case noActiveCard = "no_active_card"
    case wrongID = "wrong_id"
    case alreadyUsed = "already_used"
    case expired = "expired"
    case tooSoon = "too_soon"
    case clickStartedBeforeShown = "click_before_shown"
    case invalidBinding = "invalid_binding"
    case stopped = "stopped"
    case pausedByOwner = "paused_by_owner"
    case redirected = "redirected"
}

enum ApprovalQueueDecision: Equatable {
    case approved(card: ApprovalCard)
    case declined(card: ApprovalCard)
    case expired(card: ApprovalCard)
    case cancelled(card: ApprovalCard, reason: ApprovalRefusalReason)
    case refused(reason: ApprovalRefusalReason)
}

/// Serializes approval cards across two workers and the guarded session sheet so
/// at most one card is ever visible. Lifetime starts when a card becomes visible,
/// never while queued. Nothing ever expires into a yes.
final class TaskApprovalQueue {
    static let defaultLifetime: TimeInterval = 30.0
    static let minimumConfirmDelay: TimeInterval = 0.5
    private static let maxUsedIDHistory = 512

    private let clock: () -> TimeInterval
    private(set) var activeCard: ApprovalCard?
    private var pendingCards: [ApprovalCard] = []
    private var usedIDs: Set<String> = []
    private var usedIDOrder: [String] = []

    /// Re-validates a card before showing it from the queue and before confirming.
    var isBindingValid: (ApprovalCard) -> Bool = { _ in true }
    var onActiveCardChanged: ((ApprovalCard?) -> Void)?
    var onCardShown: ((ApprovalCard) -> Void)?
    var onCardCancelled: ((ApprovalCard, ApprovalRefusalReason) -> Void)?
    var onCardExpired: ((ApprovalCard) -> Void)?
    var onLog: ((_ code: String, _ reason: String?) -> Void)?

    init(clock: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }) {
        self.clock = clock
    }

    var queuedCount: Int { pendingCards.count }
    var queuedCards: [ApprovalCard] { pendingCards }

    @discardableResult
    func enqueue(_ card: ApprovalCard) -> Bool {
        if usedIDs.contains(card.id) {
            onLog?("card_refused", ApprovalRefusalReason.alreadyUsed.rawValue)
            return false
        }
        if activeCard?.id == card.id || pendingCards.contains(where: { $0.id == card.id }) {
            return false
        }
        // Replace an older queued card from the exact same worker and kind.
        if card.kind == .foregroundOnce {
            let replaced = pendingCards.filter {
                $0.kind == .foregroundOnce && $0.binding.workerID == card.binding.workerID
            }
            if !replaced.isEmpty {
                pendingCards.removeAll {
                    $0.kind == .foregroundOnce && $0.binding.workerID == card.binding.workerID
                }
                for old in replaced {
                    markUsed(old.id)
                    onLog?("card_cancelled", ApprovalRefusalReason.redirected.rawValue)
                    onCardCancelled?(old, .redirected)
                }
            }
        }
        pendingCards.append(card)
        promoteNextIfIdle()
        return true
    }

    func confirm(cardID: String, source: ApprovalConfirmSource) -> ApprovalQueueDecision {
        // Expire first so an expired card can never be confirmed.
        if expireIfNeeded()?.id == cardID { return .refused(reason: .expired) }

        guard let active = activeCard else {
            let reason: ApprovalRefusalReason = usedIDs.contains(cardID) ? .alreadyUsed : .noActiveCard
            onLog?("card_refused", reason.rawValue)
            return .refused(reason: reason)
        }
        if usedIDs.contains(cardID) {
            onLog?("card_refused", ApprovalRefusalReason.alreadyUsed.rawValue)
            return .refused(reason: .alreadyUsed)
        }
        guard cardID == active.id else {
            onLog?("card_refused", ApprovalRefusalReason.wrongID.rawValue)
            return .refused(reason: .wrongID)
        }
        guard let shownAt = active.shownAt, let expiresAt = active.expiresAt else {
            onLog?("card_refused", ApprovalRefusalReason.noActiveCard.rawValue)
            return .refused(reason: .noActiveCard)
        }
        let now = clock()
        if now >= expiresAt {
            expireActiveCard(active)
            return .refused(reason: .expired)
        }
        switch source {
        case .buttonClick(let pointerDownAt):
            if pointerDownAt < shownAt {
                onLog?("card_refused", ApprovalRefusalReason.clickStartedBeforeShown.rawValue)
                return .refused(reason: .clickStartedBeforeShown)
            }
            // The click itself must begin after the delay, not only end after it.
            if pointerDownAt - shownAt < Self.minimumConfirmDelay || now - shownAt < Self.minimumConfirmDelay {
                onLog?("card_refused", ApprovalRefusalReason.tooSoon.rawValue)
                return .refused(reason: .tooSoon)
            }
        case .buttonKeyPress(let pressedAt):
            if pressedAt < shownAt {
                onLog?("card_refused", ApprovalRefusalReason.clickStartedBeforeShown.rawValue)
                return .refused(reason: .clickStartedBeforeShown)
            }
            if now - shownAt < Self.minimumConfirmDelay || pressedAt - shownAt < Self.minimumConfirmDelay {
                onLog?("card_refused", ApprovalRefusalReason.tooSoon.rawValue)
                return .refused(reason: .tooSoon)
            }
        }
        guard isBindingValid(active) else {
            activeCard = nil
            markUsed(active.id)
            onLog?("card_refused", ApprovalRefusalReason.invalidBinding.rawValue)
            onCardCancelled?(active, .invalidBinding)
            promoteNextIfIdle()
            return .refused(reason: .invalidBinding)
        }
        activeCard = nil
        markUsed(active.id)
        onLog?("card_answered", "approved")
        promoteNextIfIdle()
        return .approved(card: active)
    }

    @discardableResult
    func decline(cardID: String) -> ApprovalQueueDecision {
        expireIfNeeded()
        if let active = activeCard, active.id == cardID {
            activeCard = nil
            markUsed(active.id)
            onLog?("card_declined", "denied")
            promoteNextIfIdle()
            return .declined(card: active)
        }
        if let index = pendingCards.firstIndex(where: { $0.id == cardID }) {
            let removed = pendingCards.remove(at: index)
            markUsed(removed.id)
            onLog?("card_declined", "denied")
            return .declined(card: removed)
        }
        let reason: ApprovalRefusalReason = usedIDs.contains(cardID) ? .alreadyUsed : .wrongID
        onLog?("card_refused", reason.rawValue)
        return .refused(reason: reason)
    }

    func cancelWorker(workerID: String, reason: ApprovalRefusalReason) {
        let queued = pendingCards.filter { $0.binding.workerID == workerID }
        if !queued.isEmpty {
            pendingCards.removeAll { $0.binding.workerID == workerID }
            for card in queued {
                markUsed(card.id)
                onLog?("card_cancelled", reason.rawValue)
                onCardCancelled?(card, reason)
            }
        }
        if let active = activeCard, active.binding.workerID == workerID {
            activeCard = nil
            markUsed(active.id)
            onLog?("card_cancelled", reason.rawValue)
            onCardCancelled?(active, reason)
            promoteNextIfIdle()
        }
    }

    /// Removes one specific card (active or queued) by id without confirming it.
    func cancelCard(id: String, reason: ApprovalRefusalReason) {
        if let index = pendingCards.firstIndex(where: { $0.id == id }) {
            let removed = pendingCards.remove(at: index)
            markUsed(removed.id)
            onLog?("card_cancelled", reason.rawValue)
            onCardCancelled?(removed, reason)
            return
        }
        if let active = activeCard, active.id == id {
            activeCard = nil
            markUsed(active.id)
            onLog?("card_cancelled", reason.rawValue)
            onCardCancelled?(active, reason)
            promoteNextIfIdle()
        }
    }

    func stopAll() {
        let oldActive = activeCard
        let oldPending = pendingCards
        activeCard = nil
        pendingCards.removeAll()
        if let oldActive {
            markUsed(oldActive.id)
            onLog?("card_cancelled", ApprovalRefusalReason.stopped.rawValue)
            onCardCancelled?(oldActive, .stopped)
        }
        for card in oldPending {
            markUsed(card.id)
            onLog?("card_cancelled", ApprovalRefusalReason.stopped.rawValue)
            onCardCancelled?(card, .stopped)
        }
        onActiveCardChanged?(nil)
    }

    @discardableResult
    func expireIfNeeded() -> ApprovalCard? {
        guard let active = activeCard, let expiresAt = active.expiresAt else { return nil }
        guard clock() >= expiresAt else { return nil }
        expireActiveCard(active)
        return active
    }

    private func expireActiveCard(_ active: ApprovalCard) {
        activeCard = nil
        markUsed(active.id)
        onLog?("card_expired", "expired")
        onCardExpired?(active)
        promoteNextIfIdle()
    }

    private func promoteNextIfIdle() {
        while activeCard == nil && !pendingCards.isEmpty {
            var next = pendingCards.removeFirst()
            guard isBindingValid(next) else {
                markUsed(next.id)
                onLog?("card_refused", ApprovalRefusalReason.invalidBinding.rawValue)
                onCardCancelled?(next, .invalidBinding)
                continue
            }
            let now = clock()
            next.shownAt = now
            next.expiresAt = now + next.lifetime
            activeCard = next
            onLog?("card_shown", next.kind.rawValue)
            onActiveCardChanged?(next)
            onCardShown?(next)
            return
        }
        if activeCard == nil {
            onActiveCardChanged?(nil)
        }
    }

    private func markUsed(_ id: String) {
        guard usedIDs.insert(id).inserted else { return }
        usedIDOrder.append(id)
        if usedIDOrder.count > Self.maxUsedIDHistory {
            let dropped = usedIDOrder.removeFirst()
            usedIDs.remove(dropped)
        }
    }
}

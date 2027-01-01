import ApplicationServices
import CoreGraphics
import Foundation

/// Typed instant command intents accepted without a cloud round trip (CU-10).
enum InstantIntent: Equatable {
    case scroll(direction: String, amount: Int, by: String)
    case switchTab(delta: Int)

    var verb: CommandVerb {
        switch self {
        case .scroll: return .scroll
        case .switchTab: return .hotkey
        }
    }

    var isScroll: Bool {
        if case .scroll = self { return true }
        return false
    }

    var isTabSwitch: Bool {
        if case .switchTab = self { return true }
        return false
    }

    var label: String {
        switch self {
        case .scroll(let direction, _, _):
            return direction == "up" ? "Scrolling up" : "Scrolling down"
        case .switchTab(let delta):
            return delta > 0 ? "Switching to the next tab" : "Switching to the previous tab"
        }
    }

    var doneMessage: String {
        switch self {
        case .scroll(let direction, _, _):
            return direction == "up" ? "Scrolled up." : "Scrolled down."
        case .switchTab(let delta):
            return delta > 0 ? "Switched to the next tab." : "Switched to the previous tab."
        }
    }

    var hotkeyKeys: [String]? {
        guard case .switchTab(let delta) = self else { return nil }
        return delta > 0 ? ["ctrl", "tab"] : ["ctrl", "shift", "tab"]
    }

    /// Envelope arguments. Instant scroll requires window-local screenshot
    /// pixel coordinates (`x`, `y`) so the driver always sends a wheel event
    /// rather than a focused keystroke.
    func envelopeArgs(scrollPoint: CGPoint? = nil) -> [String: JSONValue]? {
        switch self {
        case .scroll(let direction, let amount, let by):
            guard let point = scrollPoint,
                  point.x.isFinite, point.y.isFinite else {
                return nil
            }
            return [
                "direction": .string(direction),
                "amount": .int(Int64(amount)),
                "by": .string(by),
                "x": .double(Double(point.x)),
                "y": .double(Double(point.y)),
            ]
        case .switchTab(let delta):
            let keys = delta > 0 ? ["ctrl", "tab"] : ["ctrl", "shift", "tab"]
            return ["keys": .array(keys.map { .string($0) })]
        }
    }
}

/// Non-blocking immediate tool dispatch seam for CU-10 instant commands.
/// Lives in `InstantCommand.swift` so `FrontWindow.swift` stays independent of
/// `FastPathAuth.swift`.
protocol InstantToolDispatching: AnyObject {
    var isReadyForInstantCall: Bool { get }
    func warmConnection()
    /// Writes `tools/call` immediately on the main thread when already initialized
    /// and delivers the raw reply. When cold, starts warming and returns `false`
    /// without sending.
    func callToolReplyIfReady(
        _ name: String,
        arguments: [String: Any],
        timeout: TimeInterval,
        completion: @escaping (DriverToolReply) -> Void
    ) -> Bool
}

enum InstantDriverReplyClassifier {
    static func classify(_ reply: DriverToolReply) -> FastPathDriverOutcome {
        switch reply {
        case .noReply:
            return .noReply(code: "no_reply")
        case .rpcError(let dict):
            switch (dict["code"] as? NSNumber)?.intValue {
            case -32600: return .rejected(code: "invalid_request")
            case -32601: return .rejected(code: "method_not_found")
            case -32602: return .rejected(code: "invalid_params")
            default: return .noReply(code: "rpc_error")
            }
        case .result(let optDict):
            guard let dict = optDict else {
                return .noReply(code: "no_reply")
            }
            if (dict["isError"] as? Bool) == true {
                let structured = dict["structuredContent"] as? [String: Any]
                if (structured?["applied"] as? Bool) == false
                    || (structured?["effect_applied"] as? Bool) == false
                    || (structured?["status"] as? String) == "not_applied" {
                    return .rejected(code: "not_applied")
                }
                return .noReply(code: "driver_error")
            }
            return .acknowledged
        }
    }
}

extension InstantToolDispatching {
    func callToolIfReady(
        _ name: String,
        arguments: [String: Any],
        timeout: TimeInterval,
        completion: @escaping (FastPathDriverOutcome) -> Void
    ) -> Bool {
        callToolReplyIfReady(name, arguments: arguments, timeout: timeout) { reply in
            completion(InstantDriverReplyClassifier.classify(reply))
        }
    }
}

extension DriverMCPClient: InstantToolDispatching {}

/// Reviewed browser allowlist for exact next/previous-tab shortcuts.
/// Restricted to Safari and Chrome until live checks confirm other browsers
/// switch tabs in visual order rather than MRU order.
enum InstantCommandBrowserAllowlist {
    static let bundleIDs: Set<String> = [
        "com.apple.safari",
        "com.google.chrome",
    ]

    static func contains(_ bundleID: String?) -> Bool {
        guard let bundleID, !bundleID.isEmpty else { return false }
        return bundleIDs.contains(bundleID.lowercased())
    }

    static func isTabSwitchShortcut(keys: [String]) -> Bool {
        keys == ["ctrl", "tab"] || keys == ["ctrl", "shift", "tab"]
    }
}

/// Pure parser over raw typed text, evaluated before `LiveRequest.words`.
/// Rejects quotes, negations, multiple intents, trailing/extra words,
/// out-of-range counts, and texts colliding with installed app names.
enum InstantCommandParser {
    static let maxPageCount = 5
    static let maxLineCount = 20
    static let defaultLineAmount = 3
    static let defaultPageAmount = 1

    private static let quoteScalars: Set<Unicode.Scalar> = [
        Unicode.Scalar(0x0022)!, // "
        Unicode.Scalar(0x0027)!, // '
        Unicode.Scalar(0x0060)!, // `
        Unicode.Scalar(0x2018)!, // ‘
        Unicode.Scalar(0x2019)!, // ’
        Unicode.Scalar(0x201C)!, // “
        Unicode.Scalar(0x201D)!, // ”
        Unicode.Scalar(0x00AB)!, // «
        Unicode.Scalar(0x00BB)!, // »
        Unicode.Scalar(0x2032)!, // ′
        Unicode.Scalar(0x2033)!, // ″
    ]

    private static let negationWords: Set<String> = [
        "no", "not", "dont", "never", "stop", "cancel",
        "without", "instead", "except", "unless", "avoid", "skip",
    ]

    private static let wordCounts: [String: Int] = [
        "a": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    ]

    private static let openPrefixes: [[String]] = [
        ["open"], ["launch"], ["switch", "to"], ["go", "to"],
    ]

    static func containsQuotes(_ raw: String) -> Bool {
        raw.unicodeScalars.contains { quoteScalars.contains($0) }
    }

    static func parse(_ raw: String, installedApps: [String] = []) -> InstantIntent? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, trimmed.utf8.count <= 80 else { return nil }
        guard !containsQuotes(trimmed) else { return nil }
        // Reject embedded newlines or tabs and any punctuation except one optional trailing period.
        var body = trimmed
        if body.hasSuffix(".") {
            body.removeLast()
            guard !body.isEmpty else { return nil }
        }
        guard body.unicodeScalars.allSatisfy({ scalar in
            let v = scalar.value
            return (v >= 0x41 && v <= 0x5A) // A-Z
                || (v >= 0x61 && v <= 0x7A) // a-z
                || (v >= 0x30 && v <= 0x39) // 0-9
                || v == 0x20 // space
        }) else {
            return nil
        }

        let tokens = body.lowercased().split(separator: " ").map(String.init)
        guard !tokens.isEmpty else { return nil }
        if tokens.contains(where: { negationWords.contains($0) }) { return nil }
        if collidesWithInstalledApp(tokens: tokens, installedApps: installedApps) { return nil }

        // Tab-switch variants (whole command only, no trailing words).
        switch tokens {
        case ["next", "tab"],
             ["go", "to", "next", "tab"],
             ["go", "to", "the", "next", "tab"],
             ["switch", "to", "next", "tab"],
             ["switch", "to", "the", "next", "tab"]:
            return .switchTab(delta: 1)
        case ["previous", "tab"],
             ["prev", "tab"],
             ["go", "to", "previous", "tab"],
             ["go", "to", "the", "previous", "tab"],
             ["go", "to", "prev", "tab"],
             ["go", "to", "the", "prev", "tab"],
             ["switch", "to", "previous", "tab"],
             ["switch", "to", "the", "previous", "tab"],
             ["switch", "to", "prev", "tab"],
             ["switch", "to", "the", "prev", "tab"]:
            return .switchTab(delta: -1)
        case ["page", "up"]:
            return .scroll(direction: "up", amount: defaultPageAmount, by: "page")
        case ["page", "down"]:
            return .scroll(direction: "down", amount: defaultPageAmount, by: "page")
        case ["scroll", "up"]:
            return .scroll(direction: "up", amount: defaultLineAmount, by: "line")
        case ["scroll", "down"]:
            return .scroll(direction: "down", amount: defaultLineAmount, by: "line")
        default:
            break
        }

        // Scroll with explicit bounded count and unit:
        // "scroll down 2 pages", "scroll 3 lines up", "scroll up 1 page", "scroll a page down".
        guard tokens.count == 4, tokens[0] == "scroll" else { return nil }
        let dir: String
        let countToken: String
        let unitToken: String
        if tokens[1] == "up" || tokens[1] == "down" {
            dir = tokens[1]
            countToken = tokens[2]
            unitToken = tokens[3]
        } else if tokens[3] == "up" || tokens[3] == "down" {
            countToken = tokens[1]
            unitToken = tokens[2]
            dir = tokens[3]
        } else {
            return nil
        }

        let unit: String
        let maxCount: Int
        switch unitToken {
        case "page", "pages":
            unit = "page"
            maxCount = maxPageCount
        case "line", "lines":
            unit = "line"
            maxCount = maxLineCount
        default:
            return nil
        }

        guard let count = parsePositiveCount(countToken, max: maxCount) else { return nil }
        return .scroll(direction: dir, amount: count, by: unit)
    }

    private static func parsePositiveCount(_ token: String, max: Int) -> Int? {
        if let word = wordCounts[token] {
            return word <= max ? word : nil
        }
        guard !token.isEmpty,
              !token.hasPrefix("0"),
              token.unicodeScalars.allSatisfy({ $0.value >= 0x30 && $0.value <= 0x39 }),
              let value = Int(token),
              value >= 1, value <= max else {
            return nil
        }
        return value
    }

    private static func collidesWithInstalledApp(tokens: [String], installedApps: [String]) -> Bool {
        guard !installedApps.isEmpty else { return false }
        let joined = tokens.joined()
        for name in installedApps {
            let appWords = LiveRequest.words(name)
            guard !appWords.isEmpty else { continue }
            if tokens == appWords || joined == appWords.joined() { return true }
            for prefix in openPrefixes {
                if tokens.count > prefix.count,
                   Array(tokens.prefix(prefix.count)) == prefix {
                    let rest = Array(tokens.dropFirst(prefix.count))
                    if rest == appWords || rest.joined() == appWords.joined() { return true }
                }
            }
        }
        return false
    }
}

/// Resolved local window target for an instant command.
struct InstantWindowTarget: Equatable {
    let pid: pid_t
    let windowID: Int
    let bundleID: String
    let bounds: CGRect
}

/// Builds a validated CU-07 `CommandEnvelope` for an instant command and
/// derives driver arguments directly from that checked envelope.
enum InstantCommandBuilder {
    /// Converts the centre of `areaFrame` (global screen points) into
    /// window-local screenshot pixels using `frameScale`. Returns `nil` when
    /// inputs are invalid or the target falls outside the window.
    static func scrollTargetPoint(
        areaFrame: CGRect,
        windowBounds: CGRect,
        frameScale: CGFloat
    ) -> CGPoint? {
        guard frameScale.isFinite, frameScale > 0,
              areaFrame.width > 0, areaFrame.height > 0,
              windowBounds.width > 0, windowBounds.height > 0 else {
            return nil
        }
        let mid = CGPoint(x: areaFrame.midX, y: areaFrame.midY)
        guard windowBounds.contains(mid) else { return nil }
        let px = (mid.x - windowBounds.minX) * frameScale
        let py = (mid.y - windowBounds.minY) * frameScale
        let maxW = windowBounds.width * frameScale
        let maxH = windowBounds.height * frameScale
        guard px.isFinite, py.isFinite,
              px >= 0, px < maxW,
              py >= 0, py < maxH else {
            return nil
        }
        return CGPoint(x: px, y: py)
    }

    static func build(
        intent: InstantIntent,
        target: InstantWindowTarget,
        actionID: String,
        generation: Int64,
        revision: Int64,
        scrollPoint: CGPoint? = nil,
        deadlineMs: Int64 = 5_000
    ) -> CommandEnvelope? {
        guard let args = intent.envelopeArgs(scrollPoint: scrollPoint) else {
            return nil
        }
        let targetKind: CommandTargetKind = intent.isTabSwitch ? .browser : .window
        let targetJSON: JSONValue = .object([
            "kind": .string(targetKind.rawValue),
            "pid": .int(Int64(target.pid)),
            "window_id": .int(Int64(target.windowID)),
            "element_token": .null,
            "frame_id": .null,
            "bundle_id": .string(target.bundleID),
            "tab_id": .null,
        ])
        let requestID = "instant-\(actionID)"
        let idempotencyKey = "instant:\(actionID)"
        let payload: JSONValue = .object([
            "v": .int(CommandEnvelope.protocolVersion),
            "request": .string(requestID),
            "branch": .string("instant"),
            "generation": .int(max(0, generation)),
            "target": targetJSON,
            "revision": .int(max(0, revision)),
            "verb": .string(intent.verb.rawValue),
            "args": .object(args),
            "expected_change": .object([
                "kind": .string(ExpectedChangeKind.stateChange.rawValue),
                "summary": .null,
            ]),
            "deadline_ms": .int(max(1, min(CommandEnvelope.maxDeadlineMs, deadlineMs))),
            "idempotency_key": .string(idempotencyKey),
        ])
        return try? CommandEnvelope.validate(json: payload)
    }

    /// Builds driver `tools/call` arguments directly from the validated
    /// envelope so the checked command and sent command cannot diverge.
    /// Never returns untargeted arguments for an instant scroll.
    static func driverArguments(from envelope: CommandEnvelope) -> [String: Any]? {
        guard let bridged = FastPathPanelBridge.toolAndArguments(for: envelope) else {
            return nil
        }
        var args = bridged.arguments
        if envelope.verb == .scroll {
            guard let x = (args["x"] as? NSNumber)?.doubleValue,
                  let y = (args["y"] as? NSNumber)?.doubleValue,
                  x.isFinite, y.isFinite else {
                return nil
            }
        }
        if FrontWindowGate.deliveryModeTools.contains(bridged.tool) {
            args["delivery_mode"] = "foreground"
        }
        return args
    }
}

// MARK: - Baseline and independent Accessibility verification reader

/// Reference wrapper keeping the exact `AXUIElement` read before dispatch so
/// verification re-reads that same element instead of searching again.
final class InstantAXElementRef: Equatable {
    let element: AXUIElement

    init(_ element: AXUIElement) {
        self.element = element
    }

    static func == (lhs: InstantAXElementRef, rhs: InstantAXElementRef) -> Bool {
        CFEqual(lhs.element, rhs.element)
    }
}

struct InstantScrollBaseline: Equatable {
    static let endEpsilon: Double = 1e-6
    static let moveEpsilon: Double = 1e-7

    let value: Double
    let areaFrame: CGRect?
    let element: InstantAXElementRef?

    init(value: Double, areaFrame: CGRect? = nil, element: InstantAXElementRef? = nil) {
        self.value = value
        self.areaFrame = areaFrame
        self.element = element
    }

    func isAtEnd(direction: String) -> Bool {
        if direction == "up" { return value <= Self.endEpsilon }
        if direction == "down" { return value >= 1.0 - Self.endEpsilon }
        return false
    }
}

struct InstantTabBaseline: Equatable {
    let index: Int
    let count: Int
    let element: InstantAXElementRef?

    init(index: Int, count: Int, element: InstantAXElementRef? = nil) {
        self.index = index
        self.count = count
        self.element = element
    }

    func expectedIndex(delta: Int) -> Int {
        guard count > 0 else { return index }
        return (index + delta + count) % count
    }
}

enum InstantBaseline: Equatable {
    case scroll(InstantScrollBaseline)
    case tab(InstantTabBaseline)
}

enum InstantBaselineResult: Equatable {
    case ready(InstantBaseline)
    case alreadyAtEnd(direction: String)
    case unavailable(code: String)
}

protocol InstantCommandStateReading: AnyObject {
    func readBaseline(for intent: InstantIntent, target: InstantWindowTarget) -> InstantBaselineResult
    func makeVerificationCheck(
        for intent: InstantIntent,
        target: InstantWindowTarget,
        baseline: InstantBaseline
    ) -> (check: VerificationCheck, reader: IndependentStateReader)
    func makeSignalScope(
        for intent: InstantIntent,
        target: InstantWindowTarget,
        baseline: InstantBaseline
    ) -> ChangeSignalScope?
}

extension InstantCommandStateReading {
    func makeSignalScope(
        for intent: InstantIntent,
        target: InstantWindowTarget,
        baseline: InstantBaseline
    ) -> ChangeSignalScope? {
        let _ = intent
        let _ = target
        let _ = baseline
        return nil
    }
}

/// Content-free read-only Accessibility reader for scroll position and selected
/// tab index. Never inspects titles, URLs, or page text.
final class InstantAccessibilityReader: InstantCommandStateReading {
    static let readerID = "instant_ax"
    static let scrollField = "scroll_pos"
    static let tabField = "tab_index"
    static let messagingTimeout: Float = 0.05
    static let maxVisitedNodes = 180
    static let searchBudgetSeconds: TimeInterval = 0.18

    private let readScrollBaselineFn: (InstantWindowTarget) -> InstantScrollBaseline?
    private let readScrollValueFn: (InstantWindowTarget, InstantAXElementRef?) -> Double?
    private let readTabBaselineFn: (InstantWindowTarget) -> InstantTabBaseline?
    private let readTabValueFn: (InstantWindowTarget, InstantAXElementRef?) -> (index: Int, count: Int)?
    private let clockNs: () -> UInt64

    init(
        readScrollPosition: ((InstantWindowTarget) -> Double?)? = nil,
        readScrollAreaFrame: ((InstantWindowTarget) -> CGRect?)? = nil,
        readTabState: ((InstantWindowTarget) -> (index: Int, count: Int)?)? = nil,
        clockNs: @escaping () -> UInt64 = {
            UInt64(max(0, ProcessInfo.processInfo.systemUptime * 1_000_000_000.0))
        }
    ) {
        if let readScrollPosition {
            self.readScrollBaselineFn = { target in
                guard let pos = readScrollPosition(target), pos.isFinite else { return nil }
                return InstantScrollBaseline(
                    value: pos,
                    areaFrame: readScrollAreaFrame?(target) ?? (target.bounds.width > 0 && target.bounds.height > 0 ? target.bounds : nil),
                    element: nil
                )
            }
            self.readScrollValueFn = { target, _ in readScrollPosition(target) }
        } else {
            self.readScrollBaselineFn = Self.liveReadScrollBaseline
            self.readScrollValueFn = { _, ref in Self.liveReadScrollValue(element: ref) }
        }

        if let readTabState {
            self.readTabBaselineFn = { target in
                guard let tab = readTabState(target) else { return nil }
                return InstantTabBaseline(index: tab.index, count: tab.count, element: nil)
            }
            self.readTabValueFn = { target, _ in readTabState(target) }
        } else {
            self.readTabBaselineFn = Self.liveReadTabBaseline
            self.readTabValueFn = { _, ref in Self.liveReadTabValue(element: ref) }
        }

        self.clockNs = clockNs
    }

    func readBaseline(for intent: InstantIntent, target: InstantWindowTarget) -> InstantBaselineResult {
        switch intent {
        case .scroll(let direction, _, _):
            guard let baseline = readScrollBaselineFn(target), baseline.value.isFinite else {
                return .unavailable(code: "scroll_unreadable")
            }
            if baseline.isAtEnd(direction: direction) {
                return .alreadyAtEnd(direction: direction)
            }
            return .ready(.scroll(baseline))
        case .switchTab:
            guard let baseline = readTabBaselineFn(target),
                  baseline.count >= 1,
                  baseline.index >= 0,
                  baseline.index < baseline.count else {
                return .unavailable(code: "tab_unreadable")
            }
            guard baseline.count > 1 else {
                return .unavailable(code: "single_tab")
            }
            return .ready(.tab(baseline))
        }
    }

    func makeSignalScope(
        for intent: InstantIntent,
        target: InstantWindowTarget,
        baseline: InstantBaseline
    ) -> ChangeSignalScope? {
        switch (intent, baseline) {
        case (.scroll, .scroll(let base)):
            return ChangeSignalScope(
                pid: target.pid,
                windowID: target.windowID,
                windowBounds: target.bounds,
                targetElement: base.element?.element,
                notifications: [
                    kAXValueChangedNotification,
                    kAXLayoutChangedNotification,
                ]
            )
        case (.switchTab, .tab(let base)):
            return ChangeSignalScope(
                pid: target.pid,
                windowID: target.windowID,
                windowBounds: target.bounds,
                targetElement: base.element?.element,
                notifications: [
                    kAXValueChangedNotification,
                    kAXSelectedChildrenChangedNotification,
                    kAXTitleChangedNotification,
                ]
            )
        default:
            return nil
        }
    }

    func makeVerificationCheck(
        for intent: InstantIntent,
        target: InstantWindowTarget,
        baseline: InstantBaseline
    ) -> (check: VerificationCheck, reader: IndependentStateReader) {
        let field: String
        let subject: String
        let readVerdict: (VerificationCheck, UInt64) -> VerificationVerdict
        switch (intent, baseline) {
        case (.scroll(let direction, _, _), .scroll(let base)):
            field = Self.scrollField
            subject = "scroll"
            let readerFn = self.readScrollValueFn
            let savedElement = base.element
            readVerdict = { check, nowNs in
                guard let current = readerFn(target, savedElement), current.isFinite else {
                    return VerificationVerdict(
                        state: .unknown, checkID: check.checkID,
                        evidenceRef: nil, observedNs: nowNs, provenAbsent: false
                    )
                }
                let changed = (direction == "down" && current > base.value + InstantScrollBaseline.moveEpsilon)
                    || (direction == "up" && current < base.value - InstantScrollBaseline.moveEpsilon)
                if changed {
                    return VerificationVerdict(
                        state: .pass, checkID: check.checkID,
                        evidenceRef: "ax:scroll_changed", observedNs: nowNs, provenAbsent: false
                    )
                }
                // Only report provenAbsent for a fresh successful read showing no change.
                return VerificationVerdict(
                    state: .fail, checkID: check.checkID,
                    evidenceRef: "ax:scroll_unchanged", observedNs: nowNs, provenAbsent: true
                )
            }
        case (.switchTab(let delta), .tab(let base)):
            field = Self.tabField
            subject = "tab"
            let expected = base.expectedIndex(delta: delta)
            let readerFn = self.readTabValueFn
            let savedElement = base.element
            readVerdict = { check, nowNs in
                guard let current = readerFn(target, savedElement),
                      current.count >= 1,
                      current.index >= 0,
                      current.index < current.count else {
                    return VerificationVerdict(
                        state: .unknown, checkID: check.checkID,
                        evidenceRef: nil, observedNs: nowNs, provenAbsent: false
                    )
                }
                if current.count == base.count && current.index == expected {
                    return VerificationVerdict(
                        state: .pass, checkID: check.checkID,
                        evidenceRef: "ax:tab_changed", observedNs: nowNs, provenAbsent: false
                    )
                }
                if current.count == base.count && current.index == base.index {
                    return VerificationVerdict(
                        state: .fail, checkID: check.checkID,
                        evidenceRef: "ax:tab_unchanged", observedNs: nowNs, provenAbsent: true
                    )
                }
                return VerificationVerdict(
                    state: .unknown, checkID: check.checkID,
                    evidenceRef: nil, observedNs: nowNs, provenAbsent: false
                )
            }
        default:
            field = intent.isTabSwitch ? Self.tabField : Self.scrollField
            subject = intent.isTabSwitch ? "tab" : "scroll"
            readVerdict = { check, nowNs in
                VerificationVerdict(
                    state: .unknown, checkID: check.checkID,
                    evidenceRef: nil, observedNs: nowNs, provenAbsent: false
                )
            }
        }
        let check = VerificationCheck(
            readerKind: .ax,
            readerID: Self.readerID,
            subject: subject,
            field: field,
            op: .eq
        )
        let verifier = ClosureIndependentReader(
            kind: .ax,
            readerID: Self.readerID,
            supportedFields: [Self.scrollField, Self.tabField],
            clockNs: clockNs,
            evaluate: readVerdict
        )
        return (check, verifier)
    }

    private final class ClosureIndependentReader: IndependentStateReader {
        let kind: VerificationReaderKind
        let readerID: String
        let supportedFields: Set<String>
        private let clockNs: () -> UInt64
        private let evaluate: (VerificationCheck, UInt64) -> VerificationVerdict

        init(
            kind: VerificationReaderKind,
            readerID: String,
            supportedFields: Set<String>,
            clockNs: @escaping () -> UInt64,
            evaluate: @escaping (VerificationCheck, UInt64) -> VerificationVerdict
        ) {
            self.kind = kind
            self.readerID = readerID
            self.supportedFields = supportedFields
            self.clockNs = clockNs
            self.evaluate = evaluate
        }

        func read(check: VerificationCheck, notBeforeNs: UInt64, deadlineNs: UInt64) -> VerificationVerdict? {
            let _ = notBeforeNs
            let _ = deadlineNs
            return evaluate(check, clockNs())
        }
    }

    // MARK: - Live read-only AX helpers

    private static func copyAttribute(_ element: AXUIElement, _ name: String) -> CFTypeRef? {
        var result: CFTypeRef?
        guard AXUIElementCopyAttributeValue(element, name as CFString, &result) == .success else {
            return nil
        }
        return result
    }

    private static func elementFrame(_ element: AXUIElement) -> CGRect? {
        guard let posRaw = copyAttribute(element, "AXPosition"),
              CFGetTypeID(posRaw) == AXValueGetTypeID(),
              let sizeRaw = copyAttribute(element, "AXSize"),
              CFGetTypeID(sizeRaw) == AXValueGetTypeID() else {
            return nil
        }
        var point = CGPoint.zero
        var size = CGSize.zero
        guard AXValueGetValue(unsafeBitCast(posRaw, to: AXValue.self), .cgPoint, &point),
              AXValueGetValue(unsafeBitCast(sizeRaw, to: AXValue.self), .cgSize, &size) else {
            return nil
        }
        return CGRect(origin: point, size: size)
    }

    private static func matchWindow(target: InstantWindowTarget, deadline: TimeInterval) -> AXUIElement? {
        let app = AXUIElementCreateApplication(target.pid)
        AXUIElementSetMessagingTimeout(app, messagingTimeout)
        guard let windows = copyAttribute(app, "AXWindows") as? [AXUIElement] else { return nil }
        let matches = windows.prefix(60).filter { win in
            guard ProcessInfo.processInfo.systemUptime < deadline,
                  let frame = elementFrame(win) else { return false }
            return abs(frame.minX - target.bounds.minX) < 2
                && abs(frame.minY - target.bounds.minY) < 2
                && abs(frame.width - target.bounds.width) < 2
                && abs(frame.height - target.bounds.height) < 2
        }
        return matches.count == 1 ? matches[0] : nil
    }

    private static func liveReadScrollBaseline(_ target: InstantWindowTarget) -> InstantScrollBaseline? {
        let deadline = ProcessInfo.processInfo.systemUptime + searchBudgetSeconds
        guard let window = matchWindow(target: target, deadline: deadline) else { return nil }
        var queue: [AXUIElement] = [window]
        var visited = 0
        var truncated = false
        var bestValue: Double?
        var bestArea: CGFloat = -1
        var bestFrame: CGRect?
        var bestBar: AXUIElement?
        while let element = queue.popLast() {
            if visited >= maxVisitedNodes || ProcessInfo.processInfo.systemUptime >= deadline {
                truncated = true
                break
            }
            visited += 1
            let role = copyAttribute(element, "AXRole") as? String
            if role == "AXScrollArea",
               let barRaw = copyAttribute(element, "AXVerticalScrollBar"),
               CFGetTypeID(barRaw) == AXUIElementGetTypeID() {
                let bar = unsafeBitCast(barRaw, to: AXUIElement.self)
                if let value = (copyAttribute(bar, "AXValue") as? NSNumber)?.doubleValue,
                   value.isFinite,
                   let frame = elementFrame(element),
                   frame.width > 0, frame.height > 0 {
                    let area = frame.width * frame.height
                    if area > bestArea {
                        bestArea = area
                        bestValue = value
                        bestFrame = frame
                        bestBar = bar
                    }
                    // Anything nested here is smaller, so skip its (often huge) contents.
                    continue
                }
            }
            if let children = copyAttribute(element, "AXChildren") as? [AXUIElement] {
                queue.append(contentsOf: children)
            }
        }
        guard !truncated, let bestValue, let bestFrame, let bestBar else {
            return nil
        }
        return InstantScrollBaseline(
            value: bestValue,
            areaFrame: bestFrame,
            element: InstantAXElementRef(bestBar)
        )
    }

    private static func liveReadScrollValue(element: InstantAXElementRef?) -> Double? {
        guard let element else { return nil }
        AXUIElementSetMessagingTimeout(element.element, messagingTimeout)
        guard let value = (copyAttribute(element.element, "AXValue") as? NSNumber)?.doubleValue,
              value.isFinite else {
            return nil
        }
        return value
    }

    private static func readTabGroupState(_ tabGroup: AXUIElement) -> (index: Int, count: Int)? {
        guard let tabs = copyAttribute(tabGroup, "AXTabs") as? [AXUIElement],
              !tabs.isEmpty else {
            return nil
        }
        let selected: AXUIElement?
        if let rawVal = copyAttribute(tabGroup, "AXValue"),
           CFGetTypeID(rawVal) == AXUIElementGetTypeID() {
            selected = unsafeBitCast(rawVal, to: AXUIElement.self)
        } else if let selList = copyAttribute(tabGroup, "AXSelectedChildren") as? [AXUIElement],
                  selList.count == 1 {
            selected = selList[0]
        } else {
            selected = nil
        }
        guard let selected, let index = tabs.firstIndex(where: { CFEqual($0, selected) }) else {
            return nil
        }
        return (index: index, count: tabs.count)
    }

    private static func liveReadTabBaseline(_ target: InstantWindowTarget) -> InstantTabBaseline? {
        let deadline = ProcessInfo.processInfo.systemUptime + searchBudgetSeconds
        guard let window = matchWindow(target: target, deadline: deadline) else { return nil }
        var queue: [AXUIElement] = [window]
        var visited = 0
        var truncated = false
        var bestMulti: InstantTabBaseline?
        var fallbackSingle: InstantTabBaseline?
        while let element = queue.popLast() {
            if visited >= maxVisitedNodes || ProcessInfo.processInfo.systemUptime >= deadline {
                truncated = true
                break
            }
            visited += 1
            let role = copyAttribute(element, "AXRole") as? String
            // Never descend into web content: a web page can contain its own tab group.
            if role == "AXWebArea" { continue }
            if role == "AXTabGroup", let state = readTabGroupState(element) {
                let candidate = InstantTabBaseline(
                    index: state.index,
                    count: state.count,
                    element: InstantAXElementRef(element)
                )
                if state.count > 1 {
                    if bestMulti == nil { bestMulti = candidate }
                } else if fallbackSingle == nil {
                    fallbackSingle = candidate
                }
            }
            if let children = copyAttribute(element, "AXChildren") as? [AXUIElement] {
                queue.append(contentsOf: children)
            }
        }
        guard !truncated else { return nil }
        return bestMulti ?? fallbackSingle
    }

    private static func liveReadTabValue(element: InstantAXElementRef?) -> (index: Int, count: Int)? {
        guard let element else { return nil }
        AXUIElementSetMessagingTimeout(element.element, messagingTimeout)
        return readTabGroupState(element.element)
    }
}

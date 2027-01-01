import CoreFoundation
import Foundation

/// Compact RFC 8259 JSON encoder with keys sorted lexicographically by UTF-8
/// bytes. Never escapes `/`, rejects non-finite floating-point numbers, and
/// produces valid wire JSON (unlike `FastPathCanonical`, which is a binary
/// digest format).
enum DeterministicJSON {
    static func encode(_ value: JSONValue) -> Data? {
        var out = Data()
        return append(value, to: &out) ? out : nil
    }

    static func encodeAny(_ value: Any) -> Data? {
        guard let converted = jsonValue(from: value) else { return nil }
        return encode(converted)
    }

    static func encodeString(_ value: JSONValue) -> String? {
        encode(value).map { String(decoding: $0, as: UTF8.self) }
    }

    private static func jsonValue(from value: Any) -> JSONValue? {
        if value is NSNull { return .null }
        if let number = value as? NSNumber {
            if CFGetTypeID(number) == CFBooleanGetTypeID() { return .bool(number.boolValue) }
            let objCType = String(cString: number.objCType)
            if objCType == "d" || objCType == "f" {
                let d = number.doubleValue
                guard d.isFinite else { return nil }
                return .double(d)
            }
            return .int(number.int64Value)
        }
        if let string = value as? String { return .string(string) }
        if let array = value as? [Any] {
            var items: [JSONValue] = []
            items.reserveCapacity(array.count)
            for item in array {
                guard let converted = jsonValue(from: item) else { return nil }
                items.append(converted)
            }
            return .array(items)
        }
        if let dict = value as? [String: Any] {
            var out: [String: JSONValue] = [:]
            out.reserveCapacity(dict.count)
            for (k, v) in dict {
                guard let converted = jsonValue(from: v) else { return nil }
                out[k] = converted
            }
            return .object(out)
        }
        return nil
    }

    private static func append(_ value: JSONValue, to out: inout Data) -> Bool {
        switch value {
        case .null:
            out.append(contentsOf: "null".utf8)
            return true
        case .bool(let flag):
            out.append(contentsOf: (flag ? "true" : "false").utf8)
            return true
        case .int(let intVal):
            out.append(contentsOf: String(intVal).utf8)
            return true
        case .double(let doubleVal):
            guard doubleVal.isFinite else { return false }
            out.append(contentsOf: String(doubleVal).utf8)
            return true
        case .string(let text):
            appendEscapedString(text, to: &out)
            return true
        case .array(let items):
            out.append(0x5B) // [
            for (index, item) in items.enumerated() {
                if index > 0 { out.append(0x2C) } // ,
                if !append(item, to: &out) { return false }
            }
            out.append(0x5D) // ]
            return true
        case .object(let dict):
            out.append(0x7B) // {
            let sortedKeys = dict.keys.sorted { $0.utf8.lexicographicallyPrecedes($1.utf8) }
            for (index, key) in sortedKeys.enumerated() {
                if index > 0 { out.append(0x2C) } // ,
                appendEscapedString(key, to: &out)
                out.append(0x3A) // :
                guard let entry = dict[key], append(entry, to: &out) else { return false }
            }
            out.append(0x7D) // }
            return true
        }
    }

    private static func appendEscapedString(_ text: String, to out: inout Data) {
        out.append(0x22) // "
        for byte in text.utf8 {
            switch byte {
            case 0x22: out.append(contentsOf: "\\\"".utf8)
            case 0x5C: out.append(contentsOf: "\\\\".utf8)
            case 0x08: out.append(contentsOf: "\\b".utf8)
            case 0x0C: out.append(contentsOf: "\\f".utf8)
            case 0x0A: out.append(contentsOf: "\\n".utf8)
            case 0x0D: out.append(contentsOf: "\\r".utf8)
            case 0x09: out.append(contentsOf: "\\t".utf8)
            case 0x00..<0x20:
                out.append(contentsOf: String(format: "\\u%04x", byte).utf8)
            default:
                out.append(byte)
            }
        }
        out.append(0x22) // "
    }
}

// MARK: - Model-facing step-group proposal (host owns IDs, window & AX checks)

struct DirectStepTarget: Equatable {
    let role: String
    let name: String
    let ancestorName: String?

    init(role: String, name: String, ancestorName: String? = nil) {
        self.role = role
        self.name = name
        self.ancestorName = ancestorName
    }
}

enum DirectExpectedState: String, Equatable {
    case present
    case absent
    case valueIs = "value_is"
}

struct DirectStepExpectation: Equatable {
    let role: String
    let name: String
    let state: DirectExpectedState
    let value: String?

    init(role: String, name: String, state: DirectExpectedState, value: String? = nil) {
        self.role = role
        self.name = name
        self.state = state
        self.value = value
    }
}

struct DirectStepProposal: Equatable {
    let verb: CommandVerb
    let target: DirectStepTarget
    let text: String?
    let submit: Bool
    let expect: DirectStepExpectation?

    init(
        verb: CommandVerb,
        target: DirectStepTarget,
        text: String? = nil,
        submit: Bool = false,
        expect: DirectStepExpectation? = nil
    ) {
        self.verb = verb
        self.target = target
        self.text = text
        self.submit = submit
        self.expect = expect
    }
}

struct DirectStepGroupProposal: Equatable {
    let steps: [DirectStepProposal]
}

// MARK: - Route, cost basis & closed outcomes (CU-16)

/// Planner execution route. The signed-in Claude Code CLI stays the default.
enum CloudPlannerRoute: String, Equatable {
    case cli
    case directAnthropic = "direct_anthropic"
}

/// Billing basis for planner usage. Metered API charges and subscription
/// estimates are never summed together or displayed under one label.
enum CloudPlannerCostBasis: String, Equatable {
    case meteredAPI = "metered_api"
    case subscriptionEstimate = "subscription_estimate"
}

/// Cache telemetry outcome derived strictly from reported usage counters.
enum CloudPlannerCacheOutcome: String, Equatable {
    case hit
    case write
    case miss
    case unknown
}

/// Disjoint token counters and cost accounting for one planner attempt.
/// Interrupted or cancelled calls whose provider usage was not delivered are
/// recorded with `known == false` and `nil` counters, never as zero.
struct CloudPlannerUsage: Equatable {
    let freshInputTokens: Int?
    let cacheWrite5mTokens: Int?
    let cacheReadTokens: Int?
    let outputTokens: Int?
    let known: Bool
    /// True only when usage came from final provider accounting (never `message_start` alone).
    let isFinal: Bool
    let costBasis: CloudPlannerCostBasis
    let costMicroUSD: Int?
    let estimatedUpperBoundMicroUSD: Int?
    let cacheOutcome: CloudPlannerCacheOutcome
    let model: String?

    static func known(
        freshInputTokens: Int,
        cacheWrite5mTokens: Int,
        cacheReadTokens: Int,
        outputTokens: Int,
        costBasis: CloudPlannerCostBasis,
        model: String?,
        costMicroUSD: Int?,
        isFinal: Bool = true
    ) -> CloudPlannerUsage {
        let fresh = max(0, freshInputTokens)
        let write = max(0, cacheWrite5mTokens)
        let read = max(0, cacheReadTokens)
        let output = max(0, outputTokens)
        let cacheOutcome: CloudPlannerCacheOutcome
        if read > 0 {
            cacheOutcome = .hit
        } else if write > 0 {
            cacheOutcome = .write
        } else {
            cacheOutcome = .miss
        }
        return CloudPlannerUsage(
            freshInputTokens: fresh,
            cacheWrite5mTokens: write,
            cacheReadTokens: read,
            outputTokens: output,
            known: true,
            isFinal: isFinal,
            costBasis: costBasis,
            costMicroUSD: costMicroUSD,
            estimatedUpperBoundMicroUSD: nil,
            cacheOutcome: cacheOutcome,
            model: model
        )
    }

    static func unknown(
        costBasis: CloudPlannerCostBasis,
        model: String? = nil,
        estimatedUpperBoundMicroUSD: Int? = nil
    ) -> CloudPlannerUsage {
        CloudPlannerUsage(
            freshInputTokens: nil,
            cacheWrite5mTokens: nil,
            cacheReadTokens: nil,
            outputTokens: nil,
            known: false,
            isFinal: false,
            costBasis: costBasis,
            costMicroUSD: nil,
            estimatedUpperBoundMicroUSD: estimatedUpperBoundMicroUSD.map { max(0, $0) },
            cacheOutcome: .unknown,
            model: model
        )
    }

    /// Content-free dictionary for telemetry logs.
    func summaryDictionary() -> [String: Any] {
        [
            "cost_basis": costBasis.rawValue,
            "usage_known": known,
            "fresh_input_tokens": freshInputTokens.map { $0 as Any } ?? NSNull(),
            "cache_creation_input_tokens": cacheWrite5mTokens.map { $0 as Any } ?? NSNull(),
            "cache_read_input_tokens": cacheReadTokens.map { $0 as Any } ?? NSNull(),
            "output_tokens": outputTokens.map { $0 as Any } ?? NSNull(),
            "cost_micro_usd": costMicroUSD.map { $0 as Any } ?? NSNull(),
            "estimated_upper_bound_micro_usd": estimatedUpperBoundMicroUSD.map { $0 as Any } ?? NSNull(),
            "cache_outcome": cacheOutcome.rawValue,
        ]
    }
}

/// Separate running totals by cost basis. Intentionally exposes no combined
/// total so metered API charges and subscription estimates are never added.
struct CloudPlannerCostTotals: Equatable {
    private(set) var meteredAPIMicroUSD: Int = 0
    private(set) var meteredUnknownUpperBoundMicroUSD: Int = 0
    private(set) var meteredKnownRequests: Int = 0
    private(set) var meteredUnknownRequests: Int = 0

    private(set) var subscriptionEstimateMicroUSD: Int = 0
    private(set) var subscriptionKnownRequests: Int = 0
    private(set) var subscriptionUnknownRequests: Int = 0

    mutating func record(_ usage: CloudPlannerUsage) {
        switch usage.costBasis {
        case .meteredAPI:
            if usage.known, let cost = usage.costMicroUSD {
                meteredAPIMicroUSD += max(0, cost)
                meteredKnownRequests += 1
            } else {
                meteredUnknownUpperBoundMicroUSD += max(0, usage.estimatedUpperBoundMicroUSD ?? 0)
                meteredUnknownRequests += 1
            }
        case .subscriptionEstimate:
            if usage.known, let cost = usage.costMicroUSD {
                subscriptionEstimateMicroUSD += max(0, cost)
                subscriptionKnownRequests += 1
            } else {
                subscriptionUnknownRequests += 1
            }
        }
    }

    func summaryDictionary() -> [String: Any] {
        [
            "metered_api": [
                "cost_basis": CloudPlannerCostBasis.meteredAPI.rawValue,
                "known_cost_micro_usd": meteredAPIMicroUSD,
                "unknown_upper_bound_micro_usd": meteredUnknownUpperBoundMicroUSD,
                "known_requests": meteredKnownRequests,
                "unknown_requests": meteredUnknownRequests,
            ],
            "subscription_estimate": [
                "cost_basis": CloudPlannerCostBasis.subscriptionEstimate.rawValue,
                "estimated_cost_micro_usd": subscriptionEstimateMicroUSD,
                "known_requests": subscriptionKnownRequests,
                "unknown_requests": subscriptionUnknownRequests,
            ],
        ]
    }
}

/// Typed, closed failure categories shared across planner routes.
enum CloudPlannerFailureKind: String, Equatable {
    case disabled
    case missingCredential = "missing_credential"
    case invalidCredential = "invalid_credential"
    case capExceeded = "cap_exceeded"
    case unknownPrice = "unknown_price"
    case unsupportedMode = "unsupported_mode"
    case refusal
    case rateLimited = "rate_limited"
    case overloaded
    case httpError = "http_error"
    case streamError = "stream_error"
    case truncatedStream = "truncated_stream"
    case truncatedToolInput = "truncated_tool_input"
    case invalidToolInput = "invalid_tool_input"
    case invalidResponse = "invalid_response"
    case connectionLost = "connection_lost"
    case timeout
    case cancelled
    case turnLimitExceeded = "turn_limit_exceeded"
    case unknownWriteOutcome = "unknown_write_outcome"
    case routeUnavailable = "route_unavailable"
    case busy
}

/// Content-free, key-free planner error. Never holds API keys, raw HTTP bodies,
/// request headers, or screen text.
struct CloudPlannerFailure: Error, Equatable, CustomStringConvertible {
    let kind: CloudPlannerFailureKind
    let statusCode: Int?
    let retryAfterSeconds: TimeInterval?
    let errorType: String?
    let errorCode: String?
    let requestID: String?
    let message: String
    let retryable: Bool
    let refusalLimit: CloudSpendRefusal?

    init(
        kind: CloudPlannerFailureKind,
        statusCode: Int? = nil,
        retryAfterSeconds: TimeInterval? = nil,
        errorType: String? = nil,
        errorCode: String? = nil,
        requestID: String? = nil,
        message: String,
        retryable: Bool = false,
        refusalLimit: CloudSpendRefusal? = nil
    ) {
        self.kind = kind
        self.statusCode = statusCode
        self.retryAfterSeconds = retryAfterSeconds
        self.errorType = errorType
        self.errorCode = errorCode
        self.requestID = requestID
        self.message = message
        self.retryable = retryable
        self.refusalLimit = refusalLimit
    }

    var description: String {
        var parts = ["CloudPlannerFailure(\(kind.rawValue)"]
        if let statusCode { parts.append("status=\(statusCode)") }
        if let errorType { parts.append("type=\(errorType)") }
        if let errorCode { parts.append("code=\(errorCode)") }
        if let requestID { parts.append("request_id=\(requestID)") }
        if let refusalLimit { parts.append("limit=\(refusalLimit.rawValue)") }
        parts.append("retryable=\(retryable))")
        return parts.joined(separator: " ")
    }
}

/// Content-free monotonic timing marks for one planner attempt.
/// Any field a route cannot truthfully observe remains `nil` and is listed in
/// `missingFields()`.
struct CloudPlannerTimings: Equatable {
    var requestStart: Double?
    var firstByte: Double?
    var firstValidTool: Double?
    var firstDispatch: Double?
    var firstVerifiedResult: Double?
    var connectionReused: Bool?

    init(
        requestStart: Double? = nil,
        firstByte: Double? = nil,
        firstValidTool: Double? = nil,
        firstDispatch: Double? = nil,
        firstVerifiedResult: Double? = nil,
        connectionReused: Bool? = nil
    ) {
        self.requestStart = requestStart
        self.firstByte = firstByte
        self.firstValidTool = firstValidTool
        self.firstDispatch = firstDispatch
        self.firstVerifiedResult = firstVerifiedResult
        self.connectionReused = connectionReused
    }

    func missingFields() -> [String] {
        var missing: [String] = []
        if requestStart == nil { missing.append("request_start") }
        if firstByte == nil { missing.append("first_byte") }
        if firstValidTool == nil { missing.append("first_valid_tool") }
        if firstDispatch == nil { missing.append("first_dispatch") }
        if firstVerifiedResult == nil { missing.append("first_verified_result") }
        if connectionReused == nil { missing.append("connection_reused") }
        return missing
    }

    func summaryDictionary() -> [String: Any] {
        [
            "request_start": requestStart.map { $0 as Any } ?? NSNull(),
            "first_byte": firstByte.map { $0 as Any } ?? NSNull(),
            "first_valid_tool": firstValidTool.map { $0 as Any } ?? NSNull(),
            "first_dispatch": firstDispatch.map { $0 as Any } ?? NSNull(),
            "first_verified_result": firstVerifiedResult.map { $0 as Any } ?? NSNull(),
            "connection_reused": connectionReused.map { $0 as Any } ?? NSNull(),
            "missing_fields": missingFields(),
        ]
    }
}

/// Closed response variants emitted by a planner turn.
enum CloudPlannerResponse: Equatable {
    case proposeStepGroup(
        toolUseID: String,
        proposal: DirectStepGroupProposal,
        rawAssistantContent: [JSONValue]
    )
    case finalResponse(
        text: String,
        unsupportedInThisMode: Bool,
        needsClarification: Bool,
        rawAssistantContent: [JSONValue]
    )
}

/// Complete result of one planner turn.
struct CloudPlannerOutcome: Equatable {
    let route: CloudPlannerRoute
    let response: CloudPlannerResponse
    let usage: CloudPlannerUsage
    let timings: CloudPlannerTimings
    let providerRequestID: String?
    let stopReason: String?
    let attempts: Int
}

/// Tool result appended after a `StepGroupPlan` finishes. Carries only the
/// content-free `replanSummary()` JSON and an optional fresh redacted scene.
struct CloudPlannerToolResult: Equatable {
    let toolUseID: String
    let summaryJSON: String
    let isError: Bool
    let freshScene: String

    init(toolUseID: String, summaryJSON: String, isError: Bool, freshScene: String = "") {
        self.toolUseID = toolUseID
        self.summaryJSON = summaryJSON
        self.isError = isError
        self.freshScene = freshScene
    }
}

/// Inputs for one planner call. Scene and notes must already have passed
/// `CloudPrivacy` validation before entering the planner.
struct CloudPlannerRequest: Equatable {
    let requestID: String
    let userText: String
    let sceneText: String
    let notesText: String
    let deadlineSeconds: TimeInterval
    let toolResult: CloudPlannerToolResult?

    init(
        requestID: String,
        userText: String,
        sceneText: String = "",
        notesText: String = "",
        deadlineSeconds: TimeInterval = 20.0,
        toolResult: CloudPlannerToolResult? = nil
    ) {
        self.requestID = requestID
        self.userText = userText
        self.sceneText = sceneText
        self.notesText = notesText
        self.deadlineSeconds = deadlineSeconds
        self.toolResult = toolResult
    }
}

/// Unified planner contract for both the default CLI route and the opt-in
/// direct Anthropic API route. Every method is declared directly on the
/// protocol so conforming adapters always participate in dynamic dispatch.
protocol CloudPlanner: AnyObject {
    var route: CloudPlannerRoute { get }
    var costBasis: CloudPlannerCostBasis { get }
    var lastUsage: CloudPlannerUsage? { get }
    var lastTimings: CloudPlannerTimings? { get }

    func prepare(completion: @escaping (Result<Void, CloudPlannerFailure>) -> Void)
    func propose(
        _ request: CloudPlannerRequest,
        completion: @escaping (Result<CloudPlannerOutcome, CloudPlannerFailure>) -> Void
    )
    func cancel(reason: String)
}

// MARK: - Pinned pricing matching bench/pricing.py

struct CloudPlannerPricingTable: Equatable {
    let modelID: String
    let asOf: String
    let rateRev: String
    /// USD per million tokens equals micro-USD per token.
    let freshInputUSDPerMillion: Decimal
    let cacheWrite5mUSDPerMillion: Decimal
    let cacheReadUSDPerMillion: Decimal
    let outputUSDPerMillion: Decimal
    let longPromptThresholdTokens: Int
    let longPromptMultiplier: Int
}

/// Pinned Haiku 5.5 rates kept equal to `bench/pricing.py`.
/// Unknown models have no entry and return `nil` (fail closed before sending).
enum CloudPlannerPricing {
    static let haiku55Model = "claude-haiku-5-5"
    static let pricingDate = "2026-12-22"
    static let rateRev = "haiku-5-5-standard-2026-12"
    static let longPromptThresholdTokens = 100_000
    static let longPromptMultiplier = 5

    private static let posix = Locale(identifier: "en_US_POSIX")

    static let haiku55 = CloudPlannerPricingTable(
        modelID: haiku55Model,
        asOf: pricingDate,
        rateRev: rateRev,
        freshInputUSDPerMillion: Decimal(string: "0.10", locale: posix)!,
        cacheWrite5mUSDPerMillion: Decimal(string: "0.125", locale: posix)!,
        cacheReadUSDPerMillion: Decimal(string: "0.01", locale: posix)!,
        outputUSDPerMillion: Decimal(string: "0.50", locale: posix)!,
        longPromptThresholdTokens: longPromptThresholdTokens,
        longPromptMultiplier: longPromptMultiplier
    )

    static let tables: [String: CloudPlannerPricingTable] = [
        haiku55Model: haiku55,
    ]

    static func table(for model: String) -> CloudPlannerPricingTable? {
        tables[model]
    }

    /// Exact micro-USD cost using single ROUND_HALF_UP rounding matching
    /// `bench/pricing.py:compute_cost`. Returns `nil` for unknown models or
    /// negative counters.
    static func computeCostMicroUSD(
        model: String,
        fresh: Int,
        cacheWrite5m: Int,
        cacheRead: Int,
        output: Int
    ) -> Int? {
        guard let table = table(for: model),
              fresh >= 0, cacheWrite5m >= 0, cacheRead >= 0, output >= 0 else {
            return nil
        }
        let totalPrompt = fresh + cacheWrite5m + cacheRead
        let factor = Decimal(totalPrompt > table.longPromptThresholdTokens ? table.longPromptMultiplier : 1)
        let exact =
            Decimal(fresh) * table.freshInputUSDPerMillion * factor
            + Decimal(cacheWrite5m) * table.cacheWrite5mUSDPerMillion * factor
            + Decimal(cacheRead) * table.cacheReadUSDPerMillion * factor
            + Decimal(output) * table.outputUSDPerMillion * factor
        return roundToInt(exact, mode: .plain)
    }

    /// Conservative worst-case reservation bound before sending a request:
    /// treats all estimated input tokens as 5-minute cache writes plus full
    /// `maxOutputTokens`, with ceiling rounding. Returns `nil` for unknown
    /// models or invalid bounds (caller must refuse to send).
    static func worstCaseReservationMicroUSD(
        model: String,
        estimatedInputTokens: Int,
        maxOutputTokens: Int
    ) -> Int? {
        guard let table = table(for: model),
              estimatedInputTokens >= 0, maxOutputTokens > 0 else {
            return nil
        }
        let factor = Decimal(estimatedInputTokens > table.longPromptThresholdTokens ? table.longPromptMultiplier : 1)
        let exact =
            Decimal(estimatedInputTokens) * table.cacheWrite5mUSDPerMillion * factor
            + Decimal(maxOutputTokens) * table.outputUSDPerMillion * factor
        return roundToInt(exact, mode: .up)
    }

    private static func roundToInt(_ value: Decimal, mode: NSDecimalNumber.RoundingMode) -> Int {
        var input = value
        var output = Decimal()
        NSDecimalRound(&output, &input, 0, mode)
        return NSDecimalNumber(decimal: output).intValue
    }
}

// MARK: - Thin per-run view over the shared CloudSpendLedger

/// Thin view over `CloudSpendLedger` scoped to one `runID`. Keeps zero
/// independent mutable state so there is never a second source of truth.
final class CloudPlannerBudget {
    /// Default hard cap per run: $0.05 (50,000 micro-USD).
    static let defaultRunCapMicroUSD = CloudSpendLimits.defaultRunCapMicroUSD

    let ledger: CloudSpendLedger
    let runID: String

    init(
        ledger: CloudSpendLedger,
        runID: String
    ) {
        self.ledger = ledger
        self.runID = runID
    }

    convenience init(capMicroUSD: Int = CloudPlannerBudget.defaultRunCapMicroUSD) {
        let safeCap = max(0, capMicroUSD)
        let dailyCap = max(CloudSpendLimits.defaultDailyCapMicroUSD, safeCap)
        let limits = CloudSpendLimits(runCapMicroUSD: safeCap, dailyCapMicroUSD: dailyCap)
        let ledger = CloudSpendLedger(limits: limits)
        let runID = "run-\(UUID().uuidString.lowercased())"
        ledger.ensureRun(runID: runID, capMicroUSD: safeCap)
        self.init(ledger: ledger, runID: runID)
    }

    var capMicroUSD: Int {
        ledger.snapshot(runID: runID).runCapMicroUSD
    }

    var committedMicroUSD: Int {
        ledger.snapshot(runID: runID).runCommittedMicroUSD
    }

    var actualMicroUSD: Int {
        ledger.snapshot(runID: runID).runActualMicroUSD
    }

    var estimatedUnknownMicroUSD: Int {
        ledger.snapshot(runID: runID).runUnknownMicroUSD
    }

    var remainingMicroUSD: Int {
        let snap = ledger.snapshot(runID: runID)
        return min(snap.runRemainingMicroUSD, snap.dayRemainingMicroUSD)
    }

    var requestCount: Int {
        ledger.snapshot(runID: runID).runRequestCount
    }

    func reserve(requestID: String, upperBoundMicroUSD: Int) -> Bool {
        if case .success = ledger.reserve(
            requestID: requestID,
            runID: runID,
            upperBoundMicroUSD: upperBoundMicroUSD
        ) {
            return true
        }
        return false
    }

    func settle(requestID: String, usage: CloudPlannerUsage) {
        _ = ledger.settle(requestID: requestID, usage: usage)
    }

    /// Releases a reservation only when the request never left the process.
    func releaseUnused(requestID: String) {
        _ = ledger.releaseUnused(requestID: requestID)
    }
}

// MARK: - Opt-in setting (off by default, fail-closed on malformed value)

enum CloudPlannerSettings {
    static let directAPIEnabledKey = "directAnthropicAPIEnabled"
    static let directDailyCapMicroUSDKey = "directAnthropicDailyCapMicroUSD"

    enum DailyCapValidation: Equatable {
        case valid(Int)
        case missing
        case invalid(String)
    }

    /// Strictly reads a real boolean from `UserDefaults`. Missing, string,
    /// integer, array, or dictionary values return `defaultValue`.
    static func strictBool(
        forKey key: String,
        defaultValue: Bool,
        in defaults: UserDefaults = .standard
    ) -> Bool {
        guard let raw = defaults.object(forKey: key) else { return defaultValue }
        guard let number = raw as? NSNumber,
              CFGetTypeID(number) == CFBooleanGetTypeID() else {
            return defaultValue
        }
        return number.boolValue
    }

    /// Strictly reads a real boolean from `UserDefaults`. Missing, string,
    /// integer, array, or dictionary values all return `false`.
    static func isDirectAPIEnabled(in defaults: UserDefaults = .standard) -> Bool {
        strictBool(forKey: directAPIEnabledKey, defaultValue: false, in: defaults)
    }

    static func setDirectAPIEnabled(_ enabled: Bool, in defaults: UserDefaults = .standard) {
        if enabled {
            defaults.set(true, forKey: directAPIEnabledKey)
        } else {
            defaults.removeObject(forKey: directAPIEnabledKey)
        }
    }

    /// Strictly validates the stored daily spend cap in micro-USD.
    /// Rejects missing, boolean, floating-point, string, container, zero,
    /// negative, or absurdly large values.
    static func dailyCapMicroUSD(in defaults: UserDefaults = .standard) -> DailyCapValidation {
        guard let raw = defaults.object(forKey: directDailyCapMicroUSDKey) else {
            return .missing
        }
        guard let number = raw as? NSNumber,
              CFGetTypeID(number) != CFBooleanGetTypeID() else {
            return .invalid("Daily spend cap must be a whole integer in micro-USD.")
        }
        if CFNumberIsFloatType(number as CFNumber) {
            return .invalid("Daily spend cap must be an integer, not a decimal number.")
        }
        let typeCode = String(cString: number.objCType)
        if typeCode == "Q" && number.uint64Value > UInt64(CloudSpendLimits.maxDailyCapMicroUSD) {
            return .invalid("Daily spend cap exceeds the allowed maximum (\(CloudSpendLimits.formatUSD(CloudSpendLimits.maxDailyCapMicroUSD))).")
        }
        let value64 = number.int64Value
        if value64 <= 0 {
            return .invalid("Daily spend cap must be greater than zero.")
        }
        if value64 > Int64(CloudSpendLimits.maxDailyCapMicroUSD) {
            return .invalid("Daily spend cap exceeds the allowed maximum (\(CloudSpendLimits.formatUSD(CloudSpendLimits.maxDailyCapMicroUSD))).")
        }
        return .valid(Int(value64))
    }

    static func setDailyCapMicroUSD(_ capMicroUSD: Int?, in defaults: UserDefaults = .standard) {
        if let capMicroUSD, CloudSpendLimits.validateDailyCap(capMicroUSD) == nil {
            defaults.set(capMicroUSD, forKey: directDailyCapMicroUSDKey)
        } else {
            defaults.removeObject(forKey: directDailyCapMicroUSDKey)
        }
    }
}

// MARK: - Parallel mode switches (CU-32; a switch is a wish, never proof)

struct ParallelSwitchStatus: Equatable {
    let requested: Bool
    let effective: Bool
    let reason: String?
}

/// Independent strict-boolean switches for parallel mode.
/// Cloud voice reuses `CloudSpeechSettings` via extension in `CloudSpeech.swift`
/// so no second speech setting key exists and harnesses without `CloudSpeech.swift`
/// continue to compile.
enum ParallelModeSettings {
    static let sceneBatchingEnabledKey = "parallelModeSceneBatchingEnabled"
    static let backgroundWorkEnabledKey = "parallelModeBackgroundWorkEnabled"
    static let concurrencyEnabledKey = "parallelModeConcurrencyEnabled"

    /// Default is `true` (matches commit 18c603d). Only a real boolean `false` turns it off.
    static func isSceneBatchingEnabled(in defaults: UserDefaults = .standard) -> Bool {
        CloudPlannerSettings.strictBool(
            forKey: sceneBatchingEnabledKey,
            defaultValue: true,
            in: defaults
        )
    }

    static func setSceneBatchingEnabled(_ enabled: Bool, in defaults: UserDefaults = .standard) {
        if enabled {
            defaults.removeObject(forKey: sceneBatchingEnabledKey)
        } else {
            defaults.set(false, forKey: sceneBatchingEnabledKey)
        }
    }

    /// Default is `false`. Only a real boolean `true` requests background work.
    static func isBackgroundWorkEnabled(in defaults: UserDefaults = .standard) -> Bool {
        CloudPlannerSettings.strictBool(
            forKey: backgroundWorkEnabledKey,
            defaultValue: false,
            in: defaults
        )
    }

    static func setBackgroundWorkEnabled(_ enabled: Bool, in defaults: UserDefaults = .standard) {
        if enabled {
            defaults.set(true, forKey: backgroundWorkEnabledKey)
        } else {
            defaults.removeObject(forKey: backgroundWorkEnabledKey)
        }
    }

    /// Default is `false`. Only a real boolean `true` requests concurrency.
    static func isConcurrencyEnabled(in defaults: UserDefaults = .standard) -> Bool {
        CloudPlannerSettings.strictBool(
            forKey: concurrencyEnabledKey,
            defaultValue: false,
            in: defaults
        )
    }

    static func setConcurrencyEnabled(_ enabled: Bool, in defaults: UserDefaults = .standard) {
        if enabled {
            defaults.set(true, forKey: concurrencyEnabledKey)
        } else {
            defaults.removeObject(forKey: concurrencyEnabledKey)
        }
    }

    static func concurrencyStatus(
        requested: Bool,
        sessionsProven: Bool,
        workerLimit: Int = 1,
        turnedOff: Bool = false
    ) -> ParallelSwitchStatus {
        guard requested else {
            return ParallelSwitchStatus(requested: false, effective: false, reason: "disabled")
        }
        guard sessionsProven else {
            return ParallelSwitchStatus(
                requested: true,
                effective: false,
                reason: "driver_sessions_unproven"
            )
        }
        guard workerLimit > 1, !turnedOff else {
            return ParallelSwitchStatus(
                requested: true,
                effective: false,
                reason: turnedOff ? "concurrency_disabled" : "one_worker_limit"
            )
        }
        return ParallelSwitchStatus(requested: true, effective: true, reason: nil)
    }

    static func concurrencyStatus(
        in defaults: UserDefaults = .standard,
        sessionsProven: Bool = false
    ) -> ParallelSwitchStatus {
        concurrencyStatus(
            requested: isConcurrencyEnabled(in: defaults),
            sessionsProven: sessionsProven
        )
    }

    static func backgroundWorkStatus(
        requested: Bool,
        backgroundActionsProven: Bool
    ) -> ParallelSwitchStatus {
        guard requested else {
            return ParallelSwitchStatus(requested: false, effective: false, reason: "disabled")
        }
        guard backgroundActionsProven else {
            return ParallelSwitchStatus(
                requested: true,
                effective: false,
                reason: "background_actions_unproven"
            )
        }
        return ParallelSwitchStatus(requested: true, effective: true, reason: nil)
    }

    static func backgroundWorkStatus(
        in defaults: UserDefaults = .standard,
        backgroundActionsProven: Bool = false
    ) -> ParallelSwitchStatus {
        backgroundWorkStatus(
            requested: isBackgroundWorkEnabled(in: defaults),
            backgroundActionsProven: backgroundActionsProven
        )
    }
}

// MARK: - Thin CLI adapter (measures ClaudeSession events without altering flow)

/// Read-only measuring adapter over `ClaudeSession` events. Does not alter
/// `PromptAgent`'s session handling, hooks, or gates. Fields the CLI stream
/// protocol does not expose (`first_byte`, `first_verified_result`,
/// `connection_reused`) stay `nil` and are reported as missing.
final class CLIPlannerAdapter: CloudPlanner {
    let route: CloudPlannerRoute = .cli
    let costBasis: CloudPlannerCostBasis = .subscriptionEstimate

    private let clock: () -> Double
    private(set) var lastUsage: CloudPlannerUsage?
    private(set) var lastTimings: CloudPlannerTimings?
    private(set) var costTotals = CloudPlannerCostTotals()
    private(set) var lastOutcome: String = "idle"
    private(set) var active = false
    private(set) var resolvedModel: String?
    private var currentTimings = CloudPlannerTimings()
    private var currentOutcomeSent = false
    private var currentOutcomeLogged = false
    private var turnCount = 0

    init(clock: @escaping () -> Double = { ProcessInfo.processInfo.systemUptime }) {
        self.clock = clock
    }

    func prepare(completion: @escaping (Result<Void, CloudPlannerFailure>) -> Void) {
        // The CLI route owns its own warm process lifecycle via PromptAgent.
        completion(.success(()))
    }

    func propose(
        _ request: CloudPlannerRequest,
        completion: @escaping (Result<CloudPlannerOutcome, CloudPlannerFailure>) -> Void
    ) {
        _ = request
        completion(.failure(CloudPlannerFailure(
            kind: .unsupportedMode,
            message: "CLI turns are driven by PromptAgent's existing session path."
        )))
    }

    func cancel(reason: String) {
        _ = reason
        guard active, !currentOutcomeSent else { return }
        finishTurn(outcome: "cancelled", usageEvent: nil)
    }

    // MARK: - Passive event mapping from ClaudeSession / PromptAgent

    func beginTurn(sentAt: Double? = nil) {
        guard !active else { return }
        turnCount += 1
        active = true
        currentOutcomeSent = false
        currentOutcomeLogged = false
        resolvedModel = nil
        currentTimings = CloudPlannerTimings(
            requestStart: sentAt ?? clock(),
            // CLI stream-json does not expose HTTP first byte, independent
            // verification, or socket reuse; leave these honestly nil.
            firstByte: nil,
            firstValidTool: nil,
            firstDispatch: nil,
            firstVerifiedResult: nil,
            connectionReused: nil
        )
        lastTimings = currentTimings
    }

    func noteModel(_ model: String?) {
        guard let model = model?.trimmingCharacters(in: .whitespacesAndNewlines),
              !model.isEmpty else { return }
        let lower = model.lowercased()
        guard !["auto", "haiku", "sonnet", "fast", "smart"].contains(lower) else { return }
        resolvedModel = model
    }

    /// Maps one non-control event from `ClaudeSession` onto measurements.
    func observeEvent(_ event: [String: Any], at timestamp: Double? = nil) {
        let now = timestamp ?? clock()
        let type = event["type"] as? String ?? ""
        if type == "system" || type == "assistant" {
            let model = event["model"] as? String
                ?? (event["message"] as? [String: Any])?["model"] as? String
            noteModel(model)
        }
        guard active else { return }
        switch type {
        case "assistant":
            let messageObject = event["message"] as? [String: Any]
            let content = messageObject?["content"] as? [[String: Any]] ?? []
            if currentTimings.firstValidTool == nil,
               content.contains(where: { block in
                   block["type"] as? String == "tool_use"
                       && (block["name"] as? String)?.isEmpty == false
               }) {
                currentTimings.firstValidTool = now
                lastTimings = currentTimings
            }
        case "result":
            let subtype = event["subtype"] as? String ?? ""
            let isError = event["is_error"] as? Bool == true || subtype != "success"
            let outcome = isError ? (subtype.isEmpty ? "failed" : subtype) : "success"
            finishTurn(outcome: outcome, usageEvent: event["usage"] as? [String: Any])
        default:
            break
        }
    }

    func noteDispatch(at timestamp: Double? = nil) {
        guard active, currentTimings.firstDispatch == nil else { return }
        currentTimings.firstDispatch = timestamp ?? clock()
        lastTimings = currentTimings
    }

    func noteVerifiedResult(at timestamp: Double? = nil) {
        guard active, currentTimings.firstVerifiedResult == nil else { return }
        currentTimings.firstVerifiedResult = timestamp ?? clock()
        lastTimings = currentTimings
    }

    @discardableResult
    func finishTurn(
        outcome: String,
        usageEvent: [String: Any]?
    ) -> (usage: CloudPlannerUsage, timings: CloudPlannerTimings, outcome: String) {
        active = false
        currentOutcomeSent = true
        lastOutcome = outcome
        let usage = Self.usage(from: usageEvent, model: resolvedModel)
        lastUsage = usage
        lastTimings = currentTimings
        costTotals.record(usage)
        return (usage, currentTimings, outcome)
    }

    func recordToLog(_ log: RunLog, outcome: String? = nil) {
        guard !currentOutcomeLogged else { return }
        currentOutcomeLogged = true
        let timings = lastTimings ?? currentTimings
        let usage = lastUsage ?? CloudPlannerUsage.unknown(costBasis: .subscriptionEstimate, model: resolvedModel)
        log.plannerAttempt(
            route: route.rawValue,
            costBasis: costBasis.rawValue,
            timings: timings,
            usage: usage,
            outcome: outcome ?? lastOutcome,
            attempts: 1,
            planningTurn: max(1, turnCount)
        )
    }

    private static func nonBoolInt(_ value: Any?) -> Int? {
        guard let num = value as? NSNumber,
              CFGetTypeID(num) != CFBooleanGetTypeID() else { return nil }
        return max(0, num.intValue)
    }

    static func usage(from raw: [String: Any]?, model: String?) -> CloudPlannerUsage {
        guard let raw,
              let fresh = nonBoolInt(raw["input_tokens"]),
              let output = nonBoolInt(raw["output_tokens"]) else {
            return CloudPlannerUsage.unknown(costBasis: .subscriptionEstimate, model: model)
        }
        let write = nonBoolInt(raw["cache_creation_input_tokens"]) ?? 0
        let read = nonBoolInt(raw["cache_read_input_tokens"]) ?? 0
        let cost = model.flatMap {
            CloudPlannerPricing.computeCostMicroUSD(
                model: $0,
                fresh: fresh,
                cacheWrite5m: write,
                cacheRead: read,
                output: output
            )
        }
        return CloudPlannerUsage.known(
            freshInputTokens: fresh,
            cacheWrite5mTokens: write,
            cacheReadTokens: read,
            outputTokens: output,
            costBasis: .subscriptionEstimate,
            model: model,
            costMicroUSD: cost
        )
    }
}

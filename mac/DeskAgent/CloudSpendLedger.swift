import CoreFoundation
import Darwin
import Foundation

// MARK: - Single source of truth for direct API spend and concurrency limits

/// Hard limits enforced atomically by `CloudSpendLedger` across all runs and
/// branches of the opt-in direct Anthropic API route. The opt-in alert text
/// formats these exact constants so displayed and enforced values cannot drift.
struct CloudSpendLimits: Equatable {
    /// Default hard spend cap per task/run: $0.05 (50,000 micro-USD).
    static let defaultRunCapMicroUSD = 50_000
    /// Default hard spend cap per local day across all runs and branches: $0.50 (500,000 micro-USD).
    static let defaultDailyCapMicroUSD = 500_000
    /// Upper sanity bound for a configured daily cap ($100.00) to reject absurd values.
    static let maxDailyCapMicroUSD = 100_000_000
    /// Maximum simultaneous in-flight direct provider HTTP calls.
    static let defaultMaxConcurrentCalls = 2
    /// Maximum provider HTTP attempts (including retries) per run.
    static let defaultMaxRequestsPerRun = 16
    /// Maximum retries per run (each request is also capped at 1 retry).
    static let defaultMaxRetriesPerRun = 8
    /// Maximum reserved tokens (estimated input + max_tokens) per run.
    static let defaultMaxTokensPerRun = 200_000
    /// A run sends no request later than this after it started.
    static let defaultMaxRunSeconds: TimeInterval = 180
    /// Short bounded wait used when a retryable error omits `Retry-After`.
    static let defaultRetryDelaySeconds: TimeInterval = 0.25

    let runCapMicroUSD: Int
    let dailyCapMicroUSD: Int
    let maxConcurrentCalls: Int
    let maxRequestsPerRun: Int
    let maxRetriesPerRun: Int
    let maxTokensPerRun: Int

    init(
        runCapMicroUSD: Int = CloudSpendLimits.defaultRunCapMicroUSD,
        dailyCapMicroUSD: Int = CloudSpendLimits.defaultDailyCapMicroUSD,
        maxConcurrentCalls: Int = CloudSpendLimits.defaultMaxConcurrentCalls,
        maxRequestsPerRun: Int = CloudSpendLimits.defaultMaxRequestsPerRun,
        maxRetriesPerRun: Int = CloudSpendLimits.defaultMaxRetriesPerRun,
        maxTokensPerRun: Int = CloudSpendLimits.defaultMaxTokensPerRun
    ) {
        self.runCapMicroUSD = runCapMicroUSD
        self.dailyCapMicroUSD = dailyCapMicroUSD
        self.maxConcurrentCalls = maxConcurrentCalls
        self.maxRequestsPerRun = maxRequestsPerRun
        self.maxRetriesPerRun = maxRetriesPerRun
        self.maxTokensPerRun = maxTokensPerRun
    }

    var isValid: Bool {
        runCapMicroUSD > 0
            && dailyCapMicroUSD > 0
            && dailyCapMicroUSD <= Self.maxDailyCapMicroUSD
            && runCapMicroUSD <= dailyCapMicroUSD
            && maxConcurrentCalls > 0
            && maxRequestsPerRun > 0
            && maxRetriesPerRun >= 0
            && maxTokensPerRun > 0
    }

    /// Validates a candidate daily cap micro-USD value.
    static func validateDailyCap(_ value: Int) -> String? {
        if value <= 0 {
            return "Daily spend cap must be greater than zero."
        }
        if value > maxDailyCapMicroUSD {
            return "Daily spend cap exceeds the allowed maximum (\(formatUSD(maxDailyCapMicroUSD)))."
        }
        return nil
    }

    static func formatUSD(_ microUSD: Int) -> String {
        String(format: "$%.2f", locale: Locale(identifier: "en_US_POSIX"), Double(microUSD) / 1_000_000.0)
    }

    /// Single source for the opt-in alert message naming both limits.
    static func optInAlertInformativeText(
        runCapMicroUSD: Int = defaultRunCapMicroUSD,
        dailyCapMicroUSD: Int = defaultDailyCapMicroUSD
    ) -> String {
        "Requests and the selected window's text will be sent to Anthropic under your stored API key and billed separately from your Claude Code subscription. Spend cap: \(formatUSD(runCapMicroUSD)) per task and \(formatUSD(dailyCapMicroUSD)) per day. Only typed, complete Fast / Auto Haiku 5.5 tasks use this mode; Smart, speech, and drawing tasks stay on Claude Code."
    }
}

// MARK: - Closed refusal categories & settlement results

/// Closed enum naming the exact limit or condition that refused metered work.
enum CloudSpendRefusal: String, Equatable, Error {
    case invalidCap = "invalid_cap"
    case unknownPrice = "unknown_price"
    case runSpendCap = "run_spend_cap"
    case dailySpendCap = "daily_spend_cap"
    case concurrencyLimit = "concurrency_limit"
    case runRequestLimit = "run_request_limit"
    case runRetryLimit = "run_retry_limit"
    case runTokenLimit = "run_token_limit"
    case runDeadlineExceeded = "run_deadline_exceeded"
    case retryAfterPending = "retry_after_pending"
    case duplicateRequestID = "duplicate_request_id"
    case storageUnavailable = "storage_unavailable"
    case arithmeticOverflow = "arithmetic_overflow"
    case invalidRequest = "invalid_request"

    var userMessage: String {
        switch self {
        case .invalidCap:
            return "Direct API mode is suspended because the daily spend cap is missing or invalid."
        case .unknownPrice:
            return "Direct API request refused because pricing for this model is unknown."
        case .runSpendCap:
            return "Stopped at the per-task spend cap."
        case .dailySpendCap:
            return "Stopped at the daily spend cap."
        case .concurrencyLimit:
            return "Direct API request refused because the simultaneous call limit is full."
        case .runRequestLimit:
            return "Stopped at the per-task provider request limit."
        case .runRetryLimit:
            return "Stopped at the per-task retry limit."
        case .runTokenLimit:
            return "Stopped at the per-task token limit."
        case .runDeadlineExceeded:
            return "Stopped at the time limit for one task."
        case .retryAfterPending:
            return "Waiting for the provider's Retry-After window before sending."
        case .duplicateRequestID:
            return "Direct API request refused because its attempt ID was already used."
        case .storageUnavailable:
            return "Direct API mode is suspended because the spend ledger cannot be verified or saved."
        case .arithmeticOverflow:
            return "Direct API request refused because spend accounting overflowed."
        case .invalidRequest:
            return "Direct API request refused because its reservation parameters were invalid."
        }
    }
}

enum CloudSpendSettlementResult: Equatable {
    case settled(chargedMicroUSD: Int)
    case markedUnknown(boundMicroUSD: Int)
    case alreadySettled(chargedMicroUSD: Int)
    case conflict(keptMicroUSD: Int, reportedMicroUSD: Int)
    case released
    case ignored
}

struct CloudSpendReservation: Equatable {
    let requestID: String
    let runID: String
    let boundMicroUSD: Int
    let tokens: Int
    let isRetry: Bool
    let dayKey: String
}

/// Content-free snapshot of ledger state safe for logs and JSON serialization.
struct CloudSpendSnapshot: Equatable {
    let dayKey: String
    let dailyCapMicroUSD: Int
    let dayCommittedMicroUSD: Int
    let dayActualMicroUSD: Int
    let dayUnknownMicroUSD: Int
    let dayOpenReservedMicroUSD: Int
    let dayRemainingMicroUSD: Int
    let overCap: Bool
    let callsInFlight: Int
    let conflictCount: Int
    let clockRegressed: Bool
    let openReservationCount: Int
    let settledCount: Int
    let lastError: String?

    let runID: String?
    let runCapMicroUSD: Int
    let runCommittedMicroUSD: Int
    let runActualMicroUSD: Int
    let runUnknownMicroUSD: Int
    let runOpenReservedMicroUSD: Int
    let runRemainingMicroUSD: Int
    let runRequestCount: Int
    let runRetryCount: Int
    let runTokensReserved: Int

    func summaryDictionary() -> [String: Any] {
        [
            "day_key": dayKey,
            "daily_cap_micro_usd": dailyCapMicroUSD,
            "day_committed_micro_usd": dayCommittedMicroUSD,
            "day_actual_micro_usd": dayActualMicroUSD,
            "day_unknown_micro_usd": dayUnknownMicroUSD,
            "day_open_reserved_micro_usd": dayOpenReservedMicroUSD,
            "day_remaining_micro_usd": dayRemainingMicroUSD,
            "over_cap": overCap,
            "calls_in_flight": callsInFlight,
            "conflict_count": conflictCount,
            "clock_regressed": clockRegressed,
            "open_reservation_count": openReservationCount,
            "settled_count": settledCount,
            "last_error": lastError.map { $0 as Any } ?? NSNull(),
            "run_id": runID.map { $0 as Any } ?? NSNull(),
            "run_cap_micro_usd": runCapMicroUSD,
            "run_committed_micro_usd": runCommittedMicroUSD,
            "run_actual_micro_usd": runActualMicroUSD,
            "run_unknown_micro_usd": runUnknownMicroUSD,
            "run_open_reserved_micro_usd": runOpenReservedMicroUSD,
            "run_remaining_micro_usd": runRemainingMicroUSD,
            "run_requests": runRequestCount,
            "run_retries": runRetryCount,
            "run_tokens_reserved": runTokensReserved,
        ]
    }
}

// MARK: - Shared, durable spend and concurrency ledger

/// Shared in-process and cross-process ledger enforcing money, concurrency,
/// request, retry, token, deadline, and Retry-After limits atomically.
///
/// Initialization performs NO filesystem access so the default CLI route never
/// creates or reads a ledger file while direct API mode is off.
final class CloudSpendLedger {
    static let schemaVersion = 1
    static let defaultFilename = "direct-ledger.json"
    static let maxFileBytes = 4_194_304
    /// Prior-day entries beyond this count are dropped; today's always stay.
    static let maxPersistedSettledEntries = 200
    static let fileLockTimeoutSeconds: TimeInterval = 0.5

    static func defaultFileURL() -> URL {
        let base = (try? ApplicationSupportDirectory.ensure())
            ?? URL(fileURLWithPath: NSHomeDirectory())
                .appendingPathComponent("Library/Application Support/DeskAgent", isDirectory: true)
        return base
            .appendingPathComponent("spend", isDirectory: true)
            .appendingPathComponent(defaultFilename)
    }

    private enum OpenStatus: String {
        case reserved
        case unknown
    }

    private struct OpenEntry: Equatable {
        var runID: String
        var boundMicroUSD: Int
        var tokens: Int
        var isRetry: Bool
        var dayKey: String
        var status: OpenStatus
    }

    private enum SettledStatus: String {
        case known
        case released
    }

    private struct SettledEntry: Equatable {
        var runID: String
        var boundMicroUSD: Int
        var chargedMicroUSD: Int
        var tokens: Int
        var isRetry: Bool
        var dayKey: String
        var status: SettledStatus
        var conflict: Bool
        var order: Int
    }

    private struct RunPolicy: Equatable {
        var capMicroUSD: Int
        var deadlineAt: Double?
        var maxRequests: Int?
        var maxRetries: Int?
        var maxTokens: Int?
    }

    private struct PersistedState {
        var dayKey: String
        var dailyCapMicroUSD: Int
        var openReservations: [String: OpenEntry] = [:]
        var settled: [String: SettledEntry] = [:]
        var nextOrder: Int = 0
        var conflictCount: Int = 0
        var clockRegressed: Bool = false
    }

    private struct RunTotals {
        var actualMicroUSD: Int = 0
        var unknownMicroUSD: Int = 0
        var openReservedMicroUSD: Int = 0
        var requestCount: Int = 0
        var retryCount: Int = 0
        var tokensReserved: Int = 0

        var committedMicroUSD: Int? {
            guard let a = CloudSpendLedger.checkedAdd(actualMicroUSD, unknownMicroUSD),
                  let total = CloudSpendLedger.checkedAdd(a, openReservedMicroUSD) else {
                return nil
            }
            return total
        }
    }

    let fileURL: URL?
    let limits: CloudSpendLimits

    private let lock = NSLock()
    private let clock: () -> Double
    private let wallClock: () -> Date
    private let timeZone: TimeZone
    private var state: PersistedState
    private var loadedFromDisk = false
    private var runPolicies: [String: RunPolicy] = [:]
    /// Request IDs currently occupying a simultaneous-call slot in this process.
    private var activeCallSlotIDs: Set<String> = []
    /// Request IDs reserved by this instance that have not yet been ended.
    private var localOpenIDs: Set<String> = []
    /// Shared monotonic `Retry-After` gate across all branches on this ledger.
    private var retryAfterUntil: Double = 0
    private var lastErrorMessage: String?

    init(
        fileURL: URL? = nil,
        limits: CloudSpendLimits = CloudSpendLimits(),
        clock: @escaping () -> Double = { ProcessInfo.processInfo.systemUptime },
        wallClock: @escaping () -> Date = { Date() },
        timeZone: TimeZone = .current
    ) {
        self.fileURL = fileURL
        self.limits = limits
        self.clock = clock
        self.wallClock = wallClock
        self.timeZone = timeZone
        self.state = PersistedState(
            dayKey: Self.dayKey(for: wallClock(), timeZone: timeZone),
            dailyCapMicroUSD: limits.dailyCapMicroUSD
        )
    }

    // MARK: - Overflow-checked arithmetic

    private static func checkedAdd(_ a: Int, _ b: Int) -> Int? {
        let (sum, overflow) = a.addingReportingOverflow(b)
        return overflow ? nil : sum
    }

    private static func checkedSub(_ a: Int, _ b: Int) -> Int? {
        let (diff, overflow) = a.subtractingReportingOverflow(b)
        return overflow ? nil : diff
    }

    // MARK: - Run registration (branches share one run; never resets existing)

    /// Registers a run's initial cap and optional limits only if not already
    /// known. Calling this for an existing runID NEVER resets spent amounts,
    /// request counts, or raises any cap or limit.
    func ensureRun(
        runID: String,
        capMicroUSD: Int? = nil,
        deadlineAt: Double? = nil,
        maxRequests: Int? = nil,
        maxRetries: Int? = nil,
        maxTokens: Int? = nil
    ) {
        guard CommandEnvelope.isRefID(runID) else { return }
        lock.lock()
        defer { lock.unlock() }
        if var existing = runPolicies[runID] {
            if let deadlineAt {
                existing.deadlineAt = existing.deadlineAt.map { min($0, deadlineAt) } ?? deadlineAt
            }
            if let maxRequests {
                let clamped = max(0, min(maxRequests, limits.maxRequestsPerRun))
                existing.maxRequests = existing.maxRequests.map { min($0, clamped) } ?? clamped
            }
            if let maxRetries {
                let clamped = max(0, min(maxRetries, limits.maxRetriesPerRun))
                existing.maxRetries = existing.maxRetries.map { min($0, clamped) } ?? clamped
            }
            if let maxTokens {
                let clamped = max(0, min(maxTokens, limits.maxTokensPerRun))
                existing.maxTokens = existing.maxTokens.map { min($0, clamped) } ?? clamped
            }
            runPolicies[runID] = existing
            return
        }
        let requested = capMicroUSD ?? limits.runCapMicroUSD
        let safeCap = min(max(0, requested), limits.dailyCapMicroUSD)
        let safeReq = maxRequests.map { max(0, min($0, limits.maxRequestsPerRun)) }
        let safeRet = maxRetries.map { max(0, min($0, limits.maxRetriesPerRun)) }
        let safeTok = maxTokens.map { max(0, min($0, limits.maxTokensPerRun)) }
        runPolicies[runID] = RunPolicy(
            capMicroUSD: safeCap,
            deadlineAt: deadlineAt,
            maxRequests: safeReq,
            maxRetries: safeRet,
            maxTokens: safeTok
        )
    }

    /// Explicitly sets a tighter or initial deadline for a run. Never extends
    /// an existing deadline.
    func tightenRunDeadline(runID: String, deadlineAt: Double) {
        guard CommandEnvelope.isRefID(runID) else { return }
        lock.lock()
        defer { lock.unlock() }
        if var existing = runPolicies[runID] {
            existing.deadlineAt = existing.deadlineAt.map { min($0, deadlineAt) } ?? deadlineAt
            runPolicies[runID] = existing
        } else {
            runPolicies[runID] = RunPolicy(capMicroUSD: limits.runCapMicroUSD, deadlineAt: deadlineAt)
        }
    }

    // MARK: - Shared Retry-After coordination

    func recordRetryAfter(delaySeconds: TimeInterval) {
        guard delaySeconds.isFinite, delaySeconds > 0 else { return }
        let until = clock() + delaySeconds
        lock.lock()
        defer { lock.unlock() }
        if until > retryAfterUntil {
            retryAfterUntil = until
        }
    }

    /// Deadline on the ledger's own clock for a run that starts now.
    func runDeadline(after seconds: TimeInterval = CloudSpendLimits.defaultMaxRunSeconds) -> Double {
        clock() + seconds
    }

    func retryAfterRemainingSeconds() -> TimeInterval {
        let now = clock()
        lock.lock()
        defer { lock.unlock() }
        let rem = retryAfterUntil - now
        return rem > 1e-9 ? rem : 0
    }

    // MARK: - Slot release (idempotent, lock-only, no disk I/O)

    /// Frees the simultaneous-call slot for `requestID` at most once.
    /// Safe to call from every exit path (success, error, cancel, timeout,
    /// invalidate, deinit, retry wait).
    @discardableResult
    func releaseCallSlot(requestID: String) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        return activeCallSlotIDs.remove(requestID) != nil
    }

    var callsInFlight: Int {
        lock.lock()
        defer { lock.unlock() }
        return activeCallSlotIDs.count
    }

    var lastStorageError: String? {
        lock.lock()
        defer { lock.unlock() }
        return lastErrorMessage
    }

    // MARK: - Recovery / explicit load (only call when direct mode is enabled)

    /// Reads and validates the ledger file (if configured), treating any
    /// previously open reservations from a prior launch as unknown at full bound.
    func recover() -> Result<CloudSpendSnapshot, CloudSpendRefusal> {
        lock.lock()
        defer { lock.unlock() }
        guard limits.isValid else {
            lastErrorMessage = CloudSpendRefusal.invalidCap.userMessage
            return .failure(.invalidCap)
        }
        if fileURL != nil {
            switch withFileLock(exclusive: true, body: { self.loadAndRollDayLocked(createIfMissing: false) }) {
            case .failure(let refusal):
                return .failure(refusal)
            case .success:
                break
            }
        } else {
            rollDayLocked()
        }
        return .success(buildSnapshotLocked(runID: nil))
    }

    // MARK: - Atomic reserve (all-or-nothing under one lock + flock)

    func reserve(
        requestID: String,
        runID: String,
        upperBoundMicroUSD: Int,
        estimatedTokens: Int = 0,
        isRetry: Bool = false,
        deadlineAt: Double? = nil,
        enforceRetryAfter: Bool = true
    ) -> Result<CloudSpendReservation, CloudSpendRefusal> {
        lock.lock()
        defer { lock.unlock() }

        guard limits.isValid else {
            lastErrorMessage = CloudSpendRefusal.invalidCap.userMessage
            return .failure(.invalidCap)
        }
        guard CommandEnvelope.isRefID(requestID),
              CommandEnvelope.isRefID(runID),
              upperBoundMicroUSD >= 0,
              estimatedTokens >= 0 else {
            return .failure(.invalidRequest)
        }

        let now = clock()

        // 1. Check run deadline first so expired calls never touch disk.
        let policy = runPolicies[runID] ?? RunPolicy(capMicroUSD: limits.runCapMicroUSD, deadlineAt: nil)
        let effectiveDeadline: Double?
        if let existing = policy.deadlineAt, let supplied = deadlineAt {
            effectiveDeadline = min(existing, supplied)
        } else {
            effectiveDeadline = policy.deadlineAt ?? deadlineAt
        }
        if let effectiveDeadline, now > effectiveDeadline {
            return .failure(.runDeadlineExceeded)
        }

        // 2. Check shared Retry-After gate across all branches.
        if enforceRetryAfter && now + 1e-9 < retryAfterUntil {
            return .failure(.retryAfterPending)
        }

        // 3. Check in-process simultaneous call slot limit.
        if activeCallSlotIDs.count >= limits.maxConcurrentCalls {
            return .failure(.concurrencyLimit)
        }

        // 4. Synchronize with durable file (if configured) and perform all checks + commit atomically.
        let result: Result<CloudSpendReservation, CloudSpendRefusal>
        if fileURL != nil {
            result = withFileLock(exclusive: true) {
                switch self.loadAndRollDayLocked(createIfMissing: false) {
                case .failure(let refusal):
                    return .failure(refusal)
                case .success:
                    break
                }
                return self.commitReservationLocked(
                    requestID: requestID,
                    runID: runID,
                    policy: policy,
                    upperBoundMicroUSD: upperBoundMicroUSD,
                    estimatedTokens: estimatedTokens,
                    isRetry: isRetry,
                    persist: true
                )
            }
        } else {
            rollDayLocked()
            result = commitReservationLocked(
                requestID: requestID,
                runID: runID,
                policy: policy,
                upperBoundMicroUSD: upperBoundMicroUSD,
                estimatedTokens: estimatedTokens,
                isRetry: isRetry,
                persist: false
            )
        }

        if case .success = result {
            if runPolicies[runID] == nil {
                runPolicies[runID] = policy
            }
        }
        return result
    }

    private func commitReservationLocked(
        requestID: String,
        runID: String,
        policy: RunPolicy,
        upperBoundMicroUSD: Int,
        estimatedTokens: Int,
        isRetry: Bool,
        persist: Bool
    ) -> Result<CloudSpendReservation, CloudSpendRefusal> {
        if state.openReservations[requestID] != nil || state.settled[requestID] != nil {
            return .failure(.duplicateRequestID)
        }
        if activeCallSlotIDs.count >= limits.maxConcurrentCalls {
            return .failure(.concurrencyLimit)
        }

        guard let dayTotals = computeDayTotalsLocked() else {
            return .failure(.arithmeticOverflow)
        }
        guard let runTotals = computeRunTotalsLocked(runID: runID) else {
            return .failure(.arithmeticOverflow)
        }

        // Check per-run request count.
        let reqLimit = policy.maxRequests ?? limits.maxRequestsPerRun
        guard let nextRequests = Self.checkedAdd(runTotals.requestCount, 1) else {
            return .failure(.arithmeticOverflow)
        }
        if nextRequests > reqLimit {
            return .failure(.runRequestLimit)
        }

        // Check per-run retry count.
        if isRetry {
            let retryLimit = policy.maxRetries ?? limits.maxRetriesPerRun
            guard let nextRetries = Self.checkedAdd(runTotals.retryCount, 1) else {
                return .failure(.arithmeticOverflow)
            }
            if nextRetries > retryLimit {
                return .failure(.runRetryLimit)
            }
        }

        // Check per-run tokens (estimated input + max_tokens).
        let tokenLimit = policy.maxTokens ?? limits.maxTokensPerRun
        guard let nextTokens = Self.checkedAdd(runTotals.tokensReserved, estimatedTokens) else {
            return .failure(.arithmeticOverflow)
        }
        if nextTokens > tokenLimit {
            return .failure(.runTokenLimit)
        }

        // Check per-run spend cap.
        guard let runCommitted = runTotals.committedMicroUSD,
              let nextRunCommitted = Self.checkedAdd(runCommitted, upperBoundMicroUSD) else {
            return .failure(.arithmeticOverflow)
        }
        if nextRunCommitted > policy.capMicroUSD {
            return .failure(.runSpendCap)
        }

        // Check daily spend cap across all runs and branches.
        guard let nextDayCommitted = Self.checkedAdd(dayTotals.committedMicroUSD, upperBoundMicroUSD) else {
            return .failure(.arithmeticOverflow)
        }
        if nextDayCommitted > state.dailyCapMicroUSD {
            return .failure(.dailySpendCap)
        }

        let entry = OpenEntry(
            runID: runID,
            boundMicroUSD: upperBoundMicroUSD,
            tokens: estimatedTokens,
            isRetry: isRetry,
            dayKey: state.dayKey,
            status: .reserved
        )
        var nextState = state
        nextState.openReservations[requestID] = entry

        if persist {
            if let error = writeStateAtomicallyLocked(nextState) {
                lastErrorMessage = error
                return .failure(.storageUnavailable)
            }
            lastErrorMessage = nil
        }

        state = nextState
        activeCallSlotIDs.insert(requestID)
        localOpenIDs.insert(requestID)
        return .success(CloudSpendReservation(
            requestID: requestID,
            runID: runID,
            boundMicroUSD: upperBoundMicroUSD,
            tokens: estimatedTokens,
            isRetry: isRetry,
            dayKey: entry.dayKey
        ))
    }

    // MARK: - Settlement by unique request ID

    /// Reconciles one attempt with provider usage.
    /// - Final known usage (with non-nil `costMicroUSD`) replaces an open or
    ///   unknown reservation once.
    /// - Repeated identical final usage is an idempotent no-op.
    /// - Different final usage for an already-settled ID is flagged as a
    ///   conflict, keeps the higher charge, and never lowers the total.
    /// - Unknown, non-final, or unpriced (`costMicroUSD == nil`) usage stays
    ///   charged at the full reserved bound as unknown.
    @discardableResult
    func settle(requestID: String, usage: CloudPlannerUsage) -> CloudSpendSettlementResult {
        let finalKnownCost: Int?
        var finalTokens: Int?
        if usage.known, usage.isFinal, let cost = usage.costMicroUSD, cost >= 0 {
            finalKnownCost = cost
            finalTokens = [usage.freshInputTokens, usage.cacheWrite5mTokens, usage.cacheReadTokens, usage.outputTokens]
                .reduce(Optional(0)) { sum, part in sum.flatMap { Self.checkedAdd($0, max(0, part ?? 0)) } }
        } else {
            finalKnownCost = nil
        }

        lock.lock()
        defer { lock.unlock() }
        // Always release the call slot once on settlement.
        activeCallSlotIDs.remove(requestID)

        let apply: () -> CloudSpendSettlementResult = {
            if let cost = finalKnownCost {
                return self.applyKnownSettlementLocked(
                    requestID: requestID, costMicroUSD: cost, tokens: finalTokens, persist: self.fileURL != nil
                )
            } else {
                return self.applyUnknownLocked(requestID: requestID, persist: self.fileURL != nil)
            }
        }

        if fileURL != nil {
            let locked = withFileLock(exclusive: true) { () -> Result<CloudSpendSettlementResult, CloudSpendRefusal> in
                switch self.loadAndRollDayLocked(createIfMissing: false) {
                case .failure(let refusal):
                    return .failure(refusal)
                case .success:
                    return .success(apply())
                }
            }
            switch locked {
            case .success(let res): return res
            case .failure: return .ignored
            }
        } else {
            return apply()
        }
    }

    /// Marks an open reservation as unknown at its full bound (cancel, timeout,
    /// cut-off stream) while still allowing a later final usage report to
    /// replace it exactly once.
    @discardableResult
    func markUnknown(requestID: String) -> CloudSpendSettlementResult {
        lock.lock()
        defer { lock.unlock() }
        activeCallSlotIDs.remove(requestID)
        if fileURL != nil {
            let locked = withFileLock(exclusive: true) { () -> Result<CloudSpendSettlementResult, CloudSpendRefusal> in
                switch self.loadAndRollDayLocked(createIfMissing: false) {
                case .failure(let refusal):
                    return .failure(refusal)
                case .success:
                    return .success(self.applyUnknownLocked(requestID: requestID, persist: true))
                }
            }
            switch locked {
            case .success(let res): return res
            case .failure: return .ignored
            }
        } else {
            return applyUnknownLocked(requestID: requestID, persist: false)
        }
    }

    /// Releases a reservation ONLY if the request never left the process
    /// (status == `.reserved`). Refuses to release `.unknown` or `.known`.
    @discardableResult
    func releaseUnused(requestID: String) -> CloudSpendSettlementResult {
        lock.lock()
        defer { lock.unlock() }
        activeCallSlotIDs.remove(requestID)
        if fileURL != nil {
            let locked = withFileLock(exclusive: true) { () -> Result<CloudSpendSettlementResult, CloudSpendRefusal> in
                switch self.loadAndRollDayLocked(createIfMissing: false) {
                case .failure(let refusal):
                    return .failure(refusal)
                case .success:
                    return .success(self.applyReleaseUnusedLocked(requestID: requestID, persist: true))
                }
            }
            switch locked {
            case .success(let res): return res
            case .failure: return .ignored
            }
        } else {
            return applyReleaseUnusedLocked(requestID: requestID, persist: false)
        }
    }

    private func applyKnownSettlementLocked(
        requestID: String, costMicroUSD: Int, tokens: Int?, persist: Bool
    ) -> CloudSpendSettlementResult {
        var nextState = state
        if let open = nextState.openReservations.removeValue(forKey: requestID) {
            nextState.nextOrder += 1
            nextState.settled[requestID] = SettledEntry(
                runID: open.runID,
                boundMicroUSD: open.boundMicroUSD,
                chargedMicroUSD: costMicroUSD,
                tokens: tokens ?? open.tokens,
                isRetry: open.isRetry,
                dayKey: open.dayKey,
                status: .known,
                conflict: false,
                order: nextState.nextOrder
            )
            pruneSettledLocked(&nextState)
            if persist {
                if let error = writeStateAtomicallyLocked(nextState) {
                    lastErrorMessage = error
                    return .ignored
                }
                lastErrorMessage = nil
            }
            state = nextState
            localOpenIDs.remove(requestID)
            return .settled(chargedMicroUSD: costMicroUSD)
        }

        if var existing = nextState.settled[requestID] {
            if existing.status == .known {
                if existing.chargedMicroUSD == costMicroUSD {
                    return .alreadySettled(chargedMicroUSD: existing.chargedMicroUSD)
                }
                // Conflict: keep the higher charge, flag it, never lower the total.
                let kept = max(existing.chargedMicroUSD, costMicroUSD)
                existing.chargedMicroUSD = kept
                existing.conflict = true
                nextState.settled[requestID] = existing
                guard let nextConflicts = Self.checkedAdd(nextState.conflictCount, 1) else {
                    lastErrorMessage = CloudSpendRefusal.arithmeticOverflow.userMessage
                    return .ignored
                }
                nextState.conflictCount = nextConflicts
                if persist {
                    if let error = writeStateAtomicallyLocked(nextState) {
                        lastErrorMessage = error
                        return .ignored
                    }
                    lastErrorMessage = nil
                }
                state = nextState
                return .conflict(keptMicroUSD: kept, reportedMicroUSD: costMicroUSD)
            }
            // Previously released unused, yet real usage arrived: charge it as a conflict!
            existing.status = .known
            existing.chargedMicroUSD = costMicroUSD
            existing.conflict = true
            nextState.settled[requestID] = existing
            if let nextConflicts = Self.checkedAdd(nextState.conflictCount, 1) {
                nextState.conflictCount = nextConflicts
            }
            if persist {
                if let error = writeStateAtomicallyLocked(nextState) {
                    lastErrorMessage = error
                    return .ignored
                }
                lastErrorMessage = nil
            }
            state = nextState
            return .conflict(keptMicroUSD: costMicroUSD, reportedMicroUSD: costMicroUSD)
        }

        return .ignored
    }

    private func applyUnknownLocked(requestID: String, persist: Bool) -> CloudSpendSettlementResult {
        var nextState = state
        guard var open = nextState.openReservations[requestID] else {
            if let existing = nextState.settled[requestID], existing.status == .known {
                return .alreadySettled(chargedMicroUSD: existing.chargedMicroUSD)
            }
            return .ignored
        }
        let changed = open.status != .unknown
        open.status = .unknown
        nextState.openReservations[requestID] = open
        if changed && persist {
            if let error = writeStateAtomicallyLocked(nextState) {
                lastErrorMessage = error
                return .ignored
            }
            lastErrorMessage = nil
        }
        state = nextState
        localOpenIDs.remove(requestID)
        return .markedUnknown(boundMicroUSD: open.boundMicroUSD)
    }

    private func applyReleaseUnusedLocked(requestID: String, persist: Bool) -> CloudSpendSettlementResult {
        var nextState = state
        guard let open = nextState.openReservations[requestID], open.status == .reserved else {
            return .ignored
        }
        nextState.openReservations.removeValue(forKey: requestID)
        nextState.nextOrder += 1
        nextState.settled[requestID] = SettledEntry(
            runID: open.runID,
            boundMicroUSD: open.boundMicroUSD,
            chargedMicroUSD: 0,
            tokens: open.tokens,
            isRetry: open.isRetry,
            dayKey: open.dayKey,
            status: .released,
            conflict: false,
            order: nextState.nextOrder
        )
        pruneSettledLocked(&nextState)
        if persist {
            if let error = writeStateAtomicallyLocked(nextState) {
                lastErrorMessage = error
                return .ignored
            }
            lastErrorMessage = nil
        }
        state = nextState
        localOpenIDs.remove(requestID)
        return .released
    }

    // MARK: - Snapshots (never create a file on disk)

    func snapshot(runID: String? = nil, refreshFromDisk: Bool = false) -> CloudSpendSnapshot {
        lock.lock()
        defer { lock.unlock() }
        if refreshFromDisk, fileURL != nil {
            _ = withFileLock(exclusive: false) {
                self.loadAndRollDayLocked(createIfMissing: false)
            }
        }
        return buildSnapshotLocked(runID: runID)
    }

    private func buildSnapshotLocked(runID: String?) -> CloudSpendSnapshot {
        let dayTotals = computeDayTotalsLocked()
        let dayActual = dayTotals?.actualMicroUSD ?? 0
        let dayUnknown = dayTotals?.unknownMicroUSD ?? 0
        let dayReserved = dayTotals?.openReservedMicroUSD ?? 0
        let dayCommitted = dayTotals?.committedMicroUSD ?? state.dailyCapMicroUSD
        let dayRemaining = max(0, state.dailyCapMicroUSD - dayCommitted)

        let runPolicy = runID.flatMap { runPolicies[$0] }
        let runCap = runPolicy?.capMicroUSD ?? limits.runCapMicroUSD
        let runTotals = runID.flatMap { computeRunTotalsLocked(runID: $0) }
        let runActual = runTotals?.actualMicroUSD ?? 0
        let runUnknown = runTotals?.unknownMicroUSD ?? 0
        let runReserved = runTotals?.openReservedMicroUSD ?? 0
        let runCommitted = runTotals?.committedMicroUSD ?? 0
        let runRemaining = max(0, runCap - runCommitted)

        return CloudSpendSnapshot(
            dayKey: state.dayKey,
            dailyCapMicroUSD: state.dailyCapMicroUSD,
            dayCommittedMicroUSD: dayCommitted,
            dayActualMicroUSD: dayActual,
            dayUnknownMicroUSD: dayUnknown,
            dayOpenReservedMicroUSD: dayReserved,
            dayRemainingMicroUSD: dayRemaining,
            overCap: dayCommitted > state.dailyCapMicroUSD || (runID != nil && runCommitted > runCap),
            callsInFlight: activeCallSlotIDs.count,
            conflictCount: state.conflictCount,
            clockRegressed: state.clockRegressed,
            openReservationCount: state.openReservations.count,
            settledCount: state.settled.count,
            lastError: lastErrorMessage,
            runID: runID,
            runCapMicroUSD: runCap,
            runCommittedMicroUSD: runCommitted,
            runActualMicroUSD: runActual,
            runUnknownMicroUSD: runUnknown,
            runOpenReservedMicroUSD: runReserved,
            runRemainingMicroUSD: runRemaining,
            runRequestCount: runTotals?.requestCount ?? 0,
            runRetryCount: runTotals?.retryCount ?? 0,
            runTokensReserved: runTotals?.tokensReserved ?? 0
        )
    }

    // MARK: - Totals & day rollover

    private func computeDayTotalsLocked() -> (actualMicroUSD: Int, unknownMicroUSD: Int, openReservedMicroUSD: Int, committedMicroUSD: Int)? {
        var actual = 0
        var unknown = 0
        var reserved = 0
        for (_, entry) in state.settled where entry.dayKey == state.dayKey && entry.status == .known {
            guard let next = Self.checkedAdd(actual, entry.chargedMicroUSD) else { return nil }
            actual = next
        }
        for (reqID, open) in state.openReservations {
            // An earlier day's unknown charge counted on that day. Only a call still
            // in flight across midnight also holds its bound today.
            guard open.dayKey == state.dayKey
                || (open.status == .reserved && localOpenIDs.contains(reqID)) else { continue }
            // Open reservations from a prior launch (not in localOpenIDs) or
            // marked unknown count as unknown at their full bound.
            let isUnknown = (open.status == .unknown) || !localOpenIDs.contains(reqID)
            if isUnknown {
                guard let next = Self.checkedAdd(unknown, open.boundMicroUSD) else { return nil }
                unknown = next
            } else {
                guard let next = Self.checkedAdd(reserved, open.boundMicroUSD) else { return nil }
                reserved = next
            }
        }
        guard let a = Self.checkedAdd(actual, unknown),
              let committed = Self.checkedAdd(a, reserved) else { return nil }
        return (actual, unknown, reserved, committed)
    }

    private func computeRunTotalsLocked(runID: String) -> RunTotals? {
        var totals = RunTotals()
        for (_, entry) in state.settled where entry.runID == runID {
            if entry.status == .known {
                guard let nextActual = Self.checkedAdd(totals.actualMicroUSD, entry.chargedMicroUSD),
                      let nextReq = Self.checkedAdd(totals.requestCount, 1),
                      let nextTokens = Self.checkedAdd(totals.tokensReserved, entry.tokens) else {
                    return nil
                }
                totals.actualMicroUSD = nextActual
                totals.requestCount = nextReq
                totals.tokensReserved = nextTokens
                if entry.isRetry {
                    guard let nextRetry = Self.checkedAdd(totals.retryCount, 1) else { return nil }
                    totals.retryCount = nextRetry
                }
            }
        }
        for (reqID, open) in state.openReservations where open.runID == runID {
            guard let nextReq = Self.checkedAdd(totals.requestCount, 1),
                  let nextTokens = Self.checkedAdd(totals.tokensReserved, open.tokens) else {
                return nil
            }
            totals.requestCount = nextReq
            totals.tokensReserved = nextTokens
            if open.isRetry {
                guard let nextRetry = Self.checkedAdd(totals.retryCount, 1) else { return nil }
                totals.retryCount = nextRetry
            }
            let isUnknown = (open.status == .unknown) || !localOpenIDs.contains(reqID)
            if isUnknown {
                guard let nextUnknown = Self.checkedAdd(totals.unknownMicroUSD, open.boundMicroUSD) else { return nil }
                totals.unknownMicroUSD = nextUnknown
            } else {
                guard let nextReserved = Self.checkedAdd(totals.openReservedMicroUSD, open.boundMicroUSD) else { return nil }
                totals.openReservedMicroUSD = nextReserved
            }
        }
        guard totals.committedMicroUSD != nil else { return nil }
        return totals
    }

    private func rollDayLocked() {
        let today = Self.dayKey(for: wallClock(), timeZone: timeZone)
        if today > state.dayKey {
            state.dayKey = today
            state.clockRegressed = false
        } else if today < state.dayKey {
            // Clock set backwards: NEVER reset the day's total.
            state.clockRegressed = true
        }
    }

    private func pruneSettledLocked(_ nextState: inout PersistedState) {
        guard nextState.settled.count > Self.maxPersistedSettledEntries else { return }
        // Keep today's entries and drop the oldest prior-day entries first.
        let removable = nextState.settled
            .filter { $0.value.dayKey < nextState.dayKey && runPolicies[$0.value.runID] == nil }
            .sorted { $0.value.order < $1.value.order }
        var toRemove = nextState.settled.count - Self.maxPersistedSettledEntries
        for (key, _) in removable where toRemove > 0 {
            nextState.settled.removeValue(forKey: key)
            toRemove -= 1
        }
    }

    static func dayKey(for date: Date, timeZone: TimeZone) -> String {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.calendar = Calendar(identifier: .gregorian)
        formatter.timeZone = timeZone
        formatter.dateFormat = "yyyy-MM-dd"
        return formatter.string(from: date)
    }

    // MARK: - Owner-only file locking and atomic JSON persistence

    private func withFileLock<T>(
        exclusive: Bool,
        body: () -> Result<T, CloudSpendRefusal>
    ) -> Result<T, CloudSpendRefusal> {
        guard let url = fileURL else { return body() }
        let parent = url.deletingLastPathComponent()
        if let err = ensureParentDirectoryLocked(parent, createIfMissing: exclusive) {
            lastErrorMessage = err
            return .failure(.storageUnavailable)
        }
        let lockURL = URL(fileURLWithPath: url.path + ".lock")
        if !exclusive && !FileManager.default.fileExists(atPath: lockURL.path) {
            return body()
        }
        let fd = Darwin.open(lockURL.path, O_CREAT | O_RDWR | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard fd >= 0 else {
            lastErrorMessage = "Could not open spend ledger lock file."
            return .failure(.storageUnavailable)
        }
        defer {
            _ = flock(fd, LOCK_UN)
            _ = Darwin.close(fd)
        }
        var st = stat()
        guard Darwin.fstat(fd, &st) == 0,
              (st.st_mode & S_IFMT) == S_IFREG,
              st.st_uid == Darwin.getuid(),
              (st.st_mode & 0o077) == 0 else {
            lastErrorMessage = "Spend ledger lock file has unsafe type, owner, or permissions."
            return .failure(.storageUnavailable)
        }
        _ = Darwin.fchmod(fd, 0o600)
        let mode = exclusive ? LOCK_EX : LOCK_SH
        // Never block the caller (often the main thread) on another copy of the app.
        let giveUpAt = ProcessInfo.processInfo.systemUptime + Self.fileLockTimeoutSeconds
        while flock(fd, mode | LOCK_NB) != 0 {
            let code = errno
            if code == EINTR { continue }
            guard code == EWOULDBLOCK, ProcessInfo.processInfo.systemUptime < giveUpAt else {
                lastErrorMessage = "Could not lock spend ledger file."
                return .failure(.storageUnavailable)
            }
            usleep(2_000)
        }
        return body()
    }

    private func ensureParentDirectoryLocked(_ parent: URL, createIfMissing: Bool) -> String? {
        let fm = FileManager.default
        var st = stat()
        if Darwin.lstat(parent.path, &st) == 0 {
            if (st.st_mode & S_IFMT) != S_IFDIR {
                return "Spend ledger directory path is not a regular directory."
            }
            if st.st_uid != Darwin.getuid() {
                return "Spend ledger directory is not owned by the current user."
            }
            if (st.st_mode & 0o077) != 0 {
                return "Spend ledger directory must be owner-only (0700)."
            }
            return nil
        }
        guard createIfMissing else { return nil }
        var missing: [URL] = []
        var cursor = parent
        while cursor.path != "/" && !fm.fileExists(atPath: cursor.path) {
            var cursorStat = stat()
            if Darwin.lstat(cursor.path, &cursorStat) == 0 && (cursorStat.st_mode & S_IFMT) == S_IFLNK {
                return "Spend ledger directory path contains a symlink."
            }
            missing.append(cursor)
            cursor = cursor.deletingLastPathComponent()
        }
        var ancestorStat = stat()
        if Darwin.lstat(cursor.path, &ancestorStat) == 0 {
            if (ancestorStat.st_mode & S_IFMT) != S_IFDIR {
                return "Spend ledger ancestor path is not a directory."
            }
        }
        for dir in missing.reversed() {
            do {
                try fm.createDirectory(at: dir, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
                try fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: dir.path)
            } catch {
                // Another process may have created it concurrently; re-verify below.
                if Darwin.lstat(dir.path, &ancestorStat) != 0 || (ancestorStat.st_mode & S_IFMT) != S_IFDIR {
                    return "Could not create spend ledger directory."
                }
            }
        }
        guard Darwin.lstat(parent.path, &st) == 0,
              (st.st_mode & S_IFMT) == S_IFDIR,
              st.st_uid == Darwin.getuid(),
              (st.st_mode & 0o077) == 0 else {
            return "Spend ledger directory failed owner-only (0700) verification."
        }
        return nil
    }

    private func loadAndRollDayLocked(createIfMissing: Bool) -> Result<Void, CloudSpendRefusal> {
        guard let url = fileURL else {
            rollDayLocked()
            return .success(())
        }
        var st = stat()
        if Darwin.lstat(url.path, &st) != 0 {
            if errno == ENOENT {
                // No file yet.
                if !loadedFromDisk {
                    state = PersistedState(
                        dayKey: Self.dayKey(for: wallClock(), timeZone: timeZone),
                        dailyCapMicroUSD: limits.dailyCapMicroUSD
                    )
                    loadedFromDisk = true
                }
                rollDayLocked()
                if createIfMissing {
                    if let error = writeStateAtomicallyLocked(state) {
                        lastErrorMessage = error
                        return .failure(.storageUnavailable)
                    }
                }
                lastErrorMessage = nil
                return .success(())
            }
            lastErrorMessage = "Spend ledger file could not be inspected."
            return .failure(.storageUnavailable)
        }

        guard (st.st_mode & S_IFMT) == S_IFREG else {
            lastErrorMessage = "Spend ledger path is not a regular file."
            return .failure(.storageUnavailable)
        }
        guard st.st_uid == Darwin.getuid() else {
            lastErrorMessage = "Spend ledger file is not owned by the current user."
            return .failure(.storageUnavailable)
        }
        guard (st.st_mode & 0o777) == 0o600 else {
            lastErrorMessage = "Spend ledger file must have owner-only (0600) permissions."
            return .failure(.storageUnavailable)
        }
        guard st.st_size >= 0 && st.st_size <= Int64(Self.maxFileBytes) else {
            lastErrorMessage = "Spend ledger file size is out of bounds."
            return .failure(.storageUnavailable)
        }

        let fd = Darwin.open(url.path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC)
        guard fd >= 0 else {
            lastErrorMessage = "Spend ledger file could not be opened."
            return .failure(.storageUnavailable)
        }
        defer { _ = Darwin.close(fd) }

        var fdStat = stat()
        guard Darwin.fstat(fd, &fdStat) == 0,
              (fdStat.st_mode & S_IFMT) == S_IFREG,
              fdStat.st_uid == Darwin.getuid(),
              (fdStat.st_mode & 0o777) == 0o600 else {
            lastErrorMessage = "Spend ledger file failed verification after open."
            return .failure(.storageUnavailable)
        }

        var data = Data()
        var buffer = [UInt8](repeating: 0, count: 16_384)
        while true {
            let n = Darwin.read(fd, &buffer, buffer.count)
            if n < 0 {
                if errno == EINTR { continue }
                lastErrorMessage = "Spend ledger file could not be read."
                return .failure(.storageUnavailable)
            }
            if n == 0 { break }
            if data.count + n > Self.maxFileBytes {
                lastErrorMessage = "Spend ledger file exceeded maximum allowed size."
                return .failure(.storageUnavailable)
            }
            data.append(contentsOf: buffer[0..<n])
        }

        switch Self.decodeState(from: data) {
        case .failure(let error):
            lastErrorMessage = error.message
            return .failure(.storageUnavailable)
        case .success(var loaded):
            loadedFromDisk = true
            // The cap the owner confirmed wins; the stored one is only a record,
            // so a changed cap keeps today's spending instead of locking the file.
            loaded.dailyCapMicroUSD = limits.dailyCapMicroUSD
            let today = Self.dayKey(for: wallClock(), timeZone: timeZone)
            if today > loaded.dayKey {
                // Unsettled charges belong to their own day. Keep the last day's
                // for late usage and drop older ones.
                let lastDay = loaded.dayKey
                loaded.openReservations = loaded.openReservations.filter {
                    $0.value.dayKey >= lastDay || self.localOpenIDs.contains($0.key)
                }
                loaded.dayKey = today
                loaded.clockRegressed = false
            } else if today < loaded.dayKey {
                loaded.clockRegressed = true
            }
            state = loaded
            lastErrorMessage = nil
            return .success(())
        }
    }

    private func writeStateAtomicallyLocked(_ nextState: PersistedState) -> String? {
        guard let url = fileURL else { return nil }
        let parent = url.deletingLastPathComponent()
        if let dirErr = ensureParentDirectoryLocked(parent, createIfMissing: true) {
            return dirErr
        }
        var targetStat = stat()
        if Darwin.lstat(url.path, &targetStat) == 0 {
            guard (targetStat.st_mode & S_IFMT) == S_IFREG else {
                return "Spend ledger target path is not a regular file."
            }
            guard targetStat.st_uid == Darwin.getuid() else {
                return "Spend ledger target file is not owned by the current user."
            }
            guard (targetStat.st_mode & 0o777) == 0o600 else {
                return "Spend ledger target file does not have 0600 permissions."
            }
        } else if errno != ENOENT {
            return "Spend ledger target file could not be inspected."
        }
        guard let encoded = Self.encodeState(nextState) else {
            return "Could not encode spend ledger state."
        }
        let tempURL = parent.appendingPathComponent(".spend-\(UUID().uuidString.lowercased()).tmp")
        let fd = Darwin.open(tempURL.path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard fd >= 0 else {
            return "Could not create temporary spend ledger file."
        }
        var closed = false
        defer {
            if !closed { _ = Darwin.close(fd) }
        }
        if Darwin.fchmod(fd, 0o600) != 0 {
            _ = Darwin.unlink(tempURL.path)
            return "Could not set 0600 permissions on temporary spend ledger file."
        }
        var writeOK = true
        encoded.withUnsafeBytes { raw in
            guard let base = raw.bindMemory(to: UInt8.self).baseAddress else { return }
            var offset = 0
            while offset < raw.count {
                let n = Darwin.write(fd, base + offset, raw.count - offset)
                if n <= 0 {
                    if errno == EINTR { continue }
                    writeOK = false
                    break
                }
                offset += n
            }
        }
        if !writeOK || Darwin.fsync(fd) != 0 {
            _ = Darwin.unlink(tempURL.path)
            return "Could not write or fsync temporary spend ledger file."
        }
        if Darwin.close(fd) != 0 {
            closed = true
            _ = Darwin.unlink(tempURL.path)
            return "Could not close temporary spend ledger file."
        }
        closed = true
        if Darwin.rename(tempURL.path, url.path) != 0 {
            _ = Darwin.unlink(tempURL.path)
            return "Could not atomically replace spend ledger file."
        }
        _ = Darwin.chmod(url.path, 0o600)
        let dirFD = Darwin.open(parent.path, O_RDONLY | O_DIRECTORY | O_CLOEXEC)
        if dirFD >= 0 {
            _ = Darwin.fsync(dirFD)
            _ = Darwin.close(dirFD)
        }
        return nil
    }

    // MARK: - Strict content-free encoding/decoding

    private static func isValidDayKey(_ value: String) -> Bool {
        let bytes = Array(value.utf8)
        guard bytes.count == 10, bytes[4] == 0x2D, bytes[7] == 0x2D else { return false }
        let digitIndices = [0, 1, 2, 3, 5, 6, 8, 9]
        return digitIndices.allSatisfy { bytes[$0] >= 0x30 && bytes[$0] <= 0x39 }
    }

    private static func encodeState(_ state: PersistedState) -> Data? {
        var openObj: [String: JSONValue] = [:]
        for (reqID, entry) in state.openReservations {
            openObj[reqID] = .object([
                "bound_micro_usd": .int(Int64(entry.boundMicroUSD)),
                "day_key": .string(entry.dayKey),
                "is_retry": .bool(entry.isRetry),
                "run_id": .string(entry.runID),
                "status": .string(entry.status.rawValue),
                "tokens": .int(Int64(entry.tokens)),
            ])
        }
        var settledObj: [String: JSONValue] = [:]
        for (reqID, entry) in state.settled {
            settledObj[reqID] = .object([
                "bound_micro_usd": .int(Int64(entry.boundMicroUSD)),
                "charged_micro_usd": .int(Int64(entry.chargedMicroUSD)),
                "conflict": .bool(entry.conflict),
                "day_key": .string(entry.dayKey),
                "is_retry": .bool(entry.isRetry),
                "order": .int(Int64(entry.order)),
                "run_id": .string(entry.runID),
                "status": .string(entry.status.rawValue),
                "tokens": .int(Int64(entry.tokens)),
            ])
        }
        let root: JSONValue = .object([
            "clock_regressed": .bool(state.clockRegressed),
            "conflicts": .int(Int64(state.conflictCount)),
            "daily_cap_micro_usd": .int(Int64(state.dailyCapMicroUSD)),
            "day_key": .string(state.dayKey),
            "next_order": .int(Int64(state.nextOrder)),
            "open_reservations": .object(openObj),
            "settled": .object(settledObj),
            "v": .int(Int64(schemaVersion)),
        ])
        guard var data = DeterministicJSON.encode(root) else { return nil }
        data.append(0x0A)
        return data
    }

    private static let rootKeys: Set<String> = [
        "clock_regressed", "conflicts", "daily_cap_micro_usd", "day_key",
        "next_order", "open_reservations", "settled", "v",
    ]
    private static let openKeys: Set<String> = [
        "bound_micro_usd", "day_key", "is_retry", "run_id", "status", "tokens",
    ]
    private static let settledKeys: Set<String> = [
        "bound_micro_usd", "charged_micro_usd", "conflict", "day_key",
        "is_retry", "order", "run_id", "status", "tokens",
    ]

    private static func nonNegativeInt(_ value: JSONValue?) -> Int? {
        guard case .int(let raw)? = value, raw >= 0, raw <= Int64(Int.max) else { return nil }
        return Int(raw)
    }

    private struct LedgerFileError: Error {
        let message: String
    }

    private static func decodeState(from data: Data) -> Result<PersistedState, LedgerFileError> {
        let parsed: JSONValue
        do {
            parsed = try StrictJSON.parse(
                data,
                maxBytes: maxFileBytes,
                maxDepth: 8,
                maxStringBytes: 256
            )
        } catch {
            return .failure(LedgerFileError(message: "Spend ledger file is malformed JSON."))
        }
        guard case .object(let obj) = parsed,
              Set(obj.keys) == rootKeys,
              let version = nonNegativeInt(obj["v"]),
              version == schemaVersion,
              let dailyCap = nonNegativeInt(obj["daily_cap_micro_usd"]),
              dailyCap > 0,
              dailyCap <= CloudSpendLimits.maxDailyCapMicroUSD,
              case .string(let dayKey)? = obj["day_key"],
              isValidDayKey(dayKey),
              let conflicts = nonNegativeInt(obj["conflicts"]),
              let nextOrder = nonNegativeInt(obj["next_order"]),
              case .bool(let clockRegressed)? = obj["clock_regressed"],
              case .object(let openObj)? = obj["open_reservations"],
              case .object(let settledObj)? = obj["settled"] else {
            return .failure(LedgerFileError(message: "Spend ledger file failed schema validation."))
        }
        var openReservations: [String: OpenEntry] = [:]
        openReservations.reserveCapacity(openObj.count)
        for (reqID, rawEntry) in openObj {
            guard CommandEnvelope.isRefID(reqID),
                  case .object(let e) = rawEntry,
                  Set(e.keys) == openKeys,
                  case .string(let runID)? = e["run_id"],
                  CommandEnvelope.isRefID(runID),
                  let bound = nonNegativeInt(e["bound_micro_usd"]),
                  let tokens = nonNegativeInt(e["tokens"]),
                  case .bool(let isRetry)? = e["is_retry"],
                  case .string(let entryDay)? = e["day_key"],
                  isValidDayKey(entryDay),
                  case .string(let statusRaw)? = e["status"],
                  let status = OpenStatus(rawValue: statusRaw) else {
                return .failure(LedgerFileError(message: "Spend ledger contains an invalid open reservation."))
            }
            openReservations[reqID] = OpenEntry(
                runID: runID,
                boundMicroUSD: bound,
                tokens: tokens,
                isRetry: isRetry,
                dayKey: entryDay,
                status: status
            )
        }

        var settled: [String: SettledEntry] = [:]
        settled.reserveCapacity(settledObj.count)
        for (reqID, rawEntry) in settledObj {
            guard CommandEnvelope.isRefID(reqID),
                  openReservations[reqID] == nil,
                  case .object(let e) = rawEntry,
                  Set(e.keys) == settledKeys,
                  case .string(let runID)? = e["run_id"],
                  CommandEnvelope.isRefID(runID),
                  let bound = nonNegativeInt(e["bound_micro_usd"]),
                  let charged = nonNegativeInt(e["charged_micro_usd"]),
                  let tokens = nonNegativeInt(e["tokens"]),
                  case .bool(let isRetry)? = e["is_retry"],
                  case .string(let entryDay)? = e["day_key"],
                  isValidDayKey(entryDay),
                  case .bool(let conflict)? = e["conflict"],
                  let order = nonNegativeInt(e["order"]),
                  case .string(let statusRaw)? = e["status"],
                  let status = SettledStatus(rawValue: statusRaw) else {
                return .failure(LedgerFileError(message: "Spend ledger contains an invalid settled entry."))
            }
            settled[reqID] = SettledEntry(
                runID: runID,
                boundMicroUSD: bound,
                chargedMicroUSD: charged,
                tokens: tokens,
                isRetry: isRetry,
                dayKey: entryDay,
                status: status,
                conflict: conflict,
                order: order
            )
        }

        // Verify totals do not overflow.
        var totalCheck = 0
        for (_, entry) in settled where entry.status == .known && entry.dayKey == dayKey {
            guard let next = checkedAdd(totalCheck, entry.chargedMicroUSD) else {
                return .failure(LedgerFileError(message: "Spend ledger settled total overflowed."))
            }
            totalCheck = next
        }
        for (_, entry) in openReservations {
            guard let next = checkedAdd(totalCheck, entry.boundMicroUSD) else {
                return .failure(LedgerFileError(message: "Spend ledger open total overflowed."))
            }
            totalCheck = next
        }

        return .success(PersistedState(
            dayKey: dayKey,
            dailyCapMicroUSD: dailyCap,
            openReservations: openReservations,
            settled: settled,
            nextOrder: nextOrder,
            conflictCount: conflicts,
            clockRegressed: clockRegressed
        ))
    }
}

import CoreGraphics
import Foundation

// MARK: - Plan, target & expected-change model (CU-13)

/// Stable error returned when a step-group plan fails admission before any input.
struct StepGroupFailure: Error, Equatable {
    let code: String
    let detailCode: String?
    let message: String

    init(code: String, detailCode: String? = nil, message: String) {
        self.code = code
        self.detailCode = detailCode
        self.message = message
    }
}

/// Semantic target for one step. Resolved late against a fresh window snapshot
/// immediately before that step runs; never carries a snapshot token.
struct StepGroupSemanticTarget: Equatable {
    let role: String
    let name: String
    let ancestorName: String?
    let tabID: String?

    init(
        role: String,
        name: String,
        ancestorName: String? = nil,
        tabID: String? = nil
    ) {
        self.role = role
        self.name = name
        self.ancestorName = ancestorName
        self.tabID = tabID
    }

    var normalizedRole: String {
        ControlGroundingNormalizer.normalizeRole(role)
    }

    var normalizedName: String {
        ControlGroundingNormalizer.normalizeName(name)
    }

    var normalizedAncestorName: String? {
        guard let ancestorName else { return nil }
        let normalized = ControlGroundingNormalizer.normalizeName(ancestorName)
        return normalized.isEmpty ? nil : normalized
    }

    var canonicalKey: String {
        [
            normalizedRole,
            normalizedName,
            normalizedAncestorName ?? "",
            tabID ?? "",
        ].joined(separator: "\u{0}")
    }

    func groundingRequest(action: String) -> GroundingRequest {
        GroundingRequest(
            role: role,
            name: name,
            ancestorName: ancestorName,
            action: action,
            targetTabID: tabID
        )
    }
}

/// Declared post-step change and its independent verification check.
struct StepGroupExpectedChange: Equatable {
    let kind: ExpectedChangeKind
    let check: VerificationCheck
    let summary: String?

    init(kind: ExpectedChangeKind, check: VerificationCheck, summary: String? = nil) {
        self.kind = kind
        self.check = check
        self.summary = summary
    }
}

/// One typed step in a `StepGroupPlan`.
/// `verb` is stored as a `String` so admission can refuse unknown verbs with a stable code.
struct StepGroupStep: Equatable {
    let verb: String
    let target: StepGroupSemanticTarget
    let args: [String: JSONValue]
    let expectedChange: StepGroupExpectedChange?
    let pid: pid_t?
    let windowID: Int?
    let bundleID: String?
    let dependsOnEarlierObservation: Bool

    init(
        verb: String,
        target: StepGroupSemanticTarget,
        args: [String: JSONValue] = [:],
        expectedChange: StepGroupExpectedChange? = nil,
        pid: pid_t? = nil,
        windowID: Int? = nil,
        bundleID: String? = nil,
        dependsOnEarlierObservation: Bool = false
    ) {
        self.verb = verb
        self.target = target
        self.args = args
        self.expectedChange = expectedChange
        self.pid = pid
        self.windowID = windowID
        self.bundleID = bundleID
        self.dependsOnEarlierObservation = dependsOnEarlierObservation
    }

    init(
        verb: CommandVerb,
        target: StepGroupSemanticTarget,
        args: [String: JSONValue] = [:],
        expectedChange: StepGroupExpectedChange? = nil,
        pid: pid_t? = nil,
        windowID: Int? = nil,
        bundleID: String? = nil,
        dependsOnEarlierObservation: Bool = false
    ) {
        self.init(
            verb: verb.rawValue,
            target: target,
            args: args,
            expectedChange: expectedChange,
            pid: pid,
            windowID: windowID,
            bundleID: bundleID,
            dependsOnEarlierObservation: dependsOnEarlierObservation
        )
    }

    var commandVerb: CommandVerb? {
        CommandVerb(rawValue: verb)
    }
}

/// One model decision containing 1–4 low-risk steps in a single app and window.
struct StepGroupPlan: Equatable {
    let requestID: String
    let idempotencyKey: String
    let pid: pid_t
    let windowID: Int
    let bundleID: String?
    let steps: [StepGroupStep]
    let planningTurns: Int
    let deadlineMs: Int64

    init(
        requestID: String,
        idempotencyKey: String,
        pid: pid_t,
        windowID: Int,
        bundleID: String? = nil,
        steps: [StepGroupStep],
        planningTurns: Int = 1,
        deadlineMs: Int64 = 5_000
    ) {
        self.requestID = requestID
        self.idempotencyKey = idempotencyKey
        self.pid = pid
        self.windowID = windowID
        self.bundleID = bundleID
        self.steps = steps
        self.planningTurns = planningTurns
        self.deadlineMs = deadlineMs
    }
}

// MARK: - Admission policy (limit of 4 lives here, never mutates CommandEnvelope.maxBatchSteps)

enum StepGroupAdmissionPolicy {
    static let maxSteps = 4

    /// Strict low-risk verb allowlist for step groups.
    /// Everything else is refused at admission before any driver call.
    static let allowedVerbs: Set<CommandVerb> = [
        .click,
        .setValue,
        .typeText,
    ]

    static let allowedSetValueArgKeys: Set<String> = ["value"]
    static let allowedTypeTextArgKeys: Set<String> = ["text", "submit", "press_enter"]

    static let dependencyArgKeys: Set<String> = [
        "from_step",
        "depends_on",
        "depends_on_step",
        "step_ref",
        "previous_value",
        "observed_value",
        "read_from",
        "source_step",
        "value_from_step",
    ]
}

enum StepGroupAdmission {
    /// Validates the entire plan before any driver call or receipt write.
    /// Returns `nil` when admitted, or a stable `StepGroupFailure` otherwise.
    /// Checks are validated here too: one that cannot be read must stop the plan
    /// before a write, not leave that write unverifiable afterwards.
    static func admit(
        _ plan: StepGroupPlan, readers: [String: IndependentStateReader]
    ) -> StepGroupFailure? {
        guard CommandEnvelope.isRefID(plan.requestID),
              CommandEnvelope.isRefID(plan.idempotencyKey),
              plan.planningTurns >= 1,
              plan.deadlineMs >= 1,
              plan.deadlineMs <= CommandEnvelope.maxDeadlineMs else {
            return StepGroupFailure(code: "invalid_plan", message: "Step group metadata is invalid.")
        }
        guard plan.pid > 0, plan.windowID > 0 else {
            return StepGroupFailure(code: "invalid_target", message: "Step group requires a valid app and window target.")
        }
        guard !plan.steps.isEmpty else {
            return StepGroupFailure(code: "empty_plan", message: "Step group must contain at least one step.")
        }
        guard plan.steps.count <= StepGroupAdmissionPolicy.maxSteps else {
            return StepGroupFailure(
                code: "plan_too_large",
                message: "Step group allows at most \(StepGroupAdmissionPolicy.maxSteps) steps."
            )
        }

        var seenPids: Set<pid_t> = [plan.pid]
        var seenWindows: Set<Int> = [plan.windowID]
        var seenBundles: Set<String> = []
        if let rawBundle = plan.bundleID?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
           !rawBundle.isEmpty {
            seenBundles.insert(rawBundle)
        }
        var seenWriteTargets: Set<String> = []

        for (index, step) in plan.steps.enumerated() {
            guard let verb = step.commandVerb else {
                return StepGroupFailure(
                    code: "unknown_verb",
                    detailCode: ReceiptPrivacy.safeToken(step.verb),
                    message: "Step \(index + 1) uses an unknown verb."
                )
            }
            guard StepGroupAdmissionPolicy.allowedVerbs.contains(verb) else {
                return StepGroupFailure(
                    code: "disallowed_verb",
                    detailCode: verb.rawValue,
                    message: "Step \(index + 1) verb is not allowed in a step group."
                )
            }
            if let stepPid = step.pid {
                seenPids.insert(stepPid)
                if seenPids.count > 1 || stepPid <= 0 {
                    return StepGroupFailure(code: "multi_app", message: "Step group may only target one app.")
                }
            }
            if let stepBundle = step.bundleID?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
               !stepBundle.isEmpty {
                seenBundles.insert(stepBundle)
                if seenBundles.count > 1 {
                    return StepGroupFailure(code: "multi_app", message: "Step group may only target one app.")
                }
            }
            if let stepWid = step.windowID {
                seenWindows.insert(stepWid)
                if seenWindows.count > 1 || stepWid <= 0 {
                    return StepGroupFailure(code: "multi_window", message: "Step group may only target one window.")
                }
            }
            guard !step.target.normalizedRole.isEmpty, !step.target.normalizedName.isEmpty else {
                return StepGroupFailure(code: "invalid_target", message: "Step \(index + 1) requires role and name.")
            }
            if let tabID = step.target.tabID, !CommandEnvelope.isOpaqueID(tabID) {
                return StepGroupFailure(code: "invalid_target", message: "Step \(index + 1) has an invalid tab identifier.")
            }
            if step.dependsOnEarlierObservation || containsObservationDependency(step.args) {
                return StepGroupFailure(
                    code: "dependent_step",
                    message: "Step \(index + 1) depends on an earlier observation."
                )
            }
            guard let expected = step.expectedChange,
                  expected.kind != .none,
                  expected.kind != .unknown else {
                return StepGroupFailure(
                    code: "missing_expected_change",
                    message: "Step \(index + 1) must declare an expected change."
                )
            }
            if expected.check.isImageOnly {
                return StepGroupFailure(
                    code: "image_hash_is_not_evidence",
                    message: "Step \(index + 1) expected change cannot rely on an image hash."
                )
            }
            if let checkError = FastPathVerifier.validateCheck(expected.check, readers: readers) {
                return StepGroupFailure(
                    code: checkError,
                    message: "Step \(index + 1) expected change cannot be checked."
                )
            }
            if let argsError = validateArgs(verb: verb, args: step.args, index: index) {
                return argsError
            }
            if !seenWriteTargets.insert(step.target.canonicalKey).inserted {
                return StepGroupFailure(
                    code: "duplicate_target_write",
                    message: "Step \(index + 1) writes to a target already written in this group."
                )
            }
        }
        return nil
    }

    private static func validateArgs(verb: CommandVerb, args: [String: JSONValue], index: Int) -> StepGroupFailure? {
        let keys = Set(args.keys)
        switch verb {
        case .click:
            guard keys.isEmpty else {
                return StepGroupFailure(
                    code: "invalid_args",
                    message: "Step \(index + 1) click must not include coordinates, labels, or extra arguments."
                )
            }
            return nil
        case .setValue:
            guard keys == StepGroupAdmissionPolicy.allowedSetValueArgKeys,
                  let value = args["value"] else {
                return StepGroupFailure(
                    code: "invalid_args",
                    message: "Step \(index + 1) set_value requires only a scalar value argument."
                )
            }
            switch value {
            case .array, .object:
                return StepGroupFailure(
                    code: "invalid_args",
                    message: "Step \(index + 1) set_value value must be scalar."
                )
            default:
                return nil
            }
        case .typeText:
            guard keys.isSubset(of: StepGroupAdmissionPolicy.allowedTypeTextArgKeys),
                  case .string? = args["text"] else {
                return StepGroupFailure(
                    code: "invalid_args",
                    message: "Step \(index + 1) type_text requires a string text argument without coordinates."
                )
            }
            for flag in ["submit", "press_enter"] {
                if let raw = args[flag] {
                    guard case .bool = raw else {
                        return StepGroupFailure(
                            code: "invalid_args",
                            message: "Step \(index + 1) \(flag) must be a boolean."
                        )
                    }
                }
            }
            return nil
        default:
            return StepGroupFailure(
                code: "disallowed_verb",
                detailCode: verb.rawValue,
                message: "Step \(index + 1) verb is not allowed in a step group."
            )
        }
    }

    private static func containsObservationDependency(_ args: [String: JSONValue]) -> Bool {
        for (key, value) in args {
            let lowerKey = key.lowercased()
            if StepGroupAdmissionPolicy.dependencyArgKeys.contains(lowerKey) {
                return true
            }
            if nestedObjectContainsDependencyKey(value) {
                return true
            }
        }
        return false
    }

    private static func nestedObjectContainsDependencyKey(_ value: JSONValue) -> Bool {
        switch value {
        case .object(let dict):
            return containsObservationDependency(dict)
        case .array(let items):
            return items.contains(where: nestedObjectContainsDependencyKey)
        case .null, .bool, .int, .double, .string:
            return false
        }
    }
}

// MARK: - Semantic digest & envelope builder

enum StepGroupEnvelopeBuilder {
    static func stepIdempotencyKey(parent: String, index: Int) -> String {
        if parent.utf8.count <= 120 {
            return "\(parent):step:\(index)"
        }
        let prefix = String(FastPathCanonical.sha256Hex(Data(parent.utf8)).prefix(32))
        return "s\(index):\(prefix)"
    }

    /// Canonical intent material based on the semantic step (role, name,
    /// ancestor, tab, verb, args, expected change, bundle) plus window identity
    /// (pid, window ID, process start). Excludes snapshot tokens, generation,
    /// revision, and deadlines so re-grounding the same window produces the
    /// exact same receipt digest, while resuming in a different window or after
    /// an app restart yields `batch_plan_mismatch`.
    static func semanticIntentMaterial(
        plan: StepGroupPlan,
        step: StepGroupStep,
        index: Int,
        resolvedBundleID: String,
        processStartNs: Int
    ) -> Data? {
        let stepKey = stepIdempotencyKey(parent: plan.idempotencyKey, index: index)
        let expectedJSON: JSONValue = step.expectedChange.map { ec in
            .object([
                "kind": .string(ec.kind.rawValue),
                "reader_kind": .string(ec.check.readerKind.rawValue),
                "reader_id": .string(ec.check.readerID),
                "subject": .string(ec.check.subject),
                "field": .string(ec.check.field),
                "op": .string(ec.check.op.rawValue),
            ])
        } ?? .null
        let payload: JSONValue = .object([
            "request": .string(plan.requestID),
            "branch": .string(ControlGroundingEnvelopeBuilder.branch),
            "idempotency_key": .string(stepKey),
            "verb": .string(step.verb),
            "args": .object(step.args),
            "target": .object([
                "bundle_id": .string(resolvedBundleID.lowercased()),
                "pid": .int(Int64(plan.pid)),
                "window_id": .int(Int64(plan.windowID)),
                "process_start_ns": .int(Int64(processStartNs)),
                "role": .string(step.target.normalizedRole),
                "name": .string(step.target.normalizedName),
                "ancestor": step.target.normalizedAncestorName.map(JSONValue.string) ?? .null,
                "tab_id": step.target.tabID.map(JSONValue.string) ?? .null,
            ]),
            "expected_change": expectedJSON,
        ])
        return FastPathCanonical.encode(payload)
    }

    /// Builds a validated single-step `CommandEnvelope` bound to a freshly
    /// grounded handle (`branch = "grounding"`, `target.kind = .node`).
    static func stepEnvelope(
        plan: StepGroupPlan,
        step: StepGroupStep,
        index: Int,
        handle: GroundedControlHandle,
        generation: Int64,
        revision: Int64
    ) -> CommandEnvelope? {
        guard let verb = step.commandVerb,
              let expected = step.expectedChange else {
            return nil
        }
        let stepKey = stepIdempotencyKey(parent: plan.idempotencyKey, index: index)
        if verb == .click {
            return ControlGroundingEnvelopeBuilder.clickEnvelope(
                from: handle,
                requestID: plan.requestID,
                generation: generation,
                revision: revision,
                idempotencyKey: stepKey,
                deadlineMs: plan.deadlineMs
            )
        }
        let targetJSON: JSONValue = .object([
            "kind": .string(CommandTargetKind.node.rawValue),
            "pid": .int(Int64(handle.pid)),
            "window_id": .int(Int64(handle.windowID)),
            "element_token": .string(handle.elementToken),
            "frame_id": .null,
            "bundle_id": .string(handle.bundleID),
            "tab_id": handle.tabID.map(JSONValue.string) ?? .null,
        ])
        let payload: JSONValue = .object([
            "v": .int(CommandEnvelope.protocolVersion),
            "request": .string(plan.requestID),
            "branch": .string(ControlGroundingEnvelopeBuilder.branch),
            "generation": .int(max(0, generation)),
            "target": targetJSON,
            "revision": .int(max(0, revision)),
            "verb": .string(verb.rawValue),
            "args": .object(step.args),
            "expected_change": .object([
                "kind": .string(expected.kind.rawValue),
                "summary": expected.summary.map(JSONValue.string) ?? .null,
            ]),
            "deadline_ms": .int(max(1, min(CommandEnvelope.maxDeadlineMs, plan.deadlineMs))),
            "idempotency_key": .string(stepKey),
        ])
        return try? CommandEnvelope.validate(json: payload)
    }

    /// Derives checked single-operation driver arguments directly from the
    /// validated step envelope. Never returns `run_steps`.
    static func driverArguments(from envelope: CommandEnvelope) -> (tool: String, arguments: [String: Any])? {
        if envelope.verb == .click {
            guard let args = ControlGroundingEnvelopeBuilder.driverArguments(from: envelope) else {
                return nil
            }
            return (envelope.verb.rawValue, args)
        }
        guard StepGroupAdmissionPolicy.allowedVerbs.contains(envelope.verb),
              let bridged = FastPathPanelBridge.toolAndArguments(for: envelope) else {
            return nil
        }
        var args = bridged.arguments
        guard let token = args["element_token"] as? String, !token.isEmpty,
              args["x"] == nil, args["y"] == nil else {
            return nil
        }
        if FrontWindowGate.deliveryModeTools.contains(bridged.tool) {
            args["delivery_mode"] = "foreground"
        }
        return (bridged.tool, args)
    }
}

// MARK: - Result & content-free metrics

struct StepGroupMetrics: Equatable {
    let planningTurns: Int
    let driverCalls: Int
    let groundingCalls: Int
    let writeCalls: Int
    let verifiedSteps: Int
    let durationMs: Double

    func summaryDictionary() -> [String: Any] {
        [
            "planning_turns": max(0, planningTurns),
            "driver_calls": max(0, driverCalls),
            "grounding_calls": max(0, groundingCalls),
            "write_calls": max(0, writeCalls),
            "verified_steps": max(0, verifiedSteps),
            "duration_ms": max(0.0, durationMs),
        ]
    }
}

struct StepGroupResult: Equatable {
    let batchID: String
    let verifiedPrefix: [Int]
    let stoppedAtStep: Int?
    let code: String
    let detailCode: String?
    let effectKnown: Bool
    let receiptID: String?
    let reviewRequired: Bool
    let visualNeededCode: String?
    let metrics: StepGroupMetrics
    let batchResult: FastPathBatchResult?

    var ok: Bool { stoppedAtStep == nil && code == "ok" }

    /// Compact, content-free payload giving the model only what it needs to
    /// replan from the stopping point. Never contains labels, values, titles,
    /// or snapshot tokens.
    func replanSummary() -> [String: Any] {
        var out: [String: Any] = [
            "ok": ok,
            "batch_id": batchID,
            "verified_prefix": verifiedPrefix,
            "stopped_at_step": stoppedAtStep.map { $0 as Any } ?? NSNull(),
            "code": code,
            "effect_known": effectKnown,
            "review_required": reviewRequired,
            "planning_turns": metrics.planningTurns,
            "driver_calls": metrics.driverCalls,
            "verified_steps": metrics.verifiedSteps,
        ]
        if let detailCode { out["detail_code"] = detailCode }
        if let visualNeededCode { out["visual_needed_code"] = visualNeededCode }
        if let receiptID { out["receipt_id"] = receiptID }
        return out
    }
}

// MARK: - Runner (builds directly on FastPathExecutor & ControlGroundingCoordinator)

/// Transparent wrapper counting actual `get_window_state` driver calls sent.
private final class CountingGroundingDriver: GroundingToolDispatching {
    private let base: GroundingToolDispatching
    private let onSent: () -> Void

    init(base: GroundingToolDispatching, onSent: @escaping () -> Void) {
        self.base = base
        self.onSent = onSent
    }

    var connectionEpoch: Int { base.connectionEpoch }
    var isReadyForInstantCall: Bool { base.isReadyForInstantCall }
    func warmConnection() { base.warmConnection() }

    func callToolReplyIfReady(
        _ name: String,
        arguments: [String: Any],
        timeout: TimeInterval,
        completion: @escaping (DriverToolReply) -> Void
    ) -> Bool {
        var counted = false
        let wrapped: (DriverToolReply) -> Void = { [weak self] reply in
            if !counted {
                counted = true
                self?.onSent()
            }
            completion(reply)
        }
        let sent = base.callToolReplyIfReady(name, arguments: arguments, timeout: timeout, completion: wrapped)
        if sent && !counted {
            counted = true
            onSent()
        }
        return sent
    }
}

/// Manages one in-flight step group on the main thread, enforcing late grounding,
/// post-grounding classification, surroundings checks between steps and immediately
/// before each input, per-step timeouts, exact-once completion, and cancellation.
final class StepGroupSession {
    private let plan: StepGroupPlan
    private let resolvedBundleID: String
    private let gate: FrontWindowGate
    private let driver: GroundingToolDispatching
    private let groundingStore: GroundingEvidenceStore
    private let receiptStore: FastPathReceiptStore
    private let readers: [String: IndependentStateReader]
    private let processStartNs: (pid_t) -> Int
    private let bundleIDForPid: (pid_t) -> String?
    private let isStoppedFn: () -> Bool
    private let isPausedFn: () -> Bool
    private let currentTurnIDFn: () -> Int
    private let currentGenerationFn: () -> Int64
    private let isDocumentApp: Bool
    private let documentHasText: Bool?
    private let isProtectedOSApp: Bool
    private let isOwnPanel: Bool
    private let stepTimeout: TimeInterval
    private let clockNs: () -> UInt64
    private let logNow: () -> Double
    private let verifyWaitNs: UInt64
    private let verifyPollDelaysMs: [UInt64]
    private let verifyAttemptOnce: Bool
    private let signalSource: ChangeSignalSource?
    private let subscribeTimeoutNs: UInt64
    private let onVerifyMetrics: ((VerificationResult) -> Void)?
    private let makeDispatcher: (
        _ revisionForTarget: ((CommandTarget) -> Int64)?,
        _ dispatchAsync: @escaping FastPathDispatcher.OutcomeAsyncDriverDispatch
    ) -> FastPathDispatcher
    private let operatorReport: ((FastPathOperatorNotice) -> Void)?
    private let onComplete: (StepGroupResult) -> Void

    private let startTurnID: Int
    private let startEpoch: Int
    private let startProcessStartNs: Int
    private let startedAt: Double
    private var baselineSnapshot: FastPathWindowSnapshot?

    private var batchID = "unavailable"
    private let batchTracker = FastPathBatchTracker()
    private var finished = false
    private var cancelled = false
    private var activeToken = 0
    private var currentStepDispatched = false
    private var stopsAfterCurrentStep = false
    private var currentStepTimer: DispatchWorkItem?
    private var activeDispatchReply: ((FastPathDriverOutcome) -> Void)?
    private var activeSignalRelay: ChangeSignalRelay?

    private var groundingCalls = 0
    private var writeCalls = 0

    private var lastStopCode: String?
    private var lastDetailCode: String?
    private var lastEffectKnown = true
    private var lastReviewRequired = false
    private var lastVisualNeededCode: String?

    init(
        plan: StepGroupPlan,
        resolvedBundleID: String,
        gate: FrontWindowGate,
        driver: GroundingToolDispatching,
        groundingStore: GroundingEvidenceStore,
        receiptStore: FastPathReceiptStore,
        readers: [String: IndependentStateReader],
        processStartNs: @escaping (pid_t) -> Int,
        bundleIDForPid: @escaping (pid_t) -> String?,
        isStopped: @escaping () -> Bool,
        isPaused: @escaping () -> Bool,
        currentTurnID: @escaping () -> Int,
        currentGeneration: @escaping () -> Int64,
        isDocumentApp: Bool,
        documentHasText: Bool?,
        isProtectedOSApp: Bool,
        isOwnPanel: Bool,
        stepTimeout: TimeInterval,
        clockNs: @escaping () -> UInt64,
        logNow: @escaping () -> Double,
        verifyWaitNs: UInt64,
        verifyPollDelaysMs: [UInt64],
        verifyAttemptOnce: Bool,
        signalSource: ChangeSignalSource? = nil,
        subscribeTimeoutNs: UInt64 = ChangeSignalDefaults.subscribeTimeoutNs,
        onVerifyMetrics: ((VerificationResult) -> Void)? = nil,
        makeDispatcher: @escaping (
            _ revisionForTarget: ((CommandTarget) -> Int64)?,
            _ dispatchAsync: @escaping FastPathDispatcher.OutcomeAsyncDriverDispatch
        ) -> FastPathDispatcher,
        operatorReport: ((FastPathOperatorNotice) -> Void)?,
        onComplete: @escaping (StepGroupResult) -> Void
    ) {
        self.plan = plan
        self.resolvedBundleID = resolvedBundleID
        self.gate = gate
        self.driver = driver
        self.groundingStore = groundingStore
        self.receiptStore = receiptStore
        self.readers = readers
        self.processStartNs = processStartNs
        self.bundleIDForPid = bundleIDForPid
        self.isStoppedFn = isStopped
        self.isPausedFn = isPaused
        self.currentTurnIDFn = currentTurnID
        self.currentGenerationFn = currentGeneration
        self.isDocumentApp = isDocumentApp
        self.documentHasText = documentHasText
        self.isProtectedOSApp = isProtectedOSApp
        self.isOwnPanel = isOwnPanel
        self.stepTimeout = max(0.05, stepTimeout)
        self.clockNs = clockNs
        self.logNow = logNow
        self.verifyWaitNs = verifyWaitNs
        self.verifyPollDelaysMs = verifyPollDelaysMs
        self.verifyAttemptOnce = verifyAttemptOnce
        self.signalSource = signalSource
        self.subscribeTimeoutNs = subscribeTimeoutNs
        self.onVerifyMetrics = onVerifyMetrics
        self.makeDispatcher = makeDispatcher
        self.operatorReport = operatorReport
        self.onComplete = onComplete

        self.startTurnID = currentTurnID()
        self.startEpoch = driver.connectionEpoch
        self.startProcessStartNs = processStartNs(plan.pid)
        self.startedAt = logNow()
    }

    private var targetForSnapshot: CommandTarget {
        CommandTarget(
            kind: .window,
            pid: Int64(plan.pid),
            windowID: Int64(plan.windowID),
            elementToken: nil,
            frameID: nil,
            bundleID: resolvedBundleID,
            tabID: nil
        )
    }

    func start() {
        guard Thread.isMainThread else {
            finishOnce(
                verifiedPrefix: [],
                stoppedAtStep: 0,
                code: "not_main_thread",
                detailCode: nil,
                effectKnown: true,
                receiptID: nil,
                reviewRequired: false,
                visualNeededCode: nil,
                batchResult: nil
            )
            return
        }
        guard startProcessStartNs > 0 else {
            finishOnce(
                verifiedPrefix: [],
                stoppedAtStep: 0,
                code: "process_unavailable",
                detailCode: nil,
                effectKnown: true,
                receiptID: nil,
                reviewRequired: false,
                visualNeededCode: nil,
                batchResult: nil
            )
            return
        }
        let resolvedTarget = FrontWindowGate.ResolvedTarget(pid: plan.pid, windowID: plan.windowID)
        guard gate.isInFront(resolvedTarget),
              let initialSnapshot = FastPathWindowSnapshot.capture(
                  for: targetForSnapshot,
                  windows: gate.windows(),
                  frontmostPid: gate.frontmostPid()
              ) else {
            finishOnce(
                verifiedPrefix: [],
                stoppedAtStep: 0,
                code: "window_changed",
                detailCode: nil,
                effectKnown: true,
                receiptID: nil,
                reviewRequired: false,
                visualNeededCode: nil,
                batchResult: nil
            )
            return
        }
        self.baselineSnapshot = initialSnapshot

        guard let computedBatchID = receiptStore.batchID(for: plan.idempotencyKey),
              let computedRunID = receiptStore.runID(for: plan.requestID) else {
            finishOnce(
                verifiedPrefix: [],
                stoppedAtStep: 0,
                code: "receipt_key_unavailable",
                detailCode: nil,
                effectKnown: true,
                receiptID: nil,
                reviewRequired: false,
                visualNeededCode: nil,
                batchResult: nil
            )
            return
        }
        self.batchID = computedBatchID

        var checksByStep: [Int: [VerificationCheck]] = [:]
        var stepDigests: [String?] = []
        stepDigests.reserveCapacity(plan.steps.count)
        for (index, step) in plan.steps.enumerated() {
            if let expected = step.expectedChange {
                checksByStep[index] = [expected.check]
            }
            if let material = StepGroupEnvelopeBuilder.semanticIntentMaterial(
                plan: plan,
                step: step,
                index: index,
                resolvedBundleID: resolvedBundleID,
                processStartNs: startProcessStartNs
            ) {
                stepDigests.append(receiptStore.semanticDigest(for: material))
            } else {
                stepDigests.append(nil)
            }
        }

        let dispatcher = makeDispatcher(
            { [weak self] _ in Int64(max(0, self?.currentTurnIDFn() ?? 0)) },
            { [weak self] envelope, reply in
                guard let self else {
                    reply(.rejected(code: "stopped"))
                    return
                }
                self.dispatchSingleStep(envelope: envelope, reply: reply)
            }
        )

        FastPathExecutor.executeLateBoundBatch(
            batchID: computedBatchID,
            runID: computedRunID,
            stepVerbs: plan.steps.map(\.verb),
            stepDigests: stepDigests,
            dispatcher: dispatcher,
            receiptStore: receiptStore,
            checksByStep: checksByStep,
            readers: readers,
            status: .typed,
            useAsyncDispatch: true,
            isStopped: { [weak self] in
                guard let self else { return true }
                return self.cancelled || self.isHardInvalidated() != nil
            },
            isPaused: { [weak self] in
                self?.isPausedFn() ?? true
            },
            clockNs: clockNs,
            waitNs: verifyWaitNs,
            pollDelaysMs: verifyPollDelaysMs,
            attemptOnce: verifyAttemptOnce,
            progressTracker: batchTracker,
            signalSource: signalSource,
            signalScopeForStep: { [weak self] envelope, checks in
                guard let self else { return nil }
                return ChangeSignalScope(
                    pid: self.plan.pid,
                    windowID: self.plan.windowID,
                    windowBounds: self.baselineSnapshot?.targetBounds,
                    targetElement: nil,
                    notifications: ChangeSignalScope.notifications(for: checks, verb: envelope.verb)
                )
            },
            subscribeTimeoutNs: subscribeTimeoutNs,
            onVerifyMetrics: onVerifyMetrics,
            onSignalRelay: { [weak self] relay in
                self?.activeSignalRelay = relay
            },
            prepareStep: { [weak self] index, ready in
                guard let self else {
                    ready(.stop(code: "stopped", isProtected: false, message: "Stopped."))
                    return
                }
                self.prepareStep(index: index, ready: ready)
            },
            afterStepVerified: { [weak self] index, done in
                guard let self else {
                    done("stopped")
                    return
                }
                // This step's effect is settled; the next one has not been sent.
                self.currentStepDispatched = false
                let endsHere = self.stopsAfterCurrentStep && index + 1 < self.plan.steps.count
                let surroundCode = endsHere ? "stopped" : self.checkSurroundings(checkBounds: true)
                if let surroundCode {
                    self.recordStop(
                        code: surroundCode,
                        detailCode: surroundCode,
                        effectKnown: true,
                        reviewRequired: false,
                        visualNeededCode: nil
                    )
                }
                done(surroundCode)
            },
            operatorReport: operatorReport
        ) { [weak self] batchResult in
            self?.handleBatchComplete(batchResult)
        }
    }

    /// Lets a step that was already sent finish and be checked, and sends no other.
    func stopAfterCurrentStep() {
        if currentStepDispatched {
            stopsAfterCurrentStep = true
        } else {
            cancel(code: "stopped")
        }
    }

    /// Cancels the group immediately (Stop, timeout, or invalidated reply).
    /// Drops any future driver replies and fires completion exactly once.
    func cancel(code: String = "stopped") {
        let work = { [weak self] in
            guard let self, !self.finished else { return }
            self.cancelled = true
            self.activeToken &+= 1
            self.cancelStepTimer()
            let relay = self.activeSignalRelay
            self.activeSignalRelay = nil
            relay?.cancel()
            let progress = self.batchTracker.snapshot()
            let receiptID = progress.currentReceiptID
                ?? (self.batchID != "unavailable"
                    ? self.receiptStore.latestReceipt(batchID: self.batchID, stepIndex: progress.currentStepIndex)?.id
                    : nil)
            let unresolvedReceipt = receiptID.flatMap { self.receiptStore.getReceipt(id: $0)?.isUnresolved } ?? false
            let allVerified = progress.verifiedPrefix.count == self.plan.steps.count
            let effectKnown = allVerified || (!self.currentStepDispatched && !unresolvedReceipt)
            let pendingReply = self.activeDispatchReply
            self.activeDispatchReply = nil
            self.finishOnce(
                verifiedPrefix: progress.verifiedPrefix,
                stoppedAtStep: allVerified ? nil : progress.currentStepIndex,
                code: allVerified ? "ok" : code,
                detailCode: allVerified ? nil : code,
                effectKnown: effectKnown,
                receiptID: receiptID,
                reviewRequired: false,
                visualNeededCode: nil,
                batchResult: nil
            )
            // Release panel shield and let executeStep leave the receipt unresolved
            // without running verification readers (since cancelled is already true).
            pendingReply?(.noReply(code: code))
        }
        if Thread.isMainThread { work() } else { DispatchQueue.main.async(execute: work) }
    }

    // MARK: - Surroundings checks

    /// Checks Stop, pause, turn, driver epoch, process start, and bundle identity.
    private func isHardInvalidated() -> String? {
        if cancelled { return lastStopCode ?? "stopped" }
        if isPausedFn() { return "paused" }
        if isStoppedFn() { return "stopped" }
        if currentTurnIDFn() != startTurnID { return "turn_changed" }
        if driver.connectionEpoch != startEpoch { return "epoch_mismatch" }
        let liveStart = processStartNs(plan.pid)
        if liveStart <= 0 || liveStart != startProcessStartNs { return "process_reused" }
        guard let liveBundle = bundleIDForPid(plan.pid),
              !liveBundle.isEmpty,
              liveBundle.lowercased() == resolvedBundleID.lowercased() else {
            return "bundle_mismatch"
        }
        return nil
    }

    /// Full check reused between steps, after grounding, immediately before each
    /// input, and after each verified step.
    private func checkSurroundings(checkBounds: Bool) -> String? {
        if let hard = isHardInvalidated() { return hard }
        guard let baseline = baselineSnapshot,
              let current = FastPathWindowSnapshot.capture(
                  for: targetForSnapshot,
                  windows: gate.windows(),
                  frontmostPid: gate.frontmostPid()
              ) else {
            return "window_changed"
        }
        // Ask for the specific cause first: a modal also takes the front position.
        if let code = current.hasUnexpectedModalOrShift(comparedTo: baseline, checkBounds: checkBounds) {
            return code
        }
        let resolvedTarget = FrontWindowGate.ResolvedTarget(pid: plan.pid, windowID: plan.windowID)
        return gate.isInFront(resolvedTarget) ? nil : "window_changed"
    }

    // MARK: - Per-step late grounding & classification

    private func prepareStep(
        index: Int,
        ready: @escaping (FastPathExecutor.LateBoundStepPreparation) -> Void
    ) {
        guard !finished, !cancelled else {
            ready(.stop(code: lastStopCode ?? "stopped", isProtected: false, message: "Stopped."))
            return
        }
        activeToken &+= 1
        let myToken = activeToken
        currentStepDispatched = false
        clearStopMetadata()

        if let surroundCode = checkSurroundings(checkBounds: true) {
            recordStop(code: surroundCode, detailCode: surroundCode, effectKnown: true, reviewRequired: false, visualNeededCode: nil)
            ready(.stop(code: surroundCode, isProtected: false, message: "Stopped at step \(index + 1): \(surroundCode)."))
            return
        }
        guard driver.isReadyForInstantCall else {
            driver.warmConnection()
            recordStop(code: "driver_cold", detailCode: "driver_cold", effectKnown: true, reviewRequired: false, visualNeededCode: nil)
            ready(.stop(code: "driver_cold", isProtected: false, message: "Stopped at step \(index + 1): driver is not ready."))
            return
        }

        let step = plan.steps[index]
        guard let expected = step.expectedChange else {
            recordStop(code: "missing_expected_change", detailCode: nil, effectKnown: true, reviewRequired: false, visualNeededCode: nil)
            ready(.stop(code: "missing_expected_change", isProtected: false, message: "Stopped at step \(index + 1): missing expected change."))
            return
        }

        scheduleStepTimer(token: myToken, forWrite: false)
        let countedDriver = CountingGroundingDriver(base: driver) { [weak self] in
            self?.groundingCalls += 1
        }
        ControlGroundingCoordinator.run(
            request: step.target.groundingRequest(action: step.verb),
            pid: plan.pid,
            windowID: plan.windowID,
            bundleID: resolvedBundleID,
            driver: countedDriver,
            store: groundingStore,
            processStartNs: processStartNs,
            isStopped: { [weak self] in
                guard let self else { return true }
                return self.cancelled || self.isHardInvalidated() != nil
            },
            isPaused: isPausedFn,
            timeout: stepTimeout,
            // Never silently re-observe across an epoch/process reset mid-group.
            actionMayHaveBeenSent: true,
            isDocumentApp: isDocumentApp,
            documentHasText: documentHasText,
            isProtectedOSApp: isProtectedOSApp,
            isOwnPanel: isOwnPanel
        ) { [weak self] result, _, _, _ in
            guard let self, !self.finished, !self.cancelled, self.activeToken == myToken else {
                return
            }
            self.cancelStepTimer()
            if let surroundCode = self.checkSurroundings(checkBounds: true) {
                self.recordStop(code: surroundCode, detailCode: surroundCode, effectKnown: true, reviewRequired: false, visualNeededCode: nil)
                ready(.stop(code: surroundCode, isProtected: false, message: "Stopped at step \(index + 1): \(surroundCode)."))
                return
            }
            switch result {
            case .resolved(let handle, let evidence):
                guard let envelope = StepGroupEnvelopeBuilder.stepEnvelope(
                    plan: self.plan,
                    step: step,
                    index: index,
                    handle: handle,
                    generation: self.currentGenerationFn(),
                    revision: Int64(max(0, self.currentTurnIDFn()))
                ) else {
                    self.recordStop(code: "invalid_plan", detailCode: "envelope_error", effectKnown: true, reviewRequired: false, visualNeededCode: nil)
                    ready(.stop(code: "invalid_plan", isProtected: false, message: "Stopped at step \(index + 1): could not build command."))
                    return
                }
                let classification = FastPathClassifier.classify(
                    envelope: envelope,
                    status: .typed,
                    targetEvidence: evidence
                )
                if classification.effect == .deny {
                    self.recordStop(
                        code: classification.code,
                        detailCode: classification.code,
                        effectKnown: true,
                        reviewRequired: true,
                        visualNeededCode: nil
                    )
                    ready(.stop(
                        code: classification.code,
                        isProtected: true,
                        message: "Stopped at step \(index + 1): denied by local policy."
                    ))
                    return
                }
                if classification.effect == .protected {
                    self.recordStop(
                        code: "review_required",
                        detailCode: classification.code,
                        effectKnown: true,
                        reviewRequired: true,
                        visualNeededCode: nil
                    )
                    ready(.stop(
                        code: "review_required",
                        isProtected: true,
                        message: "Stopped at step \(index + 1): requires review before running."
                    ))
                    return
                }
                guard StepGroupEnvelopeBuilder.driverArguments(from: envelope) != nil else {
                    self.recordStop(code: "invalid_args", detailCode: nil, effectKnown: true, reviewRequired: false, visualNeededCode: nil)
                    ready(.stop(code: "invalid_args", isProtected: false, message: "Stopped at step \(index + 1): invalid driver arguments."))
                    return
                }
                var digestOverride: String?
                if let material = StepGroupEnvelopeBuilder.semanticIntentMaterial(
                    plan: self.plan,
                    step: step,
                    index: index,
                    resolvedBundleID: self.resolvedBundleID,
                    processStartNs: self.startProcessStartNs
                ) {
                    digestOverride = self.receiptStore.semanticDigest(for: material)
                }
                ready(.ready(
                    envelope: envelope,
                    checks: [expected.check],
                    grant: nil,
                    requestDigestOverride: digestOverride
                ))
            case .visualNeeded(let visualCode):
                self.recordStop(
                    code: "visual_needed",
                    detailCode: visualCode,
                    effectKnown: true,
                    reviewRequired: false,
                    visualNeededCode: visualCode
                )
                ready(.stop(
                    code: "visual_needed",
                    isProtected: false,
                    message: "Stopped at step \(index + 1): visual grounding needed."
                ))
            case .ambiguous(_, let ambigCode):
                self.recordStop(code: ambigCode, detailCode: ambigCode, effectKnown: true, reviewRequired: false, visualNeededCode: nil)
                ready(.stop(code: ambigCode, isProtected: false, message: "Stopped at step \(index + 1): target is ambiguous."))
            case .unavailable(let unavailCode):
                self.recordStop(code: unavailCode, detailCode: unavailCode, effectKnown: true, reviewRequired: false, visualNeededCode: nil)
                ready(.stop(code: unavailCode, isProtected: false, message: "Stopped at step \(index + 1): target is unavailable."))
            case .stale(let staleCode):
                self.recordStop(code: staleCode, detailCode: staleCode, effectKnown: true, reviewRequired: false, visualNeededCode: nil)
                ready(.stop(code: staleCode, isProtected: false, message: "Stopped at step \(index + 1): snapshot is stale."))
            }
        }
    }

    // MARK: - Single-operation dispatch with late-reply & timeout guards

    private func dispatchSingleStep(
        envelope: CommandEnvelope,
        reply: @escaping (FastPathDriverOutcome) -> Void
    ) {
        guard !finished, !cancelled else {
            reply(.rejected(code: lastStopCode ?? "stopped"))
            return
        }
        // Final surroundings check immediately before every input.
        if let surroundCode = checkSurroundings(checkBounds: true) {
            recordStop(code: surroundCode, detailCode: surroundCode, effectKnown: true, reviewRequired: false, visualNeededCode: nil)
            reply(.rejected(code: surroundCode))
            return
        }
        guard let bridged = StepGroupEnvelopeBuilder.driverArguments(from: envelope) else {
            reply(.rejected(code: "invalid_args"))
            return
        }
        guard driver.isReadyForInstantCall else {
            driver.warmConnection()
            reply(.rejected(code: "driver_cold"))
            return
        }

        let dispatchToken = activeToken
        let dispatchEpoch = driver.connectionEpoch
        let dispatchTurn = currentTurnIDFn()
        currentStepDispatched = true
        activeDispatchReply = reply
        writeCalls += 1
        scheduleStepTimer(token: dispatchToken, forWrite: true)

        let sent = driver.callToolIfReady(
            bridged.tool,
            arguments: bridged.arguments,
            timeout: stepTimeout
        ) { [weak self] outcome in
            let handleReply = { [weak self] in
                guard let self, !self.finished, !self.cancelled, self.activeToken == dispatchToken else {
                    return
                }
                if self.driver.connectionEpoch != dispatchEpoch {
                    self.cancel(code: "epoch_mismatch")
                    return
                }
                if self.currentTurnIDFn() != dispatchTurn {
                    self.cancel(code: "turn_changed")
                    return
                }
                if let hard = self.isHardInvalidated() {
                    self.cancel(code: hard)
                    return
                }
                self.cancelStepTimer()
                guard let pendingReply = self.activeDispatchReply else { return }
                self.activeDispatchReply = nil
                pendingReply(outcome)
            }
            if Thread.isMainThread {
                handleReply()
            } else {
                DispatchQueue.main.async(execute: handleReply)
            }
        }
        if !sent {
            cancelStepTimer()
            activeDispatchReply = nil
            currentStepDispatched = false
            writeCalls = max(0, writeCalls - 1)
            driver.warmConnection()
            reply(.rejected(code: "driver_cold"))
        }
    }

    // MARK: - Completion & timers

    private func handleBatchComplete(_ batchResult: FastPathBatchResult) {
        guard !finished else { return }
        cancelStepTimer()
        activeDispatchReply = nil
        if batchResult.stoppedAtStep == nil {
            finishOnce(
                verifiedPrefix: batchResult.verifiedPrefix,
                stoppedAtStep: nil,
                code: "ok",
                detailCode: nil,
                effectKnown: true,
                receiptID: nil,
                reviewRequired: false,
                visualNeededCode: nil,
                batchResult: batchResult
            )
            return
        }
        let code: String
        let detailCode: String?
        let effectKnown: Bool
        var receiptID = batchResult.notice?.receiptID
        let reviewRequired: Bool
        let visualNeededCode: String?

        if let recorded = lastStopCode {
            code = recorded
            detailCode = lastDetailCode
            effectKnown = lastEffectKnown
            reviewRequired = lastReviewRequired
            visualNeededCode = lastVisualNeededCode
        } else if let lastOutcome = batchResult.outcomes.last {
            switch lastOutcome {
            case .confirmed(let receipt, _):
                code = checkSurroundings(checkBounds: true) ?? "stopped"
                detailCode = code
                effectKnown = true
                receiptID = receiptID ?? receipt.id
                reviewRequired = false
                visualNeededCode = nil
            case .rejected(let receipt, let outcomeCode, _, _):
                code = outcomeCode
                detailCode = outcomeCode
                effectKnown = true
                receiptID = receiptID ?? receipt?.id
                reviewRequired = false
                visualNeededCode = nil
            case .unknown(let receipt, let outcomeCode, _):
                code = outcomeCode
                detailCode = outcomeCode
                effectKnown = false
                receiptID = receiptID ?? receipt.id
                reviewRequired = false
                visualNeededCode = nil
            }
        } else {
            code = checkSurroundings(checkBounds: true) ?? (isPausedFn() ? "paused" : "stopped")
            detailCode = code
            effectKnown = !currentStepDispatched
            reviewRequired = false
            visualNeededCode = nil
        }

        finishOnce(
            verifiedPrefix: batchResult.verifiedPrefix,
            stoppedAtStep: batchResult.stoppedAtStep,
            code: code,
            detailCode: detailCode,
            effectKnown: effectKnown,
            receiptID: receiptID,
            reviewRequired: reviewRequired,
            visualNeededCode: visualNeededCode,
            batchResult: batchResult
        )
    }

    private func scheduleStepTimer(token: Int, forWrite: Bool) {
        cancelStepTimer()
        let grace: TimeInterval = forWrite
            ? min(0.25, max(0.05, stepTimeout * 0.25))
            : 0.0
        let item = DispatchWorkItem { [weak self] in
            guard let self, !self.finished, !self.cancelled, self.activeToken == token else { return }
            if forWrite && self.currentStepDispatched {
                // Deliver timeout through executeStep so the receipt is saved
                // and state is read back once, while late driver replies are dropped.
                guard let pendingReply = self.activeDispatchReply else { return }
                self.activeToken &+= 1
                self.activeDispatchReply = nil
                self.cancelStepTimer()
                pendingReply(.noReply(code: "timeout"))
                return
            }
            self.cancel(code: "timeout")
        }
        currentStepTimer = item
        DispatchQueue.main.asyncAfter(deadline: .now() + stepTimeout + grace, execute: item)
    }

    private func cancelStepTimer() {
        currentStepTimer?.cancel()
        currentStepTimer = nil
    }

    private func clearStopMetadata() {
        lastStopCode = nil
        lastDetailCode = nil
        lastEffectKnown = true
        lastReviewRequired = false
        lastVisualNeededCode = nil
    }

    private func recordStop(
        code: String,
        detailCode: String?,
        effectKnown: Bool,
        reviewRequired: Bool,
        visualNeededCode: String?
    ) {
        lastStopCode = code
        lastDetailCode = detailCode
        lastEffectKnown = effectKnown
        lastReviewRequired = reviewRequired
        lastVisualNeededCode = visualNeededCode
    }

    private func finishOnce(
        verifiedPrefix: [Int],
        stoppedAtStep: Int?,
        code: String,
        detailCode: String?,
        effectKnown: Bool,
        receiptID: String?,
        reviewRequired: Bool,
        visualNeededCode: String?,
        batchResult: FastPathBatchResult?
    ) {
        guard !finished else { return }
        finished = true
        cancelStepTimer()
        let relay = activeSignalRelay
        activeSignalRelay = nil
        relay?.cancel()
        activeDispatchReply = nil
        let durationMs = max(0.0, (logNow() - startedAt) * 1000.0)
        let metrics = StepGroupMetrics(
            planningTurns: plan.planningTurns,
            driverCalls: groundingCalls + writeCalls,
            groundingCalls: groundingCalls,
            writeCalls: writeCalls,
            verifiedSteps: verifiedPrefix.count,
            durationMs: durationMs
        )
        let result = StepGroupResult(
            batchID: batchID,
            verifiedPrefix: verifiedPrefix,
            stoppedAtStep: stoppedAtStep,
            code: code,
            detailCode: detailCode,
            effectKnown: effectKnown,
            receiptID: receiptID,
            reviewRequired: reviewRequired,
            visualNeededCode: visualNeededCode,
            metrics: metrics,
            batchResult: batchResult
        )
        onComplete(result)
    }
}

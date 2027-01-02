import AppKit
import Foundation

/// Errors returned when creating or registering a worker on `TaskCoordinator`.
enum TaskCoordinatorError: Error, Equatable, LocalizedError {
    case workerLimitReached(limit: Int)
    case backgroundActionsUnsupported
    case shuttingDown

    var errorDescription: String? {
        switch self {
        case .workerLimitReached(let limit):
            let noun = limit == 1 ? "task" : "tasks"
            return "Only \(limit) \(noun) can run at a time until multiple driver sessions are proven."
        case .backgroundActionsUnsupported:
            return "Background actions aren't enabled yet because the driver hasn't been proven for them."
        case .shuttingDown:
            return "DeskAgent is shutting down."
        }
    }
}

/// System events observed once by the coordinator and fanned out to every worker.
enum TaskEnvironmentEvent {
    case wake
    case spaceChange
    case displayChange
}

/// Identity minted once per worker by `TaskCoordinator`.
struct TaskWorkerIdentity {
    let workerID: String
    /// True only for the very first worker on a coordinator; keeps its driver
    /// calls and log files identical to the legacy single-task path.
    let usesDefaultDriverSession: Bool
    /// Initial driver session label for non-first workers; nil for the first worker.
    let initialDriverSessionID: String?
    /// Action mode fixed for the worker (defaults to `.foreground`).
    let actionMode: WorkerActionMode

    init(
        workerID: String,
        usesDefaultDriverSession: Bool,
        initialDriverSessionID: String?,
        actionMode: WorkerActionMode = .foreground
    ) {
        self.workerID = workerID
        self.usesDefaultDriverSession = usesDefaultDriverSession
        self.initialDriverSessionID = initialDriverSessionID
        self.actionMode = actionMode
    }
}

/// Result of attempting to cancel a single driver session without restarting
/// the shared driver daemon. Closing a session does not guarantee that native
/// effects already dispatched have stopped.
enum DriverScopedCancelResult: Equatable {
    case confirmed
    case refused
    case timedOut
}

/// Optional capability for cancelling one worker's driver session without
/// stopping the shared daemon. Production keeps `coordinator.scopedCancel == nil`
/// because CU-04 has not proven scoped cancellation on Cua Driver 0.55.0.
/// Nothing in production may switch this on by configuration, env var, or UI.
protocol DriverScopedCancel: AnyObject {
    func cancelSession(
        sessionID: String,
        timeout: TimeInterval,
        completion: @escaping (DriverScopedCancelResult) -> Void
    )
}

/// Owns state shared across tasks in this DeskAgent process: the worker registry
/// (capped at 1 unless explicitly enabled after driver proof), driver lifecycle
/// and resets, the model-keyed spare CLI pool, global Stop, shared environment
/// observers, focused-panel ownership, and one-time receipt recovery.
///
/// Main-thread only, except `instantReceiptQueue` / `instantReceiptLock`.
final class TaskCoordinator {
    static let driverPath = CuaPin.appPath + "/Contents/MacOS/cua-driver"

    /// One shared action lease table for all workers on this coordinator (CU-21).
    let leases = ActionLeases()
    /// Monotonic revision table bumped whenever owner input touches a window/app/all (CU-26).
    let ownerWindowRevisions = OwnerWindowRevisionTable()
    /// One shared panel click-through / placement-hold counter across workers (CU-21).
    let panelReservations = PanelShieldReservations()
    /// Monotonic clock passed into `ActionLeases` (which holds no clock of its own).
    var clock: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }

    /// Maximum concurrent workers allowed on this coordinator.
    /// Always 1 unless constructed with `maxWorkers > 1` AND `driverSessionsProven: true`,
    /// in which case it is capped at 2.
    let maxWorkers: Int
    let driverSessionsProven: Bool
    /// Raw wish from `ParallelModeSettings` (or explicit constructor override).
    let concurrencyRequested: Bool
    let backgroundWorkRequested: Bool
    private(set) var concurrencyDisabled = false
    private(set) var concurrencyDisableReason: String?
    /// The worker that goes on after `disableConcurrency`.
    private weak var retainedWorker: PromptAgent?
    /// How long an action that was already sent may take to finish after
    /// `disableConcurrency` before its task is stopped like with the Stop button.
    var concurrencyDrainTimeout: TimeInterval = 10.0
    /// How many workers may exist for new work.
    var workerLimit: Int { concurrencyDisabled ? 1 : maxWorkers }
    private var loggedBlockedSwitches = false

    var isSingleWorker: Bool { maxWorkers <= 1 }

    var concurrencyStatus: ParallelSwitchStatus {
        ParallelModeSettings.concurrencyStatus(
            requested: concurrencyRequested,
            sessionsProven: driverSessionsProven,
            workerLimit: maxWorkers,
            turnedOff: concurrencyDisabled
        )
    }

    var backgroundWorkStatus: ParallelSwitchStatus {
        ParallelModeSettings.backgroundWorkStatus(
            requested: backgroundWorkRequested,
            backgroundActionsProven: backgroundActionSupport != nil
        )
    }

    private final class WeakWorker {
        weak var agent: PromptAgent?
        init(_ agent: PromptAgent) { self.agent = agent }
    }

    private var workers: [WeakWorker] = []
    private var nextWorkerSequence: UInt64 = 0
    private var nextSessionSequence: UInt64 = 0
    // MARK: - CU-28 Multi-worker controls (nil/empty with one worker)
    private var workerSlots: [String: TaskSlot] = [:]
    private(set) var approvalQueue: TaskApprovalQueue?
    private(set) var routeQuestionState: TaskRouteQuestionState?
    private(set) var routeNotice: String? {
        didSet { routeNoticeUntil = routeNotice == nil ? nil : clock() + 12 }
    }
    private var routeNoticeUntil: TimeInterval?
    var onTaskControlsChanged: (() -> Void)?
    var guardedApprovalValidator: ((String) -> Bool)?
    private var pendingGuardedPresenters: [String: () -> Void] = [:]
    private var pendingGuardedCancels: [String: (ApprovalRefusalReason) -> Void] = [:]

    /// The single worker that the prompt panel, keyboard, mouse shield and live
    /// speech driver talk to. Defaults to the first registered worker.
    private(set) weak var focusedWorker: PromptAgent?
    /// There is one panel. Every worker must know when it has the keyboard and
    /// let clicks through it, also a worker the panel does not talk to.
    weak var panelKeyboard: PanelKeyboardState?
    weak var panelShield: PanelMouseShield?

    /// Whether the owner is speaking to the focused worker. It holds no step and
    /// leaves the other workers' speech generation alone.
    private(set) var ownerIsSpeaking = false

    /// Driver daemon lifecycle (shared across all workers in this process).
    private(set) var driverReady = true
    private(set) var driverResetActive = false
    private(set) var driverResetGeneration = 0
    private(set) var freezingForPendingReset = false
    private(set) var shuttingDown = false
    private var driverStoppedForShutdown = false

    /// Only ends a hung `cua-driver stop`; a slow one must still be allowed to finish.
    static let defaultDriverStopTimeout: TimeInterval = 10.0
    /// Only ends a hung `cua-driver status`; a busy Mac may need seconds to start it.
    static let defaultDriverStatusTimeout: TimeInterval = 5.0
    /// Time for `status` to report ready after `serve`.
    static let defaultDriverReadyTimeout: TimeInterval = 10.0
    /// Quit waits on the main thread, so it waits less.
    static let defaultDriverQuitStopTimeout: TimeInterval = 3.0
    /// Short limit for one scoped session cancel before falling back to a shared driver reset.
    static let defaultScopedCancelTimeout: TimeInterval = 0.5
    /// Grace window between SIGTERM and SIGKILL when ending a hung driver child by pid.
    static let driverKillGrace: TimeInterval = 0.2

    var driverStopTimeout: TimeInterval = TaskCoordinator.defaultDriverStopTimeout
    var driverStatusTimeout: TimeInterval = TaskCoordinator.defaultDriverStatusTimeout
    var driverReadyTimeout: TimeInterval = TaskCoordinator.defaultDriverReadyTimeout
    var driverQuitStopTimeout: TimeInterval = TaskCoordinator.defaultDriverQuitStopTimeout
    var scopedCancelTimeout: TimeInterval = TaskCoordinator.defaultScopedCancelTimeout

    /// Optional scoped cancellation capability (always nil in production until CU-04 proves it).
    var scopedCancel: DriverScopedCancel?
    /// Optional background-action capability (always nil in production until CU-04 proves it).
    /// No setting, environment variable, or default may populate this.
    var backgroundActionSupport: BackgroundActionSupport?
    /// Optional factory for browser split children (always nil in production).
    /// No setting, environment variable, or default may populate this.
    var browserSplitChildFactory: ((_ goal: TaskSplitGoal) -> TaskSplitChild?)?
    /// Optional bundle-ID lookup for mixed split native targets (tests only; nil uses NSWorkspace).
    var splitNativeBundleIDResolver: ((String) -> String?)?
    /// Maximum wait time for a native part visibly queued behind a browser part (never endless).
    var mixedQueueWaitTimeout: TimeInterval = 30.0
    /// Invoked once by `stopAll` on the main thread (used by `App.swift` to invalidate local approvals).
    var onEmergencyStop: (() -> Void)?
    /// Invoked when rollback releases a worker's or browser split child's cursor overlay.
    var onReleaseBrowserCursors: ((String) -> Void)?

    // MARK: - CU-27 Task split (two workers only; never instantiated with one worker)

    /// Optional injected split planner (tests and single-shot overrides).
    var splitPlanner: TaskSplitPlanner?
    /// Optional factory creating a direct split planner on the shared spend ledger.
    var splitPlannerFactory: ((_ ledger: CloudSpendLedger, _ runID: String) -> TaskSplitPlanner)?
    /// Optional target resolver override; default resolves running apps and known origins.
    var splitTargetResolver: ((TaskSplitTarget) -> TaskSplitTargetResolution)?
    /// Observations from DeskAgent itself used to scope split goals.
    var splitObservedTextsProvider: () -> [String] = { [] }
    /// Shared spend ledger used to reserve non-overlapping budgets for split children.
    var splitSpendLedger: CloudSpendLedger?
    /// Lazy provider for the shared spend ledger (only called when `!isSingleWorker`).
    var splitSpendLedgerProvider: (() -> CloudSpendLedger?)?
    /// Optional override for obtaining/creating the second split worker.
    var makeSplitSecondWorker: (() -> PromptAgent?)?
    /// Fallback per-request budget when no ledger is attached.
    var splitDefaultBudget = TaskSplitBudget(
        remainingMicroUSD: CloudSpendLimits.defaultRunCapMicroUSD,
        remainingRequests: CloudSpendLimits.defaultMaxRequestsPerRun,
        remainingRetries: CloudSpendLimits.defaultMaxRetriesPerRun,
        remainingTokens: CloudSpendLimits.defaultMaxTokensPerRun
    )
    /// Single-clock timeline of the most recent mixed browser+native split (CU-30).
    struct MixedSplitTimeline: Equatable {
        let browserGoalID: String
        let nativeGoalID: String
        let queued: Bool
        var browserStartedNs: UInt64?
        var browserEndedNs: UInt64?
        var nativeStartedNs: UInt64?
        var nativeEndedNs: UInt64?

        var overlapNs: UInt64 {
            guard let bs = browserStartedNs, let be = browserEndedNs,
                  let ns = nativeStartedNs, let ne = nativeEndedNs else {
                return 0
            }
            let lo = max(bs, ns)
            let hi = min(be, ne)
            return hi > lo ? (hi - lo) : 0
        }

        var overlapMs: Double {
            Double(overlapNs) / 1_000_000.0
        }
    }

    private struct ActiveBrowserSplit {
        let goal: TaskSplitGoal
        let child: TaskSplitChild
        let slot: TaskSlot
        var started = false
        var state: TaskRowState
        var waitReason: String?

        var targetLabel: String { goal.targets.first?.origin ?? "Browser" }
    }

    /// Coordinator-owned active split runner (one at a time; always nil with one worker).
    private(set) var activeSplitRunner: TaskSplitRunner?
    private(set) var lastSplitJoin: TaskSplitJoinResult?
    private(set) var lastSplitDecision: TaskSplitDecision?
    private(set) var lastMixedSplitTimeline: MixedSplitTimeline?
    private var activeBrowserSplit: ActiveBrowserSplit?
    private var mixedQueueWaitTimer: DispatchWorkItem?
    private weak var queuedNativeWorker: PromptAgent?
    private var activeSplitParentRunID: String?
    private weak var activeSplitFocusedWorker: PromptAgent?
    /// Keeps dynamically created split workers alive if they receive a follow-up
    /// task before the split ends; dropped as soon as they become idle.
    private var retainedSplitWorkers: [String: PromptAgent] = [:]

    /// Multi-worker owner takeover dependencies (never instantiated with one worker).
    var makeOwnerTakeoverSource: () -> OwnerTakeoverEventSource = { LiveOwnerTakeoverEventSource() }
    var readOwnerTakeoverWindows: () -> [OwnerTakeoverWindow]? = OwnerTakeoverSystem.copyOnScreenWindows
    var ownerTakeoverFrontmostPID: () -> pid_t? = { NSWorkspace.shared.frontmostApplication?.processIdentifier }
    var isVerifiedDriverPID: (pid_t) -> Bool = { OwnerTakeoverSystem.isPinnedDriverPID($0) }
    /// DeskAgent windows that currently let clicks through (worker cursors, shielded panel).
    var passThroughWindowIDsProvider: () -> Set<Int> = { [] }
    /// Nil: watch DeskAgent's own key windows while the monitor runs.
    var ownKeyFocusProvider: (() -> Bool)?
    var browserTakeoverTargetsProvider: () -> [OwnerTakeoverTarget] = { [] }
    var onBrowserWorkerTakeover: ((_ labels: [String], _ reason: OwnerTakeoverReasonCode, _ window: OwnerTakeoverWindowKey?) -> Void)?
    var ownerTakeoverSelfPID: pid_t = getpid()
    var ownerTakeoverDispatchToMain: (@escaping () -> Void) -> Void = { work in
        if Thread.isMainThread {
            work()
        } else {
            DispatchQueue.main.async(execute: work)
        }
    }
    private(set) var ownerTakeoverMonitor: OwnerTakeoverMonitor?

    private var scopedCancelGeneration = 0
    private var scopedCancelTimeoutItem: DispatchWorkItem?
    private var stopAllInProgress = false

    /// One warm CLI spare process keyed by model alias. Belongs to nobody until
    /// a worker atomically takes it with `takeSpare(model:)`.
    private(set) var spareSession: ClaudeSession?
    private(set) var spareReady = false
    private(set) var spareModel: String?
    var hasSpare: Bool { spareSession != nil }

    /// Shared workspace/app observers registered once and fanned out to workers.
    private var wakeObserver: NSObjectProtocol?
    private var spaceObserver: NSObjectProtocol?
    private var displayObserver: NSObjectProtocol?

    /// Shared receipt recovery queue and cache so Keychain recovery runs once
    /// per coordinator instead of once per worker.
    let instantReceiptQueue = DispatchQueue(label: "local.deskagent.instant.receipts", qos: .userInitiated)
    private let instantReceiptLock = NSLock()
    private var cachedInstantReceiptStore: FastPathReceiptStore?
    private var instantReceiptsRecovered = false

    /// Production defaults to a single worker with unproven driver sessions.
    /// Raising the limit requires passing both `maxWorkers: 2` and
    /// `driverSessionsProven: true` explicitly in code.
    convenience init(maxWorkers: Int = 1, driverSessionsProven: Bool = false) {
        self.init(
            maxWorkers: maxWorkers,
            driverSessionsProven: driverSessionsProven,
            concurrencyRequested: nil,
            backgroundWorkRequested: nil
        )
    }

    init(
        maxWorkers: Int,
        driverSessionsProven: Bool,
        concurrencyRequested: Bool?,
        backgroundWorkRequested: Bool?
    ) {
        let wantsConcurrency = concurrencyRequested ?? (maxWorkers > 1 || ParallelModeSettings.isConcurrencyEnabled())
        let wantsBackground = backgroundWorkRequested ?? ParallelModeSettings.isBackgroundWorkEnabled()
        self.concurrencyRequested = wantsConcurrency
        self.backgroundWorkRequested = wantsBackground
        if maxWorkers > 1 && driverSessionsProven {
            self.maxWorkers = min(maxWorkers, 2)
        } else {
            self.maxWorkers = 1
        }
        self.driverSessionsProven = driverSessionsProven
        if isSingleWorker {
            // Nobody to protect from: one worker never waits, expires or has to look again.
            leases.maxHoldDuration = .infinity
            leases.tracksUnknownOutcomes = false
        }
        leases.onRevoked = { [weak self] rev in
            guard let self else { return }
            self.activeWorkers().first(where: { $0.workerID == rev.workerID })?.handleLeaseRevoked(rev)
        }
        leases.onWaitOutcome = { [weak self] holderID, workerID, outcome in
            guard let self else { return }
            if let worker = self.activeWorkers().first(where: { $0.workerID == workerID }) {
                worker.handleLeaseWaitOutcome(holderID: holderID, outcome: outcome)
            } else if case .granted(let handle, _) = outcome {
                self.leases.release(epoch: handle.epoch, outcome: .refused, now: self.clock())
            }
        }
        leases.onLogEvent = { [weak self] event in
            // With one worker the run log keeps exactly the lines it had before.
            guard let self, !self.isSingleWorker else { return }
            self.activeWorkers().first(where: { $0.workerID == event.workerID })?.logLeaseEvent(event)
        }
        if !isSingleWorker {
            let queue = TaskApprovalQueue(clock: { [weak self] in
                self?.clock() ?? ProcessInfo.processInfo.systemUptime
            })
            let questions = TaskRouteQuestionState(clock: { [weak self] in
                self?.clock() ?? ProcessInfo.processInfo.systemUptime
            })
            self.approvalQueue = queue
            self.routeQuestionState = questions
            queue.isBindingValid = { [weak self] card in
                self?.validateApprovalCard(card) ?? false
            }
            queue.onActiveCardChanged = { [weak self] _ in
                self?.onTaskControlsChanged?()
            }
            queue.onCardShown = { [weak self] card in
                self?.handleApprovalCardShown(card)
            }
            queue.onCardCancelled = { [weak self] card, reason in
                self?.handleApprovalCardCancelled(card, reason: reason)
            }
            queue.onCardExpired = { [weak self] card in
                self?.handleApprovalCardExpired(card)
            }
            queue.onLog = { [weak self] code, reason in
                self?.logTaskControl(code: code, reason: reason)
            }
        }
    }

    deinit {
        stopOwnerTakeoverMonitor()
        removeEnvironmentObservers()
        discardSpare()
    }

    // MARK: - Worker registry and identity

    func allocateIdentity(actionMode: WorkerActionMode = .foreground) -> TaskWorkerIdentity {
        nextWorkerSequence += 1
        let seq = nextWorkerSequence
        let workerID = "w-\(seq)-\(UUID().uuidString.lowercased())"
        if seq == 1 {
            return TaskWorkerIdentity(
                workerID: workerID,
                usesDefaultDriverSession: true,
                initialDriverSessionID: nil,
                actionMode: actionMode
            )
        }
        return TaskWorkerIdentity(
            workerID: workerID,
            usesDefaultDriverSession: false,
            initialDriverSessionID: allocateDriverSessionLabel(),
            actionMode: actionMode
        )
    }

    /// Mints a fresh driver session label that is never reused across workers,
    /// new conversations, or replacement engine processes.
    func allocateDriverSessionLabel() -> String {
        nextSessionSequence += 1
        let suffix = String(UUID().uuidString.prefix(8)).lowercased()
        return "desk-s\(nextSessionSequence)-\(suffix)"
    }

    private func pruneDeadWorkers() {
        workers.removeAll { $0.agent == nil }
    }

    func activeWorkers() -> [PromptAgent] {
        pruneDeadWorkers()
        return workers.compactMap { $0.agent }
    }

    var registeredWorkerCount: Int {
        activeWorkers().count
    }

    func attachInitializedWorker(_ worker: PromptAgent) {
        pruneDeadWorkers()
        if !workers.contains(where: { $0.agent === worker }) {
            workers.append(WeakWorker(worker))
        }
        if !isSingleWorker {
            _ = assignSlotIfNeeded(for: worker)
        }
        if focusedWorker == nil {
            focusedWorker = worker
        }
        if !isSingleWorker {
            onTaskControlsChanged?()
        }
    }

    /// Records blocked switch requests once when a run log is open.
    /// Complete no-op at defaults so the single-worker baseline emits zero extra lines.
    func logBlockedParallelSwitchesIfNeeded(on worker: PromptAgent) {
        guard !loggedBlockedSwitches else { return }
        var loggedAny = false
        if concurrencyRequested && !driverSessionsProven {
            worker.logTaskControl(code: "concurrency_blocked", reason: "driver_sessions_unproven")
            loggedAny = true
        }
        if backgroundWorkRequested && backgroundActionSupport == nil {
            worker.logTaskControl(code: "background_blocked", reason: "background_actions_unproven")
            loggedAny = true
        }
        if loggedAny { loggedBlockedSwitches = true }
    }

    /// Creates and registers a new worker if the coordinator limit allows.
    /// Refuses before allocating a worker or gates when the limit is reached.
    func createWorker(
        runLog: RunLog? = nil,
        gates: [ActionGate]? = nil,
        actionMode: WorkerActionMode = .foreground,
        origin: RunLog.Origin = .user
    ) throws -> PromptAgent {
        pruneDeadWorkers()
        guard !shuttingDown else {
            throw TaskCoordinatorError.shuttingDown
        }
        if actionMode == .background && backgroundActionSupport == nil {
            throw TaskCoordinatorError.backgroundActionsUnsupported
        }
        guard activeWorkers().count < workerLimit else {
            throw TaskCoordinatorError.workerLimitReached(limit: workerLimit)
        }
        let identity = allocateIdentity(actionMode: actionMode)
        let log = runLog ?? RunLog(
            stateFileSuffix: identity.usesDefaultDriverSession ? nil : identity.workerID,
            workerID: identity.usesDefaultDriverSession ? nil : identity.workerID
        )
        let worker = PromptAgent(
            coordinator: self,
            identity: identity,
            runLog: log,
            gates: gates,
            origin: origin
        )
        attachInitializedWorker(worker)
        return worker
    }

    func unregister(_ worker: PromptAgent) {
        leases.revokeWorker(worker.workerID, outcome: .workerDropped, now: clock())
        if !isSingleWorker {
            approvalQueue?.cancelWorker(workerID: worker.workerID, reason: .stopped)
            workerSlots.removeValue(forKey: worker.workerID)
        }
        workers.removeAll { $0.agent == nil || $0.agent === worker }
        // Called from the worker's deinit, when a weak reference to it is already nil.
        if focusedWorker == nil || focusedWorker === worker {
            focus(workers.compactMap { $0.agent }.first)
        }
        updateOwnerTakeoverState()
        if !isSingleWorker {
            onTaskControlsChanged?()
        }
    }

    // MARK: - CU-28 Task controls, routing & serialized approvals (two workers only)

    private func assignSlotIfNeeded(for worker: PromptAgent) -> TaskSlot? {
        guard !isSingleWorker else { return nil }
        if let existing = workerSlots[worker.workerID] {
            return existing
        }
        let used = Set(workerSlots.values)
        let assigned: TaskSlot?
        if !used.contains(.a) {
            assigned = .a
        } else if !used.contains(.b) {
            assigned = .b
        } else {
            assigned = nil
        }
        if let assigned {
            workerSlots[worker.workerID] = assigned
        }
        return assigned
    }

    func slot(for worker: PromptAgent) -> TaskSlot? {
        guard !isSingleWorker else { return nil }
        return assignSlotIfNeeded(for: worker)
    }

    func worker(for slot: TaskSlot) -> PromptAgent? {
        guard !isSingleWorker else { return nil }
        return activeWorkers().first { workerSlots[$0.workerID] == slot }
    }

    var hasAnyActiveWorker: Bool {
        activeWorkers().contains { $0.phase == .running || $0.paused } || activeBrowserSplit?.state.isActive == true
    }

    /// The slot the browser part of a split is shown in and addressed by: a slot
    /// without a host task, else that of an idle one. Rows, buttons, typed and
    /// spoken words all use this one answer.
    private func browserRowSlot() -> TaskSlot? {
        guard !isSingleWorker, let browser = activeBrowserSplit else { return nil }
        var hosts: [TaskSlot: PromptAgent] = [:]
        for worker in activeWorkers() {
            if let slot = assignSlotIfNeeded(for: worker) { hosts[slot] = worker }
        }
        let order: [TaskSlot] = browser.slot == .a ? [.a, .b] : [.b, .a]
        return order.first { hosts[$0] == nil } ?? order.first { slot in
            guard let host = hosts[slot] else { return true }
            return host.phase != .running && !host.paused && host.waitNotice == nil
                && !hasPendingApproval(for: host)
        }
    }

    /// The browser part when `slot` stands for it and it has not ended.
    private func activeBrowserPart(in slot: TaskSlot) -> ActiveBrowserSplit? {
        guard let browser = activeBrowserSplit, browser.state.isActive, browserRowSlot() == slot else { return nil }
        return browser
    }

    func pauseTask(in slot: TaskSlot) {
        if let browser = activeBrowserPart(in: slot) {
            if browser.started { browser.child.pause() }
            return
        }
        worker(for: slot)?.pause()
    }

    func resumeTask(in slot: TaskSlot) {
        if let browser = activeBrowserPart(in: slot) {
            if browser.started { browser.child.resume() }
            return
        }
        worker(for: slot)?.resume()
    }

    /// Stops only the task in `slot`. A part that still waits for its turn never
    /// starts. Returns false when there is nothing to stop.
    @discardableResult
    func stopTask(in slot: TaskSlot) -> Bool {
        if let browser = activeBrowserPart(in: slot) {
            if browser.started {
                browser.child.stop(reason: "Stopped.")
                return true
            }
            guard activeSplitRunner?.dropWaitingPart(goalID: browser.goal.id) == true else { return false }
            activeBrowserSplit = nil
            notifyTaskControlsChanged()
            return true
        }
        guard let target = worker(for: slot) else { return false }
        if target.phase == .running || target.paused {
            target.stop()
            return true
        }
        guard target === queuedNativeWorker,
              let goalID = lastMixedSplitTimeline?.nativeGoalID,
              activeSplitRunner?.dropWaitingPart(goalID: goalID) == true else { return false }
        cancelMixedQueueWaitTimer()
        queuedNativeWorker = nil
        target.setWaitNotice(nil)
        return true
    }

    func notifyTaskControlsChanged() {
        guard !isSingleWorker else { return }
        onTaskControlsChanged?()
    }

    func taskRowInputs() -> [TaskRowInput] {
        guard !isSingleWorker else { return [] }
        var rows = activeWorkers().compactMap { worker -> TaskRowInput? in
            guard let slot = assignSlotIfNeeded(for: worker) else { return nil }
            // A task that was turned off keeps its row only while it ends and to say why.
            guard mayStartWork(worker) || [.running, .stopped, .failed].contains(worker.phase) else { return nil }
            let terminal: TaskRowState?
            switch worker.phase {
            case .done: terminal = .done
            case .stopped: terminal = .stopped
            case .failed: terminal = .failed
            default: terminal = nil
            }
            let hasApproval = hasPendingApproval(for: worker)
            let approvalReason = worker.foregroundPrompt?.promptLine
            return TaskRowInput(
                slot: slot,
                targetName: worker.currentTargetName ?? "",
                isRunning: worker.phase == .running,
                isPaused: worker.paused,
                hasPendingApproval: hasApproval,
                lastStep: worker.steps.last?.text,
                waitNotice: worker.waitNotice,
                pauseReason: worker.pauseReason,
                approvalReason: approvalReason,
                message: worker.message.isEmpty ? nil : worker.message,
                terminalState: terminal
            )
        }
        if let browser = activeBrowserSplit, let browserSlot = browserRowSlot() {
            // The browser part takes the place of an idle host row.
            rows.removeAll { $0.slot == browserSlot }
            let waiting = browser.state == .waiting
            let paused = browser.state == .paused
            rows.append(
                TaskRowInput(
                    slot: browserSlot,
                    targetName: browser.targetLabel,
                    isRunning: browser.started && browser.state.isActive,
                    isPaused: paused,
                    hasPendingApproval: false,
                    lastStep: "Browser lookup",
                    waitNotice: waiting ? (browser.waitReason ?? "Waiting…") : nil,
                    pauseReason: paused ? "Paused" : nil,
                    approvalReason: nil,
                    message: nil,
                    terminalState: browser.state.isActive ? nil : browser.state
                )
            )
        }
        return rows.sorted { $0.slot < $1.slot }
    }

    func routeTargets() -> [TaskRouteTarget] {
        guard !isSingleWorker else { return [] }
        var targets = activeWorkers().compactMap { worker -> TaskRouteTarget? in
            guard let slot = assignSlotIfNeeded(for: worker), mayStartWork(worker) else { return nil }
            let hasApproval = hasPendingApproval(for: worker)
            return TaskRouteTarget(
                slot: slot,
                targetName: worker.currentTargetName ?? "",
                isBusy: worker.phase == .running || worker.paused || worker.waitNotice != nil,
                isPaused: worker.paused,
                hasPendingApproval: hasApproval
            )
        }
        if let browser = activeBrowserSplit, browser.state.isActive, let browserSlot = browserRowSlot() {
            targets.removeAll { $0.slot == browserSlot }
            targets.append(
                TaskRouteTarget(
                    slot: browserSlot,
                    targetName: browser.targetLabel,
                    isBusy: true,
                    isPaused: browser.state == .paused
                )
            )
        }
        return targets.sorted { $0.slot < $1.slot }
    }

    /// While true, spoken words are held until the utterance is complete and its
    /// task is known. Otherwise nothing runs and they reach the focused worker live.
    var holdsSpeechUntilRouted: Bool {
        guard !isSingleWorker else { return false }
        return hasAnyActiveWorker
            || isPlanningSplit
            || approvalQueue?.activeCard != nil
            || routeQuestionState?.current != nil
    }

    func hasPendingApproval(for worker: PromptAgent) -> Bool {
        guard !isSingleWorker else { return false }
        if worker.foregroundPrompt != nil || worker.backgroundWindowGate?.pendingForegroundRequest != nil {
            return true
        }
        guard let queue = approvalQueue else { return false }
        if queue.activeCard?.binding.workerID == worker.workerID { return true }
        return queue.queuedCards.contains { $0.binding.workerID == worker.workerID }
    }

    func logTaskControl(code: String, reason: String? = nil, on worker: PromptAgent? = nil) {
        guard !isSingleWorker else { return }
        let target = worker ?? focusedWorker ?? activeWorkers().first
        target?.logTaskControl(code: code, reason: reason)
    }

    func enqueueForegroundApproval(_ request: BackgroundForegroundRequest, for worker: PromptAgent) {
        guard !isSingleWorker, let queue = approvalQueue else { return }
        let card = ApprovalCard(
            kind: .foregroundOnce,
            slot: assignSlotIfNeeded(for: worker),
            target: request.appLabel,
            recipient: nil,
            preview: request.promptLine,
            confirmTitle: "Bring forward once",
            declineTitle: "Stay paused",
            lifetime: TaskApprovalQueue.defaultLifetime,
            binding: ApprovalCardBinding(
                workerID: request.workerID,
                runID: request.runID,
                pid: request.pid,
                processStartNs: request.processStartNs,
                windowID: request.windowID,
                argumentsDigest: request.bindingDigest
            )
        )
        queue.enqueue(card)
        onTaskControlsChanged?()
    }

    func declineForegroundApproval(for worker: PromptAgent) {
        guard !isSingleWorker, let queue = approvalQueue else { return }
        if let active = queue.activeCard,
           active.kind == .foregroundOnce,
           active.binding.workerID == worker.workerID {
            _ = queue.decline(cardID: active.id)
        } else if let queued = queue.queuedCards.first(where: {
            $0.kind == .foregroundOnce && $0.binding.workerID == worker.workerID
        }) {
            _ = queue.decline(cardID: queued.id)
        }
        onTaskControlsChanged?()
    }

    @discardableResult
    func enqueueGuardedApproval(
        id: String,
        target: String,
        recipient: String?,
        preview: String,
        onShow: @escaping () -> Void,
        onCancel: @escaping (ApprovalRefusalReason) -> Void
    ) -> Bool {
        guard !isSingleWorker, let queue = approvalQueue else { return false }
        let card = ApprovalCard(
            id: id,
            kind: .guardedSession,
            slot: nil,
            target: target,
            recipient: recipient,
            preview: preview,
            confirmTitle: "Approve Exactly This",
            declineTitle: "Deny & Stop",
            // The sheet has its own 30 seconds and reports them; this is only a backstop.
            lifetime: TaskApprovalQueue.defaultLifetime + 10,
            binding: ApprovalCardBinding(
                workerID: Self.guardedSessionID,
                runID: 0,
                pid: 0,
                processStartNs: 0,
                windowID: 0,
                argumentsDigest: nil
            )
        )
        pendingGuardedPresenters[id] = onShow
        pendingGuardedCancels[id] = onCancel
        let accepted = queue.enqueue(card)
        if !accepted {
            pendingGuardedPresenters.removeValue(forKey: id)
            pendingGuardedCancels.removeValue(forKey: id)
        }
        onTaskControlsChanged?()
        return accepted
    }

    private static let guardedSessionID = "guarded-session"

    /// The guarded session ended or withdrew its request: none of its cards may
    /// come up later.
    func cancelGuardedApprovals() {
        approvalQueue?.cancelWorker(workerID: Self.guardedSessionID, reason: .stopped)
    }

    /// The sheet was approved and has answered; its cancel handler is not needed.
    func forgetGuardedApproval(id: String) {
        pendingGuardedPresenters.removeValue(forKey: id)
        pendingGuardedCancels.removeValue(forKey: id)
    }

    private func validateApprovalCard(_ card: ApprovalCard) -> Bool {
        switch card.kind {
        case .guardedSession:
            return guardedApprovalValidator?(card.id) ?? true
        case .foregroundOnce:
            guard let worker = activeWorkers().first(where: { $0.workerID == card.binding.workerID }),
                  worker.phase == .running,
                  worker.paused,
                  let bg = worker.backgroundWindowGate,
                  let req = bg.pendingForegroundRequest else {
                return false
            }
            guard req.runID == bg.runID,
                  req.runID == card.binding.runID,
                  req.workerID == card.binding.workerID,
                  req.pid == card.binding.pid,
                  req.processStartNs == card.binding.processStartNs,
                  req.windowID == card.binding.windowID,
                  req.bindingDigest == card.binding.argumentsDigest else {
                return false
            }
            let liveStart = bg.processStartNs(req.pid)
            guard liveStart > 0, liveStart == req.processStartNs else { return false }
            return bg.allWindows().contains { $0.pid == req.pid && $0.windowID == req.windowID }
        }
    }

    private func handleApprovalCardShown(_ card: ApprovalCard) {
        if card.kind == .guardedSession {
            let presenter = pendingGuardedPresenters.removeValue(forKey: card.id)
            presenter?()
        }
        onTaskControlsChanged?()
    }

    private func handleApprovalCardCancelled(_ card: ApprovalCard, reason: ApprovalRefusalReason) {
        switch card.kind {
        case .foregroundOnce:
            if let worker = activeWorkers().first(where: { $0.workerID == card.binding.workerID }) {
                worker.clearForegroundPromptFromQueue()
            }
        case .guardedSession:
            pendingGuardedPresenters.removeValue(forKey: card.id)
            let cancel = pendingGuardedCancels.removeValue(forKey: card.id)
            cancel?(reason)
        }
        onTaskControlsChanged?()
    }

    private func handleApprovalCardExpired(_ card: ApprovalCard) {
        switch card.kind {
        case .foregroundOnce:
            if let worker = activeWorkers().first(where: { $0.workerID == card.binding.workerID }) {
                worker.clearForegroundPromptFromQueue()
            }
        case .guardedSession:
            pendingGuardedPresenters.removeValue(forKey: card.id)
            let cancel = pendingGuardedCancels.removeValue(forKey: card.id)
            cancel?(.expired)
        }
        onTaskControlsChanged?()
    }

    @discardableResult
    func routeAndDispatch(
        text: String,
        from source: PromptAgent,
        context: String = "",
        isSpeech: Bool,
        pendingSpeechInterrupt: Bool = false,
        speechRevision: String? = nil,
        onDelivered: ((PromptAgent) -> Void)? = nil
    ) -> TaskRouteDecision {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return .focused(text: "") }
        let origin = isSpeech ? "voice" : "typed"
        guard !isSingleWorker else { return .focused(text: trimmed) }
        let targets = routeTargets()
        let decision = TaskMessageRouter.route(text: trimmed, workers: targets, isPartial: false)
        switch decision {
        case .stopAll:
            logTaskControl(code: "stop_all", reason: origin, on: source)
            stopAll()
        case .stopTask(let slot):
            logTaskControl(code: slot == .a ? "stop_task_a" : "stop_task_b", reason: origin, on: source)
            routeNotice = stopTask(in: slot) ? nil : "\(slot.displayName) is not running."
            onTaskControlsChanged?()
        case .task(let slot, let routedText, _):
            logTaskControl(code: slot == .a ? "route_task_a" : "route_task_b", reason: origin, on: source)
            if refusesForBrowserPart(slot) {
                // The words reached nobody; the notice says so.
            } else if let target = worker(for: slot), !refusesForDisabledTask(target, slot: slot) {
                routeNotice = nil
                if dispatch(
                    text: routedText,
                    to: target,
                    context: context,
                    isSpeech: isSpeech,
                    pendingSpeechInterrupt: pendingSpeechInterrupt,
                    speechRevision: speechRevision
                ) { onDelivered?(target) }
            }
            onTaskControlsChanged?()
        case .ask(let candidates, let heldText, let reason):
            let reasonCode = reason.contains("Both tasks are in ") ? "shared_target" : "ambiguous"
            logTaskControl(code: "route_asked", reason: reasonCode, on: source)
            // Only one message is held. Say so when a newer one replaces it.
            let replaced = speechRevision == nil && routeQuestionState?.current != nil
            routeNotice = replaced ? "The earlier message was not sent." : nil
            routeQuestionState?.ask(
                candidates: candidates,
                text: heldText,
                reason: reason,
                pendingSpeechInterrupt: pendingSpeechInterrupt
            )
            onTaskControlsChanged?()
        case .focused(let routedText):
            logTaskControl(code: "route_focused", reason: origin, on: source)
            routeNotice = nil
            if dispatch(
                text: routedText,
                to: source,
                context: context,
                isSpeech: isSpeech,
                pendingSpeechInterrupt: pendingSpeechInterrupt,
                speechRevision: speechRevision
            ) { onDelivered?(source) }
            onTaskControlsChanged?()
        }
        return decision
    }

    private static let nonConfirmingWords: Set<String> = [
        "yes", "yeah", "yep", "ok", "okay", "sure", "continue", "proceed", "resume", "approve", "confirm",
    ]

    private func isNonConfirmingReply(_ text: String) -> Bool {
        let stripped = text
            .lowercased()
            .trimmingCharacters(in: CharacterSet.whitespacesAndNewlines.union(CharacterSet.punctuationCharacters))
        return Self.nonConfirmingWords.contains(stripped)
    }

    /// A browser lookup takes no messages. Without this the words would start a
    /// new task on the idle host worker behind that row.
    private func refusesForBrowserPart(_ slot: TaskSlot) -> Bool {
        guard activeBrowserPart(in: slot) != nil else { return false }
        routeNotice = "\(slot.displayName) is a browser lookup and can't take messages. Stop it or wait for it to finish."
        return true
    }

    /// Returns false when the words were refused and reached nobody.
    @discardableResult
    private func dispatch(
        text: String,
        to target: PromptAgent,
        context: String,
        isSpeech: Bool,
        pendingSpeechInterrupt: Bool,
        speechRevision: String? = nil
    ) -> Bool {
        if !isSingleWorker && hasPendingApproval(for: target) && isNonConfirmingReply(text) {
            routeNotice = "Use the approval card button to approve."
            logTaskControl(code: "card_refused", reason: "wrong_id", on: target)
            onTaskControlsChanged?()
            return false
        }
        if isSpeech {
            target.speechGeneration += 1
            // Risky steps of this task stay held until its model has the new words;
            // the engine's receipt for this generation ends the hold.
            target.speakingGate.isSpeaking = true
            target.noteOwnerRedirect(text)
            if target.phase == .running {
                if pendingSpeechInterrupt { target.interruptSpeechBatch() }
                if let speechRevision { target.addLiveMessage(speechRevision) }
            }
            target.addLiveMessage("[finished speaking] \(text)")
        } else {
            // As with one worker, a follow-up to a running task carries no context line.
            target.add(text, context: target.phase == .running ? "" : context)
        }
        return true
    }

    @discardableResult
    func answerRouteQuestion(questionID: String? = nil, slot: TaskSlot) -> Bool {
        guard !isSingleWorker, let state = routeQuestionState else { return false }
        let resolution = state.answer(questionID: questionID, slot: slot)
        switch resolution {
        case .sent(let chosen, let text, let pendingInterrupt):
            routeNotice = nil
            logTaskControl(code: chosen == .a ? "route_answered_a" : "route_answered_b", reason: "question")
            if !refusesForBrowserPart(chosen), let target = worker(for: chosen),
               !refusesForDisabledTask(target, slot: chosen) {
                dispatch(
                    text: text,
                    to: target,
                    context: "",
                    isSpeech: pendingInterrupt,
                    pendingSpeechInterrupt: pendingInterrupt
                )
            }
            onTaskControlsChanged?()
            return true
        case .droppedExpired(let notice):
            routeNotice = notice
            logTaskControl(code: "route_dropped_expired", reason: "expired")
            onTaskControlsChanged?()
            return false
        case .droppedEscape(let notice):
            routeNotice = notice
            logTaskControl(code: "route_dropped_escape", reason: "escape")
            onTaskControlsChanged?()
            return false
        case .ignored:
            return false
        }
    }

    func dismissRouteQuestion(reason: String = "escape") {
        guard !isSingleWorker, let state = routeQuestionState else { return }
        if case .droppedEscape(let notice) = state.cancelForEscape() {
            routeNotice = notice
            logTaskControl(code: "route_dropped_escape", reason: reason)
            onTaskControlsChanged?()
        }
    }

    func expireControlsIfNeeded() {
        guard !isSingleWorker else { return }
        var changed = false
        if approvalQueue?.expireIfNeeded() != nil {
            changed = true
        }
        if case .droppedExpired(let notice) = routeQuestionState?.expireIfNeeded() ?? .ignored {
            routeNotice = notice
            logTaskControl(code: "route_dropped_expired", reason: "expired")
            changed = true
        } else if let until = routeNoticeUntil, clock() >= until {
            routeNotice = nil
            changed = true
        }
        if changed {
            onTaskControlsChanged?()
        }
    }

    func clearRouteNotice() {
        guard routeNotice != nil else { return }
        routeNotice = nil
        onTaskControlsChanged?()
    }

    // MARK: - Owner takeover monitoring (two workers only)

    private func stopOwnerTakeoverMonitor() {
        let monitor = ownerTakeoverMonitor
        ownerTakeoverMonitor = nil
        monitor?.stop()
    }

    /// Starts or stops the dedicated owner takeover monitor.
    /// Complete no-op in single-worker mode (no tap, no window list, no timer).
    func updateOwnerTakeoverState() {
        guard !isSingleWorker else { return }
        let workers = activeWorkers()
        let shouldMonitor = !shuttingDown && !stopAllInProgress
            && workers.count >= 2
            && workers.contains(where: { $0.phase == .running })
        guard shouldMonitor else {
            stopOwnerTakeoverMonitor()
            return
        }
        guard ownerTakeoverMonitor == nil else { return }
        let keyFocus: () -> Bool
        if let ownKeyFocusProvider {
            keyFocus = ownKeyFocusProvider
        } else {
            let watcher = OwnKeyFocusWatcher()
            keyFocus = { watcher.isFocused }
        }
        let monitor = OwnerTakeoverMonitor(
            source: makeOwnerTakeoverSource(),
            readWindows: readOwnerTakeoverWindows,
            frontmostPID: ownerTakeoverFrontmostPID,
            processStartNs: { [weak self] pid in
                self?.activeWorkers().first?.groundingProcessStartNs(pid)
                    ?? SceneReader.processLaunchTimeNs(pid: pid)
            },
            isVerifiedDriverPID: isVerifiedDriverPID,
            ownKeyFocus: keyFocus,
            snapshotProvider: { [weak self] in
                OwnerTakeoverSnapshot(
                    targets: self?.ownerTakeoverTargets() ?? [],
                    passThroughWindowIDs: self?.passThroughWindowIDsProvider() ?? [],
                    selfPID: self?.ownerTakeoverSelfPID ?? getpid()
                )
            },
            clock: clock,
            dispatchToMain: ownerTakeoverDispatchToMain,
            onAction: { [weak self] action in
                self?.handleOwnerTakeoverAction(action)
            }
        )
        ownerTakeoverMonitor = monitor
        monitor.start()
    }

    private func ownerTakeoverTargets() -> [OwnerTakeoverTarget] {
        activeWorkers().filter { $0.phase == .running }.flatMap { $0.ownerTakeoverTargets() }
            + browserTakeoverTargetsProvider()
    }

    private func handleOwnerTakeoverAction(_ action: OwnerTakeoverMonitor.Action) {
        // Stop wins over pause: a stopped monitor no longer delivers anything.
        guard !isSingleWorker, !shuttingDown else { return }
        let workers = activeWorkers()
        guard workers.count >= 2,
              workers.contains(where: { $0.phase == .running }) else {
            return
        }
        switch action.decision {
        case .ignore:
            return
        case .pauseAll(let reason):
            ownerWindowRevisions.bumpAll()
            leases.markOwnerInputAll()
            let message = OwnerTakeoverRouter.panelMessage(for: reason, appName: nil)
            for worker in workers where worker.phase == .running {
                worker.pauseForOwnerInput(
                    reason: message,
                    reasonCode: reason,
                    window: nil,
                    appName: nil,
                    eventKind: action.eventKind,
                    forPauseAll: true
                )
            }
            let browserLabels = browserTakeoverTargetsProvider().map(\.workerID)
            if !browserLabels.isEmpty {
                onBrowserWorkerTakeover?(browserLabels, reason, nil)
            }
        case .pauseWorkers(let workerIDs, let browserLabels, let reason, let window, let appName):
            if let window {
                if reason == .ownerWindowHit {
                    ownerWindowRevisions.bumpWindow(window)
                } else {
                    ownerWindowRevisions.bumpProcess(pid: window.pid, processStartNs: window.processStartNs)
                    ownerWindowRevisions.bumpWindow(window)
                }
                leases.markOwnerInput(
                    app: LeaseAppKey(pid: window.pid, processStartNs: window.processStartNs),
                    displayLabel: appName
                )
            } else if reason == .secureInput {
                let snapTargets = ownerTakeoverTargets()
                let idSet = Set(workerIDs)
                var bumped = Set<LeaseAppKey>()
                for target in snapTargets where idSet.contains(target.workerID) && target.pid > 0 {
                    let key = LeaseAppKey(pid: target.pid, processStartNs: target.processStartNs)
                    if bumped.insert(key).inserted {
                        ownerWindowRevisions.bumpProcess(pid: key.pid, processStartNs: key.processStartNs)
                        leases.markOwnerInput(app: key, displayLabel: appName ?? target.displayName)
                    }
                }
            }
            let message = OwnerTakeoverRouter.panelMessage(for: reason, appName: appName)
            let idSet = Set(workerIDs)
            for worker in workers where idSet.contains(worker.workerID) && worker.phase == .running {
                worker.pauseForOwnerInput(
                    reason: message,
                    reasonCode: reason,
                    window: window,
                    appName: appName,
                    eventKind: action.eventKind,
                    forPauseAll: false
                )
            }
            if !browserLabels.isEmpty {
                onBrowserWorkerTakeover?(browserLabels, reason, window)
            }
        }
    }

    // MARK: - Focused panel / owner speaking state

    func isFocusedWorker(_ worker: PromptAgent) -> Bool {
        focusedWorker === worker
    }

    @discardableResult
    func setFocusedWorker(_ worker: PromptAgent?) -> Bool {
        guard let worker else {
            focus(nil)
            return true
        }
        pruneDeadWorkers()
        guard workers.contains(where: { $0.agent === worker }), mayStartWork(worker) else { return false }
        focus(worker)
        return true
    }

    /// Only the focused worker can report that the owner stopped speaking, so the
    /// shared state must follow the focus or it would stay on for ever.
    private func focus(_ worker: PromptAgent?) {
        focusedWorker = worker
        ownerIsSpeaking = worker?.speakingGate.isSpeaking ?? false
    }

    func setOwnerSpeaking(_ speaking: Bool, from worker: PromptAgent) {
        guard focusedWorker === worker else { return }
        ownerIsSpeaking = speaking
    }

    // MARK: - Shared observers

    func ensureEnvironmentObservers() {
        guard !shuttingDown else { return }
        if wakeObserver == nil {
            wakeObserver = NSWorkspace.shared.notificationCenter.addObserver(
                forName: NSWorkspace.didWakeNotification, object: nil, queue: .main
            ) { [weak self] _ in
                guard let self, !self.shuttingDown else { return }
                self.discardSpare()
                for worker in self.activeWorkers() {
                    worker.handleEnvironmentEvent(.wake)
                }
            }
        }
        if spaceObserver == nil {
            spaceObserver = NSWorkspace.shared.notificationCenter.addObserver(
                forName: NSWorkspace.activeSpaceDidChangeNotification, object: nil, queue: .main
            ) { [weak self] _ in
                guard let self, !self.shuttingDown else { return }
                for worker in self.activeWorkers() {
                    worker.handleEnvironmentEvent(.spaceChange)
                }
            }
        }
        if displayObserver == nil {
            displayObserver = NotificationCenter.default.addObserver(
                forName: NSApplication.didChangeScreenParametersNotification, object: nil, queue: .main
            ) { [weak self] _ in
                guard let self, !self.shuttingDown else { return }
                for worker in self.activeWorkers() {
                    worker.handleEnvironmentEvent(.displayChange)
                }
            }
        }
    }

    func removeEnvironmentObservers() {
        if let wakeObserver { NSWorkspace.shared.notificationCenter.removeObserver(wakeObserver) }
        wakeObserver = nil
        if let spaceObserver { NSWorkspace.shared.notificationCenter.removeObserver(spaceObserver) }
        spaceObserver = nil
        if let displayObserver { NotificationCenter.default.removeObserver(displayObserver) }
        displayObserver = nil
    }

    // MARK: - Spare pool

    func discardSpare() {
        let old = spareSession
        spareSession = nil
        spareReady = false
        spareModel = nil
        old?.onEvent = nil
        old?.onHook = nil
        old?.onFrameRejected = nil
        old?.onEnded = nil
        old?.terminate()
    }

    func discardSpare(ifMatching target: ClaudeSession) {
        guard spareSession === target else { return }
        discardSpare()
    }

    func discardSpareIfModelMismatches(_ model: String) {
        if spareSession != nil, spareModel != model {
            discardSpare()
        }
    }

    /// Atomically removes and returns the warm spare if it is ready, still
    /// running, and matches `model`. Clears all spare handlers so the caller
    /// owns every subsequent event and hook.
    func takeSpare(model: String) -> ClaudeSession? {
        if let spare = spareSession, spareReady, spareModel == model {
            spareSession = nil
            spareReady = false
            spareModel = nil
            spare.onEvent = nil
            spare.onHook = nil
            spare.onFrameRejected = nil
            spare.onEnded = nil
            guard spare.isRunning else {
                spare.terminate()
                return nil
            }
            return spare
        }
        if isSingleWorker {
            discardSpare()
        }
        return nil
    }

    /// Starts one warm spare CLI process keyed by `model`. A spare has received
    /// no user message and denies every hook until a worker takes ownership.
    func prewarmSpare(
        _ current: ClaudeSession,
        model: String,
        claudePath: String,
        arguments: [String],
        environment: [String: String],
        directory: URL
    ) {
        guard !shuttingDown else { return }
        if spareSession != nil {
            if isSingleWorker && spareModel != model {
                discardSpare()
            } else {
                return
            }
        }
        do {
            try current.launch(path: claudePath, arguments: arguments,
                               environment: environment, directory: directory)
        } catch {
            current.terminate()
            return
        }
        spareSession = current
        spareReady = false
        spareModel = model
        // A spare has received no user message and is never allowed to act.
        current.onEvent = nil
        current.onHook = { [weak current] hook in
            current?.replyHook(requestId: hook.requestId, decision: "deny", reason: "Stopped.")
        }
        current.onEnded = { [weak self, weak current] in
            guard let self, let current, self.spareSession === current else { return }
            self.spareSession = nil
            self.spareReady = false
            self.spareModel = nil
        }
        current.initialize { [weak self, weak current] result in
            guard let self, let current, self.spareSession === current else { return }
            if case .success = result, current.isRunning {
                self.spareReady = true
            } else {
                self.discardSpare(ifMatching: current)
            }
        }
    }

    // MARK: - Driver lifecycle

    /// Freezes every worker other than `requester` before `requester`'s leases
    /// are released or the driver is touched, so waiting checks are held rather
    /// than denied and no new dispatch can start. No-op with one worker.
    func freezeSiblingsForPendingDriverReset(excluding requester: PromptAgent) {
        guard !isSingleWorker, !shuttingDown, !driverResetActive else { return }
        freezingForPendingReset = true
        driverReady = false
        for worker in activeWorkers() where worker !== requester {
            worker.freezeForDriverRestart()
        }
    }

    private func cancelPendingScopedCancel() {
        scopedCancelGeneration += 1
        scopedCancelTimeoutItem?.cancel()
        scopedCancelTimeoutItem = nil
    }

    /// Attempts to cancel one worker's driver session with a short time limit.
    /// If confirmed, siblings continue and the worker's app stays marked as
    /// unknown result in the lease table. If refused or timed out, falls back
    /// to a shared driver reset.
    func attemptScopedCancelOrReset(
        sessionID: String,
        from requester: PromptAgent,
        cap: DriverScopedCancel
    ) {
        guard !shuttingDown, !driverResetActive else { return }
        cancelPendingScopedCancel()
        let generation = scopedCancelGeneration
        let timeout = max(0.01, scopedCancelTimeout)
        var settled = false

        let fallback: (PromptAgent?) -> Void = { [weak self] worker in
            guard let self, self.scopedCancelGeneration == generation, !settled else { return }
            settled = true
            self.scopedCancelTimeoutItem?.cancel()
            self.scopedCancelTimeoutItem = nil
            guard !self.shuttingDown else { return }
            self.requestDriverReset(from: worker)
        }

        let timer = DispatchWorkItem { [weak requester] in
            fallback(requester)
        }
        scopedCancelTimeoutItem = timer
        DispatchQueue.main.asyncAfter(deadline: .now() + timeout, execute: timer)

        cap.cancelSession(sessionID: sessionID, timeout: timeout) { [weak self, weak requester] result in
            let finish = { [weak self, weak requester] in
                guard let self, self.scopedCancelGeneration == generation, !settled else { return }
                switch result {
                case .confirmed:
                    settled = true
                    self.scopedCancelTimeoutItem?.cancel()
                    self.scopedCancelTimeoutItem = nil
                case .refused, .timedOut:
                    fallback(requester)
                }
            }
            if Thread.isMainThread {
                finish()
            } else {
                DispatchQueue.main.async(execute: finish)
            }
        }
    }

    private static func terminateByPID(_ child: Process, grace: TimeInterval) {
        let pid = child.processIdentifier
        guard pid > 0, child.isRunning else { return }
        child.terminate()
        let graceDeadline = Date().addingTimeInterval(max(0.01, grace))
        while child.isRunning && Date() < graceDeadline {
            usleep(10_000)
        }
        if child.isRunning {
            kill(pid, SIGKILL)
            let killDeadline = Date().addingTimeInterval(0.2)
            while child.isRunning && Date() < killDeadline {
                usleep(10_000)
            }
        }
    }

    private static func runDriverCommand(
        _ arguments: [String],
        executable: String,
        timeout: TimeInterval
    ) -> (ran: Bool, timedOut: Bool, exitCode: Int32) {
        let child = Process()
        child.executableURL = URL(fileURLWithPath: executable)
        child.arguments = arguments
        child.standardInput = FileHandle.nullDevice
        child.standardOutput = FileHandle.nullDevice
        child.standardError = FileHandle.nullDevice
        let done = DispatchSemaphore(value: 0)
        child.terminationHandler = { _ in done.signal() }
        do {
            try child.run()
        } catch {
            child.terminationHandler = nil
            return (false, false, -1)
        }
        let waited = done.wait(timeout: .now() + max(0.01, timeout))
        if waited == .timedOut {
            terminateByPID(child, grace: driverKillGrace)
            child.terminationHandler = nil
            return (true, true, -1)
        }
        child.terminationHandler = nil
        return (true, false, child.terminationStatus)
    }

    /// Stops and restarts the shared driver daemon once. Concurrent requests
    /// while a reset is already in progress coalesce into the running reset.
    /// Every child command (`stop`, `serve`, `status`) is bounded and ended by
    /// pid (`terminate`, then `SIGKILL`) on timeout.
    func requestDriverReset(from requester: PromptAgent?) {
        guard !shuttingDown else { return }
        if driverResetActive { return }
        freezingForPendingReset = false
        driverReady = false
        driverResetActive = true
        driverResetGeneration += 1
        let generation = driverResetGeneration

        for worker in activeWorkers() {
            worker.driverResetDidStart(initiatedBy: requester)
        }

        let driver = Self.driverPath
        let stopLimit = max(0.05, driverStopTimeout)
        let statusLimit = max(0.05, driverStatusTimeout)
        let readyLimit = max(0.05, driverReadyTimeout)
        let requesterWorkerID = requester?.workerID

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            var ready = false
            let stopResult = Self.runDriverCommand(["stop"], executable: driver, timeout: stopLimit)
            if !stopResult.timedOut {
                let serve = Process()
                serve.executableURL = URL(fileURLWithPath: driver)
                serve.arguments = ["serve"]
                serve.standardInput = FileHandle.nullDevice
                serve.standardOutput = FileHandle.nullDevice
                serve.standardError = FileHandle.nullDevice
                if (try? serve.run()) != nil {
                    let overallDeadline = Date().addingTimeInterval(readyLimit)
                    // `serve` may fail because a daemon already runs, so only
                    // `status` decides.
                    while Date() < overallDeadline {
                        let remaining = overallDeadline.timeIntervalSinceNow
                        if remaining <= 0 { break }
                        let probe = Self.runDriverCommand(
                            ["status"],
                            executable: driver,
                            timeout: min(statusLimit, remaining)
                        )
                        if probe.ran && !probe.timedOut && probe.exitCode == 0 {
                            ready = true
                            break
                        }
                        let sleepRemaining = overallDeadline.timeIntervalSinceNow
                        if sleepRemaining > 0 {
                            Thread.sleep(forTimeInterval: min(0.04, sleepRemaining))
                        }
                    }
                    if !ready && serve.isRunning {
                        Self.terminateByPID(serve, grace: Self.driverKillGrace)
                    }
                }
            }
            DispatchQueue.main.async {
                guard let self, self.driverResetGeneration == generation else { return }
                self.driverResetActive = false
                self.freezingForPendingReset = false
                guard !self.shuttingDown else { return }
                if ready {
                    self.leases.markDriverRestart(excludingWorkerID: requesterWorkerID)
                    self.driverBecameReady()
                } else {
                    self.driverFailedToRecover()
                }
            }
        }
    }

    private func driverBecameReady() {
        driverReady = true
        for worker in activeWorkers() {
            worker.driverDidBecomeReady()
        }
    }

    private func driverFailedToRecover() {
        driverReady = false
        for worker in activeWorkers() {
            worker.driverDidFailToRecover()
        }
    }

    static func runStopDriverSynchronously(timeout: TimeInterval = defaultDriverQuitStopTimeout) {
        _ = runDriverCommand(["stop"], executable: driverPath, timeout: timeout)
    }

    // MARK: - CU-27 Task split orchestration (complete no-op with one worker)

    private final class PromptAgentSplitChild: TaskSplitChild {
        weak var agent: PromptAgent?
        /// Keeps a worker created specifically for this split alive until the split ends.
        private let retainedAgent: PromptAgent?
        let childID: String
        /// What the owner had in front when asking; both parts get it, like one task would.
        let context: String
        let origin: RunLog.Origin

        init(
            _ agent: PromptAgent,
            context: String,
            origin: RunLog.Origin? = nil,
            retain: Bool = false
        ) {
            self.agent = agent
            self.retainedAgent = retain ? agent : nil
            self.context = context
            self.origin = origin ?? agent.resolveRunOrigin()
            self.childID = agent.workerID
        }

        deinit {
            if let retained = retainedAgent {
                retained.coordinator.retainSplitWorkerIfActive(retained)
            }
        }

        var isPaused: Bool {
            agent?.paused ?? false
        }

        func start(
            goal: TaskSplitGoal,
            requestText: String,
            budget: TaskSplitChildBudget?,
            onFinished: @escaping (TaskSplitChildOutcome) -> Void
        ) {
            guard let agent else {
                onFinished(TaskSplitChildOutcome(state: .failed(code: "worker_unavailable")))
                return
            }
            // A worker that is already busy with a newer request keeps to it.
            guard agent.phase != .running, !agent.paused, !agent.isShuttingDown else {
                onFinished(TaskSplitChildOutcome(state: .notStarted(reason: "the worker is busy with a newer request")))
                return
            }
            agent.startAsSplitChild(
                goal: goal,
                requestText: requestText,
                context: context,
                budget: budget,
                origin: origin,
                onFinished: onFinished
            )
        }

        func stop(reason: String) {
            agent?.stop(reason: reason)
        }

        func pause() {
            agent?.pause()
        }

        func resume() {
            agent?.resume()
        }
    }

    func notifySplitChildPaused(goalID: String) {
        guard !isSingleWorker else { return }
        activeSplitRunner?.notifyChildPaused(goalID: goalID)
    }

    func notifySplitChildResumed(goalID: String) {
        guard !isSingleWorker else { return }
        activeSplitRunner?.notifyChildResumed(goalID: goalID)
    }

    func notifySplitChildOwnerMessage(goalID: String) {
        guard !isSingleWorker else { return }
        activeSplitRunner?.notifyOwnerMessageToChild(goalID: goalID)
    }

    func retainSplitWorkerIfActive(_ worker: PromptAgent) {
        guard !shuttingDown, worker.phase == .running || worker.paused else { return }
        retainedSplitWorkers[worker.workerID] = worker
    }

    func releaseTemporaryWorkerIfIdle(_ worker: PromptAgent) {
        guard worker.phase != .running && !worker.paused else { return }
        retainedSplitWorkers.removeValue(forKey: worker.workerID)
    }

    /// True while a plan is being made and neither part has started.
    var isPlanningSplit: Bool { activeSplitRunner?.state == .planning }

    /// The owner sent something else before the plan came: the earlier request
    /// runs now as one ordinary task and the plan is ignored.
    func abandonSplitPlanning(for worker: PromptAgent) {
        guard isPlanningSplit, activeSplitFocusedWorker === worker else { return }
        activeSplitRunner?.abandonPlanning()
    }

    func stopSplitPlanning(for worker: PromptAgent, reason: String) {
        guard isPlanningSplit, activeSplitFocusedWorker === worker else { return }
        activeSplitRunner?.stopAll(reason: reason)
    }

    /// Returns true if a split attempt took ownership of this request.
    /// Complete no-op returning false in single-worker mode.
    func tryStartSplit(
        ownerRequest: String,
        context: String,
        focusedWorker: PromptAgent,
        runOriginal: @escaping () -> Void
    ) -> Bool {
        guard !concurrencyDisabled, !isSingleWorker else { return false }
        guard !shuttingDown, !stopAllInProgress else { return false }
        guard activeSplitRunner?.isActive != true else { return false }
        guard !focusedWorker.isSplitChild else { return false }
        guard TaskSplitDetector.looksMultiGoal(ownerRequest) else { return false }

        let parentRunID = "split-\(UUID().uuidString.lowercased())"
        let activeLedger = splitSpendLedger ?? splitSpendLedgerProvider?()
        let planner: TaskSplitPlanner?
        if let injected = splitPlanner {
            planner = injected
        } else if let factory = splitPlannerFactory,
                  let ledger = activeLedger {
            ledger.ensureRun(runID: parentRunID)
            planner = factory(ledger, parentRunID)
        } else {
            planner = nil
        }
        guard let planner else { return false }

        let runner = TaskSplitRunner()
        activeSplitRunner = runner
        lastSplitJoin = nil
        lastSplitDecision = nil
        activeSplitParentRunID = parentRunID
        activeSplitFocusedWorker = focusedWorker

        let parentOrigin = focusedWorker.resolveRunOrigin()
        let observed = splitObservedTextsProvider()
        let focusedChild = PromptAgentSplitChild(focusedWorker, context: context, origin: parentOrigin)
        let resolver: (TaskSplitTarget) -> TaskSplitTargetResolution = splitTargetResolver ?? { [weak self] target in
            self?.defaultResolveSplitTarget(target) ?? TaskSplitTargetResolution(processKey: nil, isKnown: false)
        }

        runner.start(
            ownerRequest: ownerRequest,
            observedTexts: observed,
            planner: planner,
            focusedChild: focusedChild,
            makeSecondChild: { [weak self, weak focusedWorker] in
                guard let self, !self.shuttingDown, !self.isSingleWorker else { return nil }
                if let override = self.makeSplitSecondWorker {
                    guard let second = override(), second !== focusedWorker else { return nil }
                    return PromptAgentSplitChild(second, context: context, origin: parentOrigin, retain: true)
                }
                if let existing = self.activeWorkers().first(where: {
                    $0 !== focusedWorker && $0.phase != .running && !$0.paused && !$0.isShuttingDown
                }) {
                    return PromptAgentSplitChild(existing, context: context, origin: parentOrigin)
                }
                guard let created = try? self.createWorker() else { return nil }
                return PromptAgentSplitChild(created, context: context, origin: parentOrigin, retain: true)
            },
            budgetProvider: { [weak self] in
                guard let self else { return nil }
                if let ledger = activeLedger {
                    let snap = ledger.snapshot(runID: parentRunID)
                    let remainingCap = min(snap.runRemainingMicroUSD, snap.dayRemainingMicroUSD)
                    let remainingReq = max(0, ledger.limits.maxRequestsPerRun - snap.runRequestCount)
                    let remainingRet = max(0, ledger.limits.maxRetriesPerRun - snap.runRetryCount)
                    let remainingTok = max(0, ledger.limits.maxTokensPerRun - snap.runTokensReserved)
                    return (
                        parentRunID: parentRunID,
                        budget: TaskSplitBudget(
                            remainingMicroUSD: remainingCap,
                            remainingRequests: remainingReq,
                            remainingRetries: remainingRet,
                            remainingTokens: remainingTok,
                            minPerGoalMicroUSD: self.splitDefaultBudget.minPerGoalMicroUSD,
                            minPerGoalRequests: self.splitDefaultBudget.minPerGoalRequests
                        )
                    )
                }
                return (parentRunID: parentRunID, budget: self.splitDefaultBudget)
            },
            reserveBudgets: { [weak self] budgetA, budgetB in
                guard self != nil else { return false }
                guard let ledger = activeLedger else { return true }
                let parentSnap = ledger.snapshot(runID: parentRunID)
                let parentRemaining = min(parentSnap.runRemainingMicroUSD, parentSnap.dayRemainingMicroUSD)
                guard budgetA.capMicroUSD + budgetB.capMicroUSD <= parentRemaining else { return false }
                let deadline = ledger.runDeadline()
                ledger.ensureRun(
                    runID: budgetA.childRunID,
                    capMicroUSD: budgetA.capMicroUSD,
                    deadlineAt: deadline,
                    maxRequests: budgetA.maxRequests,
                    maxRetries: budgetA.maxRetries,
                    maxTokens: budgetA.maxTokens
                )
                ledger.ensureRun(
                    runID: budgetB.childRunID,
                    capMicroUSD: budgetB.capMicroUSD,
                    deadlineAt: deadline,
                    maxRequests: budgetB.maxRequests,
                    maxRetries: budgetB.maxRetries,
                    maxTokens: budgetB.maxTokens
                )
                return true
            },
            resolveTarget: resolver,
            preparePlan: { [weak self, weak focusedWorker] decision in
                guard let self, let focusedWorker else { return nil }
                return self.prepareMixedSplitPlan(
                    decision: decision,
                    focusedWorker: focusedWorker,
                    context: context
                )
            },
            fallbackSingle: { [weak self] in
                guard let self, self.activeSplitRunner === runner else { return }
                self.lastSplitDecision = runner.decision
                self.activeSplitRunner = nil
                self.activeSplitParentRunID = nil
                self.activeSplitFocusedWorker = nil
                runOriginal()
            },
            onJoined: { [weak self, weak focusedWorker] join, decision in
                guard let self else { return }
                self.lastSplitJoin = join
                self.lastSplitDecision = decision
                if self.activeSplitRunner === runner {
                    self.activeSplitRunner = nil
                    self.activeSplitParentRunID = nil
                    self.activeSplitFocusedWorker = nil
                }
                let nextPhase: PromptAgent.Phase
                if runner.stopped || join.outcomeCode == "stopped" {
                    nextPhase = .stopped
                } else if join.allEnded {
                    nextPhase = .done
                } else {
                    nextPhase = .failed
                }
                focusedWorker?.applySplitJoin(message: join.text, phase: nextPhase)
            },
            onLog: { [weak focusedWorker] decision, join in
                let outcomeA = join.goalResults.first(where: { $0.goalID == "a" })?.state.statusCode
                let outcomeB = join.goalResults.first(where: { $0.goalID == "b" })?.state.statusCode
                let goalCount = join.goalResults.count
                focusedWorker?.logTaskSplit(
                    decision: decision.code,
                    reason: decision.reason.rawValue,
                    goalCount: goalCount,
                    outcomeA: outcomeA,
                    outcomeB: outcomeB,
                    verifiedFacts: join.verifiedFactCount,
                    contradictions: join.contradictions.count,
                    joinOutcome: join.outcomeCode
                )
            }
        )
        return true
    }

    private static func isBrowserOnlyGoal(_ goal: TaskSplitGoal) -> Bool {
        !goal.targets.isEmpty && goal.targets.allSatisfy {
            guard let origin = $0.origin, !origin.isEmpty else { return false }
            return $0.app == nil || $0.app?.isEmpty == true
        }
    }

    private static func isNativeGoal(_ goal: TaskSplitGoal) -> Bool {
        !goal.targets.isEmpty && goal.targets.contains {
            guard let app = $0.app, !app.isEmpty else { return false }
            return true
        }
    }

    private func resolveNativeBundleID(for appName: String) -> String? {
        if let resolver = splitNativeBundleIDResolver {
            return resolver(appName)
        }
        let lower = appName.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !lower.isEmpty else { return nil }
        let matches = NSWorkspace.shared.runningApplications.filter {
            $0.localizedName?.lowercased() == lower || $0.bundleIdentifier?.lowercased() == lower
        }
        guard matches.count == 1 else { return nil }
        return matches[0].bundleIdentifier
    }

    private func cancelMixedQueueWaitTimer() {
        mixedQueueWaitTimer?.cancel()
        mixedQueueWaitTimer = nil
    }

    private func clearActiveBrowserSplit() {
        cancelMixedQueueWaitTimer()
        queuedNativeWorker?.setWaitNotice(nil)
        queuedNativeWorker = nil
        activeBrowserSplit = nil
        onTaskControlsChanged?()
    }

    private func selectIdleWorker(
        actionMode: WorkerActionMode,
        preferring focusedWorker: PromptAgent
    ) -> (worker: PromptAgent, created: Bool)? {
        if focusedWorker.actionMode == actionMode,
           focusedWorker.phase != .running,
           !focusedWorker.paused,
           !focusedWorker.isShuttingDown {
            return (focusedWorker, false)
        }
        if let existing = activeWorkers().first(where: {
            $0.actionMode == actionMode
                && $0.phase != .running
                && !$0.paused
                && !$0.isShuttingDown
        }) {
            return (existing, false)
        }
        guard let created = try? createWorker(actionMode: actionMode) else {
            return nil
        }
        return (created, true)
    }

    /// Builds an execution plan when `browserSplitChildFactory` is installed and
    /// the validated split pairs one origin-only browser goal with one native goal.
    /// Returns `nil` when `browserSplitChildFactory == nil` or for non-mixed pairs.
    private func prepareMixedSplitPlan(
        decision: TaskSplitDecision,
        focusedWorker: PromptAgent,
        context: String
    ) -> TaskSplitRunnerPlan? {
        guard let browserFactory = browserSplitChildFactory else { return nil }
        let goalA: TaskSplitGoal
        let goalB: TaskSplitGoal
        switch decision {
        case .together(let first, let second, _),
             .inOrder(let first, let second, _):
            goalA = first
            goalB = second
        case .single:
            return nil
        }

        let browserGoal: TaskSplitGoal
        let nativeGoal: TaskSplitGoal
        if Self.isBrowserOnlyGoal(goalA) && Self.isNativeGoal(goalB) {
            browserGoal = goalA
            nativeGoal = goalB
        } else if Self.isBrowserOnlyGoal(goalB) && Self.isNativeGoal(goalA) {
            browserGoal = goalB
            nativeGoal = goalA
        } else {
            return nil
        }

        let parentOrigin = focusedWorker.resolveRunOrigin()
        guard let browserChild = browserFactory(browserGoal) else { return nil }
        let appLabel = nativeGoal.targets.compactMap(\.app).first ?? "that app"
        let nativeSlot = slot(for: focusedWorker) ?? .a
        let browserSlot: TaskSlot = nativeSlot == .a ? .b : .a

        let isIndependent: Bool
        if case .together = decision,
           browserGoal.needs.isEmpty,
           nativeGoal.needs.isEmpty,
           browserGoal.effect != .commit,
           nativeGoal.effect != .commit {
            isIndependent = true
        } else {
            isIndependent = false
        }

        // Only allow background mode when independent AND app is proven in capability list.
        var backgroundSelection: (worker: PromptAgent, created: Bool)?
        if isIndependent,
           let support = backgroundActionSupport,
           let bundleID = resolveNativeBundleID(for: appLabel),
           support.hasProvenActions(forBundleID: bundleID) {
            backgroundSelection = selectIdleWorker(actionMode: .background, preferring: focusedWorker)
        }

        let queued = isIndependent && backgroundSelection == nil
        lastMixedSplitTimeline = MixedSplitTimeline(
            browserGoalID: browserGoal.id,
            nativeGoalID: nativeGoal.id,
            queued: queued,
            browserStartedNs: nil,
            browserEndedNs: nil,
            nativeStartedNs: nil,
            nativeEndedNs: nil
        )

        activeBrowserSplit = ActiveBrowserSplit(
            goal: browserGoal,
            child: browserChild,
            slot: browserSlot,
            state: .waiting,
            waitReason: "Waiting for the first part to finish."
        )

        if let realBrowser = browserChild as? BrowserSplitChild {
            let existing = realBrowser.onLifecycleEvent
            realBrowser.onLifecycleEvent = { [weak self, weak realBrowser] event in
                existing?(event)
                guard let self else { return }
                switch event {
                case .started:
                    self.activeBrowserSplit?.state = .working
                    self.activeBrowserSplit?.waitReason = nil
                    let ts = realBrowser?.startedNs ?? DispatchTime.now().uptimeNanoseconds
                    if self.lastMixedSplitTimeline?.browserStartedNs == nil {
                        self.lastMixedSplitTimeline?.browserStartedNs = ts
                    }
                case .waiting(let reason):
                    self.activeBrowserSplit?.state = .waiting
                    self.activeBrowserSplit?.waitReason = reason
                case .paused:
                    self.activeBrowserSplit?.state = .paused
                    self.activeBrowserSplit?.waitReason = "Paused"
                case .finished:
                    let ts = realBrowser?.endedNs ?? DispatchTime.now().uptimeNanoseconds
                    self.lastMixedSplitTimeline?.browserEndedNs = ts
                }
                self.notifyTaskControlsChanged()
            }
        }

        let recordStart: (String) -> Void = { [weak self] goalID in
            guard let self else { return }
            let now = DispatchTime.now().uptimeNanoseconds
            if goalID == browserGoal.id {
                if self.lastMixedSplitTimeline?.browserStartedNs == nil {
                    self.lastMixedSplitTimeline?.browserStartedNs = now
                }
                self.activeBrowserSplit?.started = true
                self.activeBrowserSplit?.state = .working
                self.activeBrowserSplit?.waitReason = nil
                self.notifyTaskControlsChanged()
            } else if goalID == nativeGoal.id {
                if self.lastMixedSplitTimeline?.nativeStartedNs == nil {
                    self.lastMixedSplitTimeline?.nativeStartedNs = now
                }
            }
        }
        let recordEnd: (String, TaskSplitChildOutcome) -> Void = { [weak self] goalID, outcome in
            guard let self else { return }
            let now = DispatchTime.now().uptimeNanoseconds
            if goalID == browserGoal.id {
                let realEnd = (browserChild as? BrowserSplitChild)?.endedNs
                self.lastMixedSplitTimeline?.browserEndedNs = realEnd ?? now
                switch outcome.state {
                case .verified: self.activeBrowserSplit?.state = .done
                case .stopped: self.activeBrowserSplit?.state = .stopped
                default: self.activeBrowserSplit?.state = .failed
                }
                self.notifyTaskControlsChanged()
            } else if goalID == nativeGoal.id {
                self.lastMixedSplitTimeline?.nativeEndedNs = now
            }
        }

        // Case 1: Independent + proven background -> overlap both simultaneously.
        if let bgSelection = backgroundSelection {
            let nativeChild = PromptAgentSplitChild(
                bgSelection.worker,
                context: context,
                origin: parentOrigin,
                retain: bgSelection.created
            )
            let togetherFirst: TaskSplitChild = goalA.id == browserGoal.id ? browserChild : nativeChild
            let togetherSecond: TaskSplitChild = goalA.id == browserGoal.id ? nativeChild : browserChild
            notifyTaskControlsChanged()
            return TaskSplitRunnerPlan(
                decision: .together(first: goalA, second: goalB, reason: .independentTargets),
                firstChild: togetherFirst,
                secondChild: togetherSecond,
                allowSecondAfterFirstFailure: false,
                onChildStarted: recordStart,
                onChildEnded: recordEnd,
                onEnded: { [weak self] in
                    self?.clearActiveBrowserSplit()
                }
            )
        }

        // Case 2: Ordered (either visibly queued because background capability is
        // missing, OR dependent where native waits for verified browser facts).
        let nativeFirst = !isIndependent && goalA.id == nativeGoal.id
        if nativeFirst {
            guard let fgSelection = selectIdleWorker(actionMode: .foreground, preferring: focusedWorker) else {
                clearActiveBrowserSplit()
                return nil
            }
            let nativeChild = PromptAgentSplitChild(
                fgSelection.worker,
                context: context,
                origin: parentOrigin,
                retain: fgSelection.created
            )
            notifyTaskControlsChanged()
            return TaskSplitRunnerPlan(
                decision: decision,
                firstChild: nativeChild,
                secondChild: browserChild,
                allowSecondAfterFirstFailure: false,
                onChildStarted: recordStart,
                onChildEnded: recordEnd,
                onEnded: { [weak self] in
                    self?.clearActiveBrowserSplit()
                }
            )
        }

        guard let fgSelection = selectIdleWorker(actionMode: .foreground, preferring: focusedWorker) else {
            clearActiveBrowserSplit()
            return nil
        }
        let nativeChild = PromptAgentSplitChild(
            fgSelection.worker,
            context: context,
            origin: parentOrigin,
            retain: fgSelection.created
        )
        let waitReason = isIndependent
            ? "Waiting for the browser lookup to finish before bringing \(appLabel) forward."
            : "Waiting for the browser lookup to verify its result before drafting in \(appLabel)."
        queuedNativeWorker = fgSelection.worker
        fgSelection.worker.setWaitNotice(waitReason)

        // Bounded queue wait: never silent, never endless.
        cancelMixedQueueWaitTimer()
        let limit = max(0.1, mixedQueueWaitTimeout)
        let timer = DispatchWorkItem { [weak self, weak browserChild] in
            guard let self, self.activeBrowserSplit != nil else { return }
            browserChild?.stop(reason: "queue_wait_timeout")
        }
        mixedQueueWaitTimer = timer
        DispatchQueue.main.asyncAfter(deadline: .now() + limit, execute: timer)

        let effectiveDecision: TaskSplitDecision = isIndependent
            ? .inOrder(first: browserGoal, second: nativeGoal, reason: .backgroundCapabilityMissing)
            : .inOrder(first: browserGoal, second: nativeGoal, reason: .dependencyOrder)
        notifyTaskControlsChanged()
        return TaskSplitRunnerPlan(
            decision: effectiveDecision,
            firstChild: browserChild,
            secondChild: nativeChild,
            allowSecondAfterFirstFailure: isIndependent,
            onChildStarted: recordStart,
            onChildEnded: recordEnd,
            onBeforeSecondStart: { [weak self] in
                self?.cancelMixedQueueWaitTimer()
                self?.queuedNativeWorker?.setWaitNotice(nil)
                self?.queuedNativeWorker = nil
                self?.activeBrowserSplit = nil
                self?.notifyTaskControlsChanged()
            },
            onEnded: { [weak self] in
                self?.clearActiveBrowserSplit()
            }
        )
    }

    private func defaultResolveSplitTarget(_ target: TaskSplitTarget) -> TaskSplitTargetResolution {
        if let origin = target.origin, !origin.isEmpty {
            return TaskSplitTargetResolution(
                processKey: "origin:\(origin.lowercased())",
                isKnown: true,
                writeKey: target.canonicalKey
            )
        }
        guard let appName = target.app?.trimmingCharacters(in: .whitespacesAndNewlines),
              !appName.isEmpty else {
            return TaskSplitTargetResolution(processKey: nil, isKnown: false)
        }
        let lower = appName.lowercased()
        let matches = NSWorkspace.shared.runningApplications.filter {
            $0.localizedName?.lowercased() == lower || $0.bundleIdentifier?.lowercased() == lower
        }
        guard matches.count == 1 else {
            return TaskSplitTargetResolution(processKey: nil, isKnown: false)
        }
        let pid = matches[0].processIdentifier
        let startNs = SceneReader.processLaunchTimeNs(pid: pid)
        let procKey = "pid:\(pid):start:\(startNs)"
        let writeKey: String
        if let win = target.window {
            writeKey = "\(procKey):win:\(win)"
        } else if let doc = target.document?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(), !doc.isEmpty {
            writeKey = "\(procKey):doc:\(doc)"
        } else {
            writeKey = procKey
        }
        return TaskSplitTargetResolution(processKey: procKey, isKnown: true, writeKey: writeKey)
    }

    // MARK: - CU-32 Runtime concurrency rollback

    /// Turns concurrency off while running, until the next start. The focused task
    /// goes on; the other one finishes an action it has already sent, once, and
    /// stops there. No second worker, split or queued part starts from here on.
    /// `maxWorkers` stays as it was: the rules that keep two tasks apart must hold
    /// while the other task still finishes, so only new work is refused.
    /// Idempotent, ignored while `stopAll` runs, and a no-op with one worker.
    @discardableResult
    func disableConcurrency(reason: String = "Parallel mode was turned off.") -> Bool {
        guard !isSingleWorker, !concurrencyDisabled, !stopAllInProgress, !shuttingDown else { return false }
        let keep = focusedWorker ?? activeWorkers().first
        concurrencyDisabled = true
        concurrencyDisableReason = reason
        retainedWorker = keep

        let queuedNative = queuedNativeWorker
        cancelMixedQueueWaitTimer()
        queuedNative?.setWaitNotice(nil)
        queuedNativeWorker = nil

        if let runner = activeSplitRunner, runner.state == .planning {
            // Neither part started yet: the request runs as one ordinary task.
            if activeSplitFocusedWorker === keep {
                runner.abandonPlanning()
            } else {
                runner.stopAll(reason: reason)
            }
        } else {
            // The running parts end below or by themselves and are joined as usual.
            activeSplitRunner?.dropQueuedPart()
            if let browser = activeBrowserSplit {
                if browser.started {
                    browser.child.stop(reason: reason)
                } else {
                    activeBrowserSplit = nil
                }
                onReleaseBrowserCursors?(browser.goal.id)
                if let realBrowser = browser.child as? BrowserSplitChild,
                   realBrowser.childID != browser.goal.id {
                    onReleaseBrowserCursors?(realBrowser.childID)
                }
            }
        }

        if case .droppedEscape(let notice) = routeQuestionState?.cancelForEscape() ?? .ignored {
            routeNotice = notice
        }
        for other in activeWorkers() where other !== keep {
            if other.phase == .running || other.paused || other === queuedNative {
                let name = assignSlotIfNeeded(for: other)?.displayName ?? "The other task"
                routeNotice = "\(name) was stopped. \(reason)"
            }
            approvalQueue?.cancelWorker(workerID: other.workerID, reason: .stopped)
            onReleaseBrowserCursors?(other.workerID)
            other.stopForConcurrencyDisabled(reason: reason, wasQueuedPart: other === queuedNative)
        }
        keep?.logTaskControl(code: "concurrency_disabled", reason: "rollback")
        updateOwnerTakeoverState()
        onTaskControlsChanged?()
        return true
    }

    /// False for the other worker once concurrency was turned off: it may finish
    /// what it has sent but gets no new work before the next start.
    func mayStartWork(_ worker: PromptAgent) -> Bool {
        guard concurrencyDisabled else { return true }
        return (retainedWorker ?? focusedWorker ?? worker) === worker
    }

    /// Says so in the panel when words are meant for a task that was turned off.
    private func refusesForDisabledTask(_ target: PromptAgent, slot: TaskSlot) -> Bool {
        guard !mayStartWork(target) else { return false }
        routeNotice = "\(slot.displayName) is off. \(concurrencyDisableReason ?? "")"
        return true
    }

    // MARK: - Global Stop and shutdown

    /// Revokes every worker synchronously in one main-thread pass BEFORE any
    /// driver stop or process wait, then resets the driver at most once and
    /// finishes each worker's stop handling. A second Stop finds nothing running,
    /// so the first reason stays visible.
    func stopAll(reason: String = "Stopped.") {
        guard !stopAllInProgress else { return }
        stopAllInProgress = true
        defer { stopAllInProgress = false }

        stopOwnerTakeoverMonitor()
        cancelPendingScopedCancel()
        // Nothing of a split may start from here on. Its parts are ordinary
        // workers and are stopped with all others below.
        let splitRunner = isSingleWorker ? nil : activeSplitRunner
        splitRunner?.latchStop()
        let browserChild = isSingleWorker ? nil : activeBrowserSplit?.child
        if !isSingleWorker {
            cancelMixedQueueWaitTimer()
            queuedNativeWorker?.setWaitNotice(nil)
            queuedNativeWorker = nil
            activeBrowserSplit = nil
        }

        let targets = activeWorkers()
        // Phase 1: synchronous revocation across all workers.
        let stops = targets.map { $0.revokeForOwnerStop(reason: reason, forStopAll: true) }
        leases.revokeAll(outcome: .stopped, now: clock())
        browserChild?.stop(reason: reason)
        ownerIsSpeaking = false
        // Closes the guarded session's sheet, which answers for itself.
        onEmergencyStop?()
        if !isSingleWorker {
            approvalQueue?.stopAll()
            if case .droppedEscape(let notice) = routeQuestionState?.cancelForEscape() ?? .ignored {
                routeNotice = notice
            }
        }
        // Phase 2: at most one driver reset, then per-worker follow-up.
        if stops.contains(where: { $0.acting }) && !shuttingDown {
            requestDriverReset(from: nil)
        }
        for stop in stops {
            stop.worker.finishStop(stop, reason: reason, ownerStop: true)
        }
        splitRunner?.stopAll(reason: reason, stopChildren: false)
        if !isSingleWorker {
            onTaskControlsChanged?()
        }
    }

    /// Shuts down all registered workers, discards the spare pool, removes
    /// shared observers, and stops the driver daemon at most once if any worker
    /// was running an acting tool.
    func shutdown() {
        shuttingDown = true
        stopOwnerTakeoverMonitor()
        cancelPendingScopedCancel()
        if !isSingleWorker, let runner = activeSplitRunner {
            activeSplitRunner = nil
            activeSplitParentRunID = nil
            activeSplitFocusedWorker = nil
            runner.latchStop()
        }
        if !isSingleWorker {
            let browserChild = activeBrowserSplit?.child
            clearActiveBrowserSplit()
            browserChild?.stop(reason: "Shutting down.")
        }
        removeEnvironmentObservers()
        discardSpare()
        let targets = activeWorkers()
        retainedSplitWorkers.removeAll()
        var anyActing = false
        for worker in targets {
            if worker.shutdownForCoordinator() {
                anyActing = true
            }
        }
        leases.revokeAll(outcome: .stopped, now: clock())
        if !isSingleWorker {
            approvalQueue?.stopAll()
            routeQuestionState?.clear()
            routeNotice = nil
            workerSlots.removeAll()
        }
        workers.removeAll()
        focusedWorker = nil
        ownerIsSpeaking = false
        guard anyActing, !driverStoppedForShutdown else { return }
        driverStoppedForShutdown = true
        Self.runStopDriverSynchronously(timeout: driverQuitStopTimeout)
    }

    func workerDidShutdown(_ worker: PromptAgent, wasRunning: Bool, wasActing: Bool) {
        unregister(worker)
        let remaining = activeWorkers().filter { !$0.isShuttingDown }
        if remaining.isEmpty {
            shuttingDown = true
            cancelPendingScopedCancel()
            removeEnvironmentObservers()
            discardSpare()
            guard wasRunning && wasActing && !driverStoppedForShutdown else { return }
            driverStoppedForShutdown = true
            Self.runStopDriverSynchronously(timeout: driverQuitStopTimeout)
        } else if wasRunning && wasActing && !shuttingDown {
            // Another worker is still live; restart the driver instead of leaving
            // it permanently stopped. Any acting sibling will be stopped cleanly.
            requestDriverReset(from: worker)
        }
    }

    // MARK: - Shared receipt store and one-time recovery

    func withReceiptStore(
        factory: @escaping () throws -> FastPathReceiptStore,
        _ body: @escaping (FastPathReceiptStore?) -> Void
    ) {
        instantReceiptQueue.async { [weak self] in
            guard let self else { body(nil); return }
            self.instantReceiptLock.lock()
            if let existing = self.cachedInstantReceiptStore {
                self.instantReceiptLock.unlock()
                body(existing)
                return
            }
            self.instantReceiptLock.unlock()
            guard let created = try? factory() else {
                body(nil)
                return
            }
            self.instantReceiptLock.lock()
            if let existing = self.cachedInstantReceiptStore {
                self.instantReceiptLock.unlock()
                body(existing)
                return
            }
            self.cachedInstantReceiptStore = created
            self.instantReceiptLock.unlock()
            body(created)
        }
    }

    /// Runs launch recovery at most once per coordinator across all workers.
    func recoverReceiptsIfNeeded(
        factory: @escaping () throws -> FastPathReceiptStore,
        clockNs: @escaping () -> UInt64,
        onFreshNotices: @escaping ([FastPathOperatorNotice]) -> Void
    ) {
        instantReceiptLock.lock()
        if instantReceiptsRecovered {
            instantReceiptLock.unlock()
            DispatchQueue.main.async { onFreshNotices([]) }
            return
        }
        instantReceiptsRecovered = true
        instantReceiptLock.unlock()

        withReceiptStore(factory: factory) { store in
            guard let store else {
                DispatchQueue.main.async { onFreshNotices([]) }
                return
            }
            let alreadyBlocked = Set(store.listReceipts().filter { $0.state == .blocked }.map(\.id))
            let result = try? FastPathRecovery.recover(
                store: store, checksByReceipt: [:], readers: [:],
                clockNs: clockNs, isStopped: { false }, operatorReport: nil
            )
            let freshNotices = (result?.notices ?? []).filter { notice in
                guard let id = notice.receiptID else { return true }
                return !alreadyBlocked.contains(id)
            }
            DispatchQueue.main.async {
                onFreshNotices(freshNotices)
            }
        }
    }

    // MARK: - DrawService lease bridges (safe from any queue)

    private func runOnMain<T>(_ work: () -> T) -> T {
        if Thread.isMainThread { return work() }
        return DispatchQueue.main.sync(execute: work)
    }

    /// Validates a `DrawPermit`'s bound lease immediately before `DrawExecutor`
    /// posts events. Returns true only when the lease still matches epoch, owner,
    /// process start time, and window.
    func validateDrawPermitLease(
        epoch: UInt64,
        owner: String,
        pid: pid_t,
        windowID: Int,
        processStartNs: Int?
    ) -> Bool {
        runOnMain {
            guard let live = leases.activeHandles().first(where: { $0.epoch == epoch }),
                  live.workerID == owner else {
                return false
            }
            if let processStartNs, processStartNs > 0,
               let bound = live.requirement.targets.first(where: { $0.app.pid == pid }),
               bound.app.processStartNs != processStartNs {
                return false
            }
            guard let worker = activeWorkers().first(where: { $0.workerID == owner }) else { return false }
            if !isSingleWorker && worker.paused { return false }
            return worker.validateLeaseBeforeInput(live) == nil
        }
    }

    /// Acquires a foreground target+host lease for a standalone/scripted draw
    /// that did not arrive through a CLI hook.
    func acquireStandaloneDrawLease(pid: pid_t, windowID: Int) -> UInt64? {
        runOnMain {
            let startNs = isSingleWorker ? 0 : SceneReader.processLaunchTimeNs(pid: pid)
            let req = ActionLeaseClassifier.requirement(
                pid: pid, windowID: windowID, processStartNs: startNs, mode: .foreground
            )
            let holder = "draw-standalone-\(UUID().uuidString.lowercased())"
            // With one worker the draw counts as its own, so it can never be refused here.
            let owner = isSingleWorker ? activeWorkers().first?.workerID : nil
            let result = leases.request(
                workerID: owner ?? "draw-service", holderID: holder,
                requirement: req, now: clock(), deadline: clock()
            )
            if case .granted(let handle, _, _) = result {
                return handle.epoch
            }
            return nil
        }
    }

    func releaseStandaloneDrawLease(epoch: UInt64, outcome: LeaseEndOutcome) {
        runOnMain {
            _ = leases.release(epoch: epoch, outcome: outcome, now: clock())
        }
    }
}

/// Knows from any thread whether a DeskAgent window has the keyboard. The tap asks
/// when the key arrives: a moment later Return may already have closed the panel.
final class OwnKeyFocusWatcher {
    private let lock = NSLock()
    private var focused = NSApp?.keyWindow != nil
    private var observers: [NSObjectProtocol] = []

    init() {
        let center = NotificationCenter.default
        observers = [
            center.addObserver(forName: NSWindow.didBecomeKeyNotification, object: nil, queue: nil) { [weak self] _ in
                self?.set(true)
            },
            center.addObserver(forName: NSWindow.didResignKeyNotification, object: nil, queue: nil) { [weak self] _ in
                self?.set(false)
            },
        ]
    }

    deinit {
        for observer in observers { NotificationCenter.default.removeObserver(observer) }
    }

    var isFocused: Bool {
        lock.lock(); defer { lock.unlock() }
        return focused
    }

    private func set(_ value: Bool) {
        lock.lock(); defer { lock.unlock() }
        focused = value
    }
}

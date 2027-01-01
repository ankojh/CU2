import AppKit
import Foundation

/// Errors returned when creating or registering a worker on `TaskCoordinator`.
enum TaskCoordinatorError: Error, Equatable, LocalizedError {
    case workerLimitReached(limit: Int)
    case shuttingDown

    var errorDescription: String? {
        switch self {
        case .workerLimitReached(let limit):
            let noun = limit == 1 ? "task" : "tasks"
            return "Only \(limit) \(noun) can run at a time until multiple driver sessions are proven."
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
    /// One shared panel click-through / placement-hold counter across workers (CU-21).
    let panelReservations = PanelShieldReservations()
    /// Monotonic clock passed into `ActionLeases` (which holds no clock of its own).
    var clock: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }

    /// Maximum concurrent workers allowed on this coordinator.
    /// Always 1 unless constructed with `maxWorkers > 1` AND `driverSessionsProven: true`,
    /// in which case it is capped at 2.
    let maxWorkers: Int
    let driverSessionsProven: Bool

    var isSingleWorker: Bool { maxWorkers <= 1 }

    private final class WeakWorker {
        weak var agent: PromptAgent?
        init(_ agent: PromptAgent) { self.agent = agent }
    }

    private var workers: [WeakWorker] = []
    private var nextWorkerSequence: UInt64 = 0
    private var nextSessionSequence: UInt64 = 0

    /// The single worker that the prompt panel, keyboard, mouse shield and live
    /// speech driver talk to. Defaults to the first registered worker.
    private(set) weak var focusedWorker: PromptAgent?
    /// There is one panel. Every worker must know when it has the keyboard and
    /// let clicks through it, also a worker the panel does not talk to.
    weak var panelKeyboard: PanelKeyboardState?
    weak var panelShield: PanelMouseShield?

    /// Shared owner-speaking state so speech directed at the focused worker
    /// still holds risky steps on every other worker without bumping their
    /// speech generation.
    private(set) var ownerIsSpeaking = false
    private(set) var ownerLastWordsChangedAt: TimeInterval?

    /// Driver daemon lifecycle (shared across all workers in this process).
    private(set) var driverReady = true
    private(set) var driverResetActive = false
    private(set) var driverResetGeneration = 0
    private(set) var shuttingDown = false
    private var driverStoppedForShutdown = false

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
    init(maxWorkers: Int = 1, driverSessionsProven: Bool = false) {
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
    }

    deinit {
        removeEnvironmentObservers()
        discardSpare()
    }

    // MARK: - Worker registry and identity

    func allocateIdentity() -> TaskWorkerIdentity {
        nextWorkerSequence += 1
        let seq = nextWorkerSequence
        let workerID = "w-\(seq)-\(UUID().uuidString.lowercased())"
        if seq == 1 {
            return TaskWorkerIdentity(
                workerID: workerID,
                usesDefaultDriverSession: true,
                initialDriverSessionID: nil
            )
        }
        return TaskWorkerIdentity(
            workerID: workerID,
            usesDefaultDriverSession: false,
            initialDriverSessionID: allocateDriverSessionLabel()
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
        if focusedWorker == nil {
            focusedWorker = worker
        }
    }

    /// Creates and registers a new worker if the coordinator limit allows.
    /// Refuses before allocating a worker or gates when the limit is reached.
    func createWorker(runLog: RunLog? = nil, gates: [ActionGate]? = nil) throws -> PromptAgent {
        pruneDeadWorkers()
        guard !shuttingDown else {
            throw TaskCoordinatorError.shuttingDown
        }
        guard activeWorkers().count < maxWorkers else {
            throw TaskCoordinatorError.workerLimitReached(limit: maxWorkers)
        }
        let identity = allocateIdentity()
        let log = runLog ?? RunLog(
            stateFileSuffix: identity.usesDefaultDriverSession ? nil : identity.workerID,
            workerID: identity.usesDefaultDriverSession ? nil : identity.workerID
        )
        let worker = PromptAgent(
            coordinator: self,
            identity: identity,
            runLog: log,
            gates: gates
        )
        attachInitializedWorker(worker)
        return worker
    }

    func unregister(_ worker: PromptAgent) {
        leases.revokeWorker(worker.workerID, outcome: .workerDropped, now: clock())
        workers.removeAll { $0.agent == nil || $0.agent === worker }
        // Called from the worker's deinit, when a weak reference to it is already nil.
        if focusedWorker == nil || focusedWorker === worker {
            focus(workers.compactMap { $0.agent }.first)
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
        guard workers.contains(where: { $0.agent === worker }) else { return false }
        focus(worker)
        return true
    }

    /// Only the focused worker can report that the owner stopped speaking, so the
    /// shared state must follow the focus or it would hold every worker for ever.
    private func focus(_ worker: PromptAgent?) {
        focusedWorker = worker
        ownerIsSpeaking = worker?.speakingGate.isSpeaking ?? false
        ownerLastWordsChangedAt = worker?.speakingGate.lastWordsChangedAt
    }

    func setOwnerSpeaking(_ speaking: Bool, from worker: PromptAgent) {
        guard focusedWorker === worker else { return }
        ownerIsSpeaking = speaking
    }

    func noteOwnerWordsChanged(at time: TimeInterval, from worker: PromptAgent) {
        guard focusedWorker === worker else { return }
        ownerLastWordsChangedAt = time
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

    /// Stops and restarts the shared driver daemon once. Concurrent requests
    /// while a reset is already in progress coalesce into the running reset.
    func requestDriverReset(from requester: PromptAgent?) {
        guard !shuttingDown else { return }
        if driverResetActive { return }
        driverReady = false
        driverResetActive = true
        driverResetGeneration += 1
        let generation = driverResetGeneration

        for worker in activeWorkers() {
            worker.driverResetDidStart(initiatedBy: requester)
        }

        let driver = Self.driverPath
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let stop = Process()
            stop.executableURL = URL(fileURLWithPath: driver)
            stop.arguments = ["stop"]
            stop.standardInput = FileHandle.nullDevice
            stop.standardOutput = FileHandle.nullDevice
            stop.standardError = FileHandle.nullDevice
            if (try? stop.run()) != nil { stop.waitUntilExit() }

            let serve = Process()
            serve.executableURL = URL(fileURLWithPath: driver)
            serve.arguments = ["serve"]
            serve.standardInput = FileHandle.nullDevice
            serve.standardOutput = FileHandle.nullDevice
            serve.standardError = FileHandle.nullDevice
            try? serve.run()

            let deadline = Date().addingTimeInterval(10.0)
            var ready = false
            while Date() < deadline {
                let status = Process()
                status.executableURL = URL(fileURLWithPath: driver)
                status.arguments = ["status"]
                status.standardInput = FileHandle.nullDevice
                status.standardOutput = FileHandle.nullDevice
                status.standardError = FileHandle.nullDevice
                if (try? status.run()) != nil {
                    status.waitUntilExit()
                    if status.terminationStatus == 0 {
                        ready = true
                        break
                    }
                }
                Thread.sleep(forTimeInterval: 0.04)
            }
            DispatchQueue.main.async {
                guard let self, self.driverResetGeneration == generation else { return }
                self.driverResetActive = false
                if ready && !self.shuttingDown {
                    self.driverBecameReady()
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

    static func runStopDriverSynchronously() {
        let child = Process()
        child.executableURL = URL(fileURLWithPath: driverPath)
        child.arguments = ["stop"]
        child.standardInput = FileHandle.nullDevice
        child.standardOutput = FileHandle.nullDevice
        child.standardError = FileHandle.nullDevice
        if (try? child.run()) != nil { child.waitUntilExit() }
    }

    // MARK: - Global Stop and shutdown

    /// Revokes every worker synchronously in one main-thread pass BEFORE any
    /// driver stop or process wait, then resets the driver at most once and
    /// finishes each worker's stop handling.
    func stopAll(reason: String = "Stopped.") {
        let targets = activeWorkers()
        // Phase 1: synchronous revocation across all workers.
        let stops = targets.map { $0.revokeForOwnerStop(reason: reason) }
        leases.revokeAll(outcome: .stopped, now: clock())
        ownerIsSpeaking = false
        // Phase 2: at most one driver reset, then per-worker follow-up.
        if stops.contains(where: { $0.acting }) && !shuttingDown {
            requestDriverReset(from: nil)
        }
        for stop in stops {
            stop.worker.finishStop(stop, reason: reason, ownerStop: true)
        }
    }

    /// Shuts down all registered workers, discards the spare pool, removes
    /// shared observers, and stops the driver daemon at most once if any worker
    /// was running an acting tool.
    func shutdown() {
        shuttingDown = true
        removeEnvironmentObservers()
        discardSpare()
        let targets = activeWorkers()
        var anyActing = false
        for worker in targets {
            if worker.shutdownForCoordinator() {
                anyActing = true
            }
        }
        leases.revokeAll(outcome: .stopped, now: clock())
        workers.removeAll()
        focusedWorker = nil
        ownerIsSpeaking = false
        ownerLastWordsChangedAt = nil
        guard anyActing, !driverStoppedForShutdown else { return }
        driverStoppedForShutdown = true
        Self.runStopDriverSynchronously()
    }

    func workerDidShutdown(_ worker: PromptAgent, wasRunning: Bool, wasActing: Bool) {
        unregister(worker)
        let remaining = activeWorkers().filter { !$0.isShuttingDown }
        if remaining.isEmpty {
            shuttingDown = true
            removeEnvironmentObservers()
            discardSpare()
            guard wasRunning && wasActing && !driverStoppedForShutdown else { return }
            driverStoppedForShutdown = true
            Self.runStopDriverSynchronously()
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

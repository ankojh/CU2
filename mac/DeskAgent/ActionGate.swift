import Foundation

/// What a gate may know about the action it is asked about.
struct ActionState {
    /// The turn this action belongs to was stopped; nothing from it may run.
    let stopped: Bool
    /// The CLI's id for this tool call, when it has one.
    let toolUseID: String?
    /// Monotonic time at which the check started.
    let startedAt: TimeInterval
}

/// A gate's answer for one action.
enum GateDecision {
    /// Run the action with the arguments it was given.
    case allow
    /// Run the action with these arguments instead.
    case allowWithChanges([String: Any])
    /// Ask again after this many seconds; the state may have changed by then.
    case wait(TimeInterval)
    /// Do not run the action, and tell the model why.
    case deny(String)
    /// Do not run the action; tell the model why, and attach a short fixed
    /// reason code for the run log (never free text).
    case denyWithCode(String, code: String)
}

/// Checks every action before the CLI runs it. Called on the main thread.
///
/// A gate may answer later from the main thread (for example after asking the
/// driver to bring a window forward). If it throws, never answers, or takes
/// longer than `ActionGateRunner.limit`, the action is denied.
protocol ActionGate: AnyObject {
    func check(tool: String, arguments: [String: Any], state: ActionState,
               completion: @escaping (GateDecision) -> Void) throws
}

/// Allows every action. Used until real gates are added.
final class PassThroughGate: ActionGate {
    func check(tool: String, arguments: [String: Any], state: ActionState,
               completion: @escaping (GateDecision) -> Void) {
        completion(.allow)
    }
}

/// The final answer of a chain of gates.
struct GateResult {
    let allowed: Bool
    /// The arguments to run with: the last gate's changes, or the original ones.
    let arguments: [String: Any]
    /// Why the action was denied, in plain words for the model.
    let reason: String?
    /// A short fixed code for the run log when denied (never free text).
    let code: String
}

/// Runs the gates in order for one action and enforces the time limit.
///
/// Main-thread only. Every wait, every slow gate and the whole chain share one
/// deadline (`limit`), which must stay below `ClaudeSession.hookTimeout`: if
/// DeskAgent never answers a hook at all, the CLI itself refuses the action
/// when its hook timeout passes, and if it answers late the runner has already
/// denied it. `cancelAll` ends every pending check at once with a deny, so
/// Stop takes effect before any reply from the CLI.
final class ActionGateRunner {
    /// The longest one whole check (all gates and their waits) may take, in
    /// seconds. Below `ClaudeSession.hookTimeout` (10 s).
    static let limit: TimeInterval = 7.0
    /// Shortest pause a `wait` can ask for, so a gate returning `wait(0)`
    /// cannot spin the main thread.
    static let minimumWait: TimeInterval = 0.01
    /// Plain reason used when a check runs past its limit.
    static let timeoutReason = "The safety check took too long, so the action was not run."
    /// Plain reason used when a gate throws.
    static let failedReason = "The safety check failed, so the action was not run."

    /// The limit in force. Production uses `ActionGateRunner.limit`; tests may
    /// shorten it through `PromptAgent.gateLimit`.
    var maxDuration: TimeInterval = ActionGateRunner.limit

    private struct Check {
        let tool: String
        let gates: [ActionGate]
        let state: () -> ActionState
        let startedAt: TimeInterval
        let deadline: TimeInterval
        let onWait: ((TimeInterval) -> Void)?
        let completion: (GateResult) -> Void
        var arguments: [String: Any]
        var gateIndex: Int
        var generation: Int
        var timeoutItem: DispatchWorkItem?
        var waitItem: DispatchWorkItem?
    }

    private var checks: [Int: Check] = [:]
    private var nextID = 0
    private let now: () -> TimeInterval

    init(now: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }) {
        self.now = now
    }

    /// Number of checks still waiting for an answer.
    var activeCount: Int { checks.count }

    /// Asks each gate in turn. `state` is read fresh before every gate call and
    /// after every wait. `onWait` reports each wait the moment it starts.
    /// `limit` overrides `maxDuration` for this check (for example the time
    /// left after waiting for the driver to be ready).
    func run(gates: [ActionGate], tool: String, arguments: [String: Any],
             state: @escaping () -> ActionState,
             onWait: ((TimeInterval) -> Void)? = nil,
             limit: TimeInterval? = nil,
             completion: @escaping (GateResult) -> Void) {
        nextID += 1
        let id = nextID
        let startedAt = now()
        let duration = max(0, min(limit ?? maxDuration, maxDuration))
        let deadline = startedAt + duration
        let timeoutItem = DispatchWorkItem { [weak self] in
            self?.finish(id: id, result: GateResult(
                allowed: false, arguments: arguments, reason: Self.timeoutReason, code: "timeout"))
        }
        checks[id] = Check(
            tool: tool, gates: gates, state: state, startedAt: startedAt, deadline: deadline,
            onWait: onWait, completion: completion, arguments: arguments, gateIndex: 0,
            generation: 0, timeoutItem: timeoutItem, waitItem: nil)
        DispatchQueue.main.asyncAfter(deadline: .now() + duration, execute: timeoutItem)
        advance(id: id)
    }

    /// Denies every pending check right now with `reason`.
    func cancelAll(reason: String) {
        for id in Array(checks.keys) {
            guard let check = checks[id] else { continue }
            finish(id: id, result: GateResult(allowed: false, arguments: check.arguments, reason: reason, code: "stopped"))
        }
    }

    private func advance(id: Int) {
        guard var check = checks[id] else { return }
        if now() >= check.deadline {
            finish(id: id, result: GateResult(allowed: false, arguments: check.arguments, reason: Self.timeoutReason, code: "timeout"))
            return
        }
        guard check.gateIndex < check.gates.count else {
            finish(id: id, result: GateResult(allowed: true, arguments: check.arguments, reason: nil, code: "allowed"))
            return
        }
        check.generation += 1
        let generation = check.generation
        let gate = check.gates[check.gateIndex]
        let tool = check.tool
        let arguments = check.arguments
        let state = check.state()
        checks[id] = check
        do {
            try gate.check(tool: tool, arguments: arguments, state: state) { [weak self] decision in
                self?.decide(id: id, generation: generation, decision: decision)
            }
        } catch {
            finish(id: id, result: GateResult(allowed: false, arguments: arguments, reason: Self.failedReason, code: "gate_error"))
        }
    }

    private func decide(id: Int, generation: Int, decision: GateDecision) {
        guard var check = checks[id], check.generation == generation else { return }
        switch decision {
        case .allow:
            check.gateIndex += 1
            checks[id] = check
            advance(id: id)
        case .allowWithChanges(let changed):
            check.arguments = changed
            check.gateIndex += 1
            checks[id] = check
            advance(id: id)
        case .deny(let reason):
            let text = reason.trimmingCharacters(in: .whitespacesAndNewlines)
            finish(id: id, result: GateResult(
                allowed: false, arguments: check.arguments,
                reason: text.isEmpty ? "The action was not allowed." : text, code: "denied"))
        case .denyWithCode(let reason, let code):
            let text = reason.trimmingCharacters(in: .whitespacesAndNewlines)
            finish(id: id, result: GateResult(
                allowed: false, arguments: check.arguments,
                reason: text.isEmpty ? "The action was not allowed." : text, code: code))
        case .wait(let seconds):
            let remaining = check.deadline - now()
            if remaining <= 0 {
                finish(id: id, result: GateResult(allowed: false, arguments: check.arguments, reason: Self.timeoutReason, code: "timeout"))
                return
            }
            let delay = min(max(seconds, Self.minimumWait), remaining)
            check.onWait?(delay)
            // Invalidate the completion of the call that asked to wait.
            check.generation += 1
            let item = DispatchWorkItem { [weak self] in self?.advance(id: id) }
            check.waitItem?.cancel()
            check.waitItem = item
            checks[id] = check
            DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: item)
        }
    }

    private func finish(id: Int, result: GateResult) {
        guard let check = checks.removeValue(forKey: id) else { return }
        check.timeoutItem?.cancel()
        check.waitItem?.cancel()
        check.completion(result)
    }
}

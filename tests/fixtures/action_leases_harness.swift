import Foundation

// Standalone test harness for mac/DeskAgent/ActionLeases.swift.
// Exercises deterministic lease semantics, classification rules, and a fixed-seed
// randomized interleaving suite with invariants checked after every step.

private struct SplitMix64 {
    var state: UInt64

    mutating func next() -> UInt64 {
        state &+= 0x9E37_79B9_7F4A_7C15
        var z = state
        z = (z ^ (z >> 30)) &* 0xBF58_476D_1CE4_E5B9
        z = (z ^ (z >> 27)) &* 0x94D0_49BB_1331_11EB
        return z ^ (z >> 31)
    }

    mutating func int(in range: Range<Int>) -> Int {
        let span = UInt64(range.upperBound - range.lowerBound)
        return range.lowerBound + Int(next() % span)
    }

    mutating func bool() -> Bool {
        (next() & 1) == 1
    }
}

private var failures: [String] = []
private var passedCount = 0

private func check(_ condition: @autoclosure () -> Bool, _ message: String) {
    if condition() {
        passedCount += 1
    } else {
        failures.append(message)
    }
}

private func appReq(_ pid: pid_t, start: Int = 100, window: Int? = nil, name: String? = nil, host: Bool = true) -> LeaseRequirement {
    let spec = LeaseTargetSpec(
        app: LeaseAppKey(pid: pid, processStartNs: start),
        windowID: window,
        documentRevision: nil,
        displayName: name
    )
    return LeaseRequirement(
        needsHost: host,
        targets: [spec],
        conflictsWithAll: false,
        kind: host ? .targetAndHost : .target,
        displayLabel: name
    )
}

private func multiAppReq(_ specs: [(pid_t, Int, String?)], host: Bool = false) -> LeaseRequirement {
    let targets = specs.map {
        LeaseTargetSpec(app: LeaseAppKey(pid: $0.0, processStartNs: $0.1), displayName: $0.2)
    }
    return LeaseRequirement(
        needsHost: host,
        targets: targets,
        conflictsWithAll: false,
        kind: host ? .targetAndHost : .target,
        displayLabel: specs.compactMap(\.2).first
    )
}

private func assertInvariants(_ leases: ActionLeases, seenEpochs: inout Set<UInt64>, context: String) -> Bool {
    let active = leases.activeHandles()
    // 1. Unique, strictly positive epochs, never reused across distinct active grants.
    for h in active {
        if h.epoch == 0 {
            failures.append("\(context): zero epoch")
            return false
        }
    }
    // 2. Never two different workers holding the same app, host, or conflictsWithAll.
    for i in 0..<active.count {
        for j in (i + 1)..<active.count {
            let a = active[i]
            let b = active[j]
            if a.workerID == b.workerID { continue }
            if ActionLeases.conflicts(a.requirement, b.requirement) {
                failures.append("\(context): conflicting active leases \(a.workerID) (e=\(a.epoch)) vs \(b.workerID) (e=\(b.epoch))")
                return false
            }
        }
    }
    // 3. No waiting request that could legally run right now.
    if leases.hasRunnableWaiter() {
        failures.append("\(context): runnable waiter stuck in queue")
        return false
    }
    for h in active {
        seenEpochs.insert(h.epoch)
    }
    return true
}

private func runDeterministicTests() {
    // 1. Reversed acquisition order (all-or-none, no deadlock).
    do {
        let leases = ActionLeases()
        var granted: [String: ActionLeaseHandle] = [:]
        leases.onWaitOutcome = { holder, _, outcome in
            if case .granted(let h, _) = outcome { granted[holder] = h }
        }
        let ab = multiAppReq([(100, 1, "AppA"), (200, 1, "AppB")], host: false)
        let ba = multiAppReq([(200, 1, "AppB"), (100, 1, "AppA")], host: false)
        guard case .granted(let hA, _, _) = leases.request(workerID: "A", holderID: "a1", requirement: ab, now: 0, deadline: 10) else {
            failures.append("reversed_order: A should acquire"); return
        }
        guard case .wait = leases.request(workerID: "B", holderID: "b1", requirement: ba, now: 0.1, deadline: 10) else {
            failures.append("reversed_order: B should wait"); return
        }
        leases.release(epoch: hA.epoch, outcome: .normal, now: 0.5)
        check(granted["b1"] != nil, "reversed_order: B granted immediately after A releases")
        check(leases.activeCount == 1 && leases.waiterCount == 0, "reversed_order: clean state after grant")
        leases.release(epoch: granted["b1"]!.epoch, outcome: .normal, now: 1.0)
        check(leases.activeCount == 0, "reversed_order: nothing left")
    }

    // 2. Fairness: C cannot jump ahead of B when C conflicts with B.
    do {
        let leases = ActionLeases()
        var events: [String] = []
        leases.onWaitOutcome = { holder, _, outcome in
            if case .granted = outcome { events.append(holder) }
        }
        guard case .granted(let hA, _, _) = leases.request(workerID: "A", holderID: "a1", requirement: appReq(100, name: "TextEdit"), now: 0, deadline: 10) else {
            failures.append("fairness: A should acquire"); return
        }
        guard case .wait = leases.request(workerID: "B", holderID: "b1", requirement: appReq(100, name: "TextEdit"), now: 0.1, deadline: 10) else {
            failures.append("fairness: B should wait"); return
        }
        guard case .wait = leases.request(workerID: "C", holderID: "c1", requirement: appReq(200, name: "Notes"), now: 0.2, deadline: 10) else {
            failures.append("fairness: C should wait on host"); return
        }
        leases.release(epoch: hA.epoch, outcome: .normal, now: 0.5)
        check(events == ["b1"], "fairness: B granted before C, got \(events)")
        let bHandle = leases.activeHandles().first!
        check(bHandle.workerID == "B", "fairness: B owns host")
        leases.release(epoch: bHandle.epoch, outcome: .normal, now: 0.6)
        check(events == ["b1", "c1"], "fairness: C granted after B, got \(events)")
    }

    // 3. Passing without conflict (target-only mode reserved for CU-23).
    do {
        let leases = ActionLeases()
        guard case .granted = leases.request(workerID: "A", holderID: "a1", requirement: appReq(100, host: false), now: 0, deadline: 10) else {
            failures.append("passing: A should acquire"); return
        }
        guard case .wait = leases.request(workerID: "B", holderID: "b1", requirement: appReq(100, host: false), now: 0.1, deadline: 10) else {
            failures.append("passing: B should wait"); return
        }
        let cRes = leases.request(workerID: "C", holderID: "c1", requirement: appReq(200, host: false), now: 0.2, deadline: 10)
        if case .granted = cRes {
            check(true, "passing: C passed B")
        } else {
            failures.append("passing: C should pass B without conflict")
        }
    }

    // 4. Cancelling while waiting unblocks later waiter.
    do {
        let leases = ActionLeases()
        var granted: [String] = []
        leases.onWaitOutcome = { holder, _, outcome in
            if case .granted = outcome { granted.append(holder) }
        }
        guard case .granted(let hA, _, _) = leases.request(workerID: "A", holderID: "a1", requirement: appReq(100, host: true), now: 0, deadline: 10) else {
            failures.append("cancel: A should acquire"); return
        }
        _ = leases.request(workerID: "B", holderID: "b1", requirement: appReq(100, host: true), now: 0.1, deadline: 10)
        _ = leases.request(workerID: "C", holderID: "c1", requirement: appReq(200, host: true), now: 0.2, deadline: 10)
        check(leases.cancelWaiter(holderID: "b1", now: 0.3), "cancel: B removed")
        leases.release(epoch: hA.epoch, outcome: .normal, now: 0.4)
        check(granted == ["c1"], "cancel: C granted after B cancelled and A released")
    }

    // 5. Releasing twice and old epoch.
    do {
        let leases = ActionLeases()
        guard case .granted(let h1, _, _) = leases.request(workerID: "A", holderID: "a1", requirement: appReq(100), now: 0, deadline: 10) else {
            failures.append("double_release: A should acquire"); return
        }
        check(leases.release(epoch: h1.epoch, outcome: .normal, now: 0.1) == true, "double_release: first true")
        check(leases.release(epoch: h1.epoch, outcome: .normal, now: 0.2) == false, "double_release: second false")
        guard case .granted(let h2, _, _) = leases.request(workerID: "B", holderID: "b1", requirement: appReq(100), now: 0.3, deadline: 10) else {
            failures.append("old_epoch: B should acquire"); return
        }
        check(h2.epoch > h1.epoch, "old_epoch: epoch never reused")
        check(leases.release(epoch: h1.epoch, outcome: .stopped, now: 0.4) == false, "old_epoch: old release is no-op")
        check(leases.activeCount == 1 && leases.activeHandles().first?.epoch == h2.epoch, "old_epoch: B unaffected")
        check(leases.validate(h1, expectedWorkerID: "A", now: 0.5) == .staleEpoch, "old_epoch: validate rejects old epoch")
    }

    // 6. PID reuse (same pid, different start time).
    do {
        let leases = ActionLeases()
        let oldApp = appReq(500, start: 1000, window: 1, name: "Old", host: false)
        let newApp = appReq(500, start: 2000, window: 1, name: "New", host: false)
        guard case .granted(let hOld, _, _) = leases.request(workerID: "A", holderID: "a1", requirement: oldApp, now: 0, deadline: 10) else {
            failures.append("pid_reuse: old should acquire"); return
        }
        let fail = leases.validate(hOld, expectedWorkerID: "A", now: 0.1, processStartNs: { _ in 2000 })
        check(fail == .appQuit, "pid_reuse: validate detects changed start time")
        check(leases.activeCount == 0, "pid_reuse: old lease revoked")
        guard case .granted(let hNew, _, _) = leases.request(workerID: "B", holderID: "b1", requirement: newApp, now: 0.2, deadline: 10) else {
            failures.append("pid_reuse: new process should acquire without dirty block"); return
        }
        check(hNew.epoch > hOld.epoch, "pid_reuse: fresh epoch")
    }

    // 7. Worker goes away + unknown outcome requires fresh look (even if B read before A ended!).
    do {
        let leases = ActionLeases()
        var bOutcome: LeaseWaitOutcome?
        leases.onWaitOutcome = { holder, _, out in
            if holder == "b1" { bOutcome = out }
        }
        guard case .granted = leases.request(workerID: "A", holderID: "a1", requirement: appReq(100, start: 55, name: "TextEdit"), now: 0, deadline: 10) else {
            failures.append("worker_drop: A should acquire"); return
        }
        // B reads BEFORE A crashes -> must NOT satisfy the post-crash fresh-look requirement!
        leases.noteFreshLook(workerID: "B", app: LeaseAppKey(pid: 100, processStartNs: 55))
        _ = leases.request(workerID: "B", holderID: "b1", requirement: appReq(100, start: 55, name: "TextEdit"), now: 0.1, deadline: 10)
        leases.revokeWorker("A", outcome: .workerDropped, now: 0.2)
        if case .needsFreshLook(let reason, let code)? = bOutcome {
            check(code == "lease_needs_look", "worker_drop: code lease_needs_look")
            check(reason.contains("TextEdit"), "worker_drop: names busy app")
        } else {
            failures.append("worker_drop: B should require fresh look, got \(String(describing: bOutcome))")
        }
        // After a fresh read, B succeeds.
        leases.noteFreshLook(workerID: "B", app: LeaseAppKey(pid: 100, processStartNs: 55))
        guard case .granted = leases.request(workerID: "B", holderID: "b2", requirement: appReq(100, start: 55, name: "TextEdit"), now: 0.3, deadline: 10) else {
            failures.append("worker_drop: B should acquire after fresh look"); return
        }
    }

    // 8. Safety hold time limit.
    do {
        let leases = ActionLeases(maxHoldDuration: 5.0)
        var revocations: [LeaseRevocation] = []
        leases.onRevoked = { revocations.append($0) }
        guard case .granted(let hA, _, _) = leases.request(workerID: "A", holderID: "a1", requirement: appReq(100, name: "DrawApp"), now: 1.0, deadline: 10) else {
            failures.append("timeout: A should acquire"); return
        }
        check(leases.expireStale(now: 5.9) == 0, "timeout: not expired before limit")
        check(leases.expireStale(now: 6.0) == 1, "timeout: expired at limit")
        check(revocations.first?.epoch == hA.epoch && revocations.first?.outcome == .timedOut, "timeout: revocation outcome")
        check(leases.activeCount == 0, "timeout: active empty")
    }

    // 9. Same worker parallel calls share lease; releasing first keeps second alive.
    do {
        let leases = ActionLeases()
        guard case .granted(let h1, let s1, _) = leases.request(workerID: "A", holderID: "t1", requirement: appReq(100), now: 0, deadline: 10) else {
            failures.append("share: t1 should acquire"); return
        }
        guard case .granted(let h2, let s2, _) = leases.request(workerID: "A", holderID: "t2", requirement: appReq(100), now: 0.1, deadline: 10) else {
            failures.append("share: t2 should share"); return
        }
        check(!s1 && s2, "share: t1 acquired, t2 shared")
        check(h2.epoch > h1.epoch, "share: distinct monotonic epochs")
        leases.release(epoch: h1.epoch, outcome: .normal, now: 0.2)
        check(leases.activeCount == 1 && leases.validate(h2, expectedWorkerID: "A", now: 0.3) == nil, "share: t2 still valid")
        let bRes = leases.request(workerID: "B", holderID: "b1", requirement: appReq(100), now: 0.3, deadline: 10)
        if case .wait = bRes { check(true, "share: B still blocked while t2 holds") }
        else { failures.append("share: B must wait while t2 holds") }
    }

    // 10. Deadlock guard: worker holding A cannot wait for B held by another worker.
    do {
        let leases = ActionLeases()
        _ = leases.request(workerID: "A", holderID: "a1", requirement: appReq(100, host: false), now: 0, deadline: 10)
        _ = leases.request(workerID: "B", holderID: "b1", requirement: appReq(200, host: false), now: 0, deadline: 10)
        let upgrade = leases.request(workerID: "A", holderID: "a2", requirement: appReq(200, host: false), now: 0.1, deadline: 10)
        if case .denied(_, let code, _) = upgrade {
            check(code == "lease_busy", "deadlock_guard: denied instead of waiting while holding")
        } else {
            failures.append("deadlock_guard: expected denied, got \(upgrade)")
        }
    }

    // 11. Classifier table checks.
    do {
        let lookup = ActionLeaseClassifier.TargetLookup(
            processStartNs: { Int($0) * 10 },
            displayNameForPid: { "App\($0)" },
            snapshotTarget: { $0 == "s1:1" ? (100, 101) : nil },
            browserTarget: { $0 == "tab-1" ? (200, 201) : nil },
            runningAppPid: { $0 == "Notes" ? (300, "Notes") : nil },
            documentRevision: nil
        )
        check(!ActionLeaseClassifier.requirement(tool: "get_window_state", arguments: [:], lookup: lookup).requiresLease, "cls: read")
        check(!ActionLeaseClassifier.requirement(tool: "browser_dialog", arguments: ["action": "inspect"], lookup: lookup).requiresLease, "cls: dialog inspect read")
        let clickFg = ActionLeaseClassifier.requirement(tool: "click", arguments: ["element_token": "s1:1"], mode: .foreground, lookup: lookup)
        check(clickFg.needsHost && clickFg.targets.first?.app == LeaseAppKey(pid: 100, processStartNs: 1000), "cls: click fg")
        let clickBg = ActionLeaseClassifier.requirement(tool: "click", arguments: ["element_token": "s1:1"], mode: .backgroundTargetOnly, lookup: lookup)
        check(!clickBg.needsHost && clickBg.kind == .target && clickBg.targets.first?.app == LeaseAppKey(pid: 100, processStartNs: 1000), "cls: click bg target-only")
        let launchUnknown = ActionLeaseClassifier.requirement(tool: "launch_app", arguments: ["bundle_id": "com.example.New"], lookup: lookup)
        check(launchUnknown.needsHost && launchUnknown.targets.isEmpty && !launchUnknown.conflictsWithAll, "cls: launch unknown host-only")
        let unknownTool = ActionLeaseClassifier.requirement(tool: "mystery_tool", arguments: [:], lookup: lookup)
        check(unknownTool.conflictsWithAll && unknownTool.needsHost, "cls: unknown tool conflicts all")
        let readBatch = ActionLeaseClassifier.requirement(tool: "run_steps", arguments: ["steps": [["tool": "get_window_state", "args": ["pid": 100]]]], lookup: lookup)
        check(!readBatch.requiresLease, "cls: read batch")
        let actBatch = ActionLeaseClassifier.requirement(tool: "run_steps", arguments: ["steps": [["tool": "click", "args": ["pid": 100, "window_id": 101]], ["tool": "browser_click", "args": ["target_id": "tab-1"]]]], lookup: lookup)
        check(actBatch.needsHost && actBatch.targets.count == 2 && !actBatch.conflictsWithAll, "cls: multi-target batch")
        let unresolvedBatch = ActionLeaseClassifier.requirement(tool: "run_steps", arguments: ["steps": [["tool": "click", "args": ["pid": 100]], ["tool": "click", "args": ["element_token": "unknown:1"]]]], lookup: lookup)
        check(unresolvedBatch.conflictsWithAll && unresolvedBatch.targets.count == 1, "cls: unresolved batch")
        let busyMsg = ActionLeases.busyReason(for: "TextEdit")
        check(busyMsg == "Another task is using TextEdit. Look again before you try this.", "cls: plain busy reason")
    }
}

private func runRandomizedInterleavings(seed: UInt64, steps: Int) {
    var rng = SplitMix64(state: seed)
    let leases = ActionLeases(maxHoldDuration: 2.0)
    var seenEpochs = Set<UInt64>()
    var liveEpochHistory = Set<UInt64>()
    var waiterIDs: [String] = []
    var holderCounter: UInt64 = 0
    var now: TimeInterval = 0

    let apps: [(pid_t, Int, Int, String)] = [
        (100, 1, 10, "AppA"),
        (200, 1, 20, "AppB"),
        (300, 1, 30, "AppC"),
        (100, 2, 11, "AppA2"),
    ]
    let workers = ["A", "B"]

    leases.onWaitOutcome = { holderID, _, outcome in
        waiterIDs.removeAll { $0 == holderID }
        if case .granted(let h, _) = outcome {
            if liveEpochHistory.contains(h.epoch) {
                failures.append("seed \(seed): reused epoch \(h.epoch)")
            }
            liveEpochHistory.insert(h.epoch)
        }
    }

    for step in 0..<steps {
        now += Double(rng.int(in: 0..<4)) * 0.1
        let op = rng.int(in: 0..<100)
        if op < 38 {
            // Random acquire (single, multi, host, target-only, unknown, or read)
            let w = workers[rng.int(in: 0..<workers.count)]
            holderCounter += 1
            let holder = "h-\(holderCounter)"
            let shape = rng.int(in: 0..<6)
            let req: LeaseRequirement
            switch shape {
            case 0:
                req = .read
            case 1:
                let a = apps[rng.int(in: 0..<apps.count)]
                req = appReq(a.0, start: a.1, window: a.2, name: a.3, host: true)
            case 2:
                let a = apps[rng.int(in: 0..<apps.count)]
                req = appReq(a.0, start: a.1, window: a.2, name: a.3, host: false)
            case 3:
                let a = apps[rng.int(in: 0..<apps.count)]
                let b = apps[rng.int(in: 0..<apps.count)]
                req = multiAppReq([(a.0, a.1, a.3), (b.0, b.1, b.3)], host: rng.bool())
            case 4:
                req = .hostOnly(displayLabel: "Host")
            default:
                req = .unknownAll(displayLabel: "Unknown")
            }
            let deadline = now + Double(rng.int(in: 1..<6)) * 0.25
            let res = leases.request(workerID: w, holderID: holder, requirement: req, now: now, deadline: deadline)
            switch res {
            case .granted(let h, _, _):
                if liveEpochHistory.contains(h.epoch) {
                    failures.append("seed \(seed) step \(step): reused epoch \(h.epoch)")
                    return
                }
                liveEpochHistory.insert(h.epoch)
            case .wait:
                waiterIDs.append(holder)
            case .noLeaseNeeded, .denied, .needsFreshLook:
                break
            }
        } else if op < 60 {
            // Release a random active lease
            let active = leases.activeHandles()
            if !active.isEmpty {
                let target = active[rng.int(in: 0..<active.count)]
                let outcomes: [LeaseEndOutcome] = [.normal, .refused, .unknown]
                leases.release(epoch: target.epoch, outcome: outcomes[rng.int(in: 0..<outcomes.count)], now: now)
            }
        } else if op < 70 {
            // Stop or crash a worker
            let w = workers[rng.int(in: 0..<workers.count)]
            let outcomes: [LeaseEndOutcome] = [.stopped, .paused, .engineLost, .workerDropped]
            leases.revokeWorker(w, outcome: outcomes[rng.int(in: 0..<outcomes.count)], now: now)
        } else if op < 76 {
            // App quit
            let a = apps[rng.int(in: 0..<apps.count)]
            leases.revokeApp(LeaseAppKey(pid: a.0, processStartNs: a.1), outcome: .appQuit, now: now)
        } else if op < 82 {
            // Window closed
            let a = apps[rng.int(in: 0..<apps.count)]
            leases.revokeWindow(app: LeaseAppKey(pid: a.0, processStartNs: a.1), windowID: a.2, outcome: .windowClosed, now: now)
        } else if op < 88 {
            // Cancel random waiter
            if !waiterIDs.isEmpty {
                let holder = waiterIDs[rng.int(in: 0..<waiterIDs.count)]
                leases.cancelWaiter(holderID: holder, now: now)
            }
        } else if op < 94 {
            // Fresh look
            let w = workers[rng.int(in: 0..<workers.count)]
            if rng.bool() {
                let a = apps[rng.int(in: 0..<apps.count)]
                leases.noteFreshLook(workerID: w, app: LeaseAppKey(pid: a.0, processStartNs: a.1))
            } else {
                leases.noteFreshLookAll(workerID: w)
            }
        } else {
            // Timeout sweep
            leases.expireStale(now: now)
        }

        if !assertInvariants(leases, seenEpochs: &seenEpochs, context: "seed \(seed) step \(step)") {
            return
        }
    }

    // Drain everything and verify nothing is left.
    leases.revokeAll(outcome: .stopped, now: now + 100)
    check(leases.activeCount == 0 && leases.waiterCount == 0, "seed \(seed): nothing left after drain")
}

@main
struct ActionLeasesHarness {
    static func main() {
        runDeterministicTests()
        let seed: UInt64 = 0xC021_2026_1231_0001
        if failures.isEmpty {
            runRandomizedInterleavings(seed: seed, steps: 20_000)
        }
        let result: [String: Any] = [
            "ok": failures.isEmpty,
            "passed": passedCount,
            "seed": String(seed),
            "failures": failures,
        ]
        if let data = try? JSONSerialization.data(withJSONObject: result, options: [.sortedKeys]) {
            print(String(decoding: data, as: UTF8.self))
        }
        exit(failures.isEmpty ? 0 : 1)
    }
}

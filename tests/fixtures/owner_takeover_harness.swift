import CoreGraphics
import Foundation

// Standalone test harness for mac/DeskAgent/OwnerTakeover.swift.
// Exercises every routing rule, two tasks in one process, moved windows,
// DeskAgent own windows above targets, reused pids, browser worker labels,
// scroll throttling, fault recovery, secure input, and revision stamps.

private var failures: [String] = []
private var passedCount = 0

private func check(_ condition: @autoclosure () -> Bool, _ message: String) {
    if condition() {
        passedCount += 1
    } else {
        failures.append(message)
    }
}

private final class FakeEventSource: OwnerTakeoverEventSource {
    var onEvent: ((OwnerTakeoverEvent) -> Void)?
    var onFault: ((OwnerTakeoverSourceFault) -> Void)?
    var isRunning = false
    var listenAccess = true
    var secureInput = false
    var startResult = true
    var startCalls = 0
    var stopCalls = 0
    var retryCalls = 0

    func start() -> Bool {
        startCalls += 1
        guard listenAccess else {
            onFault?(.permissionLost)
            return false
        }
        isRunning = startResult
        if !startResult {
            onFault?(.tapCreateFailed)
        }
        return startResult
    }

    func stop() {
        stopCalls += 1
        isRunning = false
    }

    @discardableResult
    func retryEnableOnce() -> Bool {
        retryCalls += 1
        guard listenAccess else { return false }
        isRunning = true
        return true
    }

    func hasListenAccess() -> Bool { listenAccess }
    func isSecureEventInputEnabled() -> Bool { secureInput }
}

private func runRouterTests() {
    let selfPID: pid_t = 999
    let starts: [pid_t: Int] = [100: 1000, 200: 2000, 300: 3000, 400: 4000]
    let startFn: (pid_t) -> Int = { starts[$0] ?? 0 }
    let verifiedDrivers: Set<pid_t> = [777]

    let winA = OwnerTakeoverWindow(
        windowID: 101, pid: 100, layer: 0,
        bounds: CGRect(x: 0, y: 0, width: 500, height: 400),
        isOnScreen: true, displayName: "Notes"
    )
    let winA2 = OwnerTakeoverWindow(
        windowID: 102, pid: 100, layer: 0,
        bounds: CGRect(x: 520, y: 0, width: 500, height: 400),
        isOnScreen: true, displayName: "Notes"
    )
    let dialogA = OwnerTakeoverWindow(
        windowID: 103, pid: 100, layer: 0,
        bounds: CGRect(x: 200, y: 100, width: 300, height: 200),
        isOnScreen: true, displayName: "Notes"
    )
    let winB = OwnerTakeoverWindow(
        windowID: 201, pid: 200, layer: 0,
        bounds: CGRect(x: 600, y: 0, width: 500, height: 400),
        isOnScreen: true, displayName: "Safari"
    )
    let winOther = OwnerTakeoverWindow(
        windowID: 301, pid: 300, layer: 0,
        bounds: CGRect(x: 0, y: 500, width: 500, height: 300),
        isOnScreen: true, displayName: "Finder"
    )
    let ownPanel = OwnerTakeoverWindow(
        windowID: 9001, pid: selfPID, layer: 3,
        bounds: CGRect(x: 50, y: 50, width: 200, height: 100),
        isOnScreen: true, displayName: "DeskAgent"
    )

    let targetA = OwnerTakeoverTarget(workerID: "A", pid: 100, processStartNs: 1000, windowID: 101, displayName: "Notes")
    let targetB = OwnerTakeoverTarget(workerID: "B", pid: 200, processStartNs: 2000, windowID: 201, displayName: "Safari")
    let targetA2 = OwnerTakeoverTarget(workerID: "B", pid: 100, processStartNs: 1000, windowID: 102, displayName: "Notes")
    let browserTarget = OwnerTakeoverTarget(
        workerID: "search-1", pid: 400, processStartNs: 4000, windowID: nil,
        displayName: "Chromium", isBrowserWorker: true
    )

    // 1. Click hits A's window -> pause only A.
    let dClickA = OwnerTakeoverRouter.route(
        event: OwnerTakeoverEvent(kind: .click, location: CGPoint(x: 10, y: 10)),
        windows: [winA, winB, winOther], frontmostPID: 200,
        targets: [targetA, targetB], selfPID: selfPID,
        verifiedDriverPIDs: verifiedDrivers, processStartNs: startFn
    )
    check(
        dClickA == .pauseWorkers(
            workerIDs: ["A"], browserWorkerLabels: [], reason: .ownerWindowHit,
            window: OwnerTakeoverWindowKey(pid: 100, processStartNs: 1000, windowID: 101),
            appName: "Notes"
        ),
        "click in A pauses only A"
    )

    // 2. Scroll hits A's window -> pause only A.
    let dScrollA = OwnerTakeoverRouter.route(
        event: OwnerTakeoverEvent(kind: .scroll, location: CGPoint(x: 20, y: 20)),
        windows: [winA, winB], frontmostPID: 200,
        targets: [targetA, targetB], selfPID: selfPID,
        verifiedDriverPIDs: verifiedDrivers, processStartNs: startFn
    )
    check(
        dScrollA == .pauseWorkers(
            workerIDs: ["A"], browserWorkerLabels: [], reason: .ownerWindowHit,
            window: OwnerTakeoverWindowKey(pid: 100, processStartNs: 1000, windowID: 101),
            appName: "Notes"
        ),
        "scroll in A pauses only A"
    )

    // 3. Key goes to focused window (frontmost pid, layer 0).
    let overlayLayer3 = OwnerTakeoverWindow(
        windowID: 299, pid: 200, layer: 3,
        bounds: CGRect(x: 0, y: 0, width: 100, height: 100),
        isOnScreen: true, displayName: "Safari"
    )
    let dKeyB = OwnerTakeoverRouter.route(
        event: OwnerTakeoverEvent(kind: .key, location: CGPoint(x: 10, y: 10)),
        windows: [overlayLayer3, winA, winB], frontmostPID: 200,
        targets: [targetA, targetB], selfPID: selfPID,
        verifiedDriverPIDs: verifiedDrivers, processStartNs: startFn
    )
    check(
        dKeyB == .pauseWorkers(
            workerIDs: ["B"], browserWorkerLabels: [], reason: .ownerWindowHit,
            window: OwnerTakeoverWindowKey(pid: 200, processStartNs: 2000, windowID: 201),
            appName: "Safari"
        ),
        "key goes to frontmost pid layer-0 window"
    )

    // 4. Escape is ignored.
    let dEsc = OwnerTakeoverRouter.route(
        event: OwnerTakeoverEvent(kind: .key, isEscape: true),
        windows: nil, frontmostPID: nil,
        targets: [targetA, targetB], selfPID: selfPID,
        verifiedDriverPIDs: verifiedDrivers, processStartNs: startFn
    )
    check(dEsc == .ignore(reason: .ignoredEscape), "escape is ignored")

    // 5. Draw tag is ignored.
    let dDraw = OwnerTakeoverRouter.route(
        event: OwnerTakeoverEvent(kind: .click, location: CGPoint(x: 10, y: 10), sourcePID: 0, userData: OwnerTakeoverRouter.defaultDrawPointerTag),
        windows: [winA], frontmostPID: 100,
        targets: [targetA], selfPID: selfPID,
        verifiedDriverPIDs: verifiedDrivers, processStartNs: startFn
    )
    check(dDraw == .ignore(reason: .ignoredDrawTag), "draw tag is ignored")

    // 6. Verified pinned driver pid is ignored.
    let dDriver = OwnerTakeoverRouter.route(
        event: OwnerTakeoverEvent(kind: .click, location: CGPoint(x: 10, y: 10), sourcePID: 777),
        windows: [winA], frontmostPID: 100,
        targets: [targetA], selfPID: selfPID,
        verifiedDriverPIDs: verifiedDrivers, processStartNs: startFn
    )
    check(dDriver == .ignore(reason: .ignoredDriver), "verified driver event is ignored")

    // 7. Unknown source pid (uncertain origin) -> pause all.
    let dUncertain = OwnerTakeoverRouter.route(
        event: OwnerTakeoverEvent(kind: .click, location: CGPoint(x: 10, y: 10), sourcePID: 888),
        windows: [winA, winB], frontmostPID: 100,
        targets: [targetA, targetB], selfPID: selfPID,
        verifiedDriverPIDs: verifiedDrivers, processStartNs: startFn
    )
    check(dUncertain == .pauseAll(reason: .uncertainOrigin), "unknown source pid pauses all")

    // 8. DeskAgent own window above target -> ignored.
    let dOwnPanel = OwnerTakeoverRouter.route(
        event: OwnerTakeoverEvent(kind: .click, location: CGPoint(x: 60, y: 60)),
        windows: [ownPanel, winA, winB], frontmostPID: 100,
        targets: [targetA, targetB], selfPID: selfPID,
        verifiedDriverPIDs: verifiedDrivers, processStartNs: startFn
    )
    check(dOwnPanel == .ignore(reason: .ignoredOwnWindow), "own window above target is ignored")

    // 9. Windows that let clicks through, or may do so, never hide a target below.
    func click(_ x: CGFloat, _ y: CGFloat, _ windows: [OwnerTakeoverWindow], targets: [OwnerTakeoverTarget]) -> OwnerTakeoverDecision {
        OwnerTakeoverRouter.route(
            event: OwnerTakeoverEvent(kind: .click, location: CGPoint(x: x, y: y)),
            windows: windows, frontmostPID: 300, targets: targets,
            passThroughWindowIDs: [9002], selfPID: selfPID,
            verifiedDriverPIDs: verifiedDrivers, processStartNs: startFn
        )
    }
    func overlay(_ id: Int, pid: pid_t, layer: Int, alpha: Double = 1) -> OwnerTakeoverWindow {
        OwnerTakeoverWindow(
            windowID: id, pid: pid, layer: layer, bounds: CGRect(x: 0, y: 0, width: 1200, height: 900),
            alpha: alpha, displayName: "Overlay"
        )
    }
    let pointer = OwnerTakeoverWindow(
        windowID: 1, pid: 50, layer: Int(CGWindowLevelForKey(.cursorWindow)),
        bounds: CGRect(x: 0, y: 0, width: 32, height: 32), displayName: "Window Server"
    )
    let workerCursor = overlay(9002, pid: selfPID, layer: 25)
    let desktop = overlay(2, pid: 300, layer: -2_147_483_603)
    for (name, above) in [
        ("pointer", pointer), ("worker cursor", workerCursor),
        ("floating overlay", overlay(3, pid: 60, layer: 1000)),
        ("invisible window", overlay(4, pid: 60, layer: 0, alpha: 0)),
    ] {
        check(click(10, 10, [above, winA, desktop], targets: [targetA, targetB]) == dClickA, "\(name) above A pauses A")
    }
    check(
        click(10, 10, [pointer, overlay(3, pid: 60, layer: 1000), winOther, desktop], targets: [targetA])
            == .ignore(reason: .ignoredOtherProcess),
        "overlay above nobody's window ignored"
    )
    check(
        click(700, 700, [pointer, winA, desktop], targets: [targetA]) == .ignore(reason: .ignoredOtherProcess),
        "click on the desktop ignored"
    )
    let finderTask = OwnerTakeoverTarget(workerID: "A", pid: 300, processStartNs: 3000, windowID: 301)
    check(
        click(700, 10, [overlay(5, pid: 50, layer: 24), desktop], targets: [targetA])
            == .ignore(reason: .ignoredOtherProcess),
        "menu bar click ignored"
    )
    if case .pauseWorkers(let ids, _, let reason, _, _) = click(700, 700, [desktop], targets: [finderTask]) {
        check(ids == ["A"] && reason == .ownerProcessHit, "click on the desktop is a click in the Finder")
    } else {
        check(false, "click on the desktop is a click in the Finder")
    }
    if case .pauseWorkers(let ids, _, let reason, _, _) = click(700, 700, [overlay(6, pid: 100, layer: 101), winB], targets: [targetA, targetB]) {
        check(ids == ["A"] && reason == .ownerProcessHit, "open menu of A pauses A")
    } else {
        check(false, "open menu of A pauses A")
    }

    // 10. Key while DeskAgent is frontmost -> ignored.
    let dOwnKey = OwnerTakeoverRouter.route(
        event: OwnerTakeoverEvent(kind: .key),
        windows: [ownPanel, winA], frontmostPID: selfPID,
        targets: [targetA], selfPID: selfPID,
        verifiedDriverPIDs: verifiedDrivers, processStartNs: startFn
    )
    check(dOwnKey == .ignore(reason: .ignoredOwnWindow), "key in own app ignored")
    let dOwnPanelKey = OwnerTakeoverRouter.route(
        event: OwnerTakeoverEvent(kind: .key),
        windows: [ownPanel, winA], frontmostPID: 100, targets: [targetA],
        ownKeyFocus: true, selfPID: selfPID, processStartNs: startFn
    )
    check(dOwnPanelKey == .ignore(reason: .ignoredOwnWindow), "key in DeskAgent's panel above a frontmost target ignored")

    // 11. Nobody's process -> ignored.
    let dOtherClick = OwnerTakeoverRouter.route(
        event: OwnerTakeoverEvent(kind: .click, location: CGPoint(x: 50, y: 550)),
        windows: [winA, winB, winOther], frontmostPID: 300,
        targets: [targetA, targetB], selfPID: selfPID,
        verifiedDriverPIDs: verifiedDrivers, processStartNs: startFn
    )
    check(dOtherClick == .ignore(reason: .ignoredOtherProcess), "nobody's window click ignored")

    let dOtherKey = OwnerTakeoverRouter.route(
        event: OwnerTakeoverEvent(kind: .key),
        windows: [winA, winB], frontmostPID: 300,
        targets: [targetA, targetB], selfPID: selfPID,
        verifiedDriverPIDs: verifiedDrivers, processStartNs: startFn
    )
    check(dOtherKey == .ignore(reason: .ignoredOtherProcess), "key in nobody's process without layer-0 window ignored")

    // 12. Two tasks in one process: clicking A's window pauses only A.
    let dSameProcExact = OwnerTakeoverRouter.route(
        event: OwnerTakeoverEvent(kind: .click, location: CGPoint(x: 10, y: 10)),
        windows: [winA, winA2], frontmostPID: 100,
        targets: [targetA, targetA2], selfPID: selfPID,
        verifiedDriverPIDs: verifiedDrivers, processStartNs: startFn
    )
    check(
        dSameProcExact == .pauseWorkers(
            workerIDs: ["A"], browserWorkerLabels: [], reason: .ownerWindowHit,
            window: OwnerTakeoverWindowKey(pid: 100, processStartNs: 1000, windowID: 101),
            appName: "Notes"
        ),
        "two tasks in one process: exact hit pauses only A"
    )

    // 13. Two tasks in one process: dialog/new window pauses both A and B.
    let dSameProcDialog = OwnerTakeoverRouter.route(
        event: OwnerTakeoverEvent(kind: .click, location: CGPoint(x: 250, y: 150)),
        windows: [dialogA, winA, winA2], frontmostPID: 100,
        targets: [targetA, targetA2], selfPID: selfPID,
        verifiedDriverPIDs: verifiedDrivers, processStartNs: startFn
    )
    check(
        dSameProcDialog == .pauseWorkers(
            workerIDs: ["A", "B"], browserWorkerLabels: [], reason: .ownerProcessHit,
            window: OwnerTakeoverWindowKey(pid: 100, processStartNs: 1000, windowID: 103),
            appName: "Notes"
        ),
        "two tasks in one process: unknown dialog pauses both"
    )

    // 14. Window moved between two events: same point now hits B.
    let winBMoved = OwnerTakeoverWindow(
        windowID: 201, pid: 200, layer: 0,
        bounds: CGRect(x: 0, y: 0, width: 500, height: 400),
        isOnScreen: true, displayName: "Safari"
    )
    let dMoved = OwnerTakeoverRouter.route(
        event: OwnerTakeoverEvent(kind: .click, location: CGPoint(x: 10, y: 10)),
        windows: [winBMoved, winA], frontmostPID: 200,
        targets: [targetA, targetB], selfPID: selfPID,
        verifiedDriverPIDs: verifiedDrivers, processStartNs: startFn
    )
    check(
        dMoved == .pauseWorkers(
            workerIDs: ["B"], browserWorkerLabels: [], reason: .ownerWindowHit,
            window: OwnerTakeoverWindowKey(pid: 200, processStartNs: 2000, windowID: 201),
            appName: "Safari"
        ),
        "moved window routes same point to B"
    )

    // 15. Reused pid (different process start time) -> ignored.
    let reusedStarts: [pid_t: Int] = [100: 9999, 200: 2000]
    let dReused = OwnerTakeoverRouter.route(
        event: OwnerTakeoverEvent(kind: .click, location: CGPoint(x: 10, y: 10)),
        windows: [winA], frontmostPID: 100,
        targets: [targetA], selfPID: selfPID,
        verifiedDriverPIDs: verifiedDrivers, processStartNs: { reusedStarts[$0] ?? 0 }
    )
    check(dReused == .ignore(reason: .ignoredOtherProcess), "reused pid is ignored")

    // 16. Failure / ambiguity cases -> pause all.
    let dNoWin = OwnerTakeoverRouter.route(
        event: OwnerTakeoverEvent(kind: .click, location: CGPoint(x: 9999, y: 9999)),
        windows: [winA, winB], frontmostPID: 100,
        targets: [targetA, targetB], selfPID: selfPID,
        verifiedDriverPIDs: verifiedDrivers, processStartNs: startFn
    )
    check(dNoWin == .pauseAll(reason: .noWindowForClick), "no window for click pauses all")

    let dNoFront = OwnerTakeoverRouter.route(
        event: OwnerTakeoverEvent(kind: .key),
        windows: [winA, winB], frontmostPID: nil,
        targets: [targetA, targetB], selfPID: selfPID,
        verifiedDriverPIDs: verifiedDrivers, processStartNs: startFn
    )
    check(dNoFront == .pauseAll(reason: .noFrontmostProcess), "no frontmost process pauses all")

    let dNoFocused = OwnerTakeoverRouter.route(
        event: OwnerTakeoverEvent(kind: .key),
        windows: [winB], frontmostPID: 100,
        targets: [targetA, targetB], selfPID: selfPID,
        verifiedDriverPIDs: verifiedDrivers, processStartNs: startFn
    )
    check(dNoFocused == .pauseAll(reason: .noFocusedWindow), "no focused window for target process pauses all")

    let dNilList = OwnerTakeoverRouter.route(
        event: OwnerTakeoverEvent(kind: .click, location: CGPoint(x: 10, y: 10)),
        windows: nil, frontmostPID: 100,
        targets: [targetA, targetB], selfPID: selfPID,
        verifiedDriverPIDs: verifiedDrivers, processStartNs: startFn
    )
    check(dNilList == .pauseAll(reason: .windowListUnavailable), "nil window list pauses all")

    let anyWindowB = OwnerTakeoverTarget(workerID: "B", pid: 200, processStartNs: 2000, windowID: nil, displayName: "Safari")
    check(click(10, 10, [winA, winB], targets: [targetA, anyWindowB]) == dClickA, "target with unknown window leaves other processes alone")
    if case .pauseWorkers(let ids, _, _, _, _) = click(700, 10, [winA, winB], targets: [targetA, anyWindowB]) {
        check(ids == ["B"], "any window of the process counts when the window is unknown")
    } else {
        check(false, "any window of the process counts when the window is unknown")
    }
    let unknownTarget = OwnerTakeoverTarget(workerID: "B", pid: 0, processStartNs: 0, windowID: nil)
    check(
        click(10, 10, [winA, winB], targets: [targetA, unknownTarget]) == .pauseAll(reason: .targetWithoutWindow),
        "native target without a process pauses all"
    )

    // 17. Browser worker matched by browser process.
    let winBrowser = OwnerTakeoverWindow(
        windowID: 401, pid: 400, layer: 0,
        bounds: CGRect(x: 10, y: 10, width: 800, height: 600),
        isOnScreen: true, displayName: "Chromium"
    )
    let dBrowser = OwnerTakeoverRouter.route(
        event: OwnerTakeoverEvent(kind: .click, location: CGPoint(x: 50, y: 50)),
        windows: [winBrowser, winA], frontmostPID: 400,
        targets: [targetA, browserTarget], selfPID: selfPID,
        verifiedDriverPIDs: verifiedDrivers, processStartNs: startFn
    )
    check(
        dBrowser == .pauseWorkers(
            workerIDs: [], browserWorkerLabels: ["search-1"], reason: .ownerBrowserWindowHit,
            window: OwnerTakeoverWindowKey(pid: 400, processStartNs: 4000, windowID: 401),
            appName: "Chromium"
        ),
        "browser worker matched by browser process label"
    )

    // 18. Secure input pauses workers targeting frontmost process, ignores other process.
    let dSecA = OwnerTakeoverRouter.routeSecureInput(
        frontmostPID: 100, targets: [targetA, targetB], selfPID: selfPID, processStartNs: startFn
    )
    check(
        dSecA == .pauseWorkers(
            workerIDs: ["A"], browserWorkerLabels: [], reason: .secureInput, window: nil, appName: "Notes"
        ),
        "secure input pauses worker in frontmost process"
    )
    let dSecOther = OwnerTakeoverRouter.routeSecureInput(
        frontmostPID: 300, targets: [targetA, targetB], selfPID: selfPID, processStartNs: startFn
    )
    check(dSecOther == .ignore(reason: .ignoredOtherProcess), "secure input in nobody's process ignored")
    let dSecNone = OwnerTakeoverRouter.routeSecureInput(
        frontmostPID: nil, targets: [targetA, targetB], selfPID: selfPID, processStartNs: startFn
    )
    check(dSecNone == .pauseAll(reason: .noFrontmostProcess), "secure input without frontmost pid pauses all")

    // 19. Revision table isolation.
    let revs = OwnerWindowRevisionTable()
    let s101 = revs.stamp(pid: 100, processStartNs: 1000, windowID: 101)
    let s102 = revs.stamp(pid: 100, processStartNs: 1000, windowID: 102)
    let s201 = revs.stamp(pid: 200, processStartNs: 2000, windowID: 201)
    revs.bumpWindow(OwnerTakeoverWindowKey(pid: 100, processStartNs: 1000, windowID: 101))
    check(revs.hasChanged(since: s101), "window bump marks 101 changed")
    check(!revs.hasChanged(since: s102), "window bump leaves 102 unchanged")
    check(!revs.hasChanged(since: s201), "window bump leaves 201 unchanged")
    revs.bumpProcess(pid: 100, processStartNs: 1000)
    check(revs.hasChanged(since: s102), "process bump marks 102 changed")
    check(!revs.hasChanged(since: s201), "process bump leaves 201 unchanged")
    revs.bumpAll()
    check(revs.hasChanged(since: s201), "global bump marks all changed")
}

private func runMonitorTests() {
    let fake = FakeEventSource()
    var now: TimeInterval = 10.0
    var readCount = 0
    var actions: [OwnerTakeoverMonitor.Action] = []
    let winA = OwnerTakeoverWindow(
        windowID: 101, pid: 100, layer: 0,
        bounds: CGRect(x: 0, y: 0, width: 300, height: 300),
        isOnScreen: true, displayName: "Notes"
    )
    let winNobody = OwnerTakeoverWindow(
        windowID: 301, pid: 300, layer: 0,
        bounds: CGRect(x: 400, y: 0, width: 300, height: 300),
        isOnScreen: true, displayName: "Finder"
    )
    let targetA = OwnerTakeoverTarget(workerID: "A", pid: 100, processStartNs: 1000, windowID: 101, displayName: "Notes")
    let monitor = OwnerTakeoverMonitor(
        source: fake,
        readWindows: {
            readCount += 1
            return [winA, winNobody]
        },
        frontmostPID: { 100 },
        processStartNs: { $0 == 100 ? 1000 : 3000 },
        isVerifiedDriverPID: { $0 == 777 },
        snapshotProvider: {
            OwnerTakeoverSnapshot(targets: [targetA], passThroughWindowIDs: [], selfPID: 999)
        },
        clock: { now },
        dispatchToMain: { $0() },
        onAction: { actions.append($0) }
    )
    monitor.start()
    check(fake.startCalls == 1, "monitor started source")

    // Scroll burst in nobody's window: read once within 0.1 s.
    for i in 0..<20 {
        now = 10.0 + Double(i) * 0.004
        fake.onEvent?(OwnerTakeoverEvent(kind: .scroll, location: CGPoint(x: 450, y: 50)))
    }
    check(readCount == 1, "scroll burst in nobody's window throttled to 1 read")

    // First scroll into A's window is NEVER skipped!
    now = 10.05
    fake.onEvent?(OwnerTakeoverEvent(kind: .scroll, location: CGPoint(x: 50, y: 50)))
    check(readCount == 2, "first scroll in another window never skipped")
    check(actions.count == 1, "scroll in A emitted pause")

    // Subsequent scrolls in A within 0.1 s are throttled.
    now = 10.06
    fake.onEvent?(OwnerTakeoverEvent(kind: .scroll, location: CGPoint(x: 60, y: 60)))
    check(readCount == 2, "scroll in already-paused A window throttled")

    // After 0.1 s window list is read again.
    now = 10.20
    fake.onEvent?(OwnerTakeoverEvent(kind: .scroll, location: CGPoint(x: 60, y: 60)))
    check(readCount == 3, "scroll after throttle window reads list again")

    // Draw tag / Escape / verified driver do not read window list.
    fake.onEvent?(OwnerTakeoverEvent(kind: .key, isEscape: true))
    fake.onEvent?(OwnerTakeoverEvent(kind: .click, location: CGPoint(x: 50, y: 50), userData: OwnerTakeoverRouter.defaultDrawPointerTag))
    fake.onEvent?(OwnerTakeoverEvent(kind: .click, location: CGPoint(x: 50, y: 50), sourcePID: 777))
    check(readCount == 3, "ignored fast-path events skip window list")

    // Tap disabled triggers fault pause-all and retry once.
    fake.isRunning = false
    monitor.checkHealth()
    check(fake.retryCalls == 1, "tap disabled retries enable once")
    check(actions.last?.decision == .pauseAll(reason: .tapDisabled), "tap disabled pauses all")

    // Permission lost triggers fault pause-all.
    fake.listenAccess = false
    monitor.checkHealth()
    check(actions.last?.decision == .pauseAll(reason: .permissionLost), "permission lost pauses all")

    monitor.stop()
    check(fake.stopCalls == 1, "monitor stopped source")
}

@main
enum OwnerTakeoverHarnessMain {
    static func main() {
        runRouterTests()
        runMonitorTests()
        let ok = failures.isEmpty
        let payload: [String: Any] = [
            "ok": ok,
            "passed": passedCount,
            "failures": failures,
        ]
        if let data = try? JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys]),
           let text = String(data: data, encoding: .utf8) {
            print(text)
        }
        exit(ok ? 0 : 1)
    }
}

// Standalone test harness for WorkerCursorController / WorkerCursorPanel using real
// AppKit panels of this process (no permissions, no input, no browser).
// Compiled and run on macOS by tests/integration/test_browser_pair.py.
import AppKit
import CoreGraphics
import Foundation

// Minimal stub so Bridge.swift compiles without Approval.swift in this standalone harness.
enum ApprovalController {
    static func canonicalVectorSelfTest() -> Bool { true }
}

private func check(_ condition: Bool, _ message: String) {
    if !condition {
        fputs("FAIL: \(message)\n", stderr)
        exit(1)
    }
}

private func pumpRunLoop(_ seconds: TimeInterval = 0.25) {
    RunLoop.main.run(until: Date().addingTimeInterval(seconds))
}

private func headedEvent(
    worker: String,
    tabID: String = "tab-1",
    seq: Int64,
    winRect: [String: Double],
    pid: pid_t,
    vpSize: [String: Double] = ["width": 600, "height": 420]
) -> [String: Any] {
    [
        "type": "browser_target_bounds",
        "worker": worker,
        "tab_id": tabID,
        "seq": seq,
        "viewport_rect": ["x": 20.0, "y": 30.0, "width": 60.0, "height": 20.0],
        "window_rect": winRect,
        "browser_pid": Int(pid),
        "viewport_size": vpSize,
    ]
}

@main
enum WorkerCursorPanelsHarness {
    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)

        var fakeNow: TimeInterval = 1000.0
        var windowListCalls = 0
        let pidA: pid_t = getpid() == 41001 ? 41003 : 41001
        let pidB: pid_t = getpid() == 41002 ? 41004 : 41002
        let winA = CursorWindowInfo(windowID: 501, pid: pidA, layer: 0, bounds: CGRect(x: 100, y: 100, width: 600, height: 500), isOnScreen: true)
        let winB = CursorWindowInfo(windowID: 502, pid: pidB, layer: 0, bounds: CGRect(x: 800, y: 120, width: 600, height: 500), isOnScreen: true)
        var currentWindows = [winA, winB]
        let display = PanelDisplay(
            frame: CGRect(x: 0, y: 0, width: 1920, height: 1080),
            visibleFrame: CGRect(x: 0, y: 0, width: 1920, height: 1080),
            scale: 2.0
        )

        let store = BrowserTargetBoundsStore()
        let controller = WorkerCursorController(
            windowList: {
                windowListCalls += 1
                return currentWindows
            },
            displays: { ([display], 1080) },
            panelWindowIDs: { [] },
            selfPID: getpid(),
            clock: { fakeNow },
            pollInterval: 0.1
        )
        store.setObserver(controller)

        // 1. Nothing created, no timer, no window-list calls before first valid position.
        pumpRunLoop(0.2)
        check(controller.createdPanelCount == 0, "no panels before any worker")
        check(!controller.isTimerRunning, "no timer before any worker")
        check(windowListCalls == 0, "no window-list calls before any worker")

        check(store.registerWorker("browser-a"), "register browser-a")
        check(store.registerWorker("browser-b"), "register browser-b")
        pumpRunLoop(0.2)
        check(controller.createdPanelCount == 0, "no panels after start without bounds")
        check(!controller.isTimerRunning, "no timer after start without bounds")
        check(windowListCalls == 0, "no window-list calls after start without bounds")

        // Headless event creates nothing and starts no timer.
        let headlessA: [String: Any] = [
            "type": "browser_target_bounds",
            "worker": "browser-a",
            "tab_id": "tab-h",
            "seq": 1,
            "viewport_rect": ["x": 10.0, "y": 10.0, "width": 50.0, "height": 20.0],
        ]
        check(store.ingest(headlessA), "headless event accepted by store")
        pumpRunLoop(0.2)
        check(controller.createdPanelCount == 0, "headless event creates no panel")
        check(!controller.isTimerRunning, "headless event starts no timer")
        check(windowListCalls == 0, "headless event reads no window list")

        // 2. First valid headed events: event handler stores and returns (no sync window-list call).
        let pointerBefore = NSEvent.mouseLocation
        let activeBefore = app.isActive
        check(
            store.ingest(headedEvent(
                worker: "browser-a",
                seq: 2,
                winRect: ["x": 100, "y": 100, "width": 600, "height": 500],
                pid: pidA
            )),
            "headed event for browser-a accepted"
        )
        check(
            store.ingest(headedEvent(
                worker: "browser-b",
                seq: 1,
                winRect: ["x": 800, "y": 120, "width": 600, "height": 500],
                pid: pidB
            )),
            "headed event for browser-b accepted"
        )
        check(windowListCalls == 0, "event handler must not read window list synchronously")
        check(controller.isTimerRunning, "timer starts after trackable headed bounds")

        // Let the real main-run-loop timer tick.
        pumpRunLoop(0.25)
        check(windowListCalls >= 1, "timer read the window list")
        check(controller.createdPanelCount == 2, "two cursor panels created")
        guard let panelA = controller.panel(for: .a), let panelB = controller.panel(for: .b) else {
            check(false, "expected both panel A and panel B")
            return
        }
        check(panelA.isVisible && panelB.isVisible, "both panels visible after tick")
        // Whoever uses this Mac may move the mouse meanwhile; only a move without the hardware is ours.
        let ownerMovedMouse = CGEventSource.secondsSinceLastEventType(.hidSystemState, eventType: .mouseMoved) < 1
        check(NSEvent.mouseLocation == pointerBefore || ownerMovedMouse, "real pointer position unchanged")
        check(app.isActive == activeBefore, "app activation state unchanged")

        // 3. Check panel safety properties for both panels.
        for (slot, panel) in [(WorkerCursorSlot.a, panelA), (.b, panelB)] {
            check(panel.ignoresMouseEvents, "panel \(slot) ignores mouse events")
            panel.ignoresMouseEvents = false
            check(panel.ignoresMouseEvents, "panel \(slot) refuses clearing ignoresMouseEvents")
            check(!panel.canBecomeKey && !panel.canBecomeMain, "panel \(slot) cannot become key or main")
            check(!panel.isKeyWindow && !panel.isMainWindow, "panel \(slot) is not key or main")
            check(panel.styleMask.contains(.borderless), "panel \(slot) is borderless")
            check(panel.styleMask.contains(.nonactivatingPanel), "panel \(slot) is non-activating")
            check(!panel.collectionBehavior.contains(.canJoinAllSpaces), "panel \(slot) must not join all spaces")
            check(panel.collectionBehavior.contains(.ignoresCycle), "panel \(slot) ignores Mission Control cycle")
            check(panel.isExcludedFromWindowsMenu, "panel \(slot) excluded from Windows menu")
            check(panel.sharingType == .none, "panel \(slot) has sharingType .none")
            check(!panel.hasShadow, "panel \(slot) has no shadow")
            check(panel.animationBehavior == .none, "panel \(slot) has no animation")
            check(panel.frame.size == WorkerCursorGeometry.panelSize, "panel \(slot) has compact size")
            check(panel.contentView?.accessibilityLabel() == slot.accessibilityName, "panel \(slot) accessibility label")
        }

        // 4. End A: A ordered out (not transparent), B stays visible, timer keeps running.
        store.endWorker("browser-a")
        check(!panelA.isVisible && panelA.alphaValue == 1.0, "panel A ordered out, not transparent")
        check(panelB.isVisible, "panel B still visible after A ends")
        check(controller.isTimerRunning, "timer stays running while B is active")

        // End B: B ordered out and timer stops.
        store.endWorker("browser-b")
        check(!panelB.isVisible && panelB.alphaValue == 1.0, "panel B ordered out")
        check(!controller.isTimerRunning, "timer stopped when all workers ended")

        // 5. Stop orders out panels, stops timer, keeps letters.
        check(store.registerWorker("browser-a"), "restart browser-a")
        check(
            store.ingest(headedEvent(
                worker: "browser-a",
                seq: 1,
                winRect: ["x": 100, "y": 100, "width": 600, "height": 500],
                pid: pidA
            )),
            "new headed event for browser-a"
        )
        pumpRunLoop(0.25)
        check(panelA.isVisible && controller.isTimerRunning, "panel A visible again")
        store.stop()
        check(!panelA.isVisible, "stop orders out panel A")
        check(!controller.isTimerRunning, "stop stops timer")
        check(controller.assignedSlot(for: "browser-a") == .a, "stop preserves letter A")

        // An event that was on its way when the stop came draws nothing.
        check(
            !store.ingest(headedEvent(
                worker: "browser-a",
                seq: 2,
                winRect: ["x": 100, "y": 100, "width": 600, "height": 500],
                pid: pidA
            )),
            "late event after stop refused"
        )
        check(!controller.isTimerRunning && !panelA.isVisible, "late event after stop shows nothing")

        // 6. Expiry orders out panel and stops timer.
        check(store.registerWorker("browser-a"), "browser-a starts after stop")
        check(
            store.ingest(headedEvent(
                worker: "browser-a",
                seq: 2,
                winRect: ["x": 100, "y": 100, "width": 600, "height": 500],
                pid: pidA
            )),
            "headed event before expiry"
        )
        pumpRunLoop(0.25)
        check(panelA.isVisible && controller.isTimerRunning, "panel A visible before expiry")
        fakeNow += 10.0
        pumpRunLoop(0.25)
        check(!panelA.isVisible, "expiry orders out panel A")
        check(!controller.isTimerRunning, "expiry stops timer")

        // 7. Reset destroys panels, stops timer, frees letters, and stops polling.
        check(
            store.ingest(headedEvent(
                worker: "browser-a",
                seq: 3,
                winRect: ["x": 100, "y": 100, "width": 600, "height": 500],
                pid: pidA
            )),
            "headed event before reset"
        )
        pumpRunLoop(0.25)
        check(controller.isTimerRunning, "timer running before reset")
        store.reset()
        check(controller.createdPanelCount == 0, "reset closes and removes all panels")
        check(!controller.isTimerRunning, "reset stops timer")
        check(controller.assignedSlot(for: "browser-a") == nil, "reset frees letters")
        let callsAfterReset = windowListCalls
        pumpRunLoop(0.25)
        check(windowListCalls == callsAfterReset, "no window-list calls after reset")

        // Keep compiler happy about mutable window list.
        currentWindows.removeAll()
        print("OK")
    }
}

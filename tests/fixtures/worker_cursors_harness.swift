// Standalone test harness for pure browser cursor geometry (mac/DeskAgent/WorkerCursors.swift).
// No AppKit windows created. Compiled and run on macOS by tests/integration/test_browser_pair.py.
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

private func approx(_ lhs: CGFloat, _ rhs: CGFloat, tol: CGFloat = 0.001) -> Bool {
    abs(lhs - rhs) <= tol
}

private func makeBounds(
    worker: String,
    tabID: String = "tab-1",
    seq: Int64 = 1,
    vpRect: BrowserRect = BrowserRect(x: 100, y: 50, width: 80, height: 30),
    winRect: BrowserRect? = BrowserRect(x: 100, y: 200, width: 800, height: 600),
    browserPID: pid_t? = 5001,
    vpSize: BrowserSize? = BrowserSize(width: 800, height: 520)
) -> BrowserTargetBounds {
    BrowserTargetBounds(
        worker: worker,
        tabID: tabID,
        seq: seq,
        viewportRect: vpRect,
        windowRect: winRect,
        browserPID: browserPID,
        viewportSize: vpSize
    )
}

@main
enum WorkerCursorsHarness {
    static func main() {
        var now: TimeInterval = 100.0
        let tracker = WorkerCursorTracker(clock: { now })
        let selfPID: pid_t = 9000
        let panelID = 900

        // Three displays: main (scale 2), left (scale 1, negative x), above (scale 2, negative y).
        let mainDisplay = PanelDisplay(
            frame: CGRect(x: 0, y: 0, width: 1920, height: 1080),
            visibleFrame: CGRect(x: 0, y: 25, width: 1920, height: 1055),
            scale: 2.0
        )
        let leftDisplay = PanelDisplay(
            frame: CGRect(x: -1440, y: 0, width: 1440, height: 900),
            visibleFrame: CGRect(x: -1440, y: 0, width: 1440, height: 900),
            scale: 1.0
        )
        let aboveDisplay = PanelDisplay(
            frame: CGRect(x: 100, y: -900, width: 1440, height: 900),
            visibleFrame: CGRect(x: 100, y: -900, width: 1440, height: 900),
            scale: 2.0
        )
        let displays = [mainDisplay, leftDisplay, aboveDisplay]

        // 1. Unassigned slot and noBounds.
        check(
            tracker.evaluate(worker: "unknown", windows: [], displays: displays, selfPID: selfPID)
                == .hide(slot: nil, reason: .unassignedSlot),
            "unknown worker returns unassignedSlot"
        )
        check(tracker.startWorker("browser-a") == .a, "first worker gets A")
        check(
            tracker.evaluate(worker: "browser-a", windows: [], displays: displays, selfPID: selfPID)
                == .hide(slot: .a, reason: .noBounds),
            "worker without bounds returns noBounds"
        )
        check(!tracker.hasTrackableBounds(), "no trackable bounds before any event")

        // 2. Missing headed metadata (headless event).
        tracker.updateBounds(makeBounds(worker: "browser-a", seq: 1, winRect: nil, browserPID: nil, vpSize: nil))
        check(!tracker.hasTrackableBounds(), "headless event is not trackable")
        check(
            tracker.evaluate(worker: "browser-a", windows: [], displays: displays, selfPID: selfPID)
                == .hide(slot: .a, reason: .missingHeadedMetadata),
            "headless event hides with missingHeadedMetadata"
        )

        // 3. Valid headed event on main display, window matched within 2pt tolerance.
        let winA = CursorWindowInfo(windowID: 101, pid: 5001, layer: 0, bounds: CGRect(x: 102, y: 198, width: 800, height: 600), isOnScreen: true)
        tracker.updateBounds(makeBounds(worker: "browser-a", seq: 2))
        check(tracker.hasTrackableBounds(), "headed event is trackable")
        let d1 = tracker.evaluate(worker: "browser-a", windows: [winA], displays: displays, selfPID: selfPID)
        // topOffset = 600 - 520 = 80; leftOffset = 0; center = (140, 65) -> (102+140, 198+80+65) = (242, 343).
        check(d1 == .show(slot: .a, point: CGPoint(x: 242, y: 343)), "expected exact cursor point on main display, got \(d1)")

        // 4. Move across all three displays (mixed scale, negative coordinates) with NO scale multiplication.
        let winAOnLeft = CursorWindowInfo(windowID: 101, pid: 5001, layer: 0, bounds: CGRect(x: -1000, y: 100, width: 800, height: 600), isOnScreen: true)
        let dLeft = tracker.evaluate(worker: "browser-a", windows: [winAOnLeft], displays: displays, selfPID: selfPID)
        check(dLeft == .show(slot: .a, point: CGPoint(x: -860, y: 245)), "cursor follows window onto left 1x display")

        let winAOnAbove = CursorWindowInfo(windowID: 101, pid: 5001, layer: 0, bounds: CGRect(x: 200, y: -800, width: 800, height: 600), isOnScreen: true)
        let dAbove = tracker.evaluate(worker: "browser-a", windows: [winAOnAbove], displays: displays, selfPID: selfPID)
        check(dAbove == .show(slot: .a, point: CGPoint(x: 340, y: -655)), "cursor follows window onto above 2x display")

        // Verify single AppKit conversion helper across negative coordinates.
        let appKitMain = WorkerCursorGeometry.appKitPanelFrame(cursorPoint: CGPoint(x: 242, y: 343), primaryHeight: 1080)
        check(approx(appKitMain.minX, 238) && approx(appKitMain.maxY, 1080 - 339), "AppKit conversion on main display")
        let appKitAbove = WorkerCursorGeometry.appKitPanelFrame(cursorPoint: CGPoint(x: 340, y: -655), primaryHeight: 1080)
        check(approx(appKitAbove.minX, 336) && approx(appKitAbove.maxY, 1080 - (-659)), "AppKit conversion on negative-y display")

        // 5. Window moved outside every display -> outsideDisplay, then recovers when moved back.
        let winAOff = CursorWindowInfo(windowID: 101, pid: 5001, layer: 0, bounds: CGRect(x: 3000, y: 3000, width: 800, height: 600), isOnScreen: true)
        check(
            tracker.evaluate(worker: "browser-a", windows: [winAOff], displays: displays, selfPID: selfPID)
                == .hide(slot: .a, reason: .outsideDisplay),
            "off-display cursor hides"
        )
        check(
            tracker.evaluate(worker: "browser-a", windows: [winA], displays: displays, selfPID: selfPID)
                == .show(slot: .a, point: CGPoint(x: 242, y: 343)),
            "cursor recovers when moved back on display"
        )

        // 6. Occlusion checks: cover above vs below, own non-panel vs DeskAgent panel, layer -1.
        let coverAbove = CursorWindowInfo(windowID: 200, pid: 7777, layer: 0, bounds: CGRect(x: 200, y: 300, width: 100, height: 100), isOnScreen: true)
        check(
            tracker.evaluate(worker: "browser-a", windows: [coverAbove, winA], displays: displays, selfPID: selfPID, panelWindowIDs: [panelID])
                == .hide(slot: .a, reason: .occluded),
            "normal window from another process above target hides cursor"
        )
        check(
            tracker.evaluate(worker: "browser-a", windows: [winA, coverAbove], displays: displays, selfPID: selfPID, panelWindowIDs: [panelID])
                == .show(slot: .a, point: CGPoint(x: 242, y: 343)),
            "normal window below target does not hide cursor"
        )
        let ownCursorOverlay = CursorWindowInfo(windowID: 901, pid: selfPID, layer: 3, bounds: CGRect(x: 200, y: 300, width: 100, height: 100), isOnScreen: true)
        check(
            tracker.evaluate(worker: "browser-a", windows: [ownCursorOverlay, winA], displays: displays, selfPID: selfPID, panelWindowIDs: [panelID])
                == .show(slot: .a, point: CGPoint(x: 242, y: 343)),
            "own non-panel window does not count as cover"
        )
        let ownPanelAbove = CursorWindowInfo(windowID: panelID, pid: selfPID, layer: 3, bounds: CGRect(x: 200, y: 300, width: 100, height: 100), isOnScreen: true)
        check(
            tracker.evaluate(worker: "browser-a", windows: [ownPanelAbove, winA], displays: displays, selfPID: selfPID, panelWindowIDs: [panelID])
                == .hide(slot: .a, reason: .occluded),
            "DeskAgent panel above target counts as cover even at floating layer"
        )
        let wallpaperAbove = CursorWindowInfo(windowID: 201, pid: 7777, layer: -1, bounds: CGRect(x: 0, y: 0, width: 1920, height: 1080), isOnScreen: true)
        check(
            tracker.evaluate(worker: "browser-a", windows: [wallpaperAbove, winA], displays: displays, selfPID: selfPID)
                == .show(slot: .a, point: CGPoint(x: 242, y: 343)),
            "non-normal layer window from another process does not count as cover"
        )

        // 7. Resize hides until the next event (even if resized back to original size).
        let winAResized = CursorWindowInfo(windowID: 101, pid: 5001, layer: 0, bounds: CGRect(x: 102, y: 198, width: 801, height: 600), isOnScreen: true)
        check(
            tracker.evaluate(worker: "browser-a", windows: [winAResized], displays: displays, selfPID: selfPID)
                == .hide(slot: .a, reason: .windowResized),
            "resized window hides cursor"
        )
        check(!tracker.hasTrackableBounds(), "windowResized stops tracking until next event")
        check(
            tracker.evaluate(worker: "browser-a", windows: [winA], displays: displays, selfPID: selfPID)
                == .hide(slot: .a, reason: .windowResized),
            "stays hidden until next event even if resized back"
        )

        // 8. New tab_id replaces old position and clears terminal hide.
        tracker.updateBounds(makeBounds(worker: "browser-a", tabID: "tab-2", seq: 3))
        check(
            tracker.evaluate(worker: "browser-a", windows: [winA], displays: displays, selfPID: selfPID)
                == .show(slot: .a, point: CGPoint(x: 242, y: 343)),
            "new event clears windowResized hide"
        )

        // 9. Two windows of same pid matching within 2pt -> ambiguousWindow; >2pt off -> windowNotFound.
        let winDup = CursorWindowInfo(windowID: 102, pid: 5001, layer: 0, bounds: CGRect(x: 100, y: 200, width: 800, height: 600), isOnScreen: true)
        tracker.updateBounds(makeBounds(worker: "browser-a", tabID: "tab-3", seq: 4))
        check(
            tracker.evaluate(worker: "browser-a", windows: [winA, winDup], displays: displays, selfPID: selfPID)
                == .hide(slot: .a, reason: .ambiguousWindow),
            "two matching windows of same pid hide as ambiguous"
        )
        let winTooFar = CursorWindowInfo(windowID: 103, pid: 5001, layer: 0, bounds: CGRect(x: 103, y: 200, width: 800, height: 600), isOnScreen: true)
        check(
            tracker.evaluate(worker: "browser-a", windows: [winTooFar], displays: displays, selfPID: selfPID)
                == .hide(slot: .a, reason: .windowNotFound),
            "window >2pt from snapshot hides as windowNotFound"
        )

        // 10. Invalid viewport offsets (too wide, too tall, width diff > 2, top offset > 300).
        let exactWin = CursorWindowInfo(windowID: 104, pid: 5001, layer: 0, bounds: CGRect(x: 100, y: 200, width: 800, height: 600), isOnScreen: true)
        let badViewports: [BrowserSize] = [
            BrowserSize(width: 801, height: 500),
            BrowserSize(width: 800, height: 601),
            BrowserSize(width: 797, height: 500), // width diff = 3 > 2
            BrowserSize(width: 800, height: 299), // top offset = 301 > 300
        ]
        var nextSeq: Int64 = 10
        for size in badViewports {
            nextSeq += 1
            tracker.updateBounds(makeBounds(worker: "browser-a", seq: nextSeq, vpSize: size))
            check(
                tracker.evaluate(worker: "browser-a", windows: [exactWin], displays: displays, selfPID: selfPID)
                    == .hide(slot: .a, reason: .invalidViewport),
                "invalid viewport \(size) must hide"
            )
        }
        // Boundary valid offsets: width diff == 2 (left offset == 1), top offset == 300.
        nextSeq += 1
        tracker.updateBounds(makeBounds(worker: "browser-a", seq: nextSeq, vpSize: BrowserSize(width: 798, height: 300)))
        let dBoundary = tracker.evaluate(worker: "browser-a", windows: [exactWin], displays: displays, selfPID: selfPID)
        check(dBoundary == .show(slot: .a, point: CGPoint(x: 241, y: 565)), "boundary viewport offsets succeed, got \(dBoundary)")

        // 11. Outside page centre.
        nextSeq += 1
        tracker.updateBounds(makeBounds(worker: "browser-a", seq: nextSeq, vpRect: BrowserRect(x: 790, y: 50, width: 40, height: 20), vpSize: BrowserSize(width: 800, height: 520)))
        check(
            tracker.evaluate(worker: "browser-a", windows: [exactWin], displays: displays, selfPID: selfPID)
                == .hide(slot: .a, reason: .outsidePage),
            "target centre past viewport width hides as outsidePage"
        )

        // 12. 10-second expiry with fake monotonic clock.
        nextSeq += 1
        tracker.updateBounds(makeBounds(worker: "browser-a", seq: nextSeq))
        now = 109.99
        check(tracker.hasTrackableBounds(), "still trackable at 9.99s")
        check(
            tracker.evaluate(worker: "browser-a", windows: [exactWin], displays: displays, selfPID: selfPID)
                == .show(slot: .a, point: CGPoint(x: 240, y: 345)),
            "shown at 9.99s"
        )
        now = 110.0
        check(!tracker.hasTrackableBounds(), "not trackable at 10.0s")
        check(
            tracker.evaluate(worker: "browser-a", windows: [exactWin], displays: displays, selfPID: selfPID)
                == .hide(slot: .a, reason: .expired),
            "hidden as expired at 10.0s"
        )

        // 13. Both workers at once, each following its own window independently.
        let winB = CursorWindowInfo(windowID: 205, pid: 6002, layer: 0, bounds: CGRect(x: 900, y: 100, width: 600, height: 500), isOnScreen: true)
        nextSeq += 1
        tracker.updateBounds(makeBounds(worker: "browser-a", seq: nextSeq))
        check(tracker.startWorker("browser-b") == .b, "second worker gets B")
        tracker.updateBounds(makeBounds(
            worker: "browser-b",
            seq: 1,
            vpRect: BrowserRect(x: 10, y: 20, width: 40, height: 20),
            winRect: BrowserRect(x: 900, y: 100, width: 600, height: 500),
            browserPID: 6002,
            vpSize: BrowserSize(width: 600, height: 420)
        ))
        let both = tracker.evaluateAll(windows: [exactWin, winB], displays: displays, selfPID: selfPID)
        check(both["browser-a"] == .show(slot: .a, point: CGPoint(x: 240, y: 345)), "worker A tracks window A")
        check(both["browser-b"] == .show(slot: .b, point: CGPoint(x: 930, y: 210)), "worker B tracks window B")

        // 14. Letters persist across end/start and stop; third worker refused until reset.
        tracker.endWorker("browser-a")
        check(tracker.slot(for: "browser-a") == .a, "browser-a keeps letter A after ending")
        check(tracker.startWorker("browser-c") == nil, "third worker refused even after A ended")
        check(
            tracker.updateBounds(makeBounds(worker: "browser-c", seq: 1)) == nil,
            "third worker bounds refused"
        )
        check(tracker.startWorker("browser-a") == .a, "browser-a keeps letter A on restart")

        tracker.stop()
        check(!tracker.hasTrackableBounds(), "stop clears trackable bounds")
        check(tracker.slot(for: "browser-a") == .a && tracker.slot(for: "browser-b") == .b, "stop keeps letters")

        tracker.reset()
        check(tracker.slot(for: "browser-a") == nil && tracker.slot(for: "browser-b") == nil, "reset frees letters")
        check(tracker.startWorker("browser-c") == .a, "after reset new worker gets A")

        print("OK")
    }
}

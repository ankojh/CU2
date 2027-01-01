// Standalone macOS cursor test host for CU-29.
// Reads browser_worker_started / browser_target_bounds / browser_worker_ended
// JSON lines from standard input, feeds them into the real
// BrowserTargetBoundsStore and WorkerCursorController, and prints a JSON report
// on stdout when standard input closes (no text, no titles, no permissions,
// no mouse movement, no typing, no screenshots).
//
// Compile with:
//   swiftc mac/DeskAgent/Bridge.swift mac/DeskAgent/PanelPlacement.swift \
//          mac/DeskAgent/WorkerCursors.swift mac/DeskAgent/WorkerCursorController.swift \
//          tests/fixtures/catalog_cursor_host.swift -o catalog_cursor_host
import AppKit
import CoreGraphics
import Darwin
import Foundation

// Minimal stub so Bridge.swift compiles without Approval.swift in this standalone host.
enum ApprovalController {
    static func canonicalVectorSelfTest() -> Bool { true }
}

private final class CursorStats {
    var shown: Bool = false
    var windowIDs: Set<Int> = []
    var totalShownSeconds: TimeInterval = 0.0
    var currentlyShownSince: TimeInterval? = nil

    func record(visible: Bool, windowID: Int?, now: TimeInterval) {
        if visible {
            shown = true
            if let windowID = windowID, windowID > 0 {
                windowIDs.insert(windowID)
            }
            if currentlyShownSince == nil {
                currentlyShownSince = now
            }
        } else if let since = currentlyShownSince {
            if now >= since {
                totalShownSeconds += now - since
            }
            currentlyShownSince = nil
        }
    }

    func finish(now: TimeInterval) {
        if let since = currentlyShownSince {
            if now >= since {
                totalShownSeconds += now - since
            }
            currentlyShownSince = nil
        }
    }

    func toJSON() -> [String: Any] {
        [
            "shown": shown,
            "window_ids": windowIDs.sorted(),
            "shown_ms": Int((totalShownSeconds * 1000.0).rounded()),
        ]
    }
}

private final class TrackingObserver: BrowserTargetBoundsObserver {
    private let forward: WorkerCursorController
    private let onSample: () -> Void
    private var latestBoundsBySlot: [WorkerCursorSlot: BrowserTargetBounds] = [:]
    private var slotByWorker: [String: WorkerCursorSlot] = [:]
    private let lock = NSLock()

    init(forward: WorkerCursorController, onSample: @escaping () -> Void) {
        self.forward = forward
        self.onSample = onSample
    }

    func latestBounds(for slot: WorkerCursorSlot) -> BrowserTargetBounds? {
        lock.lock()
        defer { lock.unlock() }
        return latestBoundsBySlot[slot]
    }

    func browserWorkerDidStart(_ worker: String) {
        DispatchQueue.main.async { [weak self] in
            guard let self = self else { return }
            self.forward.browserWorkerDidStart(worker)
            if let slot = self.forward.assignedSlot(for: worker) {
                self.lock.lock()
                self.slotByWorker[worker] = slot
                self.lock.unlock()
            }
            self.onSample()
        }
    }

    func browserWorkerDidUpdateBounds(_ bounds: BrowserTargetBounds) {
        DispatchQueue.main.async { [weak self] in
            guard let self = self else { return }
            self.forward.browserWorkerDidUpdateBounds(bounds)
            if let slot = self.forward.assignedSlot(for: bounds.worker) {
                self.lock.lock()
                self.slotByWorker[bounds.worker] = slot
                self.latestBoundsBySlot[slot] = bounds
                self.lock.unlock()
            }
            self.onSample()
        }
    }

    func browserWorkerDidEnd(_ worker: String) {
        DispatchQueue.main.async { [weak self] in
            guard let self = self else { return }
            self.onSample()
            self.forward.browserWorkerDidEnd(worker)
            self.onSample()
        }
    }

    func browserWorkersDidStop() {
        DispatchQueue.main.async { [weak self] in
            guard let self = self else { return }
            self.onSample()
            self.forward.browserWorkersDidStop()
            self.onSample()
        }
    }

    func browserWorkersDidReset() {
        DispatchQueue.main.async { [weak self] in
            guard let self = self else { return }
            self.onSample()
            self.forward.browserWorkersDidReset()
            self.onSample()
        }
    }
}

private final class CursorHostRuntime {
    let store = BrowserTargetBoundsStore()
    let controller: WorkerCursorController
    private var observer: TrackingObserver?
    private var stats: [WorkerCursorSlot: CursorStats] = [
        .a: CursorStats(),
        .b: CursorStats(),
    ]
    private var acceptedEvents: Int = 0
    private var rejectedEvents: Int = 0
    private var ignoredLines: Int = 0
    private var droppedPartialLine: Bool = false
    private let counterLock = NSLock()
    private var sampleTimer: Timer?
    private var finished: Bool = false

    init() {
        // Initialize local references before passing closure to controller.
        let winBox = WindowSnapshotBox()
        self.controller = WorkerCursorController(
            windowList: {
                let list = WorkerCursorController.onScreenCursorWindows()
                winBox.update(list)
                return list
            },
            displays: WorkerCursorController.liveDisplays,
            panelWindowIDs: { [] },
            selfPID: getpid(),
            clock: { ProcessInfo.processInfo.systemUptime },
            pollInterval: 0.1
        )
        self.winBox = winBox
        let tracker = TrackingObserver(forward: self.controller) { [weak self] in
            self?.sample()
        }
        self.observer = tracker
        self.store.setObserver(tracker)
    }

    private let winBox: WindowSnapshotBox

    func startSampling() {
        guard sampleTimer == nil else { return }
        let timer = Timer(timeInterval: 0.1, repeats: true) { [weak self] _ in
            self?.sample()
        }
        RunLoop.main.add(timer, forMode: .common)
        sampleTimer = timer
    }

    private func matchedWindowID(for slot: WorkerCursorSlot, windows: [CursorWindowInfo]) -> Int? {
        guard let obs = observer,
              let bounds = obs.latestBounds(for: slot),
              let pid = bounds.browserPID,
              let winRect = bounds.windowRect else {
            return nil
        }
        let matches = windows.filter { win in
            win.windowID > 0
                && win.pid == pid
                && win.layer == 0
                && win.isOnScreen
                && WorkerCursorGeometry.matchesWindowSnapshot(win.bounds, snapshot: winRect)
        }
        if matches.count == 1 {
            return matches[0].windowID
        }
        return nil
    }

    func sample() {
        let now = ProcessInfo.processInfo.systemUptime
        let windows = winBox.snapshot()
        for slot in WorkerCursorSlot.allCases {
            let panel = controller.panel(for: slot)
            let visible = panel?.isVisible ?? false
            let wid = visible ? matchedWindowID(for: slot, windows: windows) : nil
            stats[slot]?.record(visible: visible, windowID: wid, now: now)
        }
    }

    func ingestLine(_ lineData: Data) {
        if lineData.isEmpty {
            return
        }
        guard let obj = try? JSONSerialization.jsonObject(with: lineData, options: []),
              let body = obj as? [String: Any],
              let eventType = body["type"] as? String else {
            counterLock.lock()
            ignoredLines += 1
            counterLock.unlock()
            return
        }
        let ok: Bool
        switch eventType {
        case BrowserTargetBoundsStore.eventTypeWorkerStarted:
            ok = store.handleStartedEvent(body)
        case BrowserTargetBoundsStore.eventTypeBounds:
            ok = store.ingest(body)
        case BrowserTargetBoundsStore.eventTypeWorkerEnded:
            ok = store.handleEndedEvent(body)
        default:
            ok = false
        }
        counterLock.lock()
        if ok {
            acceptedEvents += 1
        } else {
            rejectedEvents += 1
        }
        counterLock.unlock()
    }

    func markDroppedPartialLine() {
        counterLock.lock()
        droppedPartialLine = true
        ignoredLines += 1
        counterLock.unlock()
    }

    func finishAndPrintJSON() {
        if finished {
            return
        }
        finished = true
        sample()
        let now = ProcessInfo.processInfo.systemUptime
        sampleTimer?.invalidate()
        sampleTimer = nil
        store.stop()
        store.reset()
        for slot in WorkerCursorSlot.allCases {
            stats[slot]?.finish(now: now)
        }
        counterLock.lock()
        let accepted = acceptedEvents
        let rejected = rejectedEvents
        let ignored = ignoredLines
        let partial = droppedPartialLine
        counterLock.unlock()

        let emptyStats: [String: Any] = ["shown": false, "window_ids": [Int](), "shown_ms": 0]
        let cursors: [String: Any] = [
            "A": stats[.a]?.toJSON() ?? emptyStats,
            "B": stats[.b]?.toJSON() ?? emptyStats,
        ]
        let report: [String: Any] = [
            "ok": true,
            "accepted_events": accepted,
            "rejected_events": rejected,
            "ignored_lines": ignored,
            "dropped_partial_line": partial,
            "cursors": cursors,
        ]
        if let json = try? JSONSerialization.data(withJSONObject: report, options: [.sortedKeys]),
           let text = String(data: json, encoding: .utf8) {
            print(text)
            fflush(stdout)
        }
    }
}

private final class WindowSnapshotBox {
    private let lock = NSLock()
    private var windows: [CursorWindowInfo] = []

    func update(_ newWindows: [CursorWindowInfo]) {
        lock.lock()
        windows = newWindows
        lock.unlock()
    }

    func snapshot() -> [CursorWindowInfo] {
        lock.lock()
        defer { lock.unlock() }
        return windows
    }
}

@main
enum CatalogCursorHost {
    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)

        let runtime = CursorHostRuntime()
        runtime.startSampling()

        let eofFlagLock = NSLock()
        var isEOF = false

        DispatchQueue.global(qos: .userInitiated).async {
            let newline: UInt8 = 0x0A
            var buffer = Data()
            var chunk = [UInt8](repeating: 0, count: 4096)
            while true {
                let count = chunk.withUnsafeMutableBytes { raw -> Int in
                    guard let base = raw.baseAddress else { return -1 }
                    return Darwin.read(STDIN_FILENO, base, raw.count)
                }
                if count > 0 {
                    buffer.append(chunk, count: count)
                    while let idx = buffer.firstIndex(of: newline) {
                        let line = buffer.prefix(upTo: idx)
                        var trimmed = Data(line)
                        if trimmed.last == 0x0D {
                            trimmed.removeLast()
                        }
                        if !trimmed.isEmpty {
                            runtime.ingestLine(trimmed)
                        }
                        buffer.removeSubrange(buffer.startIndex...idx)
                    }
                } else if count == 0 {
                    break
                } else {
                    if errno == EINTR {
                        continue
                    }
                    break
                }
            }
            if !buffer.isEmpty {
                runtime.markDroppedPartialLine()
            }
            DispatchQueue.main.async {
                runtime.finishAndPrintJSON()
                eofFlagLock.lock()
                isEOF = true
                eofFlagLock.unlock()
                CFRunLoopStop(CFRunLoopGetMain())
            }
        }

        while true {
            eofFlagLock.lock()
            let done = isEOF
            eofFlagLock.unlock()
            if done {
                break
            }
            RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.05))
        }
    }
}

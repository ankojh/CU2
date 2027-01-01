import CoreGraphics
import Darwin
import Foundation

/// Minimal window geometry entry in global top-left screen points (CU-25).
/// Intentionally carries no window title or owner name.
struct CursorWindowInfo: Equatable {
    let windowID: Int
    let pid: pid_t
    let layer: Int
    let bounds: CGRect
    let isOnScreen: Bool
}

/// Stable cursor identity assigned to at most two browser workers per session.
enum WorkerCursorSlot: String, Equatable, CaseIterable {
    case a = "A"
    case b = "B"

    var accessibilityName: String {
        switch self {
        case .a: return "Task A cursor"
        case .b: return "Task B cursor"
        }
    }
}

/// Why a worker cursor is hidden instead of shown.
enum WorkerCursorHideReason: String, Equatable {
    case unassignedSlot = "unassigned_slot"
    case noBounds = "no_bounds"
    case expired = "expired"
    case missingHeadedMetadata = "missing_headed_metadata"
    case windowNotFound = "window_not_found"
    case ambiguousWindow = "ambiguous_window"
    case invalidViewport = "invalid_viewport"
    case windowResized = "window_resized"
    case outsidePage = "outside_page"
    case outsideDisplay = "outside_display"
    case occluded = "occluded"
}

/// Pure positioning result for one worker cursor.
enum WorkerCursorDecision: Equatable {
    /// Show the cursor for `slot` with its pointer tip at global top-left `point`.
    case show(slot: WorkerCursorSlot, point: CGPoint)
    /// Hide (order out) any window for `slot` because of `reason`.
    case hide(slot: WorkerCursorSlot?, reason: WorkerCursorHideReason)
}

/// Pure geometry helpers for browser worker cursors (no AppKit windows).
enum WorkerCursorGeometry {
    static let maxAgeSeconds: TimeInterval = 10.0
    static let windowMatchTolerance: CGFloat = 2.0
    static let maxWidthDifference: CGFloat = 2.0
    static let maxTopOffset: CGFloat = 300.0
    static let panelSize = CGSize(width: 56, height: 44)
    static let hotspotOffset = CGPoint(x: 4, y: 4)

    static func matchesWindowSnapshot(
        _ bounds: CGRect,
        snapshot: BrowserRect,
        tolerance: CGFloat = windowMatchTolerance
    ) -> Bool {
        abs(bounds.minX - CGFloat(snapshot.x)) <= tolerance
            && abs(bounds.minY - CGFloat(snapshot.y)) <= tolerance
            && abs(bounds.width - CGFloat(snapshot.width)) <= tolerance
            && abs(bounds.height - CGFloat(snapshot.height)) <= tolerance
    }

    /// Computes the page rectangle inside `windowBounds`, assuming the page lies at
    /// the bottom of the browser window. Returns nil when the offsets are implausible.
    static func pageRect(windowBounds: CGRect, viewportSize: BrowserSize) -> CGRect? {
        let vpWidth = CGFloat(viewportSize.width)
        let vpHeight = CGFloat(viewportSize.height)
        guard vpWidth.isFinite, vpHeight.isFinite, vpWidth > 0, vpHeight > 0 else {
            return nil
        }
        guard vpWidth <= windowBounds.width, vpHeight <= windowBounds.height else {
            return nil
        }
        let widthDiff = windowBounds.width - vpWidth
        let topOffset = windowBounds.height - vpHeight
        guard widthDiff <= maxWidthDifference, topOffset <= maxTopOffset else {
            return nil
        }
        let leftOffset = widthDiff / 2.0
        return CGRect(
            x: windowBounds.minX + leftOffset,
            y: windowBounds.minY + topOffset,
            width: vpWidth,
            height: vpHeight
        )
    }

    /// Converts a global top-left cursor anchor point into an AppKit window frame.
    /// This is the single place where cursor geometry enters AppKit coordinates.
    static func appKitPanelFrame(
        cursorPoint: CGPoint,
        hotspotOffsetFromTopLeft: CGPoint = hotspotOffset,
        panelSize: CGSize = panelSize,
        primaryHeight: CGFloat
    ) -> CGRect {
        let topLeftFrame = CGRect(
            x: cursorPoint.x - hotspotOffsetFromTopLeft.x,
            y: cursorPoint.y - hotspotOffsetFromTopLeft.y,
            width: panelSize.width,
            height: panelSize.height
        )
        return ScreenSpace.appKit(fromTopLeft: topLeftFrame, primaryHeight: primaryHeight)
    }
}

/// Pure, AppKit-free state machine tracking cursor identity, window lock, expiry,
/// resize suppression, display containment, and occlusion for up to two browser workers.
final class WorkerCursorTracker {
    private struct WorkerState {
        var bounds: BrowserTargetBounds
        var receivedAt: TimeInterval
        var lockedWindowID: Int?
        var matchedWindowSize: CGSize?
        var terminalHide: WorkerCursorHideReason?
    }

    private let clock: () -> TimeInterval
    /// Retained for the entire session so a worker that ends and restarts keeps its
    /// letter, and a third worker name is refused until session reset.
    private var slotByWorker: [String: WorkerCursorSlot] = [:]
    private var states: [String: WorkerState] = [:]

    init(clock: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }) {
        self.clock = clock
    }

    @discardableResult
    func startWorker(_ worker: String) -> WorkerCursorSlot? {
        if let existing = slotByWorker[worker] {
            return existing
        }
        if !slotByWorker.values.contains(.a) {
            slotByWorker[worker] = .a
            return .a
        }
        if !slotByWorker.values.contains(.b) {
            slotByWorker[worker] = .b
            return .b
        }
        return nil
    }

    func slot(for worker: String) -> WorkerCursorSlot? {
        slotByWorker[worker]
    }

    var activeWorkers: [String] {
        states.keys.sorted { lhs, rhs in
            let leftRank = slotByWorker[lhs] == .a ? 0 : 1
            let rightRank = slotByWorker[rhs] == .a ? 0 : 1
            if leftRank != rightRank { return leftRank < rightRank }
            return lhs < rhs
        }
    }

    @discardableResult
    func updateBounds(_ bounds: BrowserTargetBounds, now: TimeInterval? = nil) -> WorkerCursorSlot? {
        guard let slot = startWorker(bounds.worker) else {
            return nil
        }
        let timestamp = now ?? clock()
        let terminal: WorkerCursorHideReason?
        if bounds.windowRect == nil || bounds.browserPID == nil || bounds.viewportSize == nil {
            terminal = .missingHeadedMetadata
        } else {
            terminal = nil
        }
        states[bounds.worker] = WorkerState(
            bounds: bounds,
            receivedAt: timestamp,
            lockedWindowID: nil,
            matchedWindowSize: nil,
            terminalHide: terminal
        )
        return slot
    }

    func endWorker(_ worker: String) {
        states.removeValue(forKey: worker)
    }

    func stop() {
        states.removeAll()
    }

    func reset() {
        states.removeAll()
        slotByWorker.removeAll()
    }

    /// True while at least one worker has unexpired headed bounds that are not in a
    /// terminal hide state (such as invalid viewport or resized window).
    func hasTrackableBounds(now: TimeInterval? = nil) -> Bool {
        let currentNow = now ?? clock()
        for state in states.values {
            guard state.terminalHide == nil else { continue }
            guard currentNow >= state.receivedAt,
                  currentNow - state.receivedAt < WorkerCursorGeometry.maxAgeSeconds else {
                continue
            }
            if state.bounds.windowRect != nil
                && state.bounds.browserPID != nil
                && state.bounds.viewportSize != nil {
                return true
            }
        }
        return false
    }

    func evaluate(
        worker: String,
        windows: [CursorWindowInfo],
        displays: [PanelDisplay],
        now: TimeInterval? = nil,
        selfPID: pid_t = getpid(),
        panelWindowIDs: Set<Int> = []
    ) -> WorkerCursorDecision {
        guard let slot = slotByWorker[worker] else {
            return .hide(slot: nil, reason: .unassignedSlot)
        }
        guard var state = states[worker] else {
            return .hide(slot: slot, reason: .noBounds)
        }
        let currentNow = now ?? clock()
        if currentNow < state.receivedAt
            || currentNow - state.receivedAt >= WorkerCursorGeometry.maxAgeSeconds {
            state.terminalHide = .expired
            states[worker] = state
            return .hide(slot: slot, reason: .expired)
        }
        if let terminal = state.terminalHide {
            return .hide(slot: slot, reason: terminal)
        }
        guard let windowRect = state.bounds.windowRect,
              let browserPID = state.bounds.browserPID,
              let viewportSize = state.bounds.viewportSize else {
            state.terminalHide = .missingHeadedMetadata
            states[worker] = state
            return .hide(slot: slot, reason: .missingHeadedMetadata)
        }

        let targetIndex: Int
        if let lockedID = state.lockedWindowID, let matchedSize = state.matchedWindowSize {
            guard let foundIndex = windows.firstIndex(where: {
                $0.windowID == lockedID && $0.pid == browserPID && $0.layer == 0 && $0.isOnScreen
            }) else {
                return .hide(slot: slot, reason: .windowNotFound)
            }
            let currentBounds = windows[foundIndex].bounds
            if currentBounds.width != matchedSize.width || currentBounds.height != matchedSize.height {
                state.terminalHide = .windowResized
                states[worker] = state
                return .hide(slot: slot, reason: .windowResized)
            }
            targetIndex = foundIndex
        } else {
            let matches = windows.indices.filter { index in
                let window = windows[index]
                return window.windowID > 0
                    && window.pid == browserPID
                    && window.layer == 0
                    && window.isOnScreen
                    && WorkerCursorGeometry.matchesWindowSnapshot(window.bounds, snapshot: windowRect)
            }
            guard !matches.isEmpty else {
                return .hide(slot: slot, reason: .windowNotFound)
            }
            guard matches.count == 1 else {
                return .hide(slot: slot, reason: .ambiguousWindow)
            }
            targetIndex = matches[0]
            state.lockedWindowID = windows[targetIndex].windowID
            state.matchedWindowSize = windows[targetIndex].bounds.size
            states[worker] = state
        }

        let targetWindow = windows[targetIndex]
        guard let pageRect = WorkerCursorGeometry.pageRect(
            windowBounds: targetWindow.bounds,
            viewportSize: viewportSize
        ) else {
            state.terminalHide = .invalidViewport
            states[worker] = state
            return .hide(slot: slot, reason: .invalidViewport)
        }

        let centerX = state.bounds.viewportRect.x + state.bounds.viewportRect.width / 2.0
        let centerY = state.bounds.viewportRect.y + state.bounds.viewportRect.height / 2.0
        guard centerX.isFinite, centerY.isFinite,
              centerX >= 0.0, centerX <= viewportSize.width,
              centerY >= 0.0, centerY <= viewportSize.height else {
            state.terminalHide = .outsidePage
            states[worker] = state
            return .hide(slot: slot, reason: .outsidePage)
        }

        let cursorPoint = CGPoint(
            x: pageRect.minX + CGFloat(centerX),
            y: pageRect.minY + CGFloat(centerY)
        )
        guard displays.contains(where: { $0.frame.contains(cursorPoint) }) else {
            return .hide(slot: slot, reason: .outsideDisplay)
        }

        for earlier in windows[..<targetIndex] {
            guard earlier.isOnScreen,
                  earlier.windowID != targetWindow.windowID,
                  earlier.bounds.width > 0,
                  earlier.bounds.height > 0 else {
                continue
            }
            if earlier.pid == selfPID {
                if panelWindowIDs.contains(earlier.windowID),
                   earlier.bounds.contains(cursorPoint) {
                    return .hide(slot: slot, reason: .occluded)
                }
                continue
            }
            if earlier.layer == 0, earlier.bounds.contains(cursorPoint) {
                return .hide(slot: slot, reason: .occluded)
            }
        }

        return .show(slot: slot, point: cursorPoint)
    }

    func evaluateAll(
        windows: [CursorWindowInfo],
        displays: [PanelDisplay],
        now: TimeInterval? = nil,
        selfPID: pid_t = getpid(),
        panelWindowIDs: Set<Int> = []
    ) -> [String: WorkerCursorDecision] {
        let currentNow = now ?? clock()
        var decisions: [String: WorkerCursorDecision] = [:]
        for worker in activeWorkers {
            decisions[worker] = evaluate(
                worker: worker,
                windows: windows,
                displays: displays,
                now: currentNow,
                selfPID: selfPID,
                panelWindowIDs: panelWindowIDs
            )
        }
        return decisions
    }
}

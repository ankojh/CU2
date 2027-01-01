import AppKit
import CoreGraphics
import Foundation

/// Draws a small high-contrast pointer with a shape- and letter-coded badge.
/// Task A uses a circle badge; Task B uses a diamond badge, so identity does not
/// rely on colour alone. White and dark outer strokes keep both readable on light
/// and dark pages.
final class WorkerCursorView: NSView {
    let slot: WorkerCursorSlot

    override var isFlipped: Bool { true }

    init(slot: WorkerCursorSlot, frame: NSRect) {
        self.slot = slot
        super.init(frame: frame)
        setAccessibilityElement(true)
        setAccessibilityRole(.image)
        setAccessibilityLabel(slot.accessibilityName)
        setAccessibilityIdentifier("deskagent.worker.cursor.\(slot.rawValue.lowercased())")
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) {
        fatalError("init(coder:) is not supported")
    }

    override func draw(_ dirtyRect: NSRect) {
        _ = dirtyRect
        let tip = WorkerCursorGeometry.hotspotOffset

        // Pointer arrow silhouette anchored at `tip`.
        let pointer = NSBezierPath()
        pointer.move(to: tip)
        pointer.line(to: CGPoint(x: tip.x, y: tip.y + 20))
        pointer.line(to: CGPoint(x: tip.x + 5.5, y: tip.y + 15.5))
        pointer.line(to: CGPoint(x: tip.x + 9.5, y: tip.y + 23))
        pointer.line(to: CGPoint(x: tip.x + 12.5, y: tip.y + 21.5))
        pointer.line(to: CGPoint(x: tip.x + 8.5, y: tip.y + 14))
        pointer.line(to: CGPoint(x: tip.x + 15, y: tip.y + 14))
        pointer.close()
        pointer.lineJoinStyle = .round

        NSColor(calibratedWhite: 0.0, alpha: 0.55).setStroke()
        pointer.lineWidth = 4.0
        pointer.stroke()

        NSColor.white.setStroke()
        pointer.lineWidth = 2.0
        pointer.stroke()

        let pointerFill: NSColor
        switch slot {
        case .a: pointerFill = NSColor(calibratedRed: 0.05, green: 0.45, blue: 0.56, alpha: 1.0)
        case .b: pointerFill = NSColor(calibratedRed: 0.71, green: 0.33, blue: 0.04, alpha: 1.0)
        }
        pointerFill.setFill()
        pointer.fill()

        // Distinct badge shape per slot: circle for A, diamond for B.
        let badgeCenter = CGPoint(x: 34, y: 26)
        let badge = NSBezierPath()
        switch slot {
        case .a:
            let radius: CGFloat = 12.0
            badge.appendOval(in: CGRect(
                x: badgeCenter.x - radius,
                y: badgeCenter.y - radius,
                width: radius * 2.0,
                height: radius * 2.0
            ))
        case .b:
            let half: CGFloat = 13.0
            badge.move(to: CGPoint(x: badgeCenter.x, y: badgeCenter.y - half))
            badge.line(to: CGPoint(x: badgeCenter.x + half, y: badgeCenter.y))
            badge.line(to: CGPoint(x: badgeCenter.x, y: badgeCenter.y + half))
            badge.line(to: CGPoint(x: badgeCenter.x - half, y: badgeCenter.y))
            badge.close()
            badge.lineJoinStyle = .round
        }

        NSColor(calibratedWhite: 0.0, alpha: 0.45).setStroke()
        badge.lineWidth = 4.5
        badge.stroke()

        NSColor.white.setStroke()
        badge.lineWidth = 2.2
        badge.stroke()

        pointerFill.setFill()
        badge.fill()

        let letter = slot.rawValue as NSString
        let font = NSFont.systemFont(ofSize: 13, weight: .bold)
        let attrs: [NSAttributedString.Key: Any] = [
            .font: font,
            .foregroundColor: NSColor.white,
        ]
        let textSize = letter.size(withAttributes: attrs)
        let textOrigin = CGPoint(
            x: badgeCenter.x - textSize.width / 2.0,
            y: badgeCenter.y - textSize.height / 2.0
        )
        letter.draw(at: textOrigin, withAttributes: attrs)
    }
}

/// Small borderless, non-activating, click-through overlay panel for one browser worker.
/// Never becomes key or main, never joins all Spaces, never enters the window menu or
/// Mission Control's cycle, and excludes itself from legacy capture paths.
final class WorkerCursorPanel: NSPanel {
    let slot: WorkerCursorSlot

    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }

    override var ignoresMouseEvents: Bool {
        get { super.ignoresMouseEvents }
        set { super.ignoresMouseEvents = true }
    }

    init(slot: WorkerCursorSlot) {
        self.slot = slot
        let size = WorkerCursorGeometry.panelSize
        super.init(
            contentRect: NSRect(x: 0, y: 0, width: size.width, height: size.height),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        super.ignoresMouseEvents = true
        title = slot.accessibilityName
        setAccessibilityLabel(slot.accessibilityName)
        isFloatingPanel = true
        level = .floating
        // A window ordered out in one Space must come back in the Space on screen.
        collectionBehavior = [.ignoresCycle, .transient, .moveToActiveSpace]
        isExcludedFromWindowsMenu = true
        sharingType = .none
        hasShadow = false
        animationBehavior = .none
        isOpaque = false
        backgroundColor = .clear
        hidesOnDeactivate = false
        isMovable = false
        isMovableByWindowBackground = false
        isReleasedWhenClosed = false
        contentView = WorkerCursorView(slot: slot, frame: NSRect(origin: .zero, size: size))
    }
}

/// Observes `BrowserTargetBoundsStore` and positions at most two small cursor panels
/// using a main-run-loop timer (at most 10 Hz) that runs only while a headed worker
/// has trackable bounds. No panel, timer or window-list call exists otherwise.
final class WorkerCursorController: BrowserTargetBoundsObserver {
    private let tracker: WorkerCursorTracker
    private let windowList: () -> [CursorWindowInfo]
    private let displays: () -> (displays: [PanelDisplay], primaryHeight: CGFloat)
    private let panelWindowIDs: () -> Set<Int>
    private let selfPID: pid_t
    private let clock: () -> TimeInterval
    private let pollInterval: TimeInterval
    private var panels: [WorkerCursorSlot: WorkerCursorPanel] = [:]
    private var timer: Timer?

    init(
        windowList: @escaping () -> [CursorWindowInfo] = WorkerCursorController.onScreenCursorWindows,
        displays: @escaping () -> (displays: [PanelDisplay], primaryHeight: CGFloat) = WorkerCursorController.liveDisplays,
        panelWindowIDs: @escaping () -> Set<Int> = { [] },
        selfPID: pid_t = getpid(),
        clock: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime },
        pollInterval: TimeInterval = 0.1
    ) {
        self.tracker = WorkerCursorTracker(clock: clock)
        self.windowList = windowList
        self.displays = displays
        self.panelWindowIDs = panelWindowIDs
        self.selfPID = selfPID
        self.clock = clock
        self.pollInterval = max(0.1, pollInterval)
    }

    deinit {
        stopTimer()
        closeAllPanels()
    }

    /// Window numbers of any created cursor panels (empty when none exist).
    var windowIDs: Set<Int> {
        var ids = Set<Int>()
        for panel in panels.values where panel.windowNumber > 0 {
            ids.insert(panel.windowNumber)
        }
        return ids
    }

    var isTimerRunning: Bool { timer != nil }
    var createdPanelCount: Int { panels.count }

    func panel(for slot: WorkerCursorSlot) -> WorkerCursorPanel? {
        panels[slot]
    }

    func assignedSlot(for worker: String) -> WorkerCursorSlot? {
        tracker.slot(for: worker)
    }

    /// Lightweight on-screen window inventory without titles, owner names or permissions.
    static func onScreenCursorWindows() -> [CursorWindowInfo] {
        let options: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
        guard let raw = CGWindowListCopyWindowInfo(options, kCGNullWindowID) as? [[String: Any]] else {
            return []
        }
        return raw.compactMap { entry in
            guard let number = entry[kCGWindowNumber as String] as? NSNumber,
                  let owner = entry[kCGWindowOwnerPID as String] as? NSNumber else {
                return nil
            }
            let layer = (entry[kCGWindowLayer as String] as? NSNumber)?.intValue ?? 0
            var bounds = CGRect.zero
            if let rect = entry[kCGWindowBounds as String] as? NSDictionary,
               let parsed = CGRect(dictionaryRepresentation: rect) {
                bounds = parsed
            }
            let isOnScreen = (entry[kCGWindowIsOnscreen as String] as? NSNumber)?.boolValue ?? false
            return CursorWindowInfo(
                windowID: number.intValue,
                pid: owner.int32Value,
                layer: layer,
                bounds: bounds,
                isOnScreen: isOnScreen
            )
        }
    }

    static func liveDisplays() -> (displays: [PanelDisplay], primaryHeight: CGFloat) {
        let screens = NSScreen.screens
        guard let primary = screens.first(where: { $0.frame.origin == .zero }) ?? screens.first else {
            return ([], 0)
        }
        let height = primary.frame.height
        let list = screens.map { screen in
            PanelDisplay(
                frame: ScreenSpace.topLeft(fromAppKit: screen.frame, primaryHeight: height),
                visibleFrame: ScreenSpace.topLeft(fromAppKit: screen.visibleFrame, primaryHeight: height),
                scale: screen.backingScaleFactor
            )
        }
        return (list, height)
    }

    // MARK: - BrowserTargetBoundsObserver

    func browserWorkerDidStart(_ worker: String) {
        onMain { [weak self] in
            self?.tracker.startWorker(worker)
        }
    }

    func browserWorkerDidUpdateBounds(_ bounds: BrowserTargetBounds) {
        onMain { [weak self] in
            guard let self else { return }
            let now = self.clock()
            let slot = self.tracker.updateBounds(bounds, now: now)
            if self.tracker.hasTrackableBounds(now: now) {
                if let slot,
                   bounds.windowRect == nil || bounds.browserPID == nil || bounds.viewportSize == nil {
                    self.panels[slot]?.orderOut(nil)
                }
                self.startTimerIfNeeded()
            } else {
                if let slot {
                    self.panels[slot]?.orderOut(nil)
                }
                self.stopTimer()
            }
        }
    }

    func browserWorkerDidEnd(_ worker: String) {
        onMain { [weak self] in
            guard let self else { return }
            let slot = self.tracker.slot(for: worker)
            self.tracker.endWorker(worker)
            if let slot {
                self.panels[slot]?.orderOut(nil)
            }
            if !self.tracker.hasTrackableBounds(now: self.clock()) {
                self.stopTimer()
            }
        }
    }

    func browserWorkersDidStop() {
        onMain { [weak self] in
            guard let self else { return }
            self.tracker.stop()
            self.hideAllPanels()
            self.stopTimer()
        }
    }

    func browserWorkersDidReset() {
        onMain { [weak self] in
            guard let self else { return }
            self.tracker.reset()
            self.closeAllPanels()
            self.stopTimer()
        }
    }

    // MARK: - Timer & panel updates

    private func onMain(_ work: @escaping () -> Void) {
        if Thread.isMainThread {
            work()
        } else {
            DispatchQueue.main.async(execute: work)
        }
    }

    private func startTimerIfNeeded() {
        guard timer == nil else { return }
        let created = Timer(timeInterval: pollInterval, repeats: true) { [weak self] _ in
            self?.tick()
        }
        RunLoop.main.add(created, forMode: .common)
        timer = created
    }

    private func stopTimer() {
        timer?.invalidate()
        timer = nil
    }

    private func tick() {
        let now = clock()
        guard tracker.hasTrackableBounds(now: now) else {
            hideAllPanels()
            stopTimer()
            return
        }
        let snapshot = windowList()
        let displayInfo = displays()
        let panelIDs = panelWindowIDs()
        let decisions = tracker.evaluateAll(
            windows: snapshot,
            displays: displayInfo.displays,
            now: now,
            selfPID: selfPID,
            panelWindowIDs: panelIDs
        )
        var shownSlots = Set<WorkerCursorSlot>()
        for decision in decisions.values {
            switch decision {
            case .show(let slot, let point):
                shownSlots.insert(slot)
                showPanel(slot: slot, at: point, primaryHeight: displayInfo.primaryHeight)
            case .hide(let maybeSlot, _):
                if let slot = maybeSlot {
                    panels[slot]?.orderOut(nil)
                }
            }
        }
        for (slot, panel) in panels where !shownSlots.contains(slot) {
            panel.orderOut(nil)
        }
        if !tracker.hasTrackableBounds(now: now) {
            stopTimer()
        }
    }

    private func showPanel(slot: WorkerCursorSlot, at point: CGPoint, primaryHeight: CGFloat) {
        let panel: WorkerCursorPanel
        if let existing = panels[slot] {
            panel = existing
        } else {
            let created = WorkerCursorPanel(slot: slot)
            panels[slot] = created
            panel = created
        }
        let frame = WorkerCursorGeometry.appKitPanelFrame(
            cursorPoint: point,
            primaryHeight: primaryHeight
        )
        panel.setFrame(frame, display: true, animate: false)
        if !panel.isVisible {
            panel.orderFrontRegardless()
        }
    }

    private func hideAllPanels() {
        for panel in panels.values {
            panel.orderOut(nil)
        }
    }

    private func closeAllPanels() {
        for panel in panels.values {
            panel.orderOut(nil)
            panel.close()
        }
        panels.removeAll()
    }
}

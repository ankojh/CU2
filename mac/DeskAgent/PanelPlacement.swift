import CoreGraphics
import Foundation

/// One display in global screen points with the top-left origin of the main
/// display (the coordinate space of CGWindowList bounds). `visibleFrame`
/// excludes the menu bar and Dock.
struct PanelDisplay: Equatable {
    let frame: CGRect
    let visibleFrame: CGRect
    let scale: CGFloat

    init(frame: CGRect, visibleFrame: CGRect, scale: CGFloat = 1) {
        self.frame = frame
        self.visibleFrame = visibleFrame
        self.scale = scale
    }
}

enum PanelSide: String, Equatable {
    case left, right
}

/// Tracks click-through when the panel grows during an in-flight pointer action.
/// `PanelClickGate` checks the frame once at action start, so any growth while an
/// action runs must let clicks through until all overlapping actions end.
struct PanelGrowthClickGuard: Equatable {
    private(set) var ignoresMouse = false
    private(set) var pointerActionActive = false
    private(set) var grewDuringAction = false

    var effectiveIgnoresMouse: Bool { ignoresMouse || grewDuringAction }

    mutating func setIgnoresMouse(_ ignores: Bool) -> Bool {
        ignoresMouse = ignores
        return effectiveIgnoresMouse
    }

    mutating func setPointerActionActive(_ active: Bool) -> Bool {
        pointerActionActive = active
        if !active {
            grewDuringAction = false
        }
        return effectiveIgnoresMouse
    }

    mutating func contentWillResize(newHeight: CGFloat, currentHeight: CGFloat) -> Bool {
        if pointerActionActive, newHeight > currentHeight {
            grewDuringAction = true
        }
        return effectiveIgnoresMouse
    }
}

/// Everything the placement decision depends on. Pure value: no screen,
/// window or pointer APIs are read here.
struct PanelPlacementInput: Equatable {
    var displays: [PanelDisplay]
    /// The window holding the work, in global screen points (top-left origin).
    var targetWindow: CGRect?
    /// The expanded panel size. The width is 264; the height follows the content.
    var panelSize: CGSize
    /// The collapsed mic-button size.
    var collapsedSize: CGSize = CGSize(width: 50, height: 46)
    /// Where the panel is now, or nil before its first placement.
    var currentFrame: CGRect?
    var isCollapsed: Bool = false
    /// Pointer is over a collapsed panel (expand) or over a hover-expanded panel (stay expanded).
    var isHovered: Bool = false
    /// The panel is expanded right now only because the pointer hovered the collapsed button.
    var isHoverExpanded: Bool = false
    /// The owner's pointer, global screen points.
    var pointer: CGPoint? = nil
    /// The owner is typing in the panel.
    var ownerTyping: Bool = false
    /// When the panel last moved automatically. Hover expand/collapse does not count.
    var lastMoveAt: TimeInterval? = nil
    var now: TimeInterval = 0
    /// The owner dragged the panel: placement stays out of the way until relaunch (position only).
    var dragOverride: Bool = false
    /// The owner opened the panel (shortcut, menu or click): keep it expanded while it has the keyboard.
    var holdExpanded: Bool = false
    /// True when `holdExpanded` is driven only by speech (not owner-open or an asking card/question).
    var speechHoldOnly: Bool = false
    /// Saved top-left origin of a dragged collapsed icon that speech unfolded, so it folds back there.
    var returnToCollapsedOrigin: CGPoint? = nil
}

struct PanelPlacementPlan: Equatable {
    /// Frame to apply now (global screen points, top-left origin), or nil to leave the panel where it is.
    let frame: CGRect?
    /// True when the panel should show only the mic button.
    let collapsed: Bool
    /// Side of the display the panel is on (nil only when there are no displays).
    let side: PanelSide?
    /// Index into `PanelPlacementInput.displays`.
    let displayIndex: Int?

    static func stay(_ input: PanelPlacementInput, side: PanelSide?, index: Int?) -> PanelPlacementPlan {
        PanelPlacementPlan(frame: nil, collapsed: input.isCollapsed, side: side, displayIndex: index)
    }
}

/// Pure placement rules: right edge near the top on the display holding the
/// work; when the target window overlaps a side, prefer the side with less
/// overlap; when it overlaps both sides, collapse to the mic button. The panel
/// never moves under the pointer, while the owner is typing, or more than once
/// every two seconds (hover expand/collapse is immediate).
enum PanelPlacement {
    static let edgeInset: CGFloat = 16
    static let topInset: CGFloat = 8
    static let moveInterval: TimeInterval = 2.0
    static let collapsedSize = CGSize(width: 50, height: 46)

    static func plan(_ input: PanelPlacementInput) -> PanelPlacementPlan {
        guard !input.displays.isEmpty else {
            return PanelPlacementPlan(frame: nil, collapsed: input.isCollapsed, side: nil, displayIndex: nil)
        }
        let index = chooseDisplay(input)
        let display = input.displays[index]
        let currentSide = input.currentFrame.flatMap { Self.side(of: $0, on: display) }
        let expanded = CGSize(width: max(1, input.panelSize.width), height: max(1, input.panelSize.height))
        let collapsed = CGSize(width: max(1, input.collapsedSize.width), height: max(1, input.collapsedSize.height))

        // Dragging overrides position only: hover and owner-open still resize the panel
        // around the dragged top-left corner, and a vanished display is rescued.
        if input.dragOverride {
            if let current = input.currentFrame, !isOnAnyDisplay(current, displays: input.displays) {
                let size = input.isCollapsed ? collapsed : expanded
                let rescued = frame(side: .right, size: size, display: display)
                return PanelPlacementPlan(frame: rescued, collapsed: input.isCollapsed,
                                          side: .right, displayIndex: index)
            }
            if let current = input.currentFrame {
                let dragIndex = bestDisplay(for: current, in: input.displays) ?? index
                let dragDisplay = input.displays[dragIndex]
                let dragSide = Self.side(of: current, on: dragDisplay)
                if input.isCollapsed && (input.isHovered || input.holdExpanded) {
                    // Hover and owner-open fold back around the same corner, so only an
                    // unfold by speech (which returns to its saved spot) may shift the panel.
                    let inPlace = CGRect(x: current.minX, y: current.minY,
                                         width: expanded.width, height: expanded.height)
                    let expandedFrame = input.speechHoldOnly && !input.isHovered
                        ? clamped(inPlace, to: dragDisplay) : inPlace
                    return PanelPlacementPlan(frame: expandedFrame, collapsed: false,
                                              side: Self.side(of: expandedFrame, on: dragDisplay),
                                              displayIndex: dragIndex)
                }
                if input.isHoverExpanded && !input.isHovered {
                    let collapsedFrame = CGRect(x: current.minX, y: current.minY,
                                                 width: collapsed.width, height: collapsed.height)
                    return PanelPlacementPlan(frame: collapsedFrame, collapsed: true,
                                              side: dragSide, displayIndex: dragIndex)
                }
                if !input.isCollapsed, !input.holdExpanded, let origin = input.returnToCollapsedOrigin {
                    let pointerOnPanel = input.pointer.map { current.contains($0) } ?? false
                    if !pointerOnPanel && !input.ownerTyping {
                        let parked = CGRect(x: origin.x, y: origin.y,
                                            width: collapsed.width, height: collapsed.height)
                        let collapsedFrame = isOnAnyDisplay(parked, displays: input.displays)
                            ? parked : clamped(parked, to: dragDisplay)
                        return PanelPlacementPlan(frame: collapsedFrame, collapsed: true,
                                                  side: Self.side(of: collapsedFrame, on: dragDisplay),
                                                  displayIndex: dragIndex)
                    }
                }
                return .stay(input, side: dragSide, index: dragIndex)
            }
        }

        let leftFrame = frame(side: .left, size: expanded, display: display)
        let rightFrame = frame(side: .right, size: expanded, display: display)
        let leftOverlap = overlap(leftFrame, input.targetWindow)
        let rightOverlap = overlap(rightFrame, input.targetWindow)
        let bothOverlap = leftOverlap > 0 && rightOverlap > 0
        let desiredCollapsed = bothOverlap && !input.isHovered && !input.holdExpanded
        let offscreen = input.currentFrame.map { !isOnAnyDisplay($0, displays: input.displays) } ?? false

        let preferred: PanelSide
        if leftOverlap < rightOverlap {
            preferred = .left
        } else if rightOverlap < leftOverlap {
            preferred = .right
        } else {
            preferred = .right
        }

        // The owner opened the panel (or speech holds it open): it stays expanded
        // whatever window is underneath. When speech is the only reason for the hold
        // and the panel is already open on a display, keep its current side instead
        // of jumping mid-sentence.
        if input.holdExpanded {
            if input.speechHoldOnly, let current = input.currentFrame, !input.isCollapsed, !offscreen {
                let currentDisplayIndex = bestDisplay(for: current, in: input.displays) ?? index
                let sideNow = Self.side(of: current, on: input.displays[currentDisplayIndex])
                return .stay(input, side: sideNow, index: currentDisplayIndex)
            }
            let heldFrame = frame(side: preferred, size: expanded, display: display)
            if let current = input.currentFrame, !input.isCollapsed, framesAreClose(current, heldFrame) {
                return PanelPlacementPlan(frame: nil, collapsed: false, side: preferred, displayIndex: index)
            }
            let blocked = input.ownerTyping
                || (input.pointer.map { input.currentFrame?.contains($0) ?? false } ?? false)
            if !input.isCollapsed, blocked {
                return .stay(input, side: currentSide ?? preferred, index: index)
            }
            return PanelPlacementPlan(frame: heldFrame, collapsed: false,
                                      side: preferred, displayIndex: index)
        }

        let size = desiredCollapsed ? collapsed : expanded
        var side = preferred
        var desired = frame(side: side, size: size, display: display)

        // Hover expand/collapse is driven by the owner's pointer and is immediate.
        if input.isCollapsed && input.isHovered && !desiredCollapsed {
            return PanelPlacementPlan(frame: desired, collapsed: false, side: side, displayIndex: index)
        }
        if input.isHoverExpanded && !input.isHovered {
            if desiredCollapsed {
                let collapsedFrame = frame(side: preferred, size: collapsed, display: display)
                return PanelPlacementPlan(frame: collapsedFrame, collapsed: true, side: preferred, displayIndex: index)
            }
        }

        if let current = input.currentFrame, !offscreen, input.isCollapsed == desiredCollapsed,
           framesAreClose(current, desired) {
            return PanelPlacementPlan(frame: nil, collapsed: desiredCollapsed, side: side, displayIndex: index)
        }

        // Automatic moves wait while the owner types (a few seconds after the last
        // key), while they point at the panel, and for two seconds after the last
        // automatic move. A vanished display is rescued at once.
        if !offscreen {
            if input.ownerTyping {
                return .stay(input, side: currentSide ?? side, index: index)
            }
            if let pointer = input.pointer, let current = input.currentFrame, current.contains(pointer) {
                return .stay(input, side: currentSide ?? side, index: index)
            }
            if let last = input.lastMoveAt, input.currentFrame != nil, input.now - last < moveInterval {
                return .stay(input, side: currentSide ?? side, index: index)
            }
        }
        if let pointer = input.pointer, desired.contains(pointer) {
            // Never move under the pointer. The other side works when it does
            // not cover the work, or when the panel is only a mic button.
            let alternate: PanelSide = side == .right ? .left : .right
            let alternateOverlap = alternate == .left ? leftOverlap : rightOverlap
            let alternateFrame = frame(side: alternate, size: size, display: display)
            let alternateCoversWork = !desiredCollapsed && alternateOverlap > 0
            if !alternateCoversWork && !alternateFrame.contains(pointer) {
                if let current = input.currentFrame, !offscreen, framesAreClose(current, alternateFrame) {
                    return .stay(input, side: alternate, index: index)
                }
                side = alternate
                desired = alternateFrame
            } else if !offscreen {
                return .stay(input, side: currentSide ?? side, index: index)
            }
        }
        return PanelPlacementPlan(frame: desired, collapsed: desiredCollapsed, side: side, displayIndex: index)
    }

    /// Computes the resized AppKit frame (bottom-left origin), keeping the top edge fixed
    /// while preventing growth past the screen's visible bottom. A panel the owner parked
    /// lower than that (beside the Dock) is never pushed up.
    static func resizedAppKitFrame(current: CGRect, width: CGFloat, height: CGFloat, visibleMinY: CGFloat?) -> CGRect {
        let floorY = min(visibleMinY ?? -.greatestFiniteMagnitude, current.minY)
        let y = max(floorY, current.maxY - height)
        return CGRect(x: current.minX, y: y, width: width, height: height)
    }

    /// True when the rect overlaps at least one display still connected.
    static func isOnAnyDisplay(_ rect: CGRect, displays: [PanelDisplay]) -> Bool {
        for display in displays {
            let intersection = display.frame.intersection(rect)
            if !intersection.isNull, !intersection.isEmpty { return true }
        }
        return false
    }

    /// The display holding the work: the one with the largest overlap with the
    /// target window. With no target, keep the current panel display, else the main display.
    static func chooseDisplay(_ input: PanelPlacementInput) -> Int {
        if let target = input.targetWindow, !target.isEmpty, let index = bestDisplay(for: target, in: input.displays) {
            return index
        }
        if let current = input.currentFrame, let index = bestDisplay(for: current, in: input.displays) {
            return index
        }
        return 0
    }

    static func bestDisplay(for rect: CGRect, in displays: [PanelDisplay]) -> Int? {
        var bestIndex = 0
        var bestArea: CGFloat = 0
        var found = false
        for (index, display) in displays.enumerated() {
            let overlap = display.frame.intersection(rect)
            guard !overlap.isNull, !overlap.isEmpty else { continue }
            let area = overlap.width * overlap.height
            if area > bestArea {
                bestArea = area
                bestIndex = index
                found = true
            }
        }
        if found { return bestIndex }
        let center = CGPoint(x: rect.midX, y: rect.midY)
        if let index = displays.firstIndex(where: { $0.frame.contains(center) }) { return index }
        return displays.indices.min { lhs, rhs in
            distanceSquared(center, displays[lhs].frame) < distanceSquared(center, displays[rhs].frame)
        }
    }

    static func frame(side: PanelSide, size: CGSize, display: PanelDisplay) -> CGRect {
        let visible = display.visibleFrame.isEmpty ? display.frame : display.visibleFrame
        let rawX: CGFloat
        switch side {
        case .left: rawX = visible.minX + edgeInset
        case .right: rawX = visible.maxX - edgeInset - size.width
        }
        let highestX = max(visible.minX, visible.maxX - size.width)
        let x = min(max(rawX, visible.minX), highestX)
        let rawY = visible.minY + topInset
        let highestY = max(visible.minY, visible.maxY - size.height)
        let y = min(max(rawY, visible.minY), highestY)
        return CGRect(x: x, y: y, width: size.width, height: size.height)
    }

    private static func clamped(_ rect: CGRect, to display: PanelDisplay) -> CGRect {
        let visible = display.visibleFrame.isEmpty ? display.frame : display.visibleFrame
        let highestX = max(visible.minX, visible.maxX - rect.width)
        let highestY = max(visible.minY, visible.maxY - rect.height)
        let x = min(max(rect.minX, visible.minX), highestX)
        let y = min(max(rect.minY, visible.minY), highestY)
        return CGRect(x: x, y: y, width: rect.width, height: rect.height)
    }

    private static func side(of rect: CGRect, on display: PanelDisplay) -> PanelSide {
        rect.midX <= display.frame.midX ? .left : .right
    }

    private static func overlap(_ rect: CGRect, _ target: CGRect?) -> CGFloat {
        guard let target, !target.isEmpty, !target.isNull else { return 0 }
        let intersection = rect.intersection(target)
        guard !intersection.isNull, !intersection.isEmpty else { return 0 }
        return intersection.width * intersection.height
    }

    private static func framesAreClose(_ lhs: CGRect, _ rhs: CGRect) -> Bool {
        abs(lhs.minX - rhs.minX) < 0.5 && abs(lhs.minY - rhs.minY) < 0.5
            && abs(lhs.width - rhs.width) < 0.5 && abs(lhs.height - rhs.height) < 0.5
    }

    private static func distanceSquared(_ point: CGPoint, _ rect: CGRect) -> CGFloat {
        let dx = max(rect.minX - point.x, 0, point.x - rect.maxX)
        let dy = max(rect.minY - point.y, 0, point.y - rect.maxY)
        return dx * dx + dy * dy
    }
}

/// Converts between AppKit frames (bottom-left origin, points) and the global
/// top-left point space used by CGWindowList, the driver and placement.
enum ScreenSpace {
    static func topLeft(fromAppKit frame: CGRect, primaryHeight: CGFloat) -> CGRect {
        CGRect(x: frame.minX, y: primaryHeight - frame.maxY, width: frame.width, height: frame.height)
    }

    static func appKit(fromTopLeft frame: CGRect, primaryHeight: CGFloat) -> CGRect {
        CGRect(x: frame.minX, y: primaryHeight - frame.maxY, width: frame.width, height: frame.height)
    }

    static func topLeftPoint(fromAppKit point: CGPoint, primaryHeight: CGFloat) -> CGPoint {
        CGPoint(x: point.x, y: primaryHeight - point.y)
    }
}

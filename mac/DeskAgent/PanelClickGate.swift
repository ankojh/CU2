import CoreGraphics
import Foundation

/// What the click gate needs from DeskAgent's panel. The real panel forwards
/// this to its window; tests use a fake.
protocol PanelMouseShield: AnyObject {
    /// The panel's current frame in global screen points (origin top-left of the main display).
    var panelFrameInScreenPoints: CGRect { get }
    var isPanelVisible: Bool { get }
    /// When true the panel lets every click pass through to what is under it.
    func setIgnoresMouseEvents(_ ignores: Bool)
    /// True while a pointer action is in flight, so placement must not move the panel.
    func setPointerActionActive(_ active: Bool)
}

/// A gate that reserves something for one action (the panel's mouse pass-through)
/// hears when that action ends, whatever the outcome.
protocol ActionEndObserving: AnyObject {
    func actionEnded(toolUseID: String?)
    /// Stop, engine loss or shutdown: release everything held for actions now.
    func cancelAllActions()
}

/// Shared click-through and placement-hold reservation counter across all workers.
/// Only the last reservation to finish restores the panel. Main-thread only.
final class PanelShieldReservations {
    private var entries: [String: Bool] = [:]
    private var panelIgnoring = false
    private var panelHolding = false

    var activeCount: Int { entries.count }
    var isIgnoringMouse: Bool { entries.values.contains(true) }

    func set(key: String, ignoresMouse: Bool, on panel: PanelMouseShield?) {
        entries[key] = ignoresMouse
        sync(on: panel)
    }

    func remove(key: String, on panel: PanelMouseShield?) {
        entries.removeValue(forKey: key)
        sync(on: panel)
    }

    func removeAll(prefix: String, on panel: PanelMouseShield?) {
        entries = entries.filter { !$0.key.hasPrefix(prefix) }
        sync(on: panel)
    }

    private func sync(on panel: PanelMouseShield?) {
        let ignores = isIgnoringMouse
        let holding = !entries.isEmpty
        guard let panel else {
            panelIgnoring = false
            panelHolding = false
            return
        }
        if ignores != panelIgnoring {
            panelIgnoring = ignores
            panel.setIgnoresMouseEvents(ignores)
        }
        if holding != panelHolding {
            panelHolding = holding
            panel.setPointerActionActive(holding)
        }
    }
}

/// Runs after the front-window gate, once the target window is resolved.
///
/// Clicks must never hit DeskAgent's panel while allowing the owner to use it.
/// The gate only shields actions that can really press the pointer:
/// - set_value, type_text/press_key/hotkey without x,y, and AX element-token
///   clicks (click/right_click) do not move the real pointer;
/// - double_click by element token can fall back to a pixel double-click at the
///   element centre, and scroll by element token sends a real wheel event at the
///   element, so those are unknown pointer positions;
/// - x/y clicks, drags, draw canvases, and keyboard tools given x,y are mapped
///   from window-local screenshot pixels to global screen points.
/// A pointer action whose target window does not intersect the panel never
/// needs the mouse ignored. When the window does overlap, a pointer position is
/// only trusted when the screenshot scale (get_window_state frame_scale) has
/// been learned for that window; otherwise the position is unknown and the
/// panel ignores the mouse for the whole action. Unknown positions or paths
/// under the panel also ignore for the whole action. A batch only counts its
/// pointer steps. Every pointer action holds placement until it ends, and the
/// ignore always ends on the tool result, a denial, Stop, engine loss,
/// shutdown, or the safety time limit.
final class PanelClickGate: ActionGate, ActionEndObserving, FrontWindowObserving {
    /// The panel to shield, read fresh for each action. Nil until the panel exists.
    var panel: () -> PanelMouseShield? = { nil }
    var windows: () -> [FrontWindowInfo] = { FrontWindowInfo.onScreen() }
    var allWindows: () -> [FrontWindowInfo] = { FrontWindowInfo.list(optionOnScreenOnly: false) }
    /// Longest the panel may ignore the mouse for one action. Ticket 05's draw
    /// runs up to 60 s; this stays below the CLI's 90 s tool timeout.
    var ignoreTimeLimit: TimeInterval = 75.0
    var schedule: (TimeInterval, @escaping () -> Void) -> Void = { delay, work in
        DispatchQueue.main.asyncAfter(deadline: .now() + max(0, delay), execute: work)
    }

    private struct ActiveAction {
        let ignoresMouse: Bool
        var timer: DispatchWorkItem?
    }

    private struct PointerDecision {
        /// True when the panel must let the mouse through for the whole action.
        let ignoreMouse: Bool
        /// Where a known pointer touch is, for diagnostics.
        let point: CGPoint?
    }

    /// One pointer effect inside a tool or a run_steps step.
    private enum PointerCheck {
        /// This step uses no real pointer.
        case none
        /// Window-local screenshot pixels.
        case point(CGFloat, CGFloat)
        case segment(CGFloat, CGFloat, CGFloat, CGFloat)
        /// Canvas rect in window-local screenshot pixels, with the screenshot's
        /// pixel size the draw tool was given (`image_size`).
        case rect(CGFloat, CGFloat, CGFloat, CGFloat, imageWidth: CGFloat?, imageHeight: CGFloat?)
        /// The tool presses/moves the pointer at a position the gate cannot know.
        case unknown
    }

    private var active: [String: ActiveAction] = [:]
    private var anonymousCounter = 0
    private var snapshotScales: [String: CGFloat] = [:]
    private let ownerPrefix = UUID().uuidString.lowercased() + ":"
    private let localReservations = PanelShieldReservations()
    /// Coordinator-owned shared reservation counter. When set, overlapping
    /// clicks across workers share one count so the last one restores the panel.
    var sharedReservations: PanelShieldReservations?

    private var reservations: PanelShieldReservations {
        sharedReservations ?? localReservations
    }

    /// Number of actions currently holding the panel for this gate.
    var activeCount: Int { active.count }
    var isIgnoringMouse: Bool { active.values.contains { $0.ignoresMouse } }
    /// Total reservations across all workers sharing the panel.
    var sharedActiveCount: Int { reservations.activeCount }
    var sharedIsIgnoringMouse: Bool { reservations.isIgnoringMouse }

    // MARK: - ActionGate

    func check(tool rawTool: String, arguments rawArguments: [String: Any], state: ActionState,
               completion: @escaping (GateDecision) -> Void) throws {
        let tool = FrontWindowGate.shortTool(rawTool)
        guard let panel = panel(), panel.isPanelVisible else {
            completion(.allow)
            return
        }
        let frame = panel.panelFrameInScreenPoints
        guard !frame.isNull, frame.width > 0, frame.height > 0 else {
            completion(.allow)
            return
        }
        guard let decision = pointerDecision(tool: tool, arguments: rawArguments, panelFrame: frame) else {
            completion(.allow)
            return
        }
        let key = state.toolUseID ?? nextAnonymousKey()
        begin(key: key, ignoresMouse: decision.ignoreMouse)
        completion(.allow)
    }

    // MARK: - ActionEndObserving

    func actionEnded(toolUseID: String?) {
        if let toolUseID {
            end(key: toolUseID)
        } else {
            cancelAllActions()
        }
    }

    func cancelAllActions() {
        for entry in active.values { entry.timer?.cancel() }
        active.removeAll()
        reservations.removeAll(prefix: ownerPrefix, on: panel())
    }

    /// Used during worker deinit, when weak references inside `panel` are already nil.
    func releaseSharedReservations(on explicitPanel: PanelMouseShield?) {
        for entry in active.values { entry.timer?.cancel() }
        active.removeAll()
        reservations.removeAll(prefix: ownerPrefix, on: explicitPanel)
    }

    // MARK: - FrontWindowObserving

    func postToolUse(tool rawTool: String, toolUseID: String?, input: [String: Any], response: Any?,
                     completion: @escaping () -> Void) {
        if FrontWindowGate.shortTool(rawTool) == "get_window_state" {
            observeScale(input: input, response: response)
        }
        completion()
    }

    // MARK: - Active reservations

    private func nextAnonymousKey() -> String {
        anonymousCounter += 1
        return "anonymous-\(anonymousCounter)"
    }

    private func begin(key: String, ignoresMouse: Bool) {
        active[key]?.timer?.cancel()
        var entry = ActiveAction(ignoresMouse: ignoresMouse, timer: nil)
        if ignoreTimeLimit > 0 {
            let item = DispatchWorkItem { [weak self] in self?.expire(key) }
            entry.timer = item
            schedule(ignoreTimeLimit) { item.perform() }
        }
        active[key] = entry
        reservations.set(key: ownerPrefix + key, ignoresMouse: ignoresMouse, on: panel())
    }

    private func expire(_ key: String) {
        guard let entry = active.removeValue(forKey: key) else { return }
        entry.timer?.cancel()
        reservations.remove(key: ownerPrefix + key, on: panel())
    }

    private func end(key: String) {
        if let entry = active.removeValue(forKey: key) {
            entry.timer?.cancel()
        }
        reservations.remove(key: ownerPrefix + key, on: panel())
    }

    // MARK: - Pointer policy

    /// nil means the action never presses the real pointer, so the panel is untouched.
    private func pointerDecision(tool: String, arguments: [String: Any],
                                 panelFrame: CGRect) -> PointerDecision? {
        let checks: [PointerCheck]
        if tool == "run_steps" {
            checks = batchPointerChecks(arguments)
        } else {
            checks = [Self.pointerCheck(tool: tool, arguments: arguments)]
        }
        let pointerChecks = checks.filter { check in
            if case .none = check { return false }
            return true
        }
        guard !pointerChecks.isEmpty else { return nil }

        guard let (windowBounds, scale) = targetGeometry(arguments) else {
            // The window is unknown, so its overlap and pointer positions are unknown.
            return PointerDecision(ignoreMouse: true, point: nil)
        }
        guard Self.overlaps(windowBounds, panelFrame) else {
            // The action stays inside a window that does not touch the panel.
            return PointerDecision(ignoreMouse: false, point: nil)
        }

        let hitFrame = panelFrame.insetBy(dx: -0.5, dy: -0.5)
        var knownPoint: CGPoint?
        for check in pointerChecks {
            switch check {
            case .none:
                continue
            case .unknown:
                return PointerDecision(ignoreMouse: true, point: nil)
            case .point(let x, let y):
                guard let scale else {
                    // Without a learned screenshot scale the position is unknown.
                    return PointerDecision(ignoreMouse: true, point: nil)
                }
                let point = Self.point(x: x, y: y, in: windowBounds, scale: scale)
                if knownPoint == nil { knownPoint = point }
                if hitFrame.contains(point) { return PointerDecision(ignoreMouse: true, point: point) }
            case .segment(let fromX, let fromY, let toX, let toY):
                guard let scale else { return PointerDecision(ignoreMouse: true, point: nil) }
                let start = Self.point(x: fromX, y: fromY, in: windowBounds, scale: scale)
                let finish = Self.point(x: toX, y: toY, in: windowBounds, scale: scale)
                if knownPoint == nil { knownPoint = start }
                if Self.segmentIntersects(hitFrame, start, finish) {
                    return PointerDecision(ignoreMouse: true, point: start)
                }
            case .rect(let x, let y, let width, let height, let imageWidth, let imageHeight):
                // draw defines canvas in screenshot pixels of the measured
                // image (`image_size`), mapped through the window's live frame.
                guard let imageWidth, let imageHeight, imageWidth > 0, imageHeight > 0 else {
                    return PointerDecision(ignoreMouse: true, point: nil)
                }
                let scaleX = imageWidth / windowBounds.width
                let scaleY = imageHeight / windowBounds.height
                guard scaleX > 0, scaleY > 0,
                      abs(scaleX - scaleY) / max(scaleX, scaleY) <= 0.03 else {
                    return PointerDecision(ignoreMouse: true, point: nil)
                }
                let topLeft = CGPoint(x: windowBounds.minX + x / scaleX,
                                      y: windowBounds.minY + y / scaleY)
                let rect = CGRect(x: topLeft.x, y: topLeft.y,
                                  width: width / scaleX, height: height / scaleY)
                if knownPoint == nil { knownPoint = topLeft }
                if hitFrame.intersects(rect) {
                    return PointerDecision(ignoreMouse: true, point: topLeft)
                }
            }
        }
        return PointerDecision(ignoreMouse: false, point: knownPoint)
    }

    private func batchPointerChecks(_ arguments: [String: Any]) -> [PointerCheck] {
        guard let steps = arguments["steps"] as? [Any] else { return [.unknown] }
        var checks: [PointerCheck] = []
        for entry in steps {
            guard let step = entry as? [String: Any] else { continue }
            var toolName: String?
            var stepArgs: [String: Any] = [:]
            if let rawTool = step["tool"] as? String, !rawTool.isEmpty {
                toolName = FrontWindowGate.shortTool(rawTool)
                if let explicit = step["args"] as? [String: Any] {
                    stepArgs = explicit
                } else {
                    stepArgs = step
                }
            } else {
                for (key, value) in step where !["wait_for", "expect", "timeout_ms"].contains(key) {
                    if let explicit = value as? [String: Any] {
                        toolName = FrontWindowGate.shortTool(key)
                        stepArgs = explicit
                        break
                    }
                }
            }
            guard let toolName else { continue }
            checks.append(Self.pointerCheck(tool: toolName, arguments: stepArgs))
        }
        return checks
    }

    /// What real-pointer effect one tool/step has.
    private static func pointerCheck(tool: String, arguments: [String: Any]) -> PointerCheck {
        let fromZoom = (arguments["from_zoom"] as? Bool) == true
        switch tool {
        case "click":
            if let x = number(arguments["x"]), let y = number(arguments["y"]) {
                return fromZoom ? .unknown : .point(x, y)
            }
            // On the element-token AX path a middle-button click falls back to a
            // pixel click at the element's centre; its position is unknown.
            if (arguments["button"] as? String)?.lowercased() == "middle" {
                return .unknown
            }
            // Other element_token clicks (and role/name) are the AX action path: no pointer.
            return .none

        case "double_click":
            if let x = number(arguments["x"]), let y = number(arguments["y"]) {
                return fromZoom ? .unknown : .point(x, y)
            }
            // An element token may fall back to a pixel double-click at its centre.
            if arguments["element_token"] != nil { return .unknown }
            return .none

        case "right_click":
            if let x = number(arguments["x"]), let y = number(arguments["y"]) {
                return fromZoom ? .unknown : .point(x, y)
            }
            // An element token is a pure AXShowMenu RPC: no pointer.
            return .none

        case "drag":
            if fromZoom { return .unknown }
            guard let fromX = number(arguments["from_x"]),
                  let fromY = number(arguments["from_y"]),
                  let toX = number(arguments["to_x"]),
                  let toY = number(arguments["to_y"]) else { return .unknown }
            return .segment(fromX, fromY, toX, toY)

        case "scroll":
            if let x = number(arguments["x"]), let y = number(arguments["y"]) {
                return fromZoom ? .unknown : .point(x, y)
            }
            // A real wheel event at an element's centre: unknown position.
            if arguments["element_token"] != nil { return .unknown }
            // Keystroke scroll has no pointer target.
            return .none

        case "draw":
            guard let canvas = arguments["canvas"] as? [String: Any],
                  let x = number(canvas["x"]), let y = number(canvas["y"]),
                  let width = number(canvas["w"]) ?? number(canvas["width"]),
                  let height = number(canvas["h"]) ?? number(canvas["height"]),
                  width > 0, height > 0 else { return .unknown }
            let image = arguments["image_size"] as? [Any]
            let imageWidth = (image?.count == 2) ? number(image?[0]) : nil
            let imageHeight = (image?.count == 2) ? number(image?[1]) : nil
            return .rect(x, y, width, height, imageWidth: imageWidth, imageHeight: imageHeight)

        case "type_text", "press_key", "hotkey":
            // x,y pixel-focuses a field before typing; otherwise keyboard/AX only.
            if let x = number(arguments["x"]), let y = number(arguments["y"]) {
                return fromZoom ? .unknown : .point(x, y)
            }
            return .none

        case "set_value", "move_cursor", "get_window_state", "zoom",
             "wait_for", "expect", "verify_state", "invoke_menu":
            // AX value writes, cursor-only moves and reads never press the pointer.
            return .none

        default:
            // Acting tools outside the driver's pointer set (browser_* over CDP).
            return .none
        }
    }

    private func targetGeometry(_ arguments: [String: Any]) -> (CGRect, CGFloat?)? {
        let target = arguments["target"] as? [String: Any]
        guard let pid = Self.integer(arguments["pid"]) ?? target.flatMap({ Self.integer($0["pid"]) }),
              let wid = Self.integer(arguments["window_id"])
                ?? target.flatMap({ Self.integer($0["window_id"]) }) else { return nil }
        let matches: (FrontWindowInfo) -> Bool = {
            $0.pid == pid_t(pid) && $0.windowID == wid && $0.layer == 0
        }
        guard let window = windows().first(where: matches) ?? allWindows().first(where: matches),
              window.bounds.width > 0, window.bounds.height > 0 else { return nil }
        return (window.bounds, snapshotScales["\(pid):\(wid)"])
    }

    static func extractFrameScale(from response: Any?) -> CGFloat? {
        guard let raw = jsonObject(response),
              let scale = findNumber("frame_scale", in: raw), scale > 0 else { return nil }
        return scale
    }

    private func observeScale(input: [String: Any], response: Any?) {
        guard let raw = Self.jsonObject(response),
              let scale = Self.extractFrameScale(from: raw) else { return }
        let object = raw as? [String: Any] ?? [:]
        let pid = Self.integer(object["pid"]) ?? Self.integer(input["pid"])
        let wid = Self.integer(object["window_id"]) ?? Self.integer(input["window_id"])
        guard let pid, let wid else { return }
        if snapshotScales.count > 200 { snapshotScales.removeAll() }
        snapshotScales["\(pid):\(wid)"] = scale
    }

    // MARK: - Geometry

    /// Window-local screenshot pixels -> global screen points (top-left origin).
    static func point(x: CGFloat, y: CGFloat, in window: CGRect, scale: CGFloat) -> CGPoint {
        let safeScale = scale > 0 ? scale : 1
        return CGPoint(x: window.minX + x / safeScale, y: window.minY + y / safeScale)
    }

    static func overlaps(_ lhs: CGRect, _ rhs: CGRect) -> Bool {
        let intersection = lhs.intersection(rhs)
        return !intersection.isNull && !intersection.isEmpty
    }

    /// True when the segment from `start` to `finish` touches `rect` (Liang-Barsky).
    static func segmentIntersects(_ rect: CGRect, _ start: CGPoint, _ finish: CGPoint) -> Bool {
        guard !rect.isNull, rect.width > 0, rect.height > 0 else { return false }
        if rect.contains(start) || rect.contains(finish) { return true }
        let dx = finish.x - start.x
        let dy = finish.y - start.y
        var low: CGFloat = 0
        var high: CGFloat = 1
        func clip(_ p: CGFloat, _ q: CGFloat) -> Bool {
            if abs(p) < 0.000001 { return q >= 0 }
            let r = q / p
            if p < 0 {
                if r > high { return false }
                if r > low { low = r }
            } else {
                if r < low { return false }
                if r < high { high = r }
            }
            return true
        }
        return clip(-dx, start.x - rect.minX)
            && clip(dx, rect.maxX - start.x)
            && clip(-dy, start.y - rect.minY)
            && clip(dy, rect.maxY - start.y)
            && low <= high
    }

    // MARK: - JSON helpers

    private static func number(_ value: Any?) -> CGFloat? {
        guard let value else { return nil }
        if let number = value as? NSNumber {
            if CFGetTypeID(number) == CFBooleanGetTypeID() { return nil }
            let double = number.doubleValue
            return double.isFinite ? CGFloat(double) : nil
        }
        if let double = value as? Double { return double.isFinite ? CGFloat(double) : nil }
        if let int = value as? Int { return CGFloat(int) }
        if let text = value as? String, let double = Double(text), double.isFinite {
            return CGFloat(double)
        }
        return nil
    }

    private static func integer(_ value: Any?) -> Int? {
        guard let number = number(value), number.isFinite else { return nil }
        return Int(number)
    }

    private static func jsonObject(_ value: Any?) -> Any? {
        guard let value else { return nil }
        if value is [String: Any] || value is [Any] { return value }
        if let text = value as? String, let data = text.data(using: .utf8),
           let parsed = try? JSONSerialization.jsonObject(with: data) {
            return parsed
        }
        return nil
    }

    private static func findNumber(_ key: String, in value: Any?, depth: Int = 0) -> CGFloat? {
        guard depth < 8, let value else { return nil }
        if let dict = value as? [String: Any] {
            if let direct = number(dict[key]) { return direct }
            for child in dict.values {
                if let found = findNumber(key, in: child, depth: depth + 1) { return found }
            }
        } else if let array = value as? [Any] {
            for child in array {
                if let found = findNumber(key, in: child, depth: depth + 1) { return found }
            }
        } else if let text = value as? String, let data = text.data(using: .utf8),
                  let parsed = try? JSONSerialization.jsonObject(with: data) {
            return findNumber(key, in: parsed, depth: depth + 1)
        }
        return nil
    }
}

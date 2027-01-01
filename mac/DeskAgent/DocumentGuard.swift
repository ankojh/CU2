import AppKit
import ApplicationServices
import Foundation

/// One warning per pre-existing document/run. A repeated action is an explicit
/// model decision after the warning, so intentional edits remain possible.
final class DocumentGuard: ActionGate {
    static let reason = "That document already has the owner's text. Make a new one with cmd+n, unless they asked you to change this one."
    var windows: () -> Set<Int> = { Set(FrontWindowInfo.list(optionOnScreenOnly: false).map(\.windowID)) }
    var pidForWindow: (Int) -> Int? = { window in
        FrontWindowInfo.list(optionOnScreenOnly: false).first(where: { $0.windowID == window }).map { Int($0.pid) }
    }
    var frontDocument: ([String: Any]) -> (pid: Int, window: Int)? = DocumentGuard.resolveFront
    private var warnedApps: Set<String> = []
    var isDocument: ([String: Any]) -> Bool = { _ in false }
    var hasText: (Int, Int) -> Bool? = DocumentGuard.probe
    private var existing: Set<Int> = []
    private var warned: Set<Int> = []
    private var created: Set<Int> = []
    private var tokens: [String: [String: Any]] = [:]
    private var runStarted = false
    func beginRun() { existing = windows().subtracting(created); warned = []; warnedApps = []; runStarted = true }
    func newConversation() { created = []; warned = []; warnedApps = []; tokens = [:]; runStarted = false }
    func isExistingDocumentWindow(_ windowID: Int) -> Bool { existing.contains(windowID) }
    func isDocumentApp(pid: Int?, bundleID: String?) -> Bool {
        if let bundleID, !bundleID.isEmpty { return isDocument(["bundle_id": bundleID]) }
        if let pid { return isDocument(["pid": pid]) }
        return false
    }
    /// Read-only content check (never updates `warned`, `warnedApps`, or `created`).
    /// May invoke `hasText` (`DocumentGuard.probe`, ~120 ms cap) for pre-existing windows.
    func documentHasText(pid: Int?, windowID: Int?) -> Bool? {
        guard runStarted, let pid, let windowID else { return nil }
        guard existing.contains(windowID) else { return false }
        return hasText(pid, windowID)
    }

    func check(tool: String, arguments: [String: Any], state: ActionState,
               completion: @escaping (GateDecision) -> Void) {
        if state.stopped { completion(.deny("Stopped.")); return }
        var newDocuments: Set<String> = []
        func appKey(_ args: [String: Any]) -> String {
            let names = ["textedit": "com.apple.textedit", "notes": "com.apple.notes", "pages": "com.apple.iwork.pages", "stickies": "com.apple.stickies"]
            if let app = (args["app"] ?? args["bundle_id"]) as? String { return names[app.lowercased()] ?? app.lowercased() }
            if let pid = (args["pid"] as? NSNumber)?.int32Value {
                return NSRunningApplication(processIdentifier: pid)?.bundleIdentifier?.lowercased() ?? "pid:\(pid)"
            }
            return "unknown-document-app"
        }
        func protect(_ tool: String, _ args: [String: Any]) -> Bool {
            let tool = tool.components(separatedBy: "__").last ?? tool
            if tool == "run_steps", let steps = args["steps"] as? [[String: Any]] {
                for step in steps {
                    var base = args; base.removeValue(forKey: "steps")
                    if let name = (step["tool"] ?? step["action"]) as? String {
                        let nested = (step["args"] ?? step["arguments"]) as? [String: Any] ?? step
                        base.merge(nested) { _, new in new }
                        if protect(name, base) { return true }
                    } else {
                        for (name, value) in step where !["wait_for", "expect", "timeout_ms"].contains(name) {
                            if let nested = value as? [String: Any] {
                                var effective = base; effective.merge(nested) { _, new in new }
                                if protect(name, effective) { return true }
                            }
                        }
                    }
                }
                return false
            }
            var effective = args
            if let token = args["element_token"] as? String, let target = tokens[token] {
                effective.merge(target) { _, observed in observed }
            }
            if effective["pid"] == nil, let window = (effective["window_id"] as? NSNumber)?.intValue,
               let pid = pidForWindow(window) { effective["pid"] = pid }
            guard isDocument(effective) else { return false }
            let key = ((args["keys"] as? [String]) ?? ((args["modifiers"] as? [String] ?? []) + [args["key"] as? String ?? ""]))
                .joined(separator: "+").lowercased().replacingOccurrences(of: "command", with: "cmd")
            let identity = appKey(effective)
            let menu = args["path"] as? [String] ?? []
            if (["hotkey", "press_key"].contains(tool) && key == "cmd+n") || (tool == "invoke_menu" && menu.map { $0.lowercased() } == ["file", "new"]) {
                newDocuments.insert(identity)
                return false
            }
            guard ["type_text", "set_value"].contains(tool) || (["hotkey", "press_key"].contains(tool) && key == "cmd+a") else { return false }
            if effective["window_id"] == nil, effective["element_token"] == nil {
                if newDocuments.contains(identity) { return false }
                if let target = frontDocument(effective) {
                    effective["pid"] = target.pid; effective["window_id"] = target.window
                }
            }
            if warnedApps.contains(identity) { return false }
            guard let window = (effective["window_id"] as? NSNumber)?.intValue,
                  let pid = (effective["pid"] as? NSNumber)?.intValue else {
                return warnedApps.insert(identity).inserted
            }
            if !existing.contains(window) { created.insert(window); return false }
            if warned.contains(window) { return false }
            // Unknown content is protected too; failed AX reads cannot authorize
            // replacement. Only a confirmed empty document skips the warning.
            if hasText(pid, window) == false { return false }
            warned.insert(window)
            return true
        }
        completion(protect(tool, arguments) ? .deny(Self.reason) : .allow)
    }

    func observe(tool: String, input: [String: Any], response: Any?) {
        guard ["get_window_state", "get_desktop_state"].contains(tool) else { return }
        tokens = [:]
        func visit(_ value: Any, target: [String: Any]) {
            if let dict = value as? [String: Any] {
                var context = target
                for key in ["pid", "window_id", "app"] { if let value = dict[key] { context[key] = value } }
                if let snapshot = dict["snapshot_id"] as? String, let tree = dict["tree_markdown"] as? String,
                   let regex = try? NSRegularExpression(pattern: #"(?m)^\s*[-*]?\s*\[(\d+)\]"#) {
                    let text = tree as NSString
                    for match in regex.matches(in: tree, range: NSRange(location: 0, length: text.length)) {
                        tokens["\(snapshot):\(text.substring(with: match.range(at: 1)))"] = context
                    }
                }
                if let token = dict["element_token"] as? String { tokens[token] = context }
                for child in dict.values { visit(child, target: context) }
            } else if let values = value as? [Any] { values.forEach { visit($0, target: target) } }
            else if let text = value as? String, let data = text.data(using: .utf8),
                    let decoded = try? JSONSerialization.jsonObject(with: data) { visit(decoded, target: target) }
        }
        if let response { visit(response, target: input) }
    }

    private static func resolveFront(_ args: [String: Any]) -> (pid: Int, window: Int)? {
        let pid: Int?
        if let value = (args["pid"] as? NSNumber)?.intValue { pid = value }
        else if let name = (args["app"] ?? args["bundle_id"]) as? String {
            let matches = NSWorkspace.shared.runningApplications.filter {
                $0.bundleIdentifier?.lowercased() == name.lowercased() || $0.localizedName?.lowercased() == name.lowercased()
            }
            pid = matches.count == 1 ? Int(matches[0].processIdentifier) : nil
        } else { pid = nil }
        guard let pid, let window = FrontWindowInfo.list(optionOnScreenOnly: false).first(where: { Int($0.pid) == pid && $0.layer == 0 }) else { return nil }
        return (pid, window.windowID)
    }

    /// Read only enough AX content to distinguish empty from non-empty. Match
    /// the exact CG window by geometry, with a short per-element timeout.
    private static func probe(pid: Int, window: Int) -> Bool? {
        guard let info = FrontWindowInfo.list(optionOnScreenOnly: false).first(where: { $0.windowID == window && Int($0.pid) == pid }) else { return nil }
        let app = AXUIElementCreateApplication(pid_t(pid))
        AXUIElementSetMessagingTimeout(app, 0.01)
        func attribute(_ element: AXUIElement, _ name: String) -> CFTypeRef? {
            var result: CFTypeRef?
            guard AXUIElementCopyAttributeValue(element, name as CFString, &result) == .success else { return nil }
            return result
        }
        let deadline = ProcessInfo.processInfo.systemUptime + 0.12
        let matches = (attribute(app, kAXWindowsAttribute) as? [AXUIElement] ?? []).prefix(60).filter { element in
            guard ProcessInfo.processInfo.systemUptime < deadline, let raw = attribute(element, kAXPositionAttribute), CFGetTypeID(raw) == AXValueGetTypeID(),
                  let size = attribute(element, kAXSizeAttribute), CFGetTypeID(size) == AXValueGetTypeID() else { return false }
            var p = CGPoint.zero, s = CGSize.zero
            AXValueGetValue(unsafeBitCast(raw, to: AXValue.self), .cgPoint, &p)
            AXValueGetValue(unsafeBitCast(size, to: AXValue.self), .cgSize, &s)
            return abs(p.x-info.bounds.minX) < 2 && abs(p.y-info.bounds.minY) < 2 && abs(s.width-info.bounds.width) < 2 && abs(s.height-info.bounds.height) < 2
        }
        guard matches.count == 1 else { return nil }
        var pending = matches, count = 0, found = false
        while let element = pending.popLast(), count < 120, ProcessInfo.processInfo.systemUptime < deadline {
            count += 1
            let role = attribute(element, kAXRoleAttribute) as? String
            if role == "AXTextArea" {
                guard let value = attribute(element, kAXValueAttribute) as? String else { return nil }
                found = true
                if !value.isEmpty { return true }
            }
            pending.append(contentsOf: (attribute(element, kAXChildrenAttribute) as? [AXUIElement] ?? []).prefix(120-count))
        }
        return found && pending.isEmpty ? false : nil
    }
}

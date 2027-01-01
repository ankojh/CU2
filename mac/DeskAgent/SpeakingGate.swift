import Foundation

/// Fail closed while speech can still change the request. An uncertain batch is
/// held as a whole, so its risky suffix never starts behind an allowed prefix.
final class SpeakingGate: ActionGate {
    static let holdReason = "The owner is still speaking. Prepare this step but do not do it yet."
    var onHold: ((Bool) -> Void)?
    var onSpeakingChanged: ((Bool) -> Void)?
    var onWordsChanged: ((TimeInterval) -> Void)?
    var ownerSpeaking: () -> Bool = { false }
    var ownerWordsChangedAt: () -> TimeInterval? = { nil }
    var isSpeaking = false {
        didSet {
            onSpeakingChanged?(isSpeaking)
            if !isSpeaking { onHold?(false) }
        }
    }
    var lastWordsChangedAt: TimeInterval?
    func wordsChanged() {
        let at = now()
        lastWordsChangedAt = at
        onWordsChanged?(at)
    }
    var budget: () -> TimeInterval = { ActionGateRunner.limit }
    private let now: () -> TimeInterval
    private var labels: [String: String] = [:]
    private var roles: [String: String] = [:]
    private var secureTokens: Set<String> = []
    private var knownTokens: Set<String> = []
    private var snapshotTargets: [String: [String: Any]] = [:]
    var isDocumentTarget: ([String: Any]) -> Bool = { _ in false }
    init(now: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }) { self.now = now }

    func check(tool: String, arguments: [String: Any], state: ActionState,
               completion: @escaping (GateDecision) -> Void) {
        guard !state.stopped else { completion(.deny("Stopped.")); return }
        guard isSpeaking || ownerSpeaking() else { completion(.allow); return }
        let name = tool.components(separatedBy: "__").last ?? tool
        if name == "run_script" { completion(.deny(Self.holdReason)); return }
        if safe(tool: name, args: arguments) { completion(.allow); return }
        onHold?(true)
        // Leave a full second for the front-window and panel gates. The runner's
        // startedAt includes a preceding driver restart hold.
        let wordsAt = isSpeaking ? lastWordsChangedAt : (ownerWordsChangedAt() ?? lastWordsChangedAt)
        let changing = wordsAt.map { now() - $0 < 1.2 } ?? false
        let holdLimit: TimeInterval = changing ? 1 : 5
        let remaining = min(holdLimit, max(0, budget() - 1)) - (now() - state.startedAt)
        guard remaining > 0.02 else { onHold?(false); completion(.deny(Self.holdReason)); return }
        completion(.wait(min(0.05, remaining)))
    }
    static let riskyActionWords: Set<String> = ["send", "post", "publish", "submit", "buy", "pay", "delete", "remove", "overwrite", "replace", "sign", "log", "out", "logout", "settings", "preferences", "confirm", "ok", "save", "continue", "apply", "order", "checkout", "unsubscribe", "discard", "erase", "trash", "clear", "empty", "reset", "accept", "agree", "allow", "yes", "done", "share", "upload", "transfer", "book", "reserve", "call", "reply", "archive"]
    /// Shared label check used by both `SpeakingGate` and CU-27 draft enforcement.
    static func hasSafeActionLabel(_ label: String) -> Bool {
        let labelWithoutCapabilities = label.replacingOccurrences(of: #"(?i)\b(?:custom_actions|actions)\s*=\s*\[[^\]]*\]"#, with: "", options: .regularExpression)
        let expanded = labelWithoutCapabilities.replacingOccurrences(of: #"([a-z])([A-Z])"#, with: "$1 $2", options: .regularExpression)
        let words = Set(LiveRequest.words(expanded))
        return !words.isEmpty && words.isDisjoint(with: riskyActionWords)
    }
    func tokenInfo(_ token: String) -> (known: Bool, label: String?, role: String?, isSecure: Bool) {
        (knownTokens.contains(token), labels[token], roles[token], secureTokens.contains(token))
    }
    private static let reads: Set<String> = [
        "list_windows", "list_apps", "get_window_state", "get_desktop_state", "get_browser_state",
        "list_sessions", "get_session", "get_cursor_position", "get_screen_size", "get_config",
        "check_permissions", "get_recording_state", "get_agent_cursor_state", "health_report", "get_guide", "zoom"
    ]
    private func safe(tool: String, args: [String: Any]) -> Bool {
        if Self.reads.contains(tool) { return true }
        if tool == "run_steps" {
            guard let steps = args["steps"] as? [[String: Any]], !steps.isEmpty, steps.count <= 6 else { return false }
            return steps.allSatisfy { step in
                if let tool = (step["tool"] ?? step["action"]) as? String {
                    var effective = args
                    effective.removeValue(forKey: "steps")
                    let nested = (step["args"] ?? step["arguments"]) as? [String: Any] ?? step.filter { !["tool", "action"].contains($0.key) }
                    effective.merge(nested) { _, new in new }
                    return safe(tool: tool.components(separatedBy: "__").last ?? tool, args: effective)
                }
                let keyed = step.filter { !["wait_for", "expect", "timeout_ms"].contains($0.key) }
                if keyed.isEmpty { return step["wait_for"] != nil || step["expect"] != nil }
                guard keyed.count == 1, let entry = keyed.first, let nested = entry.value as? [String: Any] else { return false }
                var effective = args; effective.removeValue(forKey: "steps"); effective.merge(nested) { _, new in new }; return safe(tool: entry.key, args: effective)
            }
        }
        // Return, shortcuts and menus are always uncertain: even a benign label
        // can submit a form or remove data in the current keyboard context.
        if ["invoke_menu", "run_script"].contains(tool) { return false }
        if ["press_key", "hotkey"].contains(tool) {
            var keys = (args["keys"] as? [String]) ?? ((args["modifiers"] as? [String] ?? []) + [args["key"] as? String ?? ""])
            keys = keys.flatMap { $0.lowercased().replacingOccurrences(of: "command", with: "cmd").components(separatedBy: "+") }
            if keys.count == 1 {
                if ["left", "right", "up", "down", "arrowleft", "arrowright", "arrowup", "arrowdown", "tab", "escape"].contains(keys[0]) { return true }
                if ["return", "enter"].contains(keys[0]) { return documentTarget(args) }
            }
            return keys.count == 2 && keys[0] == "cmd" && ["n", "t", "l", "f"].contains(keys[1])
        }
        if tool == "launch_app" {
            // URLs can trigger writes, logout or arbitrary application handlers.
            return args["urls"] == nil && args["url"] == nil && args["arguments"] == nil
        }
        if ["bring_to_front", "move_cursor", "scroll", "draw"].contains(tool) { return true }
        if tool == "type_text" {
            guard let text = args["text"] as? String else { return false }
            let controls = text.unicodeScalars.filter { CharacterSet.controlCharacters.contains($0) }
            let plainDocument = documentTarget(args)
            return controls.allSatisfy { plainDocument && [10, 13, 9].contains($0.value) }
                && args["submit"] == nil && args["press_enter"] == nil
        }
        if ["click", "double_click"].contains(tool) {
            guard args["x"] == nil, args["y"] == nil else { return false }
            let token = args["element_token"] as? String
            let label = token != nil ? labels[token!] : args["name"] as? String
            guard let label else { return false }
            // Known labels without risky words permit reversible navigation.
            // Missing labels and unresolved/pixel targets remain uncertain.
            return Self.hasSafeActionLabel(label)
        }
        return false
    }
    private func documentTarget(_ args: [String: Any]) -> Bool {
        guard let token = args["element_token"] as? String else { return isDocumentTarget(args) }
        let snapshot = token.components(separatedBy: ":").first ?? ""
        guard knownTokens.contains(token), let target = snapshotTargets[snapshot] else { return false }
        var resolved = args
        resolved.merge(target) { _, observed in observed }
        return isDocumentTarget(resolved)
    }
    private func parseTree(snapshot: String, markdown: String) {
        let pattern = #"(?m)^\s*[-*]?\s*\[(\d+)\]\s+(AX\w+)\s*(.*)$"#
        guard let regex = try? NSRegularExpression(pattern: pattern) else { return }
        let ns = markdown as NSString
        for match in regex.matches(in: markdown, range: NSRange(location: 0, length: ns.length)) {
            let row = ns.substring(with: match.range(at: 1))
            let token = "\(snapshot):\(row)"
            let role = ns.substring(with: match.range(at: 2))
            knownTokens.insert(token)
            roles[token] = role
            if role == "AXSecureTextField" { secureTokens.insert(token) }
            let rest = ns.substring(with: match.range(at: 3))
            // Keep every label/id/value word: dropping metadata could hide Send.
            let hasLabel = rest.range(of: #""[^"]+"|\([^)]+\)|\[id=[^\] ]+"#, options: .regularExpression) != nil
            let label = rest.trimmingCharacters(in: .whitespacesAndNewlines)
            if hasLabel { labels[token] = label }
        }
    }
    /// Replace the token cache on every read; stale tokens cannot borrow a label
    /// from a different snapshot. Unresolved tokens remain uncertain.
    func observe(tool: String, input: [String: Any], response: Any?) {
        guard ["get_window_state", "get_browser_state", "get_desktop_state"].contains(tool) else { return }
        labels.removeAll()
        roles.removeAll()
        secureTokens.removeAll()
        knownTokens.removeAll()
        snapshotTargets.removeAll()
        func visit(_ value: Any, context: [String: Any]) {
            if let dict = value as? [String: Any] {
                var target = context
                for key in ["pid", "app", "bundle_id", "bundle_identifier"] {
                    if let value = dict[key] { target[key] = value }
                }
                if let snapshot = dict["snapshot_id"] as? String { snapshotTargets[snapshot] = target }
                if let snapshot = dict["snapshot_id"] as? String,
                   let markdown = dict["tree_markdown"] as? String {
                    parseTree(snapshot: snapshot, markdown: markdown)
                }
                if let token = dict["element_token"] as? String {
                    if let label = (dict["name"] ?? dict["label"] ?? dict["title"]) as? String {
                        labels[token] = label
                        knownTokens.insert(token)
                        if let snapshot = token.components(separatedBy: ":").first { snapshotTargets[snapshot] = target }
                    }
                    if let role = dict["role"] as? String {
                        roles[token] = role
                        if role == "AXSecureTextField" { secureTokens.insert(token) }
                    }
                    if (dict["secure"] as? Bool) == true || (dict["is_secure"] as? Bool) == true {
                        secureTokens.insert(token)
                    }
                }
                for child in dict.values { visit(child, context: target) }
            } else if let array = value as? [Any] { array.forEach { visit($0, context: context) } }
            else if let text = value as? String, let data = text.data(using: .utf8),
                    let decoded = try? JSONSerialization.jsonObject(with: data) { visit(decoded, context: context) }
        }
        if let response { visit(response, context: input) }
    }
}

import Foundation

/// Tracks whether the owner is speaking and what each on-screen control is
/// called. Speech never holds a step: the owner wants work to go on while they
/// talk, and later words or "stop" steer it through `LiveRequest`.
final class SpeakingGate: ActionGate {
    var onSpeakingChanged: ((Bool) -> Void)?
    var isSpeaking = false {
        didSet { onSpeakingChanged?(isSpeaking) }
    }
    private var labels: [String: String] = [:]
    private var roles: [String: String] = [:]
    private var secureTokens: Set<String> = []
    private var knownTokens: Set<String> = []
    var isDocumentTarget: ([String: Any]) -> Bool = { _ in false }

    func check(tool: String, arguments: [String: Any], state: ActionState,
               completion: @escaping (GateDecision) -> Void) {
        completion(state.stopped ? .deny("Stopped.") : .allow)
    }
    static let riskyActionWords: Set<String> = ["send", "post", "publish", "submit", "buy", "pay", "delete", "remove", "overwrite", "replace", "sign", "log", "out", "logout", "settings", "preferences", "confirm", "ok", "save", "continue", "apply", "order", "checkout", "unsubscribe", "discard", "erase", "trash", "clear", "empty", "reset", "accept", "agree", "allow", "yes", "done", "share", "upload", "transfer", "book", "reserve", "call", "reply", "archive"]
    /// Label check used by CU-27 draft enforcement.
    static func hasSafeActionLabel(_ label: String) -> Bool {
        let labelWithoutCapabilities = label.replacingOccurrences(of: #"(?i)\b(?:custom_actions|actions)\s*=\s*\[[^\]]*\]"#, with: "", options: .regularExpression)
        let expanded = labelWithoutCapabilities.replacingOccurrences(of: #"([a-z])([A-Z])"#, with: "$1 $2", options: .regularExpression)
        let words = Set(LiveRequest.words(expanded))
        return !words.isEmpty && words.isDisjoint(with: riskyActionWords)
    }
    func tokenInfo(_ token: String) -> (known: Bool, label: String?, role: String?, isSecure: Bool) {
        (knownTokens.contains(token), labels[token], roles[token], secureTokens.contains(token))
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
        func visit(_ value: Any) {
            if let dict = value as? [String: Any] {
                if let snapshot = dict["snapshot_id"] as? String,
                   let markdown = dict["tree_markdown"] as? String {
                    parseTree(snapshot: snapshot, markdown: markdown)
                }
                if let token = dict["element_token"] as? String {
                    if let label = (dict["name"] ?? dict["label"] ?? dict["title"]) as? String {
                        labels[token] = label
                        knownTokens.insert(token)
                    }
                    if let role = dict["role"] as? String {
                        roles[token] = role
                        if role == "AXSecureTextField" { secureTokens.insert(token) }
                    }
                    if (dict["secure"] as? Bool) == true || (dict["is_secure"] as? Bool) == true {
                        secureTokens.insert(token)
                    }
                }
                for child in dict.values { visit(child) }
            } else if let array = value as? [Any] { array.forEach { visit($0) } }
            else if let text = value as? String, let data = text.data(using: .utf8),
                    let decoded = try? JSONSerialization.jsonObject(with: data) { visit(decoded) }
        }
        if let response { visit(response) }
    }
}

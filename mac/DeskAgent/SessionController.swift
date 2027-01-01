import AppKit
import Foundation

/// Ticket 12 native macOS host session controller.
///
/// Collects trusted operator intent in AppKit (never argv, environment, web,
/// files or piped stdin), sends it to the bundled worker only on the private
/// fd2 control channel as an `I` frame, displays shared terminal states,
/// routes stop ahead of UI/acknowledgement, closes stale prompts, and hosts
/// explicit credential store/delete actions through the KeyStore.
final class SessionController {
    static let apiKeyID = "deskagent.anthropic.api_key.v1"
    static let controlFrameIntent: UInt8 = 0x49
    static let maxIntentBytes = 8192

    static let exitCodes: [String: Int] = [
        "VERIFIED": 0,
        "BLOCKED": 3,
        "NEEDS_REVIEW": 4,
        "FAILED": 5,
        "CANCELLED": 130,
    ]
    static let statusLabels: [String: String] = [
        "VERIFIED": "verified",
        "BLOCKED": "blocked",
        "NEEDS_REVIEW": "needs review",
        "FAILED": "failed",
        "CANCELLED": "cancelled",
    ]
    static let states = [
        "observing", "planning", "running", "waiting_for_confirmation",
        "verifying", "stopped", "needs_review",
    ]

    var onOperationChanged: ((String) -> Void)?
    var onStatusChanged: ((String) -> Void)?

    private weak var bridge: StrictBridge?
    private let keyStore = KeyStore()
    private let lock = NSLock()
    private var operationTextValue = "Idle"
    private var statusTextValue = "Ready"
    private var sessionActive = false
    private var stopLatchedValue = false
    private var stopReasonValue = ""
    private var lastTerminalStatus = ""
    private var lastExitCode: Int?
    private var lastRunID = ""
    private var lastProfile = ""
    private var lastScopeID = ""
    private var lastReason = ""
    private var lastChecks: [String] = []
    private var lastOutstanding: [String] = []
    private var lastEstimatedCost: Int = 0
    private var lastActualCost: Int = 0
    private var lastRemainingGoal: RemainingGoal?
    private var lastRemainingGoalMessage = ""
    private var runPromptWindow: NSWindow?
    private var previewWindow: NSWindow?
    private var pendingIntent: [String: Any]?
    private var pendingProfile = ""
    private var startOnConfirm = false
    var onStartApprovedProposal: (([String: Any]) -> Void)?
    private var profilePopup: NSPopUpButton?
    private var executionPopup: NSPopUpButton?
    private var goalField: NSSecureTextField?
    private var accountField: NSTextField?
    private var workspaceField: NSTextField?
    private var destField: NSTextField?
    private var bodyField: NSTextField?
    private var originField: NSTextField?
    private var queryField: NSTextField?
    private var workspaceRow: NSView?
    private var ordersRow: NSView?
    private var promptErrorLabel: NSTextField?
    private var learningWindow: NSWindow?
    private var learningProfilePopup: NSPopUpButton?
    private var learningActionPopup: NSPopUpButton?
    private var learningGoalField: NSSecureTextField?
    private var learningAccountField: NSTextField?
    private var learningWorkspaceField: NSTextField?
    private var learningDestField: NSTextField?
    private var learningBodyField: NSSecureTextField?
    private var learningOriginField: NSTextField?
    private var learningQueryField: NSSecureTextField?
    private var learningDigestField: NSTextField?
    private var learningNameField: NSTextField?
    private var learningToField: NSTextField?
    private var learningSessionField: NSTextField?
    private var learningRevocationField: NSTextField?
    private var learningErrorLabel: NSTextField?
    private var lastLearnLines: [String] = []
    private var lastLearnExit: Int?

    init() {
        _ = SessionController.states
    }

    // MARK: - Sanitization

    static func sanitize(_ value: Any?, maxLength: Int = 512) -> String {
        guard let value else { return "—" }
        let text: String
        if let string = value as? String {
            text = string
        } else {
            text = "\(value)"
        }
        var out = ""
        for scalar in text.unicodeScalars {
            let v = scalar.value
            if v == 0x0A {
                out += "\\n"
            } else if v == 0x0D {
                out += "\\r"
            } else if v == 0x09 {
                out += "\\t"
            } else if v < 0x20 || v == 0x7F {
                out += String(format: "\\x%02x", v)
            } else if (0x80...0x9F).contains(v)
                || (0x200B...0x200F).contains(v)
                || (0x202A...0x202E).contains(v)
                || (0x2060...0x206F).contains(v)
                || v == 0x061C || v == 0xFEFF || v == 0x2028 || v == 0x2029 {
                out += String(format: "\\u%04x", v)
            } else {
                out.unicodeScalars.append(scalar)
            }
            if out.count > maxLength + 16 { break }
        }
        if out.isEmpty { return "—" }
        if out.count > maxLength {
            return String(out.prefix(maxLength)) + "..."
        }
        return out
    }

    static func exitCode(forStatus status: String) -> Int {
        return exitCodes[status.uppercased()] ?? 5
    }

    static func label(forStatus status: String) -> String {
        return statusLabels[status.uppercased()] ?? "failed"
    }

    static func state(forStatus status: String) -> String {
        switch status.uppercased() {
        case "VERIFIED": return "verified"
        case "BLOCKED": return "blocked"
        case "NEEDS_REVIEW": return "needs_review"
        case "CANCELLED": return "stopped"
        default: return "failed"
        }
    }

    // MARK: - Session lifecycle

    func bind(bridge: StrictBridge) {
        self.bridge = bridge
    }

    func unbind() {
        bridge = nil
    }

    func beginSession() {
        lock.lock()
        sessionActive = true
        stopLatchedValue = false
        stopReasonValue = ""
        lastTerminalStatus = ""
        lastExitCode = nil
        lastRunID = ""
        lastProfile = ""
        lastReason = ""
        lastChecks = []
        lastOutstanding = []
        lastEstimatedCost = 0
        lastActualCost = 0
        lastRemainingGoal = nil
        lastRemainingGoalMessage = ""
        statusTextValue = "Starting secure session"
        operationTextValue = "Idle"
        lock.unlock()
        publish()
        DispatchQueue.main.async { [weak self] in self?.closeRunPrompt() }
    }

    func noteReady(desktopBlockedReason: String?) {
        lock.lock()
        operationTextValue = "Session ready"
        if let blocked = desktopBlockedReason {
            statusTextValue = "Worker connected; desktop blocked (\(SessionController.sanitize(blocked))); browser/tools lanes available"
        } else {
            statusTextValue = "Worker connected (handshake verified)"
        }
        lock.unlock()
        publish()
    }

    func sessionEnded(reason: String) {
        lock.lock()
        sessionActive = false
        operationTextValue = "Stopped"
        statusTextValue = "Stopped: \(SessionController.sanitize(reason))"
        stopReasonValue = SessionController.sanitize(reason)
        lock.unlock()
        DispatchQueue.main.async { [weak self] in self?.closeRunPrompt() }
        publish()
    }

    /// Called synchronously from the stop path before UI/acknowledgement.
    func noteStopFenced(reason: String) {
        lock.lock()
        stopLatchedValue = true
        stopReasonValue = SessionController.sanitize(reason)
        operationTextValue = "Stopped"
        statusTextValue = "Stopped: \(SessionController.sanitize(reason))"
        lock.unlock()
        DispatchQueue.main.async { [weak self] in self?.closeRunPrompt() }
        publish()
    }

    func finishStop(reason: String) {
        noteStopFenced(reason: reason)
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            self.closeRunPrompt()
        }
    }

    func noteOperation(_ value: String) {
        lock.lock()
        operationTextValue = SessionController.sanitize(value, maxLength: 160)
        lock.unlock()
        publish()
    }

    var isStopLatched: Bool {
        lock.lock(); defer { lock.unlock() }
        return stopLatchedValue
    }

    var operationText: String {
        lock.lock(); defer { lock.unlock() }
        return operationTextValue
    }

    var statusText: String {
        lock.lock(); defer { lock.unlock() }
        return statusTextValue
    }

    var isSessionActive: Bool {
        lock.lock(); defer { lock.unlock() }
        return sessionActive
    }

    private func publish() {
        lock.lock()
        let operation = operationTextValue
        let status = statusTextValue
        lock.unlock()
        DispatchQueue.main.async { [weak self] in
            self?.onOperationChanged?(operation)
            self?.onStatusChanged?(status)
        }
    }

    // MARK: - Worker events

    func handleEvent(_ body: [String: Any]) {
        if Thread.isMainThread {
            handleEventOnMain(body)
        } else {
            DispatchQueue.main.async { [weak self] in self?.handleEventOnMain(body) }
        }
    }

    private func handleEventOnMain(_ body: [String: Any]) {
        let type = body["type"] as? String ?? ""
        if type == "approval_cancel" {
            // AppDelegate also invalidates the native ApprovalController sheet.
            lock.lock()
            statusTextValue = "Approval cancelled"
            lock.unlock()
            publish()
            return
        }
        if type == "session_status" {
            let state = SessionController.sanitize(body["state"] as? String ?? "")
            let status = SessionController.sanitize(body["status"] as? String ?? "")
            let reason = SessionController.sanitize(body["reason"] as? String ?? "")
            lock.lock()
            if stopLatchedValue && state != "stopped" && status != "CANCELLED" {
                lock.unlock()
                return
            }
            if let runID = body["run_id"] as? String, !runID.isEmpty {
                lastRunID = SessionController.sanitize(runID, maxLength: 128)
            }
            if let profile = body["profile"] as? String, !profile.isEmpty {
                lastProfile = SessionController.sanitize(profile, maxLength: 64)
            }
            operationTextValue = state.isEmpty ? operationTextValue : "State: \(state)"
            if reason.isEmpty {
                statusTextValue = status.isEmpty ? statusTextValue : "Status: \(status)"
            } else {
                statusTextValue = "State: \(state) (\(reason))"
            }
            lock.unlock()
            publish()
            return
        }
        if type == "run_complete" {
            let status = (body["status"] as? String ?? "FAILED").uppercased()
            let exitCode = (body["exit_code"] as? NSNumber)?.intValue
                ?? SessionController.exitCode(forStatus: status)
            let reason = SessionController.sanitize(body["reason"] as? String ?? "", maxLength: 128)
            let runID = SessionController.sanitize(body["run_id"] as? String ?? "", maxLength: 128)
            let profile = SessionController.sanitize(body["profile"] as? String ?? "", maxLength: 64)
            let scopeID = SessionController.sanitize(body["scope_id"] as? String ?? "", maxLength: 128)
            let checks = (body["completed_checks"] as? [String] ?? []).map {
                SessionController.sanitize($0, maxLength: 64)
            }
            let outstanding = (body["outstanding_actions"] as? [String] ?? []).map {
                SessionController.sanitize($0, maxLength: 64)
            }
            let estimated = (body["estimated_cost_micro_usd"] as? NSNumber)?.intValue ?? 0
            let confirmed = (body["confirmed_cost_micro_usd"] as? NSNumber)?.intValue ?? 0
            var parsedRemaining: RemainingGoal?
            var remainingSummary = ""
            if let rawRemaining = body["remaining_goal"], !(rawRemaining is NSNull) {
                if let validRemaining = RemainingGoalParser.parseObject(rawRemaining) {
                    parsedRemaining = validRemaining
                    remainingSummary = validRemaining.plainSentence
                } else {
                    remainingSummary = "Remaining workflow details were rejected because they failed validation."
                }
            }
            lock.lock()
            if stopLatchedValue && status != "CANCELLED" {
                // Never let a late completion revive an old stopped run.
                lock.unlock()
                return
            }
            lastTerminalStatus = status
            lastExitCode = exitCode
            lastReason = reason
            lastRunID = runID
            lastProfile = profile
            lastScopeID = scopeID
            lastChecks = checks
            lastOutstanding = outstanding
            lastEstimatedCost = estimated
            lastActualCost = confirmed
            lastRemainingGoal = parsedRemaining
            lastRemainingGoalMessage = remainingSummary
            let label = SessionController.label(forStatus: status)
            operationTextValue = "Result: \(label) (\(status))"
            statusTextValue = remainingSummary.isEmpty
                ? "Completed: \(label); exit \(exitCode)"
                : remainingSummary
            lock.unlock()
            publish()
            return
        }
        if type == "learn_output" {
            let text = SessionController.sanitize(body["text"] as? String ?? "", maxLength: 900)
            lock.lock()
            lastLearnLines.append(text)
            if lastLearnLines.count > 200 {
                lastLearnLines.removeFirst(lastLearnLines.count - 200)
            }
            operationTextValue = "Learning: \(body["command"] as? String ?? "capture")"
            statusTextValue = "Learning capture/review output"
            lock.unlock()
            publish()
            return
        }
        if type == "learn_result" {
            let ok = (body["ok"] as? Bool) ?? false
            let code = (body["exit_code"] as? NSNumber)?.intValue ?? (ok ? 0 : 5)
            let command = SessionController.sanitize(body["command"] as? String ?? "", maxLength: 64)
            let reason = SessionController.sanitize(body["reason"] as? String ?? "", maxLength: 128)
            lock.lock()
            lastLearnExit = code
            let line = "learning result command=\(command) ok=\(ok ? "yes" : "no") exit=\(code)\(reason.isEmpty ? "" : " reason=\(reason)")"
            lastLearnLines.append(SessionController.sanitize(line, maxLength: 256))
            if lastLearnLines.count > 200 {
                lastLearnLines.removeFirst(lastLearnLines.count - 200)
            }
            operationTextValue = ok ? "Learning procedure ready" : "Learning procedure blocked"
            statusTextValue = ok ? "Learning command completed" : "Learning command blocked (exit \(code))"
            lock.unlock()
            publish()
            return
        }
        if type == "priority_stop_ack" {
            lock.lock()
            stopLatchedValue = true
            stopReasonValue = SessionController.sanitize(body["reason"] as? String ?? "stop")
            lock.unlock()
            publish()
            return
        }
    }

    // MARK: - Trusted intent dialog

    @objc private func runTaskMenuClicked() {
        presentRunPrompt()
    }

    func presentRunPrompt() {
        guard Thread.isMainThread else {
            DispatchQueue.main.async { [weak self] in self?.presentRunPrompt() }
            return
        }
        guard let bridge, bridge.isHandshakeComplete, !bridge.isStopped, !bridge.isFenced else {
            showSimpleAlert(title: "Session not ready", text: "Start the secure session and wait for the verified worker handshake before running a task.")
            return
        }
        if runPromptWindow != nil {
            runPromptWindow?.makeKeyAndOrderFront(nil)
            return
        }
        let panel = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 560, height: 500),
            styleMask: [.titled, .closable],
            backing: .buffered,
            defer: false
        )
        panel.title = "DeskAgent · Trusted Task Input"
        panel.isReleasedWhenClosed = false
        panel.center()
        let stack = NSStackView()
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 8
        stack.translatesAutoresizingMaskIntoConstraints = false
        let content = NSView(frame: panel.contentView?.bounds ?? .zero)
        content.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 18),
            stack.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -18),
            stack.topAnchor.constraint(equalTo: content.topAnchor, constant: 16),
        ])
        let note = NSTextField(labelWithString: "Trusted local input only: not argv, environment, web, files or stdin. Sensitive goal/slots are hidden.")
        note.maximumNumberOfLines = 2
        note.lineBreakMode = .byWordWrapping
        note.font = NSFont.systemFont(ofSize: 11)
        note.textColor = .secondaryLabelColor
        stack.addArrangedSubview(note)

        let profilePopup = NSPopUpButton(frame: NSRect(x: 0, y: 0, width: 240, height: 26), pullsDown: false)
        profilePopup.addItems(withTitles: ["workspace", "orders"])
        profilePopup.target = self
        profilePopup.action = #selector(profileChanged)
        stack.addArrangedSubview(makeRow(label: "Profile", control: profilePopup))
        self.profilePopup = profilePopup
        let executionPopup = NSPopUpButton(frame: NSRect(x: 0, y: 0, width: 240, height: 26), pullsDown: false)
        executionPopup.addItems(withTitles: [
            "reviewed local skill (no provider key)",
            "natural-language planner",
            "approved learned orders skill (no provider key)",
        ])
        stack.addArrangedSubview(makeRow(label: "Execution", control: executionPopup))
        self.executionPopup = executionPopup

        let goal = NSSecureTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        goal.placeholderString = "Goal (hidden)"
        stack.addArrangedSubview(makeRow(label: "Goal", control: goal))
        self.goalField = goal

        let account = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        account.stringValue = "operator-local"
        stack.addArrangedSubview(makeRow(label: "Account", control: account))
        self.accountField = account

        let workspace = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        workspace.placeholderString = "/absolute/owner-only/DeskAgentWorkspace"
        workspace.stringValue = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("DeskAgentWorkspace").path
        let dest = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        dest.placeholderString = "drafts/note.txt"
        let body = NSSecureTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        body.placeholderString = "Draft body"
        let workspaceStack = NSStackView()
        workspaceStack.orientation = .vertical
        workspaceStack.alignment = .leading
        workspaceStack.spacing = 6
        workspaceStack.addArrangedSubview(makeRow(label: "Workspace", control: workspace))
        workspaceStack.addArrangedSubview(makeRow(label: "Draft path", control: dest))
        workspaceStack.addArrangedSubview(makeRow(label: "Draft body", control: body))
        stack.addArrangedSubview(workspaceStack)
        self.workspaceField = workspace
        self.destField = dest
        self.bodyField = body
        self.workspaceRow = workspaceStack

        let origin = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        origin.placeholderString = "http://127.0.0.1:8123"
        let query = NSSecureTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        query.placeholderString = "Order query (hidden)"
        let ordersStack = NSStackView()
        ordersStack.orientation = .vertical
        ordersStack.alignment = .leading
        ordersStack.spacing = 6
        ordersStack.addArrangedSubview(makeRow(label: "Loopback origin", control: origin))
        ordersStack.addArrangedSubview(makeRow(label: "Query", control: query))
        stack.addArrangedSubview(ordersStack)
        self.originField = origin
        self.queryField = query
        self.ordersRow = ordersStack

        let error = NSTextField(labelWithString: "")
        error.textColor = .systemRed
        error.maximumNumberOfLines = 2
        stack.addArrangedSubview(error)
        self.promptErrorLabel = error

        let buttons = NSStackView()
        buttons.orientation = .horizontal
        buttons.spacing = 12
        let cancel = NSButton(title: "Cancel", target: self, action: #selector(cancelRunPrompt))
        cancel.keyEquivalent = ""
        let send = NSButton(title: "Send Trusted Intent", target: self, action: #selector(sendRunIntent))
        send.keyEquivalent = ""
        buttons.addArrangedSubview(cancel)
        buttons.addArrangedSubview(send)
        stack.addArrangedSubview(buttons)

        panel.contentView = content
        panel.defaultButtonCell = nil
        panel.initialFirstResponder = nil
        runPromptWindow = panel
        updateFieldVisibility()
        NSApp.activate(ignoringOtherApps: true)
        panel.makeKeyAndOrderFront(nil)
    }

    private func makeRow(label: String, control: NSView) -> NSStackView {
        let row = NSStackView()
        row.orientation = .horizontal
        row.alignment = .centerY
        row.spacing = 8
        let title = NSTextField(labelWithString: label)
        title.font = NSFont.systemFont(ofSize: 11)
        title.translatesAutoresizingMaskIntoConstraints = false
        control.translatesAutoresizingMaskIntoConstraints = false
        title.widthAnchor.constraint(equalToConstant: 110).isActive = true
        row.addArrangedSubview(title)
        control.widthAnchor.constraint(equalToConstant: 340).isActive = true
        row.addArrangedSubview(control)
        return row
    }

    @objc private func profileChanged() {
        updateFieldVisibility()
    }

    private func updateFieldVisibility() {
        let profile = profilePopup?.titleOfSelectedItem ?? "workspace"
        workspaceRow?.isHidden = profile != "workspace"
        ordersRow?.isHidden = profile != "orders"
    }

    private func closeInputPrompt() {
        if let panel = runPromptWindow {
            panel.orderOut(nil)
            panel.close()
        }
        runPromptWindow = nil
        profilePopup = nil
        executionPopup = nil
        goalField = nil
        accountField = nil
        workspaceField = nil
        destField = nil
        bodyField = nil
        originField = nil
        queryField = nil
        workspaceRow = nil
        ordersRow = nil
        promptErrorLabel = nil
    }

    func closeRunPrompt() {
        closeInputPrompt()
        if let panel = previewWindow {
            panel.orderOut(nil)
            panel.close()
        }
        previewWindow = nil
        pendingIntent = nil
        startOnConfirm = false
        pendingProfile = ""
    }

    @objc private func cancelRunPrompt() {
        closeRunPrompt()
    }

    /// Build the context-specific egress preview shown BEFORE consent/dispatch.
    /// Values of the goal and slots are intentionally never included; only
    /// field names, kinds, origins and secret-masked byte limits are disclosed.
    static func egressPreviewLines(
        profile: String,
        account: String,
        workspace: String?,
        origin: String?,
        slots: [String: String],
        localSkill: String?
    ) -> [String] {
        let cleanProfile = sanitize(profile, maxLength: 64)
        let cleanAccount = sanitize(account, maxLength: 128)
        var slotDescriptions: [String] = []
        let slotNames = slots.keys.sorted()
        for name in slotNames {
            let cleanName = sanitize(name, maxLength: 64)
            let slotOrigin = (profile == "workspace" && name == "body") ? "trusted_read" : "user"
            slotDescriptions.append("\(cleanName) [text, origin=\(slotOrigin)]")
        }
        let slotList = slotDescriptions.joined(separator: "; ")
        var lines: [String] = [
            "Account: \(cleanAccount)",
            "Profile: \(cleanProfile)",
        ]
        if profile == "workspace" {
            lines.append("Scope: reviewed workspace draft path below the owner-only workspace (no symlinks, no arbitrary paths)")
            lines.append("Workspace root: \(sanitize(workspace ?? "missing", maxLength: 512))")
            lines.append("Allowed operations: workspace.create_draft, workspace.read_text")
            lines.append("Expected verified outcome: draft body and existence inside the owner-only workspace are verified; no other files change.")
        } else {
            lines.append("Scope: reviewed loopback orders origin only (http://127.0.0.1:<port>; no other hosts, paths, queries or credentials)")
            lines.append("Loopback origin: \(sanitize(origin ?? "missing", maxLength: 256))")
            lines.append("Allowed operations: orders.search, orders.select")
            lines.append("Expected verified outcome: the visible query and search results match the requested search on the loopback origin.")
        }
        if let skill = localSkill {
            let cleanSkill = sanitize(skill, maxLength: 128)
            lines.append("Execution path: trusted local reviewed skill \(cleanSkill) (local-only, zero cloud calls)")
            lines.append("Cloud egress: NONE — local-only. Orders searches send the query to the selected loopback service.")
            lines.append("Data leaving device to cloud: none.")
            lines.append("Slot fields/content used locally only (values hidden; never sent off device): \(slotList)")
            lines.append("Goal: used locally only (value hidden).")
        } else {
            lines.append("Execution path: natural-language planner — named cloud provider: Anthropic Claude Haiku 5.5 (model claude-haiku-5-5) via the fixed standard Anthropic API; one cached planner; no alternate provider.")
            lines.append("Cloud egress: named Anthropic Claude Haiku 5.5 planner (claude-haiku-5-5).")
            lines.append("Data potentially leaving device to the named cloud planner:")
            lines.append("  - trusted goal text (secret-masked and truncated up to 2048 chars)")
            lines.append("  - task metadata (task/profile/scope ids, deadline) and trusted check metadata (reader, subject, field, operation, expected slot name; no values)")
            lines.append("  - slot fields/content: \(slotList) -> secret-masked value up to 1024 chars may leave")
            lines.append("  - redacted safe observation: allowlisted safe fields and visible control roles/labels/bounds only; no raw DOM, hidden/sensitive controls, secrets or raw images (a masked image only if explicitly prepared)")
            lines.append("  - allowed operation ids, compatible reviewed skill ids/descriptions, recent receipt/verdict/focus/provenance metadata")
        }
        let lengths = slotNames.map { name -> String in
            let count = (slots[name] ?? "").utf8.count
            return "\(sanitize(name, maxLength: 64))=\(count)B"
        }.joined(separator: ", ")
        lines.append("Input sizes (values hidden): \(lengths)")
        lines.append("Sensitive goal and slot values are hidden and not displayed.")
        lines.append("Nothing has been sent yet. Confirm only if this exact scope and egress are intended.")
        return lines
    }

    enum ProposalSource { case mcp, promptBar }

    // Local MCP clients and the prompt bar may only propose one of the reviewed skills.
    // Validate here even if the caller bypasses the Python adapter.
    func propose(_ fields: [String: String], ready: Bool, stopped: Bool, idle: Bool,
                 source: ProposalSource = .mcp) -> String {
        guard let action = fields["action"] else { return "invalid" }
        let state = stopped || isStopLatched ? "stopped" : (ready ? "ready" : "start_session")
        if fields.count == 1 && (action == "status" || action == "result") && previewWindow?.isVisible == true {
            return "review_pending"
        }
        if action == "status" && fields.count == 1 { return state }
        if action == "result" && fields.count == 1 {
            if state != "ready" { return state }
            return Self.exitCodes[lastTerminalStatus] != nil ? lastTerminalStatus.lowercased() : "unknown"
        }
        guard fields.count == 3 else { return "invalid" }
        let account = "operator-local"
        let profile: String
        let slots: [String: String]
        let skill: String
        var workspace: String?
        var origin: String?
        switch action {
        case "validate_draft", "review_draft":
            guard let file = fields["filename"],
                  file.range(of: #"\A[A-Za-z0-9][A-Za-z0-9_-]{0,79}\.(txt|md)\z"#, options: .regularExpression) != nil,
                  let body = fields["body"], Self.reviewable(body, limit: 4096)
            else { return "invalid" }
            profile = "workspace"
            skill = "workspace.create_draft"
            workspace = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("DeskAgentWorkspace").path
            slots = ["dest": "drafts/" + file, "body": body]
        case "validate_orders", "review_orders":
            guard let raw = fields["port"], let port = UInt16(raw), port > 0,
                  String(port) == raw, let query = fields["query"], Self.reviewable(query, limit: 512)
            else { return "invalid" }
            profile = "orders"
            skill = "orders.search"
            origin = "http://127.0.0.1:" + raw
            slots = ["query": query]
        default: return "invalid"
        }
        var intent: [String: Any] = [
            "v": 1, "account": account, "profile": profile, "skill": skill,
            "goal": "Run reviewed local skill " + skill, "slots": slots, "headless": false,
        ]
        if let workspace { intent["workspace"] = workspace }
        if let origin { intent["origin"] = origin }
        guard let encoded = try? JSONSerialization.data(withJSONObject: intent),
              encoded.count <= Self.maxIntentBytes else { return "invalid" }
        if action.hasPrefix("validate_") { return "valid" }
        guard state == "ready" || (idle && state == "start_session") else { return state }
        guard runPromptWindow == nil, previewWindow == nil, pendingIntent == nil,
              learningWindow == nil, NSApp.modalWindow == nil else { return "busy" }
        startOnConfirm = idle
        pendingIntent = intent
        pendingProfile = profile
        presentEgressPreview(profile: profile, account: account, workspace: workspace,
                             origin: origin, slots: slots, localSkill: skill, external: source)
        return "review_pending"
    }

    private static func reviewable(_ text: String, limit: Int) -> Bool {
        text.utf8.count <= limit && !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && text.unicodeScalars.allSatisfy {
                $0 == "\n" || $0 == "\t" || !CharacterSet.controlCharacters.contains($0)
            }
    }

    private func presentEgressPreview(
        profile: String,
        account: String,
        workspace: String?,
        origin: String?,
        slots: [String: String],
        localSkill: String?,
        external: ProposalSource? = nil
    ) {
        guard Thread.isMainThread else {
            DispatchQueue.main.async { [weak self] in
                self?.presentEgressPreview(profile: profile, account: account, workspace: workspace,
                                           origin: origin, slots: slots, localSkill: localSkill, external: external)
            }
            return
        }
        closeInputPrompt()
        if let existing = previewWindow {
            existing.orderOut(nil)
            existing.close()
        }
        previewWindow = nil
        var lines = SessionController.egressPreviewLines(
            profile: profile,
            account: account,
            workspace: workspace,
            origin: origin,
            slots: slots,
            localSkill: localSkill
        )
        if let external {
            lines = (external == .mcp ? [
                "Untrusted MCP proposal. Verify the destination and full text.",
                "Claude Code may already have sent the proposal to its provider.",
            ] : [
                "Reviewed workflow typed in the prompt bar. Verify the destination and full text.",
            ]) + [
                "DeskAgent will run the local skill only after your approval.",
                "Workspace or origin: " + (workspace ?? origin ?? ""),
                "Skill: " + (localSkill ?? ""),
            ] + slots.keys.sorted().map { $0 + ": " + (slots[$0] ?? "").debugDescription }
        }
        let panel = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 640, height: 520),
            styleMask: [.titled, .closable],
            backing: .buffered,
            defer: false
        )
        panel.title = "DeskAgent · Egress Preview — Confirm Before Sending"
        if let external {
            panel.title = external == .mcp
                ? "DeskAgent · Review external MCP proposal"
                : "DeskAgent · Review workflow"
            panel.styleMask.remove(.closable)
        }
        panel.isReleasedWhenClosed = false
        panel.center()
        let content = NSView(frame: panel.contentView?.bounds ?? .zero)
        let stack = NSStackView()
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 10
        stack.translatesAutoresizingMaskIntoConstraints = false
        content.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 18),
            stack.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -18),
            stack.topAnchor.constraint(equalTo: content.topAnchor, constant: 16),
            stack.bottomAnchor.constraint(equalTo: content.bottomAnchor, constant: -16),
        ])
        let heading = NSTextField(labelWithString: "Review actual egress BEFORE consent")
        heading.font = NSFont.boldSystemFont(ofSize: 14)
        stack.addArrangedSubview(heading)

        let scroll = NSScrollView()
        scroll.hasVerticalScroller = true
        scroll.borderType = .bezelBorder
        scroll.translatesAutoresizingMaskIntoConstraints = false
        let textView = NSTextView(frame: NSRect(x: 0, y: 0, width: 580, height: 380))
        textView.isEditable = false
        textView.isSelectable = true
        textView.drawsBackground = false
        textView.font = NSFont.monospacedSystemFont(ofSize: 11, weight: .regular)
        textView.string = lines.joined(separator: "\n")
        textView.textContainerInset = NSSize(width: 8, height: 8)
        scroll.documentView = textView
        stack.addArrangedSubview(scroll)
        scroll.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
        scroll.heightAnchor.constraint(greaterThanOrEqualToConstant: 370).isActive = true

        let warning = NSTextField(labelWithString: "Only a deliberate click on Confirm & Send dispatches the trusted intent. Return/Enter does not confirm.")
        warning.maximumNumberOfLines = 2
        warning.font = NSFont.systemFont(ofSize: 11)
        warning.textColor = .secondaryLabelColor
        stack.addArrangedSubview(warning)

        let buttons = NSStackView()
        buttons.orientation = .horizontal
        buttons.spacing = 12
        let cancel = NSButton(title: "Cancel", target: self, action: #selector(cancelRunPrompt))
        cancel.keyEquivalent = ""
        let confirm = NSButton(title: "Confirm & Send Trusted Intent", target: self, action: #selector(confirmPendingIntent))
        if startOnConfirm { confirm.title = "Start Secure Session & Send" }
        confirm.keyEquivalent = ""
        buttons.addArrangedSubview(cancel)
        buttons.addArrangedSubview(confirm)
        stack.addArrangedSubview(buttons)

        panel.contentView = content
        panel.defaultButtonCell = nil
        panel.initialFirstResponder = nil
        previewWindow = panel
        NSApp.activate(ignoringOtherApps: true)
        panel.makeKeyAndOrderFront(nil)
    }

    @objc private func confirmPendingIntent() {
        guard Thread.isMainThread else {
            DispatchQueue.main.async { [weak self] in self?.confirmPendingIntent() }
            return
        }
        if startOnConfirm {
            guard let approved = pendingIntent, !isStopLatched, bridge == nil else {
                closeRunPrompt()
                return
            }
            closeRunPrompt()
            onStartApprovedProposal?(approved)
            return
        }
        guard let bridge, bridge.isHandshakeComplete, !bridge.isStopped, !bridge.isFenced, !isStopLatched else {
            closeRunPrompt()
            showSimpleAlert(title: "Trusted intent not sent", text: "Session is not ready or has been stopped; start a fresh session.")
            return
        }
        guard let intent = pendingIntent, !pendingProfile.isEmpty else {
            closeRunPrompt()
            return
        }
        let profile = pendingProfile
        do {
            try bridge.sendTrustedIntent(intent)
        } catch {
            closeRunPrompt()
            showSimpleAlert(title: "Trusted intent not sent", text: "Could not send trusted intent to the verified worker.")
            return
        }
        closeRunPrompt()
        lock.lock()
        stopLatchedValue = false
        stopReasonValue = ""
        lastTerminalStatus = ""
        lastExitCode = nil
        lastRunID = ""
        lastProfile = profile
        lastReason = ""
        lastChecks = []
        lastOutstanding = []
        lastRemainingGoal = nil
        lastRemainingGoalMessage = ""
        operationTextValue = "Trusted intent sent; waiting for worker"
        statusTextValue = "Running \(SessionController.sanitize(profile)) profile"
        lock.unlock()
        publish()
    }

    private func promptError(_ message: String) {
        promptErrorLabel?.stringValue = SessionController.sanitize(message, maxLength: 300)
    }

    @objc private func sendRunIntent() {
        guard let bridge, bridge.isHandshakeComplete, !bridge.isStopped, !bridge.isFenced else {
            promptError("Session is not ready or has been stopped; start a fresh session.")
            return
        }
        let profile = profilePopup?.titleOfSelectedItem ?? "workspace"
        let goal = goalField?.stringValue ?? ""
        let account = (accountField?.stringValue ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        if goal.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            promptError("Goal is required and must be entered in this trusted dialog.")
            return
        }
        if account.isEmpty || account.count > 128 {
            promptError("Account must be non-empty text up to 128 bytes.")
            return
        }
        var slots: [String: String] = [:]
        var intent: [String: Any] = [
            "v": 1,
            "profile": profile,
            "goal": goal,
            "account": account,
            "headless": false,
        ]
        let executionIndex = executionPopup?.indexOfSelectedItem ?? 0
        let localSkill: String?
        if executionIndex == 2 {
            if profile != "orders" {
                promptError("The approved learned orders skill is available only for the orders profile.")
                return
            }
            localSkill = "orders.learned_search"
        } else if executionIndex == 0 {
            localSkill = profile == "workspace" ? "workspace.create_draft" : "orders.search"
        } else {
            localSkill = nil
        }
        if let localSkill {
            intent["skill"] = localSkill
        }
        var validatedWorkspace: String?
        var validatedOrigin: String?
        if profile == "workspace" {
            let workspace = (workspaceField?.stringValue ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let dest = (destField?.stringValue ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let body = bodyField?.stringValue ?? ""
            if !workspace.hasPrefix("/") || workspace.contains("..") {
                promptError("Workspace must be an absolute owner-only path without '..'.")
                return
            }
            if !dest.hasPrefix("drafts/") || dest.contains("..") || dest.contains("\\") {
                promptError("Draft path must stay below drafts/ (for example drafts/note.txt).")
                return
            }
            if body.isEmpty || body.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || body.utf8.count > 4096 {
                promptError("Draft body must be 1..4096 UTF-8 bytes.")
                return
            }
            slots = ["dest": dest, "body": body]
            validatedWorkspace = workspace
            intent["workspace"] = workspace
        } else {
            let origin = (originField?.stringValue ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let query = queryField?.stringValue ?? ""
            if let components = URLComponents(string: origin),
               components.scheme == "http",
               components.host == "127.0.0.1",
               let port = components.port,
               (1...65535).contains(port),
               components.user == nil,
               components.password == nil,
               (components.path.isEmpty || components.path == "/"),
               components.query == nil,
               components.fragment == nil {
                intent["origin"] = "http://127.0.0.1:\(port)"
                validatedOrigin = "http://127.0.0.1:\(port)"
            } else {
                promptError("Orders profile requires an explicit reviewed origin http://127.0.0.1:<port> with no path, query, fragment or credentials.")
                return
            }
            if query.isEmpty || query.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                promptError("Order query is required.")
                return
            }
            slots = ["query": query]
        }
        intent["slots"] = slots
        guard JSONSerialization.isValidJSONObject(intent),
              let encoded = try? JSONSerialization.data(withJSONObject: intent, options: [.sortedKeys]),
              encoded.count <= SessionController.maxIntentBytes else {
            promptError("Trusted intent exceeds the private control frame limit.")
            return
        }
        // Do NOT send here: this first button only produces a trusted,
        // context-specific egress preview.  Dispatch occurs solely in
        // confirmPendingIntent after a second deliberate click on the preview.
        pendingIntent = intent
        pendingProfile = profile
        presentEgressPreview(
            profile: profile,
            account: account,
            workspace: validatedWorkspace,
            origin: validatedOrigin,
            slots: slots,
            localSkill: localSkill
        )
    }

    // MARK: - Credential dialogs (Keychain only, never logged)

    @objc func presentCredentialDialog() {
        guard Thread.isMainThread else {
            DispatchQueue.main.async { [weak self] in self?.presentCredentialDialog() }
            return
        }
        let alert = NSAlert()
        alert.messageText = "Store Anthropic provider credential"
        alert.informativeText = "The secret is stored in macOS Keychain (service local.deskagent.host) and released to the worker only on the private credential control frame."
        let field = NSSecureTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        field.placeholderString = "Provider API key"
        alert.accessoryView = field
        let store = alert.addButton(withTitle: "Store in Keychain")
        let cancel = alert.addButton(withTitle: "Cancel")
        store.keyEquivalent = ""
        cancel.keyEquivalent = "\u{1b}"
        let response = alert.runModal()
        guard response == .alertFirstButtonReturn else { return }
        let secret = field.stringValue
        guard !secret.isEmpty else {
            setCredentialStatus("Credential store cancelled: empty value")
            return
        }
        do {
            try keyStore.store(keyId: SessionController.apiKeyID, secret: secret)
            setCredentialStatus("Credential stored in Keychain")
        } catch {
            setCredentialStatus("Blocked: Keychain credential could not be stored")
        }
    }

    @objc func deleteCredential() {
        guard Thread.isMainThread else {
            DispatchQueue.main.async { [weak self] in self?.deleteCredential() }
            return
        }
        let alert = NSAlert()
        alert.messageText = "Delete DeskAgent provider credential?"
        alert.informativeText = "Removes \(SessionController.apiKeyID) from the macOS Keychain. Local skills and diagnostics continue to work without it."
        let remove = alert.addButton(withTitle: "Delete from Keychain")
        let cancel = alert.addButton(withTitle: "Cancel")
        remove.keyEquivalent = ""
        cancel.keyEquivalent = "\u{1b}"
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        do {
            try keyStore.delete(keyId: SessionController.apiKeyID)
            setCredentialStatus("Provider credential removed from Keychain")
        } catch {
            setCredentialStatus("Blocked: Keychain credential could not be deleted")
        }
    }

    private func setCredentialStatus(_ text: String) {
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            self.onStatusChanged?(text)
        }
    }

    // MARK: - Native learning capture and review controls (ticket 14)

    private func closeLearningPrompt() {
        if let panel = learningWindow {
            panel.orderOut(nil)
            panel.close()
        }
        learningWindow = nil
        learningProfilePopup = nil
        learningActionPopup = nil
        learningGoalField = nil
        learningAccountField = nil
        learningWorkspaceField = nil
        learningDestField = nil
        learningBodyField = nil
        learningOriginField = nil
        learningQueryField = nil
        learningDigestField = nil
        learningNameField = nil
        learningToField = nil
        learningSessionField = nil
        learningRevocationField = nil
        learningErrorLabel = nil
    }

    private func learningError(_ message: String) {
        learningErrorLabel?.stringValue = SessionController.sanitize(message, maxLength: 320)
    }

    private func learningOriginValue(_ raw: String) -> String? {
        let origin = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let components = URLComponents(string: origin),
              components.scheme == "http",
              components.host == "127.0.0.1",
              let port = components.port,
              (1...65535).contains(port),
              components.user == nil,
              components.password == nil,
              (components.path.isEmpty || components.path == "/"),
              components.query == nil,
              components.fragment == nil else { return nil }
        return "http://127.0.0.1:\(port)"
    }

    func presentCaptureLearningPrompt() {
        guard Thread.isMainThread else {
            DispatchQueue.main.async { [weak self] in self?.presentCaptureLearningPrompt() }
            return
        }
        guard let bridge, bridge.isHandshakeComplete, !bridge.isStopped, !bridge.isFenced, !isStopLatched else {
            showSimpleAlert(title: "Session not ready", text: "Start the secure session and wait for the verified worker handshake before requesting learning capture.")
            return
        }
        if learningWindow != nil {
            learningWindow?.makeKeyAndOrderFront(nil)
            return
        }
        let panel = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 580, height: 560),
            styleMask: [.titled, .closable],
            backing: .buffered,
            defer: false
        )
        panel.title = "DeskAgent · Learning Capture Consent (Trusted AppKit)"
        panel.isReleasedWhenClosed = false
        panel.center()
        let stack = NSStackView()
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 8
        stack.translatesAutoresizingMaskIntoConstraints = false
        let content = NSView(frame: panel.contentView?.bounds ?? .zero)
        content.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 18),
            stack.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -18),
            stack.topAnchor.constraint(equalTo: content.topAnchor, constant: 16),
        ])
        let note = NSTextField(labelWithString: "Capture is OFF by default. One session only: value-free traces (no values, screenshots, DOM copies, coordinates, typed text or secrets); private 0700/0600 store; 7-day expiry; evaluation traces rejected. The signed host approval sheet will request fresh deliberate consent.")
        note.maximumNumberOfLines = 4
        note.lineBreakMode = .byWordWrapping
        note.font = NSFont.systemFont(ofSize: 11)
        note.textColor = .secondaryLabelColor
        stack.addArrangedSubview(note)

        let profilePopup = NSPopUpButton(frame: NSRect(x: 0, y: 0, width: 240, height: 26), pullsDown: false)
        profilePopup.addItems(withTitles: ["workspace", "orders"])
        stack.addArrangedSubview(makeRow(label: "Profile", control: profilePopup))
        self.learningProfilePopup = profilePopup

        let goal = NSSecureTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        goal.placeholderString = "Goal (hidden)"
        stack.addArrangedSubview(makeRow(label: "Goal", control: goal))
        self.learningGoalField = goal
        let account = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        account.stringValue = "operator-local"
        stack.addArrangedSubview(makeRow(label: "Account", control: account))
        self.learningAccountField = account
        let workspace = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        workspace.stringValue = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("DeskAgentWorkspace").path
        stack.addArrangedSubview(makeRow(label: "Workspace", control: workspace))
        self.learningWorkspaceField = workspace
        let dest = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        dest.placeholderString = "drafts/note.txt"
        stack.addArrangedSubview(makeRow(label: "Draft path", control: dest))
        self.learningDestField = dest
        let body = NSSecureTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        body.placeholderString = "Draft body (hidden)"
        stack.addArrangedSubview(makeRow(label: "Draft body", control: body))
        self.learningBodyField = body
        let origin = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        origin.placeholderString = "http://127.0.0.1:8123"
        stack.addArrangedSubview(makeRow(label: "Loopback origin", control: origin))
        self.learningOriginField = origin
        let query = NSSecureTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        query.placeholderString = "Order query (hidden)"
        stack.addArrangedSubview(makeRow(label: "Query", control: query))
        self.learningQueryField = query
        let error = NSTextField(labelWithString: "")
        error.textColor = .systemRed
        stack.addArrangedSubview(error)
        self.learningErrorLabel = error
        let buttons = NSStackView()
        buttons.orientation = .horizontal
        buttons.spacing = 12
        let cancel = NSButton(title: "Cancel", target: self, action: #selector(cancelLearningPrompt))
        cancel.keyEquivalent = ""
        let send = NSButton(title: "Send Capture Consent", target: self, action: #selector(sendCaptureLearningIntent))
        send.keyEquivalent = ""
        buttons.addArrangedSubview(cancel)
        buttons.addArrangedSubview(send)
        stack.addArrangedSubview(buttons)
        panel.contentView = content
        panel.defaultButtonCell = nil
        panel.initialFirstResponder = nil
        learningWindow = panel
        NSApp.activate(ignoringOtherApps: true)
        panel.makeKeyAndOrderFront(nil)
    }

    func presentLearningProceduresPrompt() {
        guard Thread.isMainThread else {
            DispatchQueue.main.async { [weak self] in self?.presentLearningProceduresPrompt() }
            return
        }
        guard let bridge, bridge.isHandshakeComplete, !bridge.isStopped, !bridge.isFenced, !isStopLatched else {
            showSimpleAlert(title: "Session not ready", text: "Start the secure session and wait for the verified worker handshake before reviewing learning procedures.")
            return
        }
        if learningWindow != nil {
            learningWindow?.makeKeyAndOrderFront(nil)
            return
        }
        let panel = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 580, height: 520),
            styleMask: [.titled, .closable],
            backing: .buffered,
            defer: false
        )
        panel.title = "DeskAgent · Review Learning Procedures"
        panel.isReleasedWhenClosed = false
        panel.center()
        let stack = NSStackView()
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 8
        stack.translatesAutoresizingMaskIntoConstraints = false
        let content = NSView(frame: panel.contentView?.bounds ?? .zero)
        content.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 18),
            stack.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -18),
            stack.topAnchor.constraint(equalTo: content.topAnchor, constant: 16),
        ])
        let note = NSTextField(labelWithString: "Native AppKit learning controls: candidates, test DIGEST (10/5/5 disposable replay), approve DIGEST (native host approval sheet), disable NAME, rollback NAME [--to DIGEST], reconcile ID and withdraw SESSION. No web or file approval path exists.")
        note.maximumNumberOfLines = 4
        note.lineBreakMode = .byWordWrapping
        note.font = NSFont.systemFont(ofSize: 11)
        note.textColor = .secondaryLabelColor
        stack.addArrangedSubview(note)
        let actionPopup = NSPopUpButton(frame: NSRect(x: 0, y: 0, width: 240, height: 26), pullsDown: false)
        actionPopup.addItems(withTitles: ["candidates", "test", "approve", "disable", "rollback", "reconcile", "withdraw"])
        stack.addArrangedSubview(makeRow(label: "Action", control: actionPopup))
        self.learningActionPopup = actionPopup
        let profilePopup = NSPopUpButton(frame: NSRect(x: 0, y: 0, width: 240, height: 26), pullsDown: false)
        profilePopup.addItems(withTitles: ["workspace", "orders"])
        stack.addArrangedSubview(makeRow(label: "Profile", control: profilePopup))
        self.learningProfilePopup = profilePopup
        let account = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        account.stringValue = "operator-local"
        stack.addArrangedSubview(makeRow(label: "Account", control: account))
        self.learningAccountField = account
        let workspace = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        workspace.stringValue = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("DeskAgentWorkspace").path
        stack.addArrangedSubview(makeRow(label: "Workspace", control: workspace))
        self.learningWorkspaceField = workspace
        let origin = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        origin.placeholderString = "http://127.0.0.1:8123"
        stack.addArrangedSubview(makeRow(label: "Loopback origin", control: origin))
        self.learningOriginField = origin
        let digest = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        digest.placeholderString = "proposal digest (for test/approve)"
        stack.addArrangedSubview(makeRow(label: "Digest", control: digest))
        self.learningDigestField = digest
        let name = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        name.placeholderString = "orders.learned_search"
        stack.addArrangedSubview(makeRow(label: "Skill name", control: name))
        self.learningNameField = name
        let to = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        to.placeholderString = "rollback target digest (optional)"
        stack.addArrangedSubview(makeRow(label: "Rollback to", control: to))
        self.learningToField = to
        let session = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        session.placeholderString = "capture session id (withdraw)"
        stack.addArrangedSubview(makeRow(label: "Session", control: session))
        self.learningSessionField = session
        let revocation = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        revocation.placeholderString = "revocation id (reconcile)"
        stack.addArrangedSubview(makeRow(label: "Revocation", control: revocation))
        self.learningRevocationField = revocation
        let error = NSTextField(labelWithString: "")
        error.textColor = .systemRed
        stack.addArrangedSubview(error)
        self.learningErrorLabel = error
        let buttons = NSStackView()
        buttons.orientation = .horizontal
        buttons.spacing = 12
        let cancel = NSButton(title: "Cancel", target: self, action: #selector(cancelLearningPrompt))
        cancel.keyEquivalent = ""
        let send = NSButton(title: "Send Learning Request", target: self, action: #selector(sendLearningProcedureIntent))
        send.keyEquivalent = ""
        buttons.addArrangedSubview(cancel)
        buttons.addArrangedSubview(send)
        stack.addArrangedSubview(buttons)
        panel.contentView = content
        panel.defaultButtonCell = nil
        panel.initialFirstResponder = nil
        learningWindow = panel
        NSApp.activate(ignoringOtherApps: true)
        panel.makeKeyAndOrderFront(nil)
    }

    @objc private func cancelLearningPrompt() {
        closeLearningPrompt()
    }

    private func sendLearningIntent(_ intent: [String: Any]) -> Bool {
        guard let bridge, bridge.isHandshakeComplete, !bridge.isStopped, !bridge.isFenced, !isStopLatched else {
            learningError("Session is not ready or has been stopped; start a fresh session.")
            return false
        }
        guard JSONSerialization.isValidJSONObject(intent),
              let encoded = try? JSONSerialization.data(withJSONObject: intent, options: [.sortedKeys]),
              encoded.count <= SessionController.maxIntentBytes else {
            learningError("Trusted learning intent exceeds the private control frame limit.")
            return false
        }
        do {
            try bridge.sendTrustedIntent(intent)
        } catch {
            learningError("Could not send trusted learning intent to the verified worker.")
            return false
        }
        closeLearningPrompt()
        lock.lock()
        lastLearnLines = []
        operationTextValue = "Learning request sent to verified worker"
        statusTextValue = "Waiting for native approval / learning result"
        lock.unlock()
        publish()
        return true
    }

    @objc private func sendCaptureLearningIntent() {
        let profile = learningProfilePopup?.titleOfSelectedItem ?? "workspace"
        let goal = learningGoalField?.stringValue ?? ""
        let account = (learningAccountField?.stringValue ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        if goal.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            learningError("Goal is required.")
            return
        }
        if account.isEmpty || account.count > 128 {
            learningError("Account must be non-empty text up to 128 bytes.")
            return
        }
        var intent: [String: Any] = [
            "v": 1,
            "purpose": "learn",
            "command": "capture",
            "profile": profile,
            "goal": goal,
            "account": account,
            "headless": false,
        ]
        var slots: [String: String] = [:]
        if profile == "workspace" {
            let workspace = (learningWorkspaceField?.stringValue ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let dest = (learningDestField?.stringValue ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let body = learningBodyField?.stringValue ?? ""
            if !workspace.hasPrefix("/") || workspace.contains("..") {
                learningError("Workspace must be an absolute owner-only path without '..'.")
                return
            }
            if !dest.hasPrefix("drafts/") || dest.contains("..") || dest.contains("\\") {
                learningError("Draft path must stay below drafts/.")
                return
            }
            if body.isEmpty || body.utf8.count > 4096 {
                learningError("Draft body must be 1..4096 UTF-8 bytes.")
                return
            }
            slots = ["dest": dest, "body": body]
            intent["workspace"] = workspace
        } else {
            guard let normalized = learningOriginValue(learningOriginField?.stringValue ?? "") else {
                learningError("Orders profile requires http://127.0.0.1:<port> with no path/query/credentials.")
                return
            }
            let query = learningQueryField?.stringValue ?? ""
            if query.isEmpty || query.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                learningError("Order query is required.")
                return
            }
            slots = ["query": query]
            intent["origin"] = normalized
        }
        intent["slots"] = slots
        _ = sendLearningIntent(intent)
    }

    @objc private func sendLearningProcedureIntent() {
        let action = learningActionPopup?.titleOfSelectedItem ?? "candidates"
        let profile = learningProfilePopup?.titleOfSelectedItem ?? "workspace"
        let account = (learningAccountField?.stringValue ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        if account.isEmpty || account.count > 128 {
            learningError("Account must be non-empty text up to 128 bytes.")
            return
        }
        var intent: [String: Any] = [
            "v": 1,
            "purpose": "learn",
            "command": action,
            "profile": profile,
            "account": account,
            "headless": false,
        ]
        let workspace = (learningWorkspaceField?.stringValue ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        if profile == "workspace" {
            if !workspace.hasPrefix("/") || workspace.contains("..") {
                learningError("Workspace must be an absolute owner-only path without '..'.")
                return
            }
            intent["workspace"] = workspace
        } else {
            guard let normalized = learningOriginValue(learningOriginField?.stringValue ?? "") else {
                learningError("Orders profile requires http://127.0.0.1:<port> with no path/query/credentials.")
                return
            }
            intent["origin"] = normalized
        }
        let digest = (learningDigestField?.stringValue ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let name = (learningNameField?.stringValue ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let to = (learningToField?.stringValue ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let session = (learningSessionField?.stringValue ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let revocation = (learningRevocationField?.stringValue ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        switch action {
        case "test", "approve":
            if digest.isEmpty { learningError("Digest is required."); return }
            intent["digest"] = digest
        case "disable", "rollback":
            if name.isEmpty { learningError("Skill name is required."); return }
            intent["name"] = name
            if action == "rollback" && !to.isEmpty { intent["to"] = to }
        case "reconcile":
            if revocation.isEmpty { learningError("Revocation id is required."); return }
            intent["revocation_id"] = revocation
        case "withdraw":
            if session.isEmpty { learningError("Session id is required."); return }
            intent["session"] = session
        default:
            break
        }
        _ = sendLearningIntent(intent)
    }

    // MARK: - Review

    func reviewLines(approvalActive: Bool, currentApp: String) -> [String] {
        lock.lock()
        let snapshot = (
            statusTextValue,
            operationTextValue,
            sessionActive,
            stopLatchedValue,
            stopReasonValue,
            lastTerminalStatus,
            lastExitCode,
            lastRunID,
            lastProfile,
            lastScopeID,
            lastReason,
            lastChecks,
            lastOutstanding,
            lastEstimatedCost,
            lastActualCost
        )
        lock.unlock()
        var lines: [String] = [
            "Status: \(SessionController.sanitize(snapshot.0))",
            "Current app: \(SessionController.sanitize(currentApp))",
            "Active operation: \(SessionController.sanitize(snapshot.1))",
            "Session active: \(snapshot.2 ? "yes" : "no")",
            "Stop latch: \(snapshot.3 ? SessionController.sanitize(snapshot.4.isEmpty ? "stopped" : snapshot.4) : "clear")",
            "Approval sheet active: \(approvalActive ? "yes" : "no")",
        ]
        if !snapshot.5.isEmpty {
            let label = SessionController.label(forStatus: snapshot.5)
            let code = snapshot.6.map { String($0) } ?? String(SessionController.exitCode(forStatus: snapshot.5))
            lines.append("Last result: \(label) (\(SessionController.sanitize(snapshot.5))); exit \(code)")
            lines.append("Run: \(SessionController.sanitize(snapshot.7))  Profile: \(SessionController.sanitize(snapshot.8))  Scope: \(SessionController.sanitize(snapshot.9))")
            lines.append("Reason: \(SessionController.sanitize(snapshot.10))")
            lines.append("Completed checks: \(snapshot.11.isEmpty ? "none" : snapshot.11.joined(separator: ", "))")
            lines.append("Pending uncertain effects: \(snapshot.12.isEmpty ? "none" : snapshot.12.joined(separator: ", "))")
            lines.append("Cost estimated: \(snapshot.13) micro-USD; actual: \(snapshot.14) micro-USD")
            lock.lock()
            let remainingSummary = lastRemainingGoalMessage
            lock.unlock()
            if !remainingSummary.isEmpty {
                lines.append("Remaining workflow: \(remainingSummary)")
            }
        }
        lock.lock()
        let learnLines = lastLearnLines
        let learnExit = lastLearnExit
        lock.unlock()
        if !learnLines.isEmpty {
            lines.append("Learning procedures (native capture/review, value-free):")
            for item in learnLines.suffix(20) {
                lines.append("  \(item)")
            }
            if let learnExit {
                lines.append("Last learning command exit: \(learnExit)")
            }
        } else {
            lines.append("Learning capture is off by default; no learning session is active.")
        }
        lines.append("States: \(SessionController.states.joined(separator: ", "))")
        lines.append("Exit codes: verified=0 invalid=2 blocked=3 needs_review=4 failure=5 cancelled=130")
        lines.append("No web-based approval surface is used; approvals are native AppKit only.")
        return lines
    }

    private func showSimpleAlert(title: String, text: String) {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = text
        let ok = alert.addButton(withTitle: "OK")
        ok.keyEquivalent = ""
        alert.runModal()
    }
}

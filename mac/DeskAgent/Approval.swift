import AppKit
import Foundation

final class ApprovalWindow: NSWindow {
    var onEscape: (() -> Void)?

    override func keyDown(with event: NSEvent) {
        // Never auto-confirm on Return/Enter or keypad Enter; only a
        // deliberate pointer click on the local Approve button may approve.
        switch event.keyCode {
        case 36, 76:
            NSSound.beep()
            return
        case 53:
            onEscape?()
            return
        default:
            super.keyDown(with: event)
        }
    }

    override func cancelOperation(_ sender: Any?) {
        onEscape?()
    }
}

final class ApprovalController: NSObject {
    private var window: ApprovalWindow?
    private var promptId = ""
    private var nonceSHA256 = ""
    private var displayEpoch = 0
    private var rawDisplay: [String: Any] = [:]
    private var active = false
    private var reply: (([String: Any]) -> Void)?
    private var timer: Timer?
    private var countdownLabel: NSTextField?
    private var expiresAt = Date()
    private let lifetimeSeconds: TimeInterval = 30.0

    var onFenceChanged: ((Bool) -> Void)?
    var onStopRequested: (() -> Void)?

    private static let requiredDisplayKeys: Set<String> = [
        "operation", "account", "recipient", "target", "diff", "amount",
        "resolved_values", "resource_version", "policy_revision", "task_id", "epoch",
    ]

    private static func sanitize(_ value: Any?) -> String {
        guard let text = value as? String else { return value == nil ? "—" : "\(value ?? "")" }
        var scalars = String.UnicodeScalarView()
        for scalar in text.unicodeScalars {
            let v = scalar.value
            if v < 0x20 || (v >= 0x7F && v <= 0x9F) { continue }
            if (0x202A...0x202E).contains(v) || (0x2066...0x2069).contains(v) { continue }
            if v == 0x200E || v == 0x200F { continue }
            scalars.append(scalar)
        }
        let cleaned = String(scalars)
        return cleaned.isEmpty ? "—" : String(cleaned.prefix(2000))
    }

    private static func isValidPrompt(_ prompt: [String: Any]) -> Bool {
        guard let promptId = prompt["prompt_id"] as? String, !promptId.isEmpty, promptId.count <= 128,
              let display = prompt["display"] as? [String: Any],
              let nonce = prompt["nonce_sha256"] as? String,
              nonce.count == 64, nonce.allSatisfy({ $0.isHexDigit }),
              let expires = prompt["expires_ns"] as? NSNumber, expires.int64Value > 0 else {
            return false
        }
        guard Set(display.keys).isSuperset(of: requiredDisplayKeys) else { return false }
        guard let operation = display["operation"] as? String, !operation.isEmpty,
              let account = display["account"] as? String, !account.isEmpty,
              let target = display["target"] as? String, !target.isEmpty,
              let taskId = display["task_id"] as? String, !taskId.isEmpty,
              let epoch = display["epoch"] as? NSNumber else {
            return false
        }
        _ = epoch
        return true
    }

    func present(prompt: [String: Any], reply: @escaping ([String: Any]) -> Void) {
        guard Thread.isMainThread else {
            DispatchQueue.main.async { [weak self] in self?.present(prompt: prompt, reply: reply) }
            return
        }
        guard Self.isValidPrompt(prompt) else {
            reply(["ok": false, "error": "invalid_approval_prompt"])
            return
        }
        guard !active else {
            reply(["ok": false, "error": "approval_already_active"])
            return
        }
        guard let display = prompt["display"] as? [String: Any],
              let promptId = prompt["prompt_id"] as? String,
              let nonce = prompt["nonce_sha256"] as? String else {
            reply(["ok": false, "error": "invalid_approval_prompt"])
            return
        }
        self.promptId = promptId
        self.nonceSHA256 = nonce
        self.rawDisplay = display
        self.displayEpoch = (display["epoch"] as? NSNumber)?.intValue ?? 0
        self.reply = reply
        self.active = true
        self.expiresAt = Date().addingTimeInterval(lifetimeSeconds)
        onFenceChanged?(true)
        buildWindow(display: display, promptId: promptId)
        timer = Timer.scheduledTimer(withTimeInterval: 0.2, repeats: true) { [weak self] _ in
            guard let self else { return }
            let remaining = self.expiresAt.timeIntervalSinceNow
            if remaining <= 0 {
                self.finish(approved: false, expired: true, invalidated: false, reason: "expired")
                return
            }
            self.countdownLabel?.stringValue = String(format: "Expires in %.1f s", remaining)
        }
    }

    private func buildWindow(display: [String: Any], promptId: String) {
        let frame = NSRect(x: 0, y: 0, width: 560, height: 430)
        let panel = ApprovalWindow(
            contentRect: frame,
            styleMask: [.titled, .closable, .fullSizeContentView],
            backing: .buffered,
            defer: false
        )
        panel.title = "DeskAgent · Trusted Local Approval"
        panel.isReleasedWhenClosed = false
        panel.level = .floating
        panel.center()
        panel.onEscape = { [weak self] in
            self?.invalidate(reason: "escape")
            self?.onStopRequested?()
        }
        panel.delegate = self

        let content = NSView(frame: frame)
        content.translatesAutoresizingMaskIntoConstraints = false
        let stack = NSStackView()
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 8
        stack.translatesAutoresizingMaskIntoConstraints = false
        content.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 18),
            stack.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -18),
            stack.topAnchor.constraint(equalTo: content.topAnchor, constant: 18),
            stack.bottomAnchor.constraint(lessThanOrEqualTo: content.bottomAnchor, constant: -16),
        ])

        let title = NSTextField(labelWithString: "Approve exact local operation")
        title.font = NSFont.boldSystemFont(ofSize: 15)
        stack.addArrangedSubview(title)

        let rows: [(String, String)] = [
            ("Prompt", promptId),
            ("Operation", Self.sanitize(display["operation"])),
            ("Account", Self.sanitize(display["account"])),
            ("Recipient", Self.sanitize(display["recipient"])),
            ("Target", Self.sanitize(display["target"])),
            ("Diff", Self.sanitize(display["diff"])),
            ("Amount", Self.sanitize(display["amount"])),
            ("Resolved values", Self.sanitize(Self.renderResolved(display["resolved_values"]))),
            ("Resource version", Self.sanitize(display["resource_version"])),
            ("Policy revision", Self.sanitize(display["policy_revision"])),
            ("Task", Self.sanitize(display["task_id"])),
            ("Epoch", "\(displayEpoch)"),
        ]
        for (labelText, valueText) in rows {
            let label = NSTextField(labelWithString: "\(labelText): \(valueText)")
            label.lineBreakMode = .byTruncatingTail
            label.maximumNumberOfLines = 2
            label.font = NSFont.monospacedSystemFont(ofSize: 11, weight: .regular)
            label.toolTip = valueText
            stack.addArrangedSubview(label)
        }

        let countdown = NSTextField(labelWithString: "Expires in 30.0 s")
        countdown.font = NSFont.systemFont(ofSize: 12)
        countdown.textColor = .systemOrange
        stack.addArrangedSubview(countdown)
        self.countdownLabel = countdown

        let warning = NSTextField(labelWithString: "Only a deliberate click approves. Return/Enter never confirms; Escape stops.")
        warning.font = NSFont.systemFont(ofSize: 11)
        warning.textColor = .secondaryLabelColor
        warning.maximumNumberOfLines = 2
        stack.addArrangedSubview(warning)

        let buttons = NSStackView()
        buttons.orientation = .horizontal
        buttons.spacing = 12
        let deny = NSButton(title: "Deny & Stop", target: self, action: #selector(denyClicked))
        deny.keyEquivalent = ""
        deny.bezelStyle = .rounded
        let approve = NSButton(title: "Approve Exactly This", target: self, action: #selector(approveClicked))
        approve.keyEquivalent = ""
        approve.bezelStyle = .rounded
        buttons.addArrangedSubview(deny)
        buttons.addArrangedSubview(approve)
        stack.addArrangedSubview(buttons)

        panel.contentView = content
        panel.defaultButtonCell = nil
        panel.initialFirstResponder = nil
        self.window = panel
        NSApp.activate(ignoringOtherApps: true)
        panel.makeKeyAndOrderFront(nil)
    }

    private static func renderResolved(_ value: Any?) -> String {
        if let dict = value as? [String: Any] {
            let keys = dict.keys.sorted()
            return keys.map { "\($0)=\(dict[$0] ?? "")" }.joined(separator: ", ")
        }
        return "\(value ?? "—")"
    }

    @objc private func approveClicked() {
        finish(approved: true, expired: false, invalidated: false, reason: "approved")
    }

    @objc private func denyClicked() {
        finish(approved: false, expired: false, invalidated: false, reason: "denied")
        onStopRequested?()
    }

    func invalidate(reason: String) {
        guard active else { return }
        finish(approved: false, expired: false, invalidated: true, reason: reason)
    }

    private func finish(approved: Bool, expired: Bool, invalidated: Bool, reason: String) {
        guard active else { return }
        active = false
        timer?.invalidate()
        timer = nil
        let callback = reply
        reply = nil
        let token = nonceSHA256
        let currentPrompt = promptId
        let epoch = displayEpoch
        window?.orderOut(nil)
        window?.close()
        window = nil
        countdownLabel = nil
        rawDisplay = [:]
        nonceSHA256 = ""
        promptId = ""
        onFenceChanged?(false)
        var response: [String: Any] = [
            "ok": true,
            "prompt_id": currentPrompt,
            "nonce_sha256": token,
            "approved": approved,
            "expired": expired,
            "invalidated": invalidated,
            "reason": reason,
            "epoch": epoch,
        ]
        if approved { response["approved_at_ns"] = Int(DispatchTime.now().uptimeNanoseconds) }
        callback?(response)
    }

    var isActive: Bool { active }
}

extension ApprovalController: NSWindowDelegate {
    func windowWillClose(_ notification: Notification) {
        _ = notification
        if active {
            finish(approved: false, expired: false, invalidated: true, reason: "closed")
            onStopRequested?()
        }
    }
}

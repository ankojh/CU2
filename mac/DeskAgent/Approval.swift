import AppKit
import CryptoKit
import Foundation

final class ApprovalWindow: NSWindow {
    var onEscape: (() -> Void)?
    private(set) var lastMouseDownAt: TimeInterval?

    override func sendEvent(_ event: NSEvent) {
        if event.type == .leftMouseDown {
            lastMouseDownAt = ProcessInfo.processInfo.systemUptime
        }
        super.sendEvent(event)
    }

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
    private var displaySHA256 = ""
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
    /// Optional confirm gate used only when serialized by `TaskApprovalQueue` (two-worker mode).
    /// Nil in single-worker mode so existing approval timing is untouched.
    var approveGuard: ((_ pointerDownAt: TimeInterval?, _ clickedAt: TimeInterval) -> Bool)?
    /// Optional notification fired once when an active sheet finishes (two-worker queue sync).
    var onFinished: ((_ approved: Bool, _ expired: Bool, _ reason: String) -> Void)?

    static func sanitizedRecipient(from display: [String: Any]) -> String? {
        guard let raw = display["recipient"] as? String else { return nil }
        let cleaned = sanitize(raw)
        return cleaned == "—" ? nil : cleaned
    }

    static func sanitizedSummary(from display: [String: Any]) -> String {
        let op = sanitize(display["operation"])
        let target = sanitize(display["target"])
        let amount = sanitize(display["amount"])
        if amount != "—" {
            return "\(op) on \(target) (\(amount))"
        }
        return "\(op) on \(target)"
    }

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

    private static func canonicalBytes(_ value: Any) -> Data? {
        if value is NSNull { return Data("N".utf8) }
        if let number = value as? NSNumber {
            if CFGetTypeID(number) == CFBooleanGetTypeID() {
                return Data((number.boolValue ? "T" : "F").utf8)
            }
            let d = number.doubleValue
            if !d.isFinite { return nil }
            // Match Python canonical encoding: finite integral floats in the
            // exact-safe Int64 range (including 1.0 and -0.0) use the integer
            // encoding regardless of the NSNumber internal numeric type;
            // non-integral values use IEEE-754 bits.
            if d == floor(d) && d >= -9_007_199_254_740_992.0 && d <= 9_007_199_254_740_992.0 {
                return Data("I\(Int64(d))".utf8)
            }
            var bits = d.bitPattern.bigEndian
            var out = Data("D".utf8)
            withUnsafeBytes(of: &bits) { raw in out.append(contentsOf: raw) }
            return out
        }
        if let text = value as? String {
            let utf8 = Array(text.utf8)
            var out = Data("S".utf8)
            var length = UInt32(utf8.count).bigEndian
            withUnsafeBytes(of: &length) { raw in out.append(contentsOf: raw) }
            out.append(contentsOf: utf8)
            return out
        }
        if let dict = value as? [String: Any] {
            let keys = dict.keys.sorted { lhs, rhs in
                Array(lhs.utf8).lexicographicallyPrecedes(Array(rhs.utf8))
            }
            var out = Data("M".utf8)
            var count = UInt32(keys.count).bigEndian
            withUnsafeBytes(of: &count) { raw in out.append(contentsOf: raw) }
            for key in keys {
                guard let keyBytes = canonicalBytes(key),
                      let value = dict[key],
                      let valueBytes = canonicalBytes(value) else { return nil }
                out.append(keyBytes)
                out.append(valueBytes)
            }
            return out
        }
        if let array = value as? [Any] {
            var out = Data("L".utf8)
            var count = UInt32(array.count).bigEndian
            withUnsafeBytes(of: &count) { raw in out.append(contentsOf: raw) }
            for item in array {
                guard let itemBytes = canonicalBytes(item) else { return nil }
                out.append(itemBytes)
            }
            return out
        }
        return nil
    }

    private static func canonicalDisplayDigest(_ display: [String: Any]) -> String? {
        guard let bytes = canonicalBytes(display) else { return nil }
        return SHA256.hash(data: bytes).map { String(format: "%02x", $0) }.joined()
    }

    /// Shared canonical vector (also asserted by Python tests from
    /// tests/fixtures/approval_display_vector.json).  Ensures integral floats
    /// and -0.0 use the same integer encoding as Python JSON round-trips.
    static func canonicalVectorSelfTest() -> Bool {
        let nested: [String: Any] = ["a": 1.0, "b": false]
        let list: [Any] = [1, 1.0, -0.0, true, NSNull(), "x"]
        let resolved: [String: Any] = [
            "bool_false": false,
            "bool_true": true,
            "float_frac": 1.5,
            "float_negfrac": -2.5,
            "float_negzero": -0.0,
            "float_one": 1.0,
            "float_zero": 0.0,
            "int_neg": -2,
            "int_one": 1,
            "int_zero": 0,
            "list": list,
            "nested": nested,
            "none": NSNull(),
            "text": "café",
        ]
        let display: [String: Any] = [
            "account": "acct",
            "amount": NSNull(),
            "diff": NSNull(),
            "epoch": 2,
            "operation": "click:n2",
            "policy_revision": 3,
            "recipient": NSNull(),
            "resolved_values": resolved,
            "resource_version": 7,
            "target": "Approve",
            "task_id": "task-vector",
        ]
        guard let digest = canonicalDisplayDigest(display) else { return false }
        return digest == "bb6cd4e6dd6bc3b64ee8976301e2c4a098eeed8bdbce56d29fa751256e41931b"
    }

    static func validatedCardFields(from prompt: [String: Any]) -> (id: String, target: String, recipient: String?, preview: String, expiresNs: Int64)? {
        guard isValidPrompt(prompt),
              let promptId = prompt["prompt_id"] as? String,
              let display = prompt["display"] as? [String: Any],
              let expires = prompt["expires_ns"] as? NSNumber else {
            return nil
        }
        return (
            id: promptId,
            target: sanitize(display["target"]),
            recipient: sanitizedRecipient(from: display),
            preview: sanitizedSummary(from: display),
            expiresNs: expires.int64Value
        )
    }

    private static func isValidPrompt(_ prompt: [String: Any]) -> Bool {
        guard let promptId = prompt["prompt_id"] as? String, !promptId.isEmpty, promptId.count <= 128,
              let display = prompt["display"] as? [String: Any],
              let nonce = prompt["nonce_sha256"] as? String,
              nonce.count == 64, nonce.allSatisfy({ $0.isHexDigit }),
              let displayDigest = prompt["display_sha256"] as? String,
              displayDigest.count == 64, displayDigest.allSatisfy({ $0.isHexDigit }),
              canonicalDisplayDigest(display) == displayDigest,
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
              let nonce = prompt["nonce_sha256"] as? String,
              let displayDigest = prompt["display_sha256"] as? String else {
            reply(["ok": false, "error": "invalid_approval_prompt"])
            return
        }
        self.promptId = promptId
        self.nonceSHA256 = nonce
        self.displaySHA256 = displayDigest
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
        if let approveGuard {
            let now = ProcessInfo.processInfo.systemUptime
            // Nil for Space or a VoiceOver press on the button itself.
            let type = NSApp.currentEvent?.type
            let byMouse = type == .leftMouseDown || type == .leftMouseUp
            guard approveGuard(byMouse ? (window?.lastMouseDownAt ?? -1) : nil, now) else {
                NSSound.beep()
                return
            }
        }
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
        let currentDisplayDigest = displaySHA256
        let currentPrompt = promptId
        let epoch = displayEpoch
        window?.orderOut(nil)
        window?.close()
        window = nil
        countdownLabel = nil
        rawDisplay = [:]
        nonceSHA256 = ""
        displaySHA256 = ""
        promptId = ""
        onFenceChanged?(false)
        var response: [String: Any] = [
            "ok": true,
            "prompt_id": currentPrompt,
            "nonce_sha256": token,
            "display_sha256": currentDisplayDigest,
            "approved": approved,
            "expired": expired,
            "invalidated": invalidated,
            "reason": reason,
            "epoch": epoch,
        ]
        if approved { response["approved_at_ns"] = Int(DispatchTime.now().uptimeNanoseconds) }
        callback?(response)
        onFinished?(approved, expired, reason)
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

import CoreFoundation
import CoreGraphics
import CryptoKit
import Foundation

// MARK: - Canonical encoding & digests

/// Cross-language canonical encoder matching `Approval.swift` and
/// `src/deskagent/contracts/command_envelope.py` byte-for-byte.
enum FastPathCanonical {
    private static let safeIntFloatBound: Double = 9_007_199_254_740_992.0

    static func sha256Hex(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    static func encode(_ value: JSONValue) -> Data? {
        var out = Data()
        return append(value, to: &out) ? out : nil
    }

    static func encodeAny(_ value: Any) -> Data? {
        jsonValue(from: value).flatMap(encode)
    }

    static func digest(_ value: JSONValue) -> String? { encode(value).map(sha256Hex) }
    static func digestAny(_ value: Any) -> String? { encodeAny(value).map(sha256Hex) }
    static func argsDigest(_ args: [String: JSONValue]) -> String? { digest(.object(args)) }

    static func envelopeJSON(_ envelope: CommandEnvelope) -> JSONValue {
        let expected: JSONValue = envelope.expectedChange.map {
            .object(["kind": .string($0.kind.rawValue), "summary": $0.summary.map(JSONValue.string) ?? .null])
        } ?? .null
        return .object([
            "v": .int(envelope.v), "request": .string(envelope.request), "branch": .string(envelope.branch),
            "generation": .int(envelope.generation), "target": targetJSON(envelope.target),
            "revision": .int(envelope.revision), "verb": .string(envelope.verb.rawValue),
            "args": .object(envelope.args), "expected_change": expected,
            "deadline_ms": .int(envelope.deadlineMs), "idempotency_key": .string(envelope.idempotencyKey),
        ])
    }

    static func envelopeDigest(_ envelope: CommandEnvelope) -> String? {
        encode(envelopeJSON(envelope)).map(sha256Hex)
    }

    static func targetJSON(_ target: CommandTarget) -> JSONValue {
        .object([
            "kind": .string(target.kind.rawValue),
            "pid": target.pid.map(JSONValue.int) ?? .null,
            "window_id": target.windowID.map(JSONValue.int) ?? .null,
            "element_token": target.elementToken.map(JSONValue.string) ?? .null,
            "frame_id": target.frameID.map(JSONValue.string) ?? .null,
            "bundle_id": target.bundleID.map(JSONValue.string) ?? .null,
            "tab_id": target.tabID.map(JSONValue.string) ?? .null,
        ])
    }

    static func foundationObject(_ value: JSONValue) -> Any {
        switch value {
        case .null: return NSNull()
        case .bool(let b): return b
        case .int(let i): return NSNumber(value: i)
        case .double(let d): return NSNumber(value: d)
        case .string(let s): return s
        case .array(let items): return items.map(foundationObject)
        case .object(let dict): return dict.mapValues(foundationObject)
        }
    }

    private static func jsonValue(from value: Any) -> JSONValue? {
        if value is NSNull { return .null }
        if let number = value as? NSNumber {
            if CFGetTypeID(number) == CFBooleanGetTypeID() { return .bool(number.boolValue) }
            let t = String(cString: number.objCType)
            return (t == "d" || t == "f") ? .double(number.doubleValue) : .int(number.int64Value)
        }
        if let s = value as? String { return .string(s) }
        if let array = value as? [Any] {
            var items: [JSONValue] = []
            items.reserveCapacity(array.count)
            for item in array {
                guard let converted = jsonValue(from: item) else { return nil }
                items.append(converted)
            }
            return .array(items)
        }
        if let dict = value as? [String: Any] {
            var out: [String: JSONValue] = [:]
            out.reserveCapacity(dict.count)
            for (k, v) in dict {
                guard let converted = jsonValue(from: v) else { return nil }
                out[k] = converted
            }
            return .object(out)
        }
        return nil
    }

    private static func append(_ value: JSONValue, to out: inout Data) -> Bool {
        switch value {
        case .null:
            out.append(0x4E); return true
        case .bool(let b):
            out.append(b ? 0x54 : 0x46); return true
        case .int(let i):
            out.append(contentsOf: "I\(i)".utf8); return true
        case .double(let d):
            guard d.isFinite else { return false }
            if d == floor(d) && d >= -safeIntFloatBound && d <= safeIntFloatBound {
                out.append(contentsOf: "I\(Int64(d))".utf8); return true
            }
            var bits = d.bitPattern.bigEndian
            out.append(0x44); withUnsafeBytes(of: &bits) { out.append(contentsOf: $0) }; return true
        case .string(let s):
            let utf8 = Array(s.utf8)
            var length = UInt32(utf8.count).bigEndian
            out.append(0x53); withUnsafeBytes(of: &length) { out.append(contentsOf: $0) }
            out.append(contentsOf: utf8); return true
        case .array(let items):
            var count = UInt32(items.count).bigEndian
            out.append(0x4C); withUnsafeBytes(of: &count) { out.append(contentsOf: $0) }
            for item in items where !append(item, to: &out) { return false }
            return true
        case .object(let dict):
            let keys = dict.keys.sorted { Array($0.utf8).lexicographicallyPrecedes(Array($1.utf8)) }
            var count = UInt32(keys.count).bigEndian
            out.append(0x4D); withUnsafeBytes(of: &count) { out.append(contentsOf: $0) }
            for key in keys {
                guard let v = dict[key], append(.string(key), to: &out), append(v, to: &out) else { return false }
            }
            return true
        }
    }
}

extension CommandEnvelope {
    func canonicalDigest() -> String? { FastPathCanonical.envelopeDigest(self) }

    /// Expands a `batch` envelope into validated step envelopes matching Python `expand_batch_steps`.
    /// Returns `nil` if any step fails validation (never skips a step or shifts indices).
    func expandedBatchSteps() -> [CommandEnvelope]? {
        guard verb == .batch, case .array(let rawSteps)? = args["steps"] else { return nil }
        var out: [CommandEnvelope] = []
        out.reserveCapacity(rawSteps.count)
        for (index, rawStep) in rawSteps.enumerated() {
            guard case .object(let obj) = rawStep,
                  let rawVerb = obj["verb"],
                  let rawTarget = obj["target"],
                  let rawArgs = obj["args"] else { return nil }
            let effectiveTarget: JSONValue
            if case .object(let t) = rawTarget, t["kind"] == .string(CommandTargetKind.none.rawValue) {
                effectiveTarget = FastPathCanonical.targetJSON(target)
            } else {
                effectiveTarget = rawTarget
            }
            let stepKey: String
            if idempotencyKey.utf8.count <= 120 {
                stepKey = "\(idempotencyKey):step:\(index)"
            } else {
                let prefix = String(FastPathCanonical.sha256Hex(Data(idempotencyKey.utf8)).prefix(32))
                stepKey = "s\(index):\(prefix)"
            }
            let stepJSON: JSONValue = .object([
                "v": .int(v), "request": .string(request), "branch": .string(branch),
                "generation": .int(generation), "target": effectiveTarget, "revision": .int(revision),
                "verb": rawVerb, "args": rawArgs, "expected_change": .null,
                "deadline_ms": .int(deadlineMs), "idempotency_key": .string(stepKey),
            ])
            guard let validated = try? CommandEnvelope.validate(json: stepJSON) else { return nil }
            out.append(validated)
        }
        return out
    }
}

// MARK: - Classification (local evidence only)

enum FastPathEnvelopeStatus: String, Equatable {
    case typed
    case legacyUntyped = "legacy_untyped"
    case unknownUntyped = "unknown_untyped"
}

enum FastPathEffectClass: String, Equatable {
    case read
    case reversibleDraft = "reversible_draft"
    case protected
    case deny
}

/// Trusted local target metadata resolved from DeskAgent's gates/AX cache.
struct FastPathTargetEvidence: Equatable {
    let bundleID: String?
    let role: String?
    let label: String?
    let isDocumentApp: Bool
    let documentHasText: Bool?
    let isProtectedOSApp: Bool
    let isOwnPanel: Bool
    let isSecureField: Bool
    let isFormSubmit: Bool
    let knownSnapshot: Bool
    let staleHandle: Bool

    init(
        bundleID: String? = nil, role: String? = nil, label: String? = nil,
        isDocumentApp: Bool = false, documentHasText: Bool? = nil,
        isProtectedOSApp: Bool = false, isOwnPanel: Bool = false,
        isSecureField: Bool = false, isFormSubmit: Bool = false,
        knownSnapshot: Bool = false, staleHandle: Bool = false
    ) {
        self.bundleID = bundleID; self.role = role; self.label = label
        self.isDocumentApp = isDocumentApp; self.documentHasText = documentHasText
        self.isProtectedOSApp = isProtectedOSApp; self.isOwnPanel = isOwnPanel
        self.isSecureField = isSecureField; self.isFormSubmit = isFormSubmit
        self.knownSnapshot = knownSnapshot; self.staleHandle = staleHandle
    }
}

struct FastPathProtectedStep: Equatable {
    let index: Int
    let envelope: CommandEnvelope
    let digest: String
    let code: String
}

/// Content-free classification result (never contains args, typed text, or recipients).
struct FastPathClassification: Equatable {
    let effect: FastPathEffectClass
    let code: String
    let protectedSteps: [FastPathProtectedStep]
    let stepEffects: [Int: FastPathEffectClass]
    /// The batch itself (not only its steps) has a protected effect, such as writing a file.
    let batchNeedsGrant: Bool

    init(
        effect: FastPathEffectClass,
        code: String,
        protectedSteps: [FastPathProtectedStep] = [],
        stepEffects: [Int: FastPathEffectClass] = [:],
        batchNeedsGrant: Bool = false
    ) {
        self.batchNeedsGrant = batchNeedsGrant
        self.effect = effect
        self.code = code
        self.protectedSteps = protectedSteps
        self.stepEffects = stepEffects
    }

    var requiresGrant: Bool { effect == .protected }

    func summaryDictionary() -> [String: Any] {
        [
            "effect": effect.rawValue,
            "code": code,
            "requires_grant": requiresGrant,
            "protected_step_indices": protectedSteps.map(\.index),
        ]
    }
}

enum FastPathClassifier {
    private static let extraProtectedBundles: Set<String> = [
        "com.apple.systempreferences", "com.apple.systemsettings",
        "com.apple.keychainaccess", "com.apple.terminal", "com.googlecode.iterm2",
    ]
    static let editableTextRoles: Set<String> = [
        "AXTextField", "AXTextArea", "AXSearchField", "AXComboBox",
    ]
    private static let navKeys: Set<String> = [
        "left", "right", "up", "down", "arrowleft", "arrowright", "arrowup", "arrowdown", "tab", "escape",
    ]
    private static let safeShortcuts: Set<String> = ["n", "t", "l", "f"]

    static func isProtectedOSBundle(_ bundleID: String) -> Bool {
        let lower = bundleID.lowercased()
        if extraProtectedBundles.contains(lower) { return true }
        return FrontWindowGate.systemBundlePrefixes.contains { lower.hasPrefix($0.lowercased()) }
    }

    /// Verbs that require a resolved `(pid, windowID)` target for front-window and modal checks.
    static func requiresWindowTarget(_ verb: CommandVerb) -> Bool {
        switch verb {
        case .observe, .launchApp, .batch: return false
        default: return true
        }
    }

    /// Verbs whose classification depends on whether a pre-existing document holds text.
    static func checksDocumentState(_ verb: CommandVerb) -> Bool {
        switch verb {
        case .typeText, .setValue, .draw, .pressKey, .hotkey: return true
        default: return false
        }
    }

    static func usesPixelCoordinates(_ args: [String: JSONValue]) -> Bool {
        ["x", "y", "from_x", "from_y", "to_x", "to_y", "canvas"].contains { args[$0] != nil }
    }

    static func normalizedKeys(_ args: [String: JSONValue]) -> [String] {
        var raw: [String] = []
        if case .array(let list)? = args["keys"] {
            raw = list.compactMap { if case .string(let s) = $0 { return s }; return nil }
        } else {
            if case .array(let mods)? = args["modifiers"] {
                raw.append(contentsOf: mods.compactMap { if case .string(let s) = $0 { return s }; return nil })
            }
            if case .string(let key)? = args["key"] { raw.append(key) }
        }
        return raw.flatMap {
            $0.lowercased().replacingOccurrences(of: "command", with: "cmd").components(separatedBy: "+")
        }.filter { !$0.isEmpty }
    }

    static func classify(
        envelope: CommandEnvelope,
        status: FastPathEnvelopeStatus = .typed,
        targetEvidence: FastPathTargetEvidence? = nil,
        stepEvidence: [Int: FastPathTargetEvidence] = [:]
    ) -> FastPathClassification {
        switch status {
        case .unknownUntyped: return FastPathClassification(effect: .deny, code: "unknown_untyped")
        case .legacyUntyped: return FastPathClassification(effect: .deny, code: "legacy_untyped")
        case .typed: break
        }
        if envelope.verb == .batch {
            return classifyBatch(envelope: envelope, baseEvidence: targetEvidence, stepEvidence: stepEvidence)
        }
        let (effect, code) = classifySingle(envelope: envelope, evidence: targetEvidence)
        return FastPathClassification(effect: effect, code: code)
    }

    private static func classifyBatch(
        envelope: CommandEnvelope,
        baseEvidence: FastPathTargetEvidence?,
        stepEvidence: [Int: FastPathTargetEvidence]
    ) -> FastPathClassification {
        var writesFile = false
        if case .object(let observe)? = envelope.args["observe"] {
            writesFile = observe["screenshot_out_file"] != nil
        }
        guard let steps = envelope.expandedBatchSteps(), !steps.isEmpty else {
            return FastPathClassification(effect: .deny, code: "invalid_batch")
        }
        var protectedSteps: [FastPathProtectedStep] = []
        var stepEffects: [Int: FastPathEffectClass] = [:]
        var sawDraft = false
        for (index, step) in steps.enumerated() {
            let evidence: FastPathTargetEvidence?
            if let explicit = stepEvidence[index] {
                evidence = explicit
            } else if let base = baseEvidence,
                      step.target.pid == envelope.target.pid,
                      step.target.windowID == envelope.target.windowID {
                evidence = FastPathTargetEvidence(
                    bundleID: base.bundleID, isDocumentApp: base.isDocumentApp,
                    documentHasText: base.documentHasText, isProtectedOSApp: base.isProtectedOSApp,
                    isOwnPanel: base.isOwnPanel
                )
            } else {
                evidence = nil
            }
            let (effect, code) = classifySingle(envelope: step, evidence: evidence)
            stepEffects[index] = effect
            if effect == .deny {
                return FastPathClassification(effect: .deny, code: code, stepEffects: stepEffects)
            }
            if effect == .protected {
                guard let digest = step.canonicalDigest() else {
                    return FastPathClassification(effect: .deny, code: "digest_error", stepEffects: stepEffects)
                }
                protectedSteps.append(FastPathProtectedStep(index: index, envelope: step, digest: digest, code: code))
            } else if effect == .reversibleDraft {
                sawDraft = true
            }
        }
        if writesFile || !protectedSteps.isEmpty {
            return FastPathClassification(
                effect: .protected, code: protectedSteps.isEmpty ? "file_write" : "nested_protected_step",
                protectedSteps: protectedSteps, stepEffects: stepEffects, batchNeedsGrant: writesFile
            )
        }
        return FastPathClassification(
            effect: sawDraft ? .reversibleDraft : .read,
            code: sawDraft ? "allowed_draft" : "allowed_read",
            stepEffects: stepEffects
        )
    }

    private static func classifySingle(
        envelope: CommandEnvelope,
        evidence: FastPathTargetEvidence?
    ) -> (FastPathEffectClass, String) {
        let args = envelope.args
        let verb = envelope.verb
        if verb == .observe {
            return args["screenshot_out_file"] != nil ? (.protected, "file_write") : (.read, "allowed_read")
        }
        if envelope.target.kind == .screen
            || args["scope"] == .string("desktop")
            || args["coordinate_frame"] == .string("desktop") {
            return (.deny, "desktop_scope")
        }
        if envelope.branch == "grounding" {
            guard let ev = evidence, ev.knownSnapshot, !ev.staleHandle else {
                return (.deny, "stale_handle")
            }
        }
        if envelope.branch == "visual_crop" {
            guard let ev = evidence, !ev.staleHandle else {
                return (.deny, "stale_crop")
            }
        }
        guard let ev = evidence else { return (.protected, "missing_evidence") }
        if ev.isOwnPanel { return (.deny, "own_panel") }
        if ev.isSecureField || ev.role == "AXSecureTextField" { return (.deny, "password_field") }
        if ev.isProtectedOSApp
            || (ev.bundleID.map(isProtectedOSBundle) ?? false)
            || (envelope.target.bundleID.map(isProtectedOSBundle) ?? false) {
            return (.protected, "protected_os_surface")
        }
        if envelope.target.kind == .none { return (.protected, "missing_target") }
        if envelope.target.kind == .node && !ev.knownSnapshot { return (.protected, "unknown_token") }
        guard let localBundle = ev.bundleID, !localBundle.isEmpty else {
            return (.protected, "missing_app_identity")
        }
        if let claimed = envelope.target.bundleID, !claimed.isEmpty,
           claimed.lowercased() != localBundle.lowercased() {
            return (.protected, "bundle_mismatch")
        }

        switch verb {
        case .observe:
            return (.read, "allowed_read")
        case .bringToFront, .scroll:
            if verb == .scroll && envelope.branch == "instant" {
                guard let x = numericArg(args["x"]), let y = numericArg(args["y"]),
                      x.isFinite, y.isFinite else {
                    return (.deny, "untargeted_scroll")
                }
            }
            return (envelope.target.pid != nil && envelope.target.windowID != nil)
                ? (.reversibleDraft, "allowed_draft") : (.protected, "missing_target")
        case .launchApp:
            if args["url"] != nil || args["urls"] != nil { return (.protected, "external_url") }
            // A name next to a bundle ID could open a different app than the one checked.
            if args["name"] != nil { return (.protected, "missing_app_identity") }
            return args["bundle_id"] != nil ? (.reversibleDraft, "allowed_draft") : (.protected, "missing_app_identity")
        case .navigate:
            return (.protected, "navigation")
        case .invokeMenu:
            return (.protected, "menu_action")
        case .drag:
            return (.protected, "drag_action")
        case .draw:
            if ev.isDocumentApp && ev.documentHasText != false { return (.protected, "document_with_text") }
            return (envelope.target.pid != nil && envelope.target.windowID != nil)
                ? (.reversibleDraft, "allowed_draft") : (.protected, "missing_target")
        case .typeText:
            if args["submit"] == .bool(true) || args["press_enter"] == .bool(true) || ev.isFormSubmit {
                return (.protected, "form_submit")
            }
            if case .string(let text)? = args["text"], !ev.isDocumentApp,
               text.unicodeScalars.contains(where: { $0.value == 10 || $0.value == 13 }) {
                return (.protected, "embedded_return")
            }
            return classifyTextWrite(ev)
        case .setValue:
            return ev.isFormSubmit ? (.protected, "form_submit") : classifyTextWrite(ev)
        case .pressKey, .hotkey:
            let keys = normalizedKeys(args)
            if keys.count == 1 {
                if navKeys.contains(keys[0]) { return (.reversibleDraft, "allowed_draft") }
                if keys[0] == "return" || keys[0] == "enter" {
                    return (ev.isDocumentApp && ev.documentHasText == false && !ev.isFormSubmit)
                        ? (.reversibleDraft, "allowed_draft") : (.protected, "confirm_or_submit")
                }
            }
            if keys.count == 2 && keys[0] == "cmd" {
                if safeShortcuts.contains(keys[1]) { return (.reversibleDraft, "allowed_draft") }
                if keys[1] == "a" && ev.isDocumentApp && ev.documentHasText != false {
                    return (.protected, "document_with_text")
                }
            }
            if verb == .hotkey,
               InstantCommandBrowserAllowlist.contains(localBundle),
               InstantCommandBrowserAllowlist.isTabSwitchShortcut(keys: keys) {
                return (envelope.target.pid != nil && envelope.target.windowID != nil)
                    ? (.reversibleDraft, "allowed_draft") : (.protected, "missing_target")
            }
            return (.protected, "shortcut_action")
        case .click, .doubleClick, .rightClick:
            if verb == .rightClick { return (.protected, "context_menu") }
            if args["x"] != nil && args["y"] != nil { return (.protected, "pixel_target") }
            if ev.isFormSubmit { return (.protected, "form_submit") }
            guard let role = ev.role, !role.isEmpty,
                  let localLabel = ev.label, !localLabel.isEmpty else {
                return (.protected, "missing_evidence")
            }
            let localNames = [normalizedLabel(localLabel), quotedName(localLabel)]
            for field in ["name", "label"] {
                if case .string(let claimed)? = args[field], !claimed.isEmpty,
                   !localNames.contains(normalizedLabel(claimed)) {
                    return (.protected, "label_mismatch")
                }
            }
            let withoutCaps = localLabel.replacingOccurrences(
                of: #"(?i)\b(?:custom_actions|actions)\s*=\s*\[[^\]]*\]"#, with: "", options: .regularExpression
            )
            let expanded = withoutCaps.replacingOccurrences(
                of: #"([a-z])([A-Z])"#, with: "$1 $2", options: .regularExpression
            )
            let words = Set(LiveRequest.words(expanded))
            guard !words.isEmpty else { return (.protected, "missing_evidence") }
            return words.isDisjoint(with: SpeakingGate.riskyActionWords)
                ? (.reversibleDraft, "allowed_draft") : (.protected, "risky_action_label")
        case .batch:
            return (.deny, "nested_batch")
        }
    }

    private static func numericArg(_ value: JSONValue?) -> Double? {
        guard let value else { return nil }
        switch value {
        case .int(let i): return Double(i)
        case .double(let d): return d
        default: return nil
        }
    }

    /// The name in a tree row such as `"Next Page" [id=next]`.
    private static func quotedName(_ raw: String) -> String? {
        raw.range(of: #"^\s*"[^"]+""#, options: .regularExpression).map { normalizedLabel(String(raw[$0])) }
    }

    private static func normalizedLabel(_ raw: String) -> String {
        var s = raw.split(whereSeparator: { $0.isWhitespace }).joined(separator: " ")
        if s.count >= 2 && s.hasPrefix("\"") && s.hasSuffix("\"") {
            s = String(s.dropFirst().dropLast()).trimmingCharacters(in: .whitespacesAndNewlines)
        }
        return s.lowercased()
    }

    private static func classifyTextWrite(_ ev: FastPathTargetEvidence) -> (FastPathEffectClass, String) {
        if ev.isDocumentApp && ev.documentHasText != false { return (.protected, "document_with_text") }
        guard let role = ev.role, !role.isEmpty else { return (.protected, "missing_role") }
        return editableTextRoles.contains(role)
            ? (.reversibleDraft, "allowed_draft") : (.protected, "unclassified_role")
    }
}

// MARK: - Window & modal snapshot

struct FastPathWindowSnapshot: Equatable {
    let pid: pid_t
    let windowID: Int
    let frontmostPid: pid_t?
    let targetBounds: CGRect
    let coveringWindowIDs: Set<Int>

    static func capture(
        for target: CommandTarget,
        windows: [FrontWindowInfo],
        frontmostPid: pid_t?,
        selfPid: pid_t = getpid()
    ) -> FastPathWindowSnapshot? {
        guard let rawPid = target.pid, let rawWid = target.windowID else { return nil }
        let pid = pid_t(rawPid), wid = Int(rawWid)
        guard let index = windows.firstIndex(where: {
            $0.pid == pid && $0.windowID == wid && $0.layer == 0 && $0.isOnScreen
        }) else { return nil }
        let targetWindow = windows[index]
        var covering: Set<Int> = []
        for earlier in windows[..<index] {
            guard earlier.isOnScreen, earlier.windowID != wid, earlier.pid != selfPid else { continue }
            let sameAppOverlay = earlier.pid == pid && earlier.layer >= 0
            let crossAppModal = earlier.layer > 0 && earlier.bounds.intersects(targetWindow.bounds)
            if sameAppOverlay || crossAppModal { covering.insert(earlier.windowID) }
        }
        return FastPathWindowSnapshot(
            pid: pid, windowID: wid, frontmostPid: frontmostPid,
            targetBounds: targetWindow.bounds, coveringWindowIDs: covering
        )
    }

    func hasUnexpectedModalOrShift(comparedTo baseline: FastPathWindowSnapshot, checkBounds: Bool) -> String? {
        if frontmostPid != baseline.frontmostPid || pid != baseline.pid || windowID != baseline.windowID {
            return "window_changed"
        }
        if !coveringWindowIDs.isSubset(of: baseline.coveringWindowIDs) { return "unexpected_modal" }
        if checkBounds && targetBounds != baseline.targetBounds { return "stale_geometry" }
        return nil
    }
}

// MARK: - Approval display (validated envelope + local metadata only)

enum FastPathApprovalDisplay {
    static let maxDisplayLength = 500

    static func sanitize(_ raw: String) -> String {
        var scalars = String.UnicodeScalarView()
        for scalar in raw.unicodeScalars {
            let v = scalar.value
            if v < 0x20 || (v >= 0x7F && v <= 0x9F) { continue }
            if (0x202A...0x202E).contains(v) || (0x2066...0x2069).contains(v) || v == 0x200E || v == 0x200F { continue }
            scalars.append(scalar)
        }
        let cleaned = String(scalars).trimmingCharacters(in: .whitespacesAndNewlines)
        return cleaned.isEmpty ? "—" : String(cleaned.prefix(2000))
    }

    private static func formatValue(_ raw: String, limit: Int = maxDisplayLength) -> (text: String, truncated: Bool, fullBytes: Int) {
        let cleaned = sanitize(raw)
        let fullBytes = raw.utf8.count
        guard cleaned.count > limit else { return (cleaned, false, fullBytes) }
        return ("\(cleaned.prefix(limit))… [truncated, \(fullBytes) bytes]", true, fullBytes)
    }

    private static func stringifyJSON(_ value: JSONValue) -> String {
        switch value {
        case .string(let s): return s
        case .int(let i): return "\(i)"
        case .double(let d): return "\(d)"
        case .bool(let b): return b ? "true" : "false"
        case .null: return "null"
        case .array(let a): return "[\(a.map(stringifyJSON).joined(separator: ", "))]"
        case .object(let d): return "{\(d.count) fields}"
        }
    }

    static func build(
        envelope: CommandEnvelope,
        evidence: FastPathTargetEvidence?,
        protectedStep: FastPathProtectedStep? = nil,
        stepEvidence: FastPathTargetEvidence? = nil,
        account: String = "local",
        policyRevision: Int = 1
    ) -> [String: Any] {
        var resolved: [String: Any] = [
            "verb": envelope.verb.rawValue,
            "target_kind": envelope.target.kind.rawValue,
            "args_sha256": FastPathCanonical.argsDigest(envelope.args) ?? "",
            "envelope_sha256": envelope.canonicalDigest() ?? "",
            "generation": envelope.generation,
            "revision": envelope.revision,
        ]
        if let label = evidence?.label, !label.isEmpty {
            resolved["local_label"] = sanitize(label)
        }
        var recipient: Any = NSNull()
        switch envelope.verb {
        case .typeText:
            if case .string(let text)? = envelope.args["text"] {
                let shown = formatValue(text)
                resolved["text"] = shown.text
                resolved["text_bytes"] = shown.fullBytes
                if shown.truncated { resolved["text_truncated"] = true }
            }
            if case .bool(let b)? = envelope.args["submit"] { resolved["submit"] = b }
            if case .bool(let b)? = envelope.args["press_enter"] { resolved["press_enter"] = b }
        case .setValue:
            if let value = envelope.args["value"] {
                let raw = stringifyJSON(value)
                let shown = formatValue(raw)
                resolved["value"] = shown.text
                resolved["value_bytes"] = shown.fullBytes
                if shown.truncated { resolved["value_truncated"] = true }
            }
        case .pressKey, .hotkey:
            resolved["keys"] = FastPathClassifier.normalizedKeys(envelope.args).map(sanitize)
        case .navigate:
            if case .string(let url)? = envelope.args["url"] {
                let shown = formatValue(url)
                recipient = shown.text
                resolved["url"] = shown.text
                resolved["url_bytes"] = shown.fullBytes
                if shown.truncated { resolved["url_truncated"] = true }
            }
        case .launchApp:
            var urls: [String] = []
            if case .string(let single)? = envelope.args["url"] { urls.append(formatValue(single).text) }
            if case .array(let many)? = envelope.args["urls"] {
                for item in many { if case .string(let s) = item { urls.append(formatValue(s).text) } }
            }
            if !urls.isEmpty {
                resolved["urls"] = urls
                recipient = urls.joined(separator: ", ")
            }
            if case .string(let bid)? = envelope.args["bundle_id"] { resolved["bundle_id"] = sanitize(bid) }
        case .invokeMenu:
            if case .array(let path)? = envelope.args["path"] {
                let parts = path.compactMap { if case .string(let s) = $0 { return sanitize(s) }; return nil }
                resolved["menu_path"] = parts
                resolved["menu_depth"] = parts.count
            }
        case .click, .doubleClick, .rightClick:
            if let x = envelope.args["x"] { resolved["x"] = FastPathCanonical.foundationObject(x) }
            if let y = envelope.args["y"] { resolved["y"] = FastPathCanonical.foundationObject(y) }
        case .drag:
            for k in ["from_x", "from_y", "to_x", "to_y"] {
                if let v = envelope.args[k] { resolved[k] = FastPathCanonical.foundationObject(v) }
            }
        case .batch:
            if case .array(let steps)? = envelope.args["steps"] { resolved["step_count"] = steps.count }
            if let step = protectedStep {
                resolved["protected_step_index"] = step.index
                resolved["protected_step_verb"] = step.envelope.verb.rawValue
                resolved["protected_step_code"] = step.code
                resolved["protected_step_digest"] = step.digest
                resolved["protected_step"] = build(
                    envelope: step.envelope, evidence: stepEvidence,
                    account: account, policyRevision: policyRevision
                )
            }
        default:
            break
        }
        return [
            "operation": sanitize("\(envelope.verb.rawValue):\(envelope.target.kind.rawValue)"),
            "account": sanitize(account),
            "recipient": recipient,
            "target": sanitize(targetSummary(envelope.target, evidence: evidence)),
            "diff": NSNull(),
            "amount": NSNull(),
            "resolved_values": resolved,
            "resource_version": envelope.revision,
            "policy_revision": policyRevision,
            "task_id": sanitize(envelope.request),
            "epoch": envelope.generation,
        ]
    }

    /// Strictly content-free summary for logs: never emits args, typed text, URLs, or recipients.
    static func logSummary(envelope: CommandEnvelope) -> [String: Any] {
        var summary = envelope.summaryDictionary()
        summary["envelope_sha256"] = envelope.canonicalDigest() ?? ""
        return summary
    }

    private static func targetSummary(_ target: CommandTarget, evidence: FastPathTargetEvidence?) -> String {
        var parts: [String] = []
        if let bid = evidence?.bundleID ?? target.bundleID { parts.append(bid) }
        if let pid = target.pid { parts.append("pid=\(pid)") }
        if let wid = target.windowID { parts.append("window=\(wid)") }
        if let role = evidence?.role { parts.append("role=\(role)") }
        if let label = evidence?.label, !label.isEmpty { parts.append("label=\(label)") }
        if let token = target.elementToken { parts.append("token=\(token)") }
        if let tab = target.tabID { parts.append("tab=\(tab)") }
        return parts.isEmpty ? target.kind.rawValue : parts.joined(separator: " ")
    }
}

// MARK: - PanelClickGate bridge

enum FastPathPanelBridge {
    static func toolAndArguments(
        for envelope: CommandEnvelope,
        resolvedTarget: CommandTarget? = nil,
        resolvedStepTargets: [Int: CommandTarget] = [:]
    ) -> (tool: String, arguments: [String: Any])? {
        if envelope.verb == .batch {
            guard let steps = envelope.expandedBatchSteps() else { return nil }
            let encoded: [[String: Any]] = steps.enumerated().map { index, step in
                ["tool": step.verb.rawValue, "args": stepArguments(for: step, resolved: resolvedStepTargets[index])]
            }
            return ("run_steps", ["steps": encoded])
        }
        return (envelope.verb.rawValue, stepArguments(for: envelope, resolved: resolvedTarget))
    }

    private static func stepArguments(for envelope: CommandEnvelope, resolved: CommandTarget?) -> [String: Any] {
        var args = envelope.args.mapValues(FastPathCanonical.foundationObject)
        let target = resolved ?? envelope.target
        if args["pid"] == nil, let pid = target.pid { args["pid"] = Int(pid) }
        if args["window_id"] == nil, let wid = target.windowID { args["window_id"] = Int(wid) }
        if args["element_token"] == nil, let tok = target.elementToken { args["element_token"] = tok }
        return args
    }
}

// MARK: - Single-use grants

final class FastPathGrant {
    let grantID: String
    let envelopeDigest: String
    let expiresAt: TimeInterval

    fileprivate init(grantID: String, envelopeDigest: String, expiresAt: TimeInterval) {
        self.grantID = grantID; self.envelopeDigest = envelopeDigest; self.expiresAt = expiresAt
    }
}

/// Thread-safe store: `consume` always removes the grant before validating any field.
final class FastPathGrantStore {
    static let defaultTTL: TimeInterval = 0.25

    private struct Record {
        let verb: CommandVerb
        let argsDigest: String
        let target: CommandTarget
        let envelopeDigest: String
        let generation: Int64
        let revision: Int64
        let stopEpoch: Int64
        let expiresAt: TimeInterval
        let windowSnapshot: FastPathWindowSnapshot?
        var revoked: Bool = false
    }

    private let lock = NSLock()
    private var liveGrants: [ObjectIdentifier: Record] = [:]
    private var currentStopEpoch: Int64 = 0
    private let capacity = 64
    var onRevoke: (() -> Void)?

    var stopEpoch: Int64 { lock.lock(); defer { lock.unlock() }; return currentStopEpoch }
    var count: Int { lock.lock(); defer { lock.unlock() }; return liveGrants.count }

    func issue(
        for envelope: CommandEnvelope,
        status: FastPathEnvelopeStatus = .typed,
        generation: Int64,
        revision: Int64,
        expectedStopEpoch: Int64,
        stopped: Bool,
        windowSnapshot: FastPathWindowSnapshot?,
        now: TimeInterval,
        ttl: TimeInterval = defaultTTL
    ) -> FastPathGrant? {
        guard status == .typed, !stopped, ttl > 0,
              envelope.generation == generation, envelope.revision == revision,
              let envDigest = envelope.canonicalDigest(),
              let argsDigest = FastPathCanonical.argsDigest(envelope.args) else { return nil }
        let needsSnapshot = FastPathClassifier.requiresWindowTarget(envelope.verb)
            || envelope.target.pid != nil || envelope.target.windowID != nil
        if needsSnapshot && windowSnapshot == nil { return nil }

        lock.lock()
        defer { lock.unlock() }
        guard currentStopEpoch == expectedStopEpoch else { return nil }
        if liveGrants.count >= capacity,
           let oldest = liveGrants.min(by: { $0.value.expiresAt < $1.value.expiresAt })?.key {
            liveGrants.removeValue(forKey: oldest)
        }
        let expiresAt = now + ttl
        let grant = FastPathGrant(grantID: UUID().uuidString.lowercased(), envelopeDigest: envDigest, expiresAt: expiresAt)
        liveGrants[ObjectIdentifier(grant)] = Record(
            verb: envelope.verb, argsDigest: argsDigest, target: envelope.target,
            envelopeDigest: envDigest, generation: generation, revision: revision,
            stopEpoch: currentStopEpoch, expiresAt: expiresAt, windowSnapshot: windowSnapshot
        )
        return grant
    }

    /// Atomically removes `grant` FIRST, then validates every binding, expiry, and Stop state.
    func consume(
        grant: FastPathGrant,
        for envelope: CommandEnvelope,
        generation: Int64,
        revision: Int64,
        stopped: Bool,
        now: TimeInterval
    ) -> Result<FastPathWindowSnapshot?, FastPathDeny> {
        let key = ObjectIdentifier(grant)
        lock.lock()
        let record = liveGrants.removeValue(forKey: key)
        let activeEpoch = currentStopEpoch
        lock.unlock()

        guard let record else {
            return .failure(FastPathDeny(code: "grant_reused", reason: "Authorization was already used or revoked."))
        }
        if record.revoked || stopped || record.stopEpoch != activeEpoch {
            return .failure(FastPathDeny(code: "stopped", reason: "Stopped."))
        }
        guard now <= record.expiresAt else {
            return .failure(FastPathDeny(code: "grant_expired", reason: "Authorization expired before dispatch."))
        }
        guard record.generation == generation && record.generation == envelope.generation else {
            return .failure(FastPathDeny(code: "generation_mismatch", reason: "Authorization generation no longer matches."))
        }
        guard record.revision == revision && record.revision == envelope.revision else {
            return .failure(FastPathDeny(code: "revision_mismatch", reason: "Target revision changed after authorization."))
        }
        guard record.verb == envelope.verb else {
            return .failure(FastPathDeny(code: "verb_mismatch", reason: "Action verb changed after authorization."))
        }
        guard record.target == envelope.target else {
            return .failure(FastPathDeny(code: "target_mismatch", reason: "Action target changed after authorization."))
        }
        guard let argsDigest = FastPathCanonical.argsDigest(envelope.args), record.argsDigest == argsDigest else {
            return .failure(FastPathDeny(code: "args_mismatch", reason: "Action arguments changed after authorization."))
        }
        guard let envDigest = envelope.canonicalDigest(), record.envelopeDigest == envDigest else {
            return .failure(FastPathDeny(code: "digest_mismatch", reason: "Action envelope digest changed after authorization."))
        }
        return .success(record.windowSnapshot)
    }

    func discard(_ grant: FastPathGrant) {
        lock.lock()
        liveGrants.removeValue(forKey: ObjectIdentifier(grant))
        lock.unlock()
    }

    func revokeAll() {
        lock.lock()
        currentStopEpoch += 1
        for key in Array(liveGrants.keys) { liveGrants[key]?.revoked = true }
        liveGrants.removeAll()
        let callback = onRevoke
        lock.unlock()
        callback?()
    }
}

struct FastPathDeny: Error, Equatable {
    let code: String
    let reason: String
}

/// Strictly content-free dispatch outcome (never emits args, typed text, or recipients).
enum FastPathDispatchResult: Equatable {
    case dispatched(envelopeDigest: String, effect: FastPathEffectClass)
    case denied(code: String, reason: String)

    func summaryDictionary() -> [String: Any] {
        switch self {
        case .dispatched(let digest, let effect):
            return ["ok": true, "envelope_sha256": digest, "effect": effect.rawValue]
        case .denied(let code, let reason):
            return ["ok": false, "code": code, "reason": reason]
        }
    }
}

/// Driver reply distinguishing acknowledgement, explicit pre-apply rejection,
/// and no reply (timeout, disconnect, crash, lost reply).
enum FastPathDriverOutcome: Equatable {
    case acknowledged
    case rejected(code: String)
    case noReply(code: String)
}

/// Strictly content-free dispatch outcome preserving denied vs rejected vs noReply vs acknowledged.
enum FastPathDispatchOutcome: Equatable {
    case acknowledged(envelopeDigest: String, effect: FastPathEffectClass)
    case denied(code: String, reason: String)
    case rejected(code: String, reason: String, effect: FastPathEffectClass)
    case noReply(code: String, effect: FastPathEffectClass)

    func summaryDictionary() -> [String: Any] {
        switch self {
        case .acknowledged(let digest, let effect):
            return ["ok": true, "status": "acknowledged", "envelope_sha256": digest, "effect": effect.rawValue]
        case .denied(let code, let reason):
            return ["ok": false, "status": "denied", "code": code, "reason": reason]
        case .rejected(let code, let reason, let effect):
            return ["ok": false, "status": "rejected", "code": code, "reason": reason, "effect": effect.rawValue]
        case .noReply(let code, let effect):
            return ["ok": false, "status": "no_reply", "code": code, "effect": effect.rawValue]
        }
    }
}

// MARK: - Single main-thread choke point

/// Sole choke point for typed fast-path commands.
/// Production callers go through `PromptAgent.makeFastPathDispatcher`, which
/// resolves evidence from live gates (callers cannot supply evidence).
/// CU-10 will be its first production caller.
final class FastPathDispatcher {
    typealias DriverDispatch = (CommandEnvelope) -> Bool
    typealias OutcomeDriverDispatch = (CommandEnvelope) -> FastPathDriverOutcome
    typealias OutcomeAsyncDriverDispatch = (CommandEnvelope, @escaping (FastPathDriverOutcome) -> Void) -> Void
    typealias TargetResolver = (CommandTarget) -> CommandTarget?
    typealias EvidenceResolver = (CommandEnvelope) -> FastPathTargetEvidence?

    private struct AuthorizedDispatch {
        let envelopeDigest: String
        let classification: FastPathClassification
        let issuedDrawPermit: Bool
        let panelKey: String
    }

    private let stopState: () -> Bool
    private let isPaused: () -> Bool
    private let isSpeaking: () -> Bool
    private let currentGeneration: () -> Int64
    private let currentRevision: (CommandTarget) -> Int64
    private let nowUptime: () -> TimeInterval
    private let targetResolver: TargetResolver
    private let evidenceResolver: EvidenceResolver
    private let frontWindowCheck: (CommandTarget) -> Bool
    private let windowSnapshot: (CommandTarget) -> FastPathWindowSnapshot?
    private let grantStore: FastPathGrantStore
    private let drawPermits: DrawPermitStore?
    private let drawPermitOwner: String?
    private let drawPermitIncludeUnowned: Bool
    private let panelReserve: ((CommandEnvelope, CommandTarget?, [Int: CommandTarget], String) -> Void)?
    private let panelRelease: ((String) -> Void)?
    private let leaseCheck: ((CommandEnvelope, CommandTarget?, [Int: CommandTarget]) -> FastPathDeny?)?
    private let dispatchDriverOutcome: OutcomeDriverDispatch
    private let dispatchDriverOutcomeAsync: OutcomeAsyncDriverDispatch?

    init(
        stopState: @escaping () -> Bool,
        isPaused: @escaping () -> Bool = { false },
        isSpeaking: @escaping () -> Bool = { false },
        currentGeneration: @escaping () -> Int64,
        currentRevision: @escaping (CommandTarget) -> Int64,
        nowUptime: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime },
        targetResolver: @escaping TargetResolver = { target in
            guard target.pid != nil && target.windowID != nil else { return nil }
            return target
        },
        evidenceResolver: @escaping EvidenceResolver = { _ in nil },
        frontWindowCheck: @escaping (CommandTarget) -> Bool,
        windowSnapshot: @escaping (CommandTarget) -> FastPathWindowSnapshot?,
        grantStore: FastPathGrantStore,
        drawPermits: DrawPermitStore? = nil,
        drawPermitOwner: String? = nil,
        drawPermitIncludeUnowned: Bool = true,
        panelReserve: ((CommandEnvelope, CommandTarget?, [Int: CommandTarget], String) -> Void)? = nil,
        panelRelease: ((String) -> Void)? = nil,
        leaseCheck: ((CommandEnvelope, CommandTarget?, [Int: CommandTarget]) -> FastPathDeny?)? = nil,
        dispatchDriverOutcome: @escaping OutcomeDriverDispatch,
        dispatchDriverOutcomeAsync: OutcomeAsyncDriverDispatch? = nil
    ) {
        self.stopState = stopState; self.isPaused = isPaused; self.isSpeaking = isSpeaking
        self.currentGeneration = currentGeneration; self.currentRevision = currentRevision
        self.nowUptime = nowUptime; self.targetResolver = targetResolver
        self.evidenceResolver = evidenceResolver; self.frontWindowCheck = frontWindowCheck
        self.windowSnapshot = windowSnapshot; self.grantStore = grantStore
        self.drawPermits = drawPermits; self.drawPermitOwner = drawPermitOwner
        self.drawPermitIncludeUnowned = drawPermitIncludeUnowned
        self.panelReserve = panelReserve
        self.panelRelease = panelRelease; self.leaseCheck = leaseCheck
        self.dispatchDriverOutcome = dispatchDriverOutcome
        self.dispatchDriverOutcomeAsync = dispatchDriverOutcomeAsync
    }

    private func revokeIssuedDrawPermits(_ store: DrawPermitStore?) {
        if let owner = drawPermitOwner {
            store?.removeAll(owner: owner, includeUnowned: drawPermitIncludeUnowned)
        } else {
            store?.removeAll()
        }
    }

    func discardGrant(_ grant: FastPathGrant?) {
        if let grant { grantStore.discard(grant) }
    }

    func dispatch(
        envelope: CommandEnvelope,
        status: FastPathEnvelopeStatus = .typed,
        grant: FastPathGrant? = nil,
        stepGrants: [Int: FastPathGrant] = [:],
        startedAt: TimeInterval? = nil,
        deadlineAt: TimeInterval? = nil
    ) -> FastPathDispatchResult {
        switch dispatchWithOutcome(
            envelope: envelope, status: status, grant: grant, stepGrants: stepGrants,
            startedAt: startedAt, deadlineAt: deadlineAt
        ) {
        case .acknowledged(let digest, let effect):
            return .dispatched(envelopeDigest: digest, effect: effect)
        case .denied(let code, let reason):
            return .denied(code: code, reason: reason)
        case .rejected(let code, let reason, _):
            return .denied(code: code, reason: reason)
        case .noReply(let code, _):
            return .denied(code: code, reason: "Driver returned no reply.")
        }
    }

    private func verifyWindowState(
        for envelope: CommandEnvelope,
        resolvedTarget: CommandTarget?,
        baseline: FastPathWindowSnapshot?
    ) -> FastPathDispatchResult? {
        guard FastPathClassifier.requiresWindowTarget(envelope.verb) else { return nil }
        guard let target = resolvedTarget ?? targetResolver(envelope.target) else {
            return .denied(code: "missing_target", reason: "Target window could not be resolved.")
        }
        if envelope.verb != .bringToFront && !frontWindowCheck(target) {
            return .denied(code: "window_changed", reason: "Target window changed after authorization.")
        }
        guard let baseline else {
            return .denied(code: "missing_window_snapshot", reason: "Window snapshot is required for authorization.")
        }
        guard let current = windowSnapshot(target) else {
            return .denied(code: "window_changed", reason: "Target window is no longer visible.")
        }
        let checkBounds = FastPathClassifier.usesPixelCoordinates(envelope.args)
        if let code = current.hasUnexpectedModalOrShift(comparedTo: baseline, checkBounds: checkBounds) {
            return .denied(code: code, reason: "Window state or modal changed after authorization.")
        }
        return nil
    }

    /// Dispatches through the exact same CU-08 checks and single-use grant
    /// consumption as `dispatch`, while keeping denied (never called), rejected
    /// (driver explicitly refused), noReply (lost/timeout), and acknowledged distinct.
    func dispatchWithOutcome(
        envelope: CommandEnvelope,
        status: FastPathEnvelopeStatus = .typed,
        grant: FastPathGrant? = nil,
        stepGrants: [Int: FastPathGrant] = [:],
        startedAt: TimeInterval? = nil,
        deadlineAt: TimeInterval? = nil
    ) -> FastPathDispatchOutcome {
        switch authorize(
            envelope: envelope, status: status, grant: grant, stepGrants: stepGrants,
            startedAt: startedAt, deadlineAt: deadlineAt
        ) {
        case .denied(let code, let reason):
            return .denied(code: code, reason: reason)
        case .authorized(let auth):
            defer { panelRelease?(auth.panelKey) }
            switch dispatchDriverOutcome(envelope) {
            case .acknowledged:
                return .acknowledged(
                    envelopeDigest: auth.envelopeDigest,
                    effect: auth.classification.effect
                )
            case .rejected(let code):
                if auth.issuedDrawPermit { revokeIssuedDrawPermits(drawPermits) }
                return .rejected(
                    code: code,
                    reason: "Driver rejected command before applying.",
                    effect: auth.classification.effect
                )
            case .noReply(let code):
                if auth.issuedDrawPermit { revokeIssuedDrawPermits(drawPermits) }
                return .noReply(
                    code: code,
                    effect: auth.classification.effect
                )
            }
        }
    }

    private enum AuthorizationOutcome {
        case authorized(AuthorizedDispatch)
        case denied(code: String, reason: String)
    }

    private func authorize(
        envelope: CommandEnvelope,
        status: FastPathEnvelopeStatus,
        grant: FastPathGrant?,
        stepGrants: [Int: FastPathGrant],
        startedAt: TimeInterval?,
        deadlineAt: TimeInterval?
    ) -> AuthorizationOutcome {
        func deny(_ r: FastPathDispatchResult) -> AuthorizationOutcome {
            if case .denied(let code, let reason) = r { return .denied(code: code, reason: reason) }
            return .denied(code: "denied", reason: "Action was denied before dispatch.")
        }
        func discardSupplied() {
            if let grant { grantStore.discard(grant) }
            for g in stepGrants.values { grantStore.discard(g) }
        }
        guard Thread.isMainThread else {
            return .denied(code: "not_main_thread", reason: "Fast-path dispatch must run on the main thread.")
        }
        guard status == .typed else {
            discardSupplied()
            return .denied(code: status.rawValue, reason: "Untyped commands are not allowed on the fast path.")
        }
        guard let envelopeDigest = envelope.canonicalDigest() else {
            discardSupplied()
            return .denied(code: "digest_error", reason: "Could not compute canonical envelope digest.")
        }
        let now = nowUptime()
        let effectiveDeadline = min(deadlineAt ?? .infinity, (startedAt ?? now) + Double(envelope.deadlineMs) / 1000.0)

        func checkLiveState(discardOnFailure: Bool) -> (Int64, FastPathDispatchResult?) {
            if stopState() {
                grantStore.revokeAll()
                return (0, .denied(code: "stopped", reason: "Stopped."))
            }
            if isPaused() {
                grantStore.revokeAll()
                return (0, .denied(code: "paused", reason: "DeskAgent is paused by the owner."))
            }
            let currentGen = currentGeneration()
            if envelope.generation != currentGen {
                if discardOnFailure { discardSupplied() }
                return (currentGen, .denied(code: "stale_generation", reason: "Command generation is stale."))
            }
            if nowUptime() > effectiveDeadline {
                if discardOnFailure { discardSupplied() }
                return (currentGen, .denied(code: "deadline_expired", reason: "Command deadline expired before dispatch."))
            }
            return (currentGen, nil)
        }
        let (gen, initialDeny) = checkLiveState(discardOnFailure: true)
        if let initialDeny { return deny(initialDeny) }

        // Resolve batch steps strictly before classification so no invalid step is dropped.
        var expandedSteps: [CommandEnvelope] = []
        if envelope.verb == .batch {
            guard let steps = envelope.expandedBatchSteps(), !steps.isEmpty else {
                discardSupplied()
                return .denied(code: "invalid_batch", reason: "Batch contains an invalid step.")
            }
            expandedSteps = steps
        }

        // Resolve live evidence from gates (note: DocumentGuard.probe runs here, before grant
        // consumption and the final check-to-dispatch step).
        let outerEvidence = evidenceResolver(envelope)
        var resolvedStepEvidence: [Int: FastPathTargetEvidence] = [:]
        if envelope.verb == .batch {
            for (index, step) in expandedSteps.enumerated() {
                if let ev = evidenceResolver(step) { resolvedStepEvidence[index] = ev }
            }
        }
        let classification = FastPathClassifier.classify(
            envelope: envelope, status: status,
            targetEvidence: outerEvidence, stepEvidence: resolvedStepEvidence
        )
        if classification.effect == .deny {
            discardSupplied()
            return .denied(code: classification.code, reason: "Action was denied by local policy.")
        }

        // Re-check mutable state after evidence resolution (in case DocumentGuard.probe waited).
        if let postProbeDeny = checkLiveState(discardOnFailure: true).1 { return deny(postProbeDeny) }
        if classification.effect != .read && isSpeaking() {
            discardSupplied()
            return .denied(code: "speaking", reason: "The owner is still speaking.")
        }

        // Resolve target window(s) and check revision + front-window state.
        let resolvedOuter = targetResolver(envelope.target)
        let outerRevTarget = resolvedOuter ?? envelope.target
        let outerRev = currentRevision(outerRevTarget)
        if envelope.revision != outerRev {
            discardSupplied()
            return .denied(code: "stale_revision", reason: "Target revision is stale.")
        }
        var resolvedStepTargets: [Int: CommandTarget] = [:]
        if envelope.verb == .batch {
            for (index, step) in expandedSteps.enumerated() {
                let stepEffect = classification.stepEffects[index] ?? .protected
                guard stepEffect != .read, FastPathClassifier.requiresWindowTarget(step.verb) else { continue }
                guard let resolved = targetResolver(step.target) else {
                    discardSupplied()
                    return .denied(code: "missing_target", reason: "Batch step target window could not be resolved.")
                }
                resolvedStepTargets[index] = resolved
                if step.revision != currentRevision(resolved) {
                    discardSupplied()
                    return .denied(code: "stale_revision", reason: "Batch step target revision is stale.")
                }
                if step.verb != .bringToFront && !frontWindowCheck(resolved) {
                    discardSupplied()
                    return .denied(code: "not_front", reason: "Batch step target window is not in front.")
                }
            }
        } else if classification.effect != .read && FastPathClassifier.requiresWindowTarget(envelope.verb) {
            guard let resolvedOuter else {
                discardSupplied()
                return .denied(code: "missing_target", reason: "Target window could not be resolved.")
            }
            if envelope.verb != .bringToFront && !frontWindowCheck(resolvedOuter) {
                discardSupplied()
                return .denied(code: "not_front", reason: "Target window is not in front.")
            }
        }

        // Consume and validate EVERY supplied grant (even if classification is draft/read).
        if envelope.verb == .batch {
            let protectedIndices = Set(classification.protectedSteps.map(\.index))
            if stepGrants.keys.contains(where: { !protectedIndices.contains($0) }) {
                discardSupplied()
                return .denied(code: "unexpected_step_grant", reason: "Grant supplied for a non-protected batch step.")
            }
            if classification.batchNeedsGrant && grant == nil {
                discardSupplied()
                return .denied(code: "approval_required", reason: "Fresh single-use authorization is required.")
            }
            if let grant {
                if case .failure(let deny) = grantStore.consume(
                    grant: grant, for: envelope, generation: gen,
                    revision: outerRev, stopped: stopState(), now: nowUptime()
                ) {
                    for g in stepGrants.values { grantStore.discard(g) }
                    return .denied(code: deny.code, reason: deny.reason)
                }
            }
            for step in classification.protectedSteps where stepGrants[step.index] == nil {
                for g in stepGrants.values { grantStore.discard(g) }
                return .denied(code: "missing_step_grant", reason: "A protected step inside the batch requires its own authorization.")
            }
            for step in classification.protectedSteps {
                guard let stepGrant = stepGrants[step.index] else {
                    return .denied(code: "missing_step_grant", reason: "A protected step inside the batch requires its own authorization.")
                }
                let stepTarget = resolvedStepTargets[step.index] ?? targetResolver(step.envelope.target) ?? step.envelope.target
                let stepRev = currentRevision(stepTarget)
                switch grantStore.consume(
                    grant: stepGrant, for: step.envelope, generation: gen,
                    revision: stepRev, stopped: stopState(), now: nowUptime()
                ) {
                case .failure(let deny):
                    for g in stepGrants.values { grantStore.discard(g) }
                    return .denied(code: deny.code, reason: deny.reason)
                case .success(let baseline):
                    if let denied = verifyWindowState(for: step.envelope, resolvedTarget: resolvedStepTargets[step.index], baseline: baseline) {
                        for g in stepGrants.values { grantStore.discard(g) }
                        return deny(denied)
                    }
                }
            }
        } else {
            if !stepGrants.isEmpty {
                discardSupplied()
                return .denied(code: "unexpected_step_grant", reason: "Step grants are only valid for batches.")
            }
            if classification.requiresGrant && grant == nil {
                return .denied(code: "approval_required", reason: "Fresh single-use authorization is required.")
            }
            if let grant {
                switch grantStore.consume(
                    grant: grant, for: envelope, generation: gen,
                    revision: outerRev, stopped: stopState(), now: nowUptime()
                ) {
                case .failure(let deny):
                    return .denied(code: deny.code, reason: deny.reason)
                case .success(let baseline):
                    if let denied = verifyWindowState(for: envelope, resolvedTarget: resolvedOuter, baseline: baseline) {
                        return deny(denied)
                    }
                }
            }
        }

        // Final uninterrupted re-check immediately before driver dispatch.
        if let finalDeny = checkLiveState(discardOnFailure: false).1 { return deny(finalDeny) }
        if envelope.revision != currentRevision(outerRevTarget) {
            return .denied(code: "stale_revision", reason: "Target revision changed before dispatch.")
        }
        if envelope.verb == .batch {
            for (index, target) in resolvedStepTargets {
                if expandedSteps[index].revision != currentRevision(target) {
                    return .denied(code: "stale_revision", reason: "Batch step target revision changed before dispatch.")
                }
                if expandedSteps[index].verb != .bringToFront && !frontWindowCheck(target) {
                    return .denied(code: "not_front", reason: "Batch step target window changed before dispatch.")
                }
            }
        } else if classification.effect != .read && envelope.verb != .bringToFront,
                  let resolvedOuter, !frontWindowCheck(resolvedOuter) {
            return .denied(code: "not_front", reason: "Target window changed before dispatch.")
        }
        if let lastDeny = checkLiveState(discardOnFailure: false).1 { return deny(lastDeny) }
        if let leaseDeny = leaseCheck?(envelope, resolvedOuter, resolvedStepTargets) {
            return .denied(code: leaseDeny.code, reason: leaseDeny.reason)
        }

        var issuedDrawPermit = false
        if envelope.verb == .draw, let drawPermits {
            var drawArgs = envelope.args.mapValues(FastPathCanonical.foundationObject)
            let drawTarget = resolvedOuter ?? envelope.target
            if drawArgs["pid"] == nil, let pid = drawTarget.pid { drawArgs["pid"] = Int(pid) }
            if drawArgs["window_id"] == nil, let wid = drawTarget.windowID { drawArgs["window_id"] = Int(wid) }
            guard let permit = DrawPermit.from(arguments: drawArgs) else {
                return .denied(code: "invalid_draw_permit", reason: "Draw target geometry is invalid.")
            }
            if let owner = drawPermitOwner {
                drawPermits.issue(permit, owner: owner)
            } else {
                drawPermits.issue(permit)
            }
            issuedDrawPermit = true
        }

        let panelKey = "fastpath:\(UUID().uuidString.lowercased())"
        panelReserve?(envelope, resolvedOuter, resolvedStepTargets, panelKey)
        return .authorized(AuthorizedDispatch(
            envelopeDigest: envelopeDigest,
            classification: classification,
            issuedDrawPermit: issuedDrawPermit,
            panelKey: panelKey
        ))
    }

    /// Asynchronous CU-08 dispatch: runs `authorize` and immediately invokes
    /// the driver write closure in the same main-thread turn with no hop or wait,
    /// holding `panelRelease` until the reply callback fires.
    func dispatchWithOutcomeAsync(
        envelope: CommandEnvelope,
        status: FastPathEnvelopeStatus = .typed,
        grant: FastPathGrant? = nil,
        stepGrants: [Int: FastPathGrant] = [:],
        startedAt: TimeInterval? = nil,
        deadlineAt: TimeInterval? = nil,
        completion: @escaping (FastPathDispatchOutcome) -> Void
    ) {
        switch authorize(
            envelope: envelope, status: status, grant: grant, stepGrants: stepGrants,
            startedAt: startedAt, deadlineAt: deadlineAt
        ) {
        case .denied(let code, let reason):
            completion(.denied(code: code, reason: reason))
        case .authorized(let auth):
            let releasePanel = panelRelease
            let permits = drawPermits
            let permitOwner = drawPermitOwner
            let includeUnowned = drawPermitIncludeUnowned
            var completed = false
            let finish: (FastPathDriverOutcome) -> Void = { driverOutcome in
                guard !completed else { return }
                completed = true
                defer { releasePanel?(auth.panelKey) }
                switch driverOutcome {
                case .acknowledged:
                    completion(.acknowledged(
                        envelopeDigest: auth.envelopeDigest,
                        effect: auth.classification.effect
                    ))
                case .rejected(let code):
                    if auth.issuedDrawPermit {
                        if let permitOwner {
                            permits?.removeAll(owner: permitOwner, includeUnowned: includeUnowned)
                        } else {
                            permits?.removeAll()
                        }
                    }
                    completion(.rejected(
                        code: code,
                        reason: "Driver rejected command before applying.",
                        effect: auth.classification.effect
                    ))
                case .noReply(let code):
                    if auth.issuedDrawPermit {
                        if let permitOwner {
                            permits?.removeAll(owner: permitOwner, includeUnowned: includeUnowned)
                        } else {
                            permits?.removeAll()
                        }
                    }
                    completion(.noReply(
                        code: code,
                        effect: auth.classification.effect
                    ))
                }
            }
            if let asyncDispatch = dispatchDriverOutcomeAsync {
                asyncDispatch(envelope, finish)
            } else {
                finish(dispatchDriverOutcome(envelope))
            }
        }
    }
}

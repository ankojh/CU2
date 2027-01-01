import CoreFoundation
import Foundation

/// Strict local parser for explicit prompt-bar reviewed skill commands (CU-15).
///
/// Matches only strings beginning with `"run skill "`. Any other text returns
/// `.notSkillCommand` and takes the existing prompt-bar route unchanged.
enum SkillCommandParseResult: Equatable {
    case notSkillCommand
    case valid([String: String])
    case invalid(String)
}

enum SkillCommandParser {
    static let prefix = "run skill "
    static let maxCommandBytes = 8192
    static let maxQueryBytes = 512
    static let maxBodyBytes = 4096
    static let usageMessage =
        "Use: run skill orders.search port=<port> query=\"<text>\" or run skill workspace.create_draft file=\"<name>\" body=\"<text>\""

    static func parse(_ raw: String) -> SkillCommandParseResult {
        let strippedLeading = dropLeadingSpaces(raw)
        guard strippedLeading.hasPrefix(prefix) else {
            return .notSkillCommand
        }
        guard raw.utf8.count <= maxCommandBytes else {
            return .invalid("Skill command is too long.")
        }
        guard !raw.unicodeScalars.contains(where: { $0.value == 0 }) else {
            return .invalid("Skill command contains invalid characters.")
        }
        let remainder = String(strippedLeading.dropFirst(prefix.count))
        guard let spaceIdx = remainder.firstIndex(of: " ") else {
            return .invalid(usageMessage)
        }
        let skillName = String(remainder[..<spaceIdx])
        var cursor = remainder.index(after: spaceIdx)
        switch skillName {
        case "orders.search":
            return parseOrders(remainder, from: &cursor)
        case "workspace.create_draft":
            return parseDraft(remainder, from: &cursor)
        default:
            return .invalid(usageMessage)
        }
    }

    static func statusMessage(for outcome: String) -> String {
        switch outcome {
        case "review_pending":
            return "Review window opened. Nothing runs until you confirm."
        case "task_running":
            return "Finish or stop the current task first."
        case "busy":
            return "Close the open review or task window first."
        case "stopped":
            return "Session is stopped. Start a new session first."
        case "invalid":
            return "Invalid skill command parameters."
        case "unavailable":
            return "Reviewed skill runner is unavailable."
        default:
            return "Skill command could not start."
        }
    }

    private static func dropLeadingSpaces(_ text: String) -> Substring {
        var idx = text.startIndex
        while idx < text.endIndex && (text[idx] == " " || text[idx] == "\t") {
            idx = text.index(after: idx)
        }
        return text[idx...]
    }

    private static func parseOrders(_ text: String, from cursor: inout String.Index) -> SkillCommandParseResult {
        guard consumeLiteral("port=", in: text, from: &cursor) else {
            return .invalid(usageMessage)
        }
        let portStart = cursor
        while cursor < text.endIndex && text[cursor] >= "0" && text[cursor] <= "9" {
            cursor = text.index(after: cursor)
        }
        let portText = String(text[portStart..<cursor])
        guard !portText.isEmpty,
              let port = UInt16(portText),
              port > 0,
              String(port) == portText else {
            return .invalid("Port must be a number from 1 to 65535.")
        }
        guard consumeLiteral(" query=", in: text, from: &cursor) else {
            return .invalid(usageMessage)
        }
        guard let query = parseQuotedString(in: text, from: &cursor, allowEscapes: true),
              onlyTrailingWhitespace(in: text, from: cursor) else {
            return .invalid(usageMessage)
        }
        guard isReviewable(query, maxBytes: maxQueryBytes) else {
            return .invalid("Order query must be 1 to 512 bytes of plain text.")
        }
        return .valid([
            "action": "review_orders",
            "port": portText,
            "query": query,
        ])
    }

    private static func parseDraft(_ text: String, from cursor: inout String.Index) -> SkillCommandParseResult {
        guard consumeLiteral("file=", in: text, from: &cursor) else {
            return .invalid(usageMessage)
        }
        guard let filename = parseQuotedString(in: text, from: &cursor, allowEscapes: false) else {
            return .invalid(usageMessage)
        }
        guard filename.range(
            of: #"\A[A-Za-z0-9][A-Za-z0-9_-]{0,79}\.(txt|md)\z"#,
            options: .regularExpression
        ) != nil else {
            return .invalid("Draft filename must be alphanumeric with .txt or .md.")
        }
        guard consumeLiteral(" body=", in: text, from: &cursor) else {
            return .invalid(usageMessage)
        }
        guard let body = parseQuotedString(in: text, from: &cursor, allowEscapes: true),
              onlyTrailingWhitespace(in: text, from: cursor) else {
            return .invalid(usageMessage)
        }
        guard isReviewable(body, maxBytes: maxBodyBytes) else {
            return .invalid("Draft body must be 1 to 4096 bytes of plain text.")
        }
        return .valid([
            "action": "review_draft",
            "filename": filename,
            "body": body,
        ])
    }

    private static func consumeLiteral(_ literal: String, in text: String, from cursor: inout String.Index) -> Bool {
        guard text[cursor...].hasPrefix(literal) else { return false }
        cursor = text.index(cursor, offsetBy: literal.count)
        return true
    }

    private static func onlyTrailingWhitespace(in text: String, from cursor: String.Index) -> Bool {
        var idx = cursor
        while idx < text.endIndex {
            let ch = text[idx]
            if ch != " " && ch != "\t" {
                return false
            }
            idx = text.index(after: idx)
        }
        return true
    }

    private static func parseQuotedString(
        in text: String,
        from cursor: inout String.Index,
        allowEscapes: Bool
    ) -> String? {
        // macOS may turn typed straight quotes into curly ones.
        guard cursor < text.endIndex, text[cursor] == "\"" || text[cursor] == "\u{201C}" else { return nil }
        let closing: Character = text[cursor] == "\"" ? "\"" : "\u{201D}"
        cursor = text.index(after: cursor)
        var out = ""
        while cursor < text.endIndex {
            let ch = text[cursor]
            if ch == closing {
                cursor = text.index(after: cursor)
                return out
            }
            if ch == "\\" {
                guard allowEscapes else { return nil }
                cursor = text.index(after: cursor)
                guard cursor < text.endIndex else { return nil }
                let esc = text[cursor]
                switch esc {
                case "\"": out.append("\"")
                case "\\": out.append("\\")
                case "n": out.append("\n")
                case "t": out.append("\t")
                default: return nil
                }
                cursor = text.index(after: cursor)
                continue
            }
            out.append(ch)
            cursor = text.index(after: cursor)
        }
        return nil
    }

    private static func isReviewable(_ text: String, maxBytes: Int) -> Bool {
        text.utf8.count <= maxBytes
            && !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && text.unicodeScalars.allSatisfy {
                $0 == "\n" || $0 == "\t" || !CharacterSet.controlCharacters.contains($0)
            }
    }
}

// MARK: - RemainingGoal wire contract (shared 1:1 with src/deskagent/knowledge/compile.py)

enum RemainingGoalErrorCode: String, Equatable {
    case invalidJSON = "invalid_json"
    case duplicateKey = "duplicate_key"
    case payloadTooLarge = "payload_too_large"
    case nullByte = "null_byte"
    case unknownVersion = "unknown_version"
    case unknownKey = "unknown_key"
    case missingKey = "missing_key"
    case invalidType = "invalid_type"
    case invalidID = "invalid_id"
    case invalidDigest = "invalid_digest"
    case invalidOp = "invalid_op"
    case invalidReason = "invalid_reason"
    case invalidSteps = "invalid_steps"
    case tooManyItems = "too_many_items"
}

struct RemainingGoalError: Error, Equatable {
    let code: RemainingGoalErrorCode
    let message: String

    init(_ code: RemainingGoalErrorCode, _ message: String) {
        self.code = code
        self.message = message
    }
}

struct VerifiedStepRef: Equatable {
    let stepIndex: Int
    let checkID: String
}

struct RemainingStep: Equatable {
    let stepIndex: Int
    let op: String
    let anchorID: String
    let checkID: String
}

struct RemainingGoal: Equatable {
    let v: Int
    let skillName: String
    let version: Int
    let digest: String
    let scopeHash: String
    let nextStepIndex: Int
    let reason: String
    let verifiedSteps: [VerifiedStepRef]
    let remainingSteps: [RemainingStep]
    let postChecks: [String]

    /// Plain local summary naming the stopped step and what is already done.
    var plainSentence: String {
        let safeSkill = RemainingGoalParser.sanitizeID(skillName)
        let doneCount = verifiedSteps.count
        let total = doneCount + remainingSteps.count
        let done: String
        switch doneCount {
        case 0: done = "Nothing was changed."
        case 1: done = "1 step is done and will not be repeated."
        default: done = "\(doneCount) steps are done and will not be repeated."
        }
        return "\(safeSkill) stopped before step \(nextStepIndex + 1) of \(total) because the screen changed. \(done)"
    }
}

enum RemainingGoalParser {
    static let protocolVersion = 1
    static let maxSteps = 12
    static let maxPostChecks = 16
    static let maxBytes = 4096
    static let maxVersion = 1_000_000

    static let allowedOps: Set<String> = [
        "click", "fill", "press", "scroll", "invoke", "inspect",
    ]
    static let allowedReasons: Set<String> = [
        "missing_anchor",
        "duplicate_anchor",
        "disabled_anchor",
        "hidden_anchor",
        "ancestor_mismatch",
        "entry_mismatch",
        "entry_not_matched",
        "anchor_set_mismatch",
    ]

    private static let topLevelKeys: Set<String> = [
        "v", "skill_name", "version", "digest", "scope_hash",
        "next_step_index", "reason", "verified_steps", "remaining_steps", "post_checks",
    ]
    private static let verifiedStepKeys: Set<String> = ["step_index", "check_id"]
    private static let remainingStepKeys: Set<String> = ["step_index", "op", "anchor_id", "check_id"]

    static func sanitizeID(_ value: String, maxLength: Int = 64) -> String {
        var out = ""
        for scalar in value.unicodeScalars {
            let v = scalar.value
            if v < 0x20 || v == 0x7F
                || (0x80...0x9F).contains(v)
                || (0x200B...0x200F).contains(v)
                || (0x202A...0x202E).contains(v)
                || (0x2060...0x206F).contains(v)
                || v == 0x061C || v == 0xFEFF || v == 0x2028 || v == 0x2029 {
                continue
            }
            out.unicodeScalars.append(scalar)
            if out.count >= maxLength { break }
        }
        return out.isEmpty ? "unknown" : out
    }

    static func parseJSON(_ data: Data) throws -> RemainingGoal {
        if data.count > maxBytes {
            throw RemainingGoalError(.payloadTooLarge, "RemainingGoal exceeds byte limit.")
        }
        if data.contains(0x00) {
            throw RemainingGoalError(.nullByte, "RemainingGoal must not contain NUL.")
        }
        let value: JSONValue
        do {
            value = try StrictJSON.parse(data, maxBytes: maxBytes, maxDepth: 16, maxStringBytes: maxBytes)
        } catch let err as CommandEnvelopeError {
            switch err.code {
            case .payloadTooLarge:
                throw RemainingGoalError(.payloadTooLarge, err.message)
            case .duplicateKey:
                throw RemainingGoalError(.duplicateKey, err.message)
            case .nullByte:
                throw RemainingGoalError(.nullByte, err.message)
            default:
                throw RemainingGoalError(.invalidJSON, err.message)
            }
        }
        return try validate(json: value)
    }

    static func parseObject(_ raw: Any) -> RemainingGoal? {
        guard let value = convertAny(raw) else { return nil }
        return try? validate(json: value)
    }

    private static func convertAny(_ raw: Any) -> JSONValue? {
        if raw is NSNull {
            return .null
        }
        if let str = raw as? String {
            return .string(str)
        }
        if let num = raw as? NSNumber {
            if CFGetTypeID(num) == CFBooleanGetTypeID() {
                return .bool(num.boolValue)
            }
            if CFNumberIsFloatType(num) {
                return .double(num.doubleValue)
            }
            return .int(num.int64Value)
        }
        if let arr = raw as? [Any] {
            var items: [JSONValue] = []
            items.reserveCapacity(arr.count)
            for elem in arr {
                guard let converted = convertAny(elem) else { return nil }
                items.append(converted)
            }
            return .array(items)
        }
        if let dict = raw as? [String: Any] {
            var map: [String: JSONValue] = [:]
            for (k, v) in dict {
                guard let converted = convertAny(v) else { return nil }
                map[k] = converted
            }
            return .object(map)
        }
        return nil
    }

    private static func validate(json: JSONValue) throws -> RemainingGoal {
        guard case .object(let obj) = json else {
            throw RemainingGoalError(.invalidType, "RemainingGoal must be an object.")
        }
        let keys = Set(obj.keys)
        if !keys.subtracting(topLevelKeys).isEmpty {
            throw RemainingGoalError(.unknownKey, "RemainingGoal contains unknown keys.")
        }
        if !topLevelKeys.subtracting(keys).isEmpty {
            throw RemainingGoalError(.missingKey, "RemainingGoal is missing required keys.")
        }
        let v = try requireInt(obj["v"], label: "v")
        if v != protocolVersion {
            throw RemainingGoalError(.unknownVersion, "Unsupported RemainingGoal version.")
        }
        let skillName = try requireID(obj["skill_name"], label: "skill_name")
        let version = try requireInt(obj["version"], label: "version")
        if version < 1 || version > maxVersion {
            throw RemainingGoalError(.invalidSteps, "version is out of range.")
        }
        let digest = try requireHex64(obj["digest"], label: "digest")
        let scopeHash = try requireHex64(obj["scope_hash"], label: "scope_hash")
        let nextStepIndex = try requireInt(obj["next_step_index"], label: "next_step_index")
        if nextStepIndex < 0 || nextStepIndex >= maxSteps {
            throw RemainingGoalError(.invalidSteps, "next_step_index is out of range.")
        }
        guard case .string(let reason) = obj["reason"] else {
            throw RemainingGoalError(.invalidType, "reason must be a string.")
        }
        guard allowedReasons.contains(reason) else {
            throw RemainingGoalError(.invalidReason, "reason is not an allowlisted drift code.")
        }

        guard case .array(let rawVerified) = obj["verified_steps"] else {
            throw RemainingGoalError(.invalidType, "verified_steps must be an array.")
        }
        guard case .array(let rawRemaining) = obj["remaining_steps"] else {
            throw RemainingGoalError(.invalidType, "remaining_steps must be an array.")
        }
        guard case .array(let rawPost) = obj["post_checks"] else {
            throw RemainingGoalError(.invalidType, "post_checks must be an array.")
        }
        if rawVerified.count > maxSteps {
            throw RemainingGoalError(.tooManyItems, "Too many verified_steps.")
        }
        if rawRemaining.count > maxSteps {
            throw RemainingGoalError(.tooManyItems, "Too many remaining_steps.")
        }
        if rawPost.count > maxPostChecks {
            throw RemainingGoalError(.tooManyItems, "Too many post_checks.")
        }

        var verifiedSteps: [VerifiedStepRef] = []
        verifiedSteps.reserveCapacity(rawVerified.count)
        for item in rawVerified {
            guard case .object(let itemObj) = item else {
                throw RemainingGoalError(.invalidType, "verified_step must be an object.")
            }
            let itemKeys = Set(itemObj.keys)
            if !itemKeys.subtracting(verifiedStepKeys).isEmpty {
                throw RemainingGoalError(.unknownKey, "verified_step contains unknown keys.")
            }
            if !verifiedStepKeys.subtracting(itemKeys).isEmpty {
                throw RemainingGoalError(.missingKey, "verified_step is missing keys.")
            }
            let idx = try requireInt(itemObj["step_index"], label: "verified_step.step_index")
            if idx < 0 || idx >= maxSteps {
                throw RemainingGoalError(.invalidSteps, "verified_step.step_index out of range.")
            }
            let checkID = try requireID(itemObj["check_id"], label: "verified_step.check_id")
            verifiedSteps.append(VerifiedStepRef(stepIndex: idx, checkID: checkID))
        }

        var remainingSteps: [RemainingStep] = []
        remainingSteps.reserveCapacity(rawRemaining.count)
        for item in rawRemaining {
            guard case .object(let itemObj) = item else {
                throw RemainingGoalError(.invalidType, "remaining_step must be an object.")
            }
            let itemKeys = Set(itemObj.keys)
            if !itemKeys.subtracting(remainingStepKeys).isEmpty {
                throw RemainingGoalError(.unknownKey, "remaining_step contains unknown keys.")
            }
            if !remainingStepKeys.subtracting(itemKeys).isEmpty {
                throw RemainingGoalError(.missingKey, "remaining_step is missing keys.")
            }
            let idx = try requireInt(itemObj["step_index"], label: "remaining_step.step_index")
            if idx < 0 || idx >= maxSteps {
                throw RemainingGoalError(.invalidSteps, "remaining_step.step_index out of range.")
            }
            guard case .string(let op) = itemObj["op"] else {
                throw RemainingGoalError(.invalidType, "remaining_step.op must be a string.")
            }
            guard allowedOps.contains(op) else {
                throw RemainingGoalError(.invalidOp, "remaining_step.op is not allowed.")
            }
            let anchorID = try requireID(itemObj["anchor_id"], label: "remaining_step.anchor_id")
            let checkID = try requireID(itemObj["check_id"], label: "remaining_step.check_id")
            remainingSteps.append(
                RemainingStep(stepIndex: idx, op: op, anchorID: anchorID, checkID: checkID)
            )
        }

        if verifiedSteps.count != nextStepIndex {
            throw RemainingGoalError(.invalidSteps, "verified_steps length must match next_step_index.")
        }
        for (expectedIdx, step) in verifiedSteps.enumerated() where step.stepIndex != expectedIdx {
            throw RemainingGoalError(.invalidSteps, "verified_steps indices must be contiguous from 0.")
        }
        if remainingSteps.isEmpty {
            throw RemainingGoalError(.invalidSteps, "remaining_steps must be non-empty.")
        }
        if verifiedSteps.count + remainingSteps.count > maxSteps {
            throw RemainingGoalError(.tooManyItems, "Total steps exceed maximum allowed.")
        }
        for (offset, step) in remainingSteps.enumerated() where step.stepIndex != nextStepIndex + offset {
            throw RemainingGoalError(
                .invalidSteps,
                "remaining_steps indices must be contiguous from next_step_index."
            )
        }

        var postChecks: [String] = []
        var seenPost = Set<String>()
        postChecks.reserveCapacity(rawPost.count)
        for item in rawPost {
            let checkID = try requireID(item, label: "post_checks[]")
            if seenPost.contains(checkID) {
                throw RemainingGoalError(.invalidSteps, "post_checks must be unique.")
            }
            seenPost.insert(checkID)
            postChecks.append(checkID)
        }

        let goal = RemainingGoal(
            v: v,
            skillName: skillName,
            version: version,
            digest: digest,
            scopeHash: scopeHash,
            nextStepIndex: nextStepIndex,
            reason: reason,
            verifiedSteps: verifiedSteps,
            remainingSteps: remainingSteps,
            postChecks: postChecks
        )
        if encodedByteCount(of: goal) > maxBytes {
            throw RemainingGoalError(.payloadTooLarge, "RemainingGoal exceeds byte limit.")
        }
        return goal
    }

    private static func encodedByteCount(of goal: RemainingGoal) -> Int {
        let dict: [String: Any] = [
            "v": goal.v,
            "skill_name": goal.skillName,
            "version": goal.version,
            "digest": goal.digest,
            "scope_hash": goal.scopeHash,
            "next_step_index": goal.nextStepIndex,
            "reason": goal.reason,
            "verified_steps": goal.verifiedSteps.map {
                ["step_index": $0.stepIndex, "check_id": $0.checkID] as [String: Any]
            },
            "remaining_steps": goal.remainingSteps.map {
                [
                    "step_index": $0.stepIndex,
                    "op": $0.op,
                    "anchor_id": $0.anchorID,
                    "check_id": $0.checkID,
                ] as [String: Any]
            },
            "post_checks": goal.postChecks,
        ]
        guard let data = try? JSONSerialization.data(withJSONObject: dict, options: [.sortedKeys]) else {
            return maxBytes + 1
        }
        return data.count
    }

    private static func requireInt(_ value: JSONValue?, label: String) throws -> Int {
        guard case .int(let int64)? = value, let result = Int(exactly: int64) else {
            throw RemainingGoalError(.invalidType, "\(label) must be an integer.")
        }
        return result
    }

    private static func requireID(_ value: JSONValue?, label: String) throws -> String {
        guard case .string(let str)? = value else {
            throw RemainingGoalError(.invalidType, "\(label) must be a string.")
        }
        guard isOpaqueID(str) else {
            throw RemainingGoalError(.invalidID, "\(label) must be a safe opaque id.")
        }
        return str
    }

    private static func requireHex64(_ value: JSONValue?, label: String) throws -> String {
        guard case .string(let str)? = value else {
            throw RemainingGoalError(.invalidType, "\(label) must be a string.")
        }
        guard str.utf8.count == 64,
              str.utf8.allSatisfy({ ($0 >= 0x30 && $0 <= 0x39) || ($0 >= 0x61 && $0 <= 0x66) }) else {
            throw RemainingGoalError(.invalidDigest, "\(label) must be 64 lowercase hex characters.")
        }
        return str
    }

    static func isOpaqueID(_ value: String) -> Bool {
        let bytes = Array(value.utf8)
        guard !bytes.isEmpty, bytes.count <= 64 else { return false }
        if value.contains("..") { return false }
        let first = bytes[0]
        guard (first >= 0x41 && first <= 0x5A)
            || (first >= 0x61 && first <= 0x7A)
            || (first >= 0x30 && first <= 0x39) else {
            return false
        }
        for byte in bytes.dropFirst() {
            let ok = (byte >= 0x41 && byte <= 0x5A)
                || (byte >= 0x61 && byte <= 0x7A)
                || (byte >= 0x30 && byte <= 0x39)
                || byte == 0x5F // _
                || byte == 0x2E // .
                || byte == 0x2D // -
            if !ok { return false }
        }
        return true
    }
}

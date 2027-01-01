import CoreFoundation
import Foundation

/// Stable rejection codes shared 1:1 with `src/deskagent/contracts/command_envelope.py`.
enum CommandEnvelopeErrorCode: String, Equatable {
    case invalidJSON = "invalid_json"
    case duplicateKey = "duplicate_key"
    case payloadTooLarge = "payload_too_large"
    case depthExceeded = "depth_exceeded"
    case stringTooLong = "string_too_long"
    case nullByte = "null_byte"
    case nonFiniteNumber = "non_finite_number"
    case unknownVersion = "unknown_version"
    case unknownVerb = "unknown_verb"
    case coordinateOutOfRange = "coordinate_out_of_range"
    case batchTooLarge = "batch_too_large"
    case invalidArgs = "invalid_args"
    case invalidField = "invalid_field"
    case duplicateCommand = "duplicate_command"
}

struct CommandEnvelopeError: Error, Equatable {
    let code: CommandEnvelopeErrorCode
    let message: String
    init(_ code: CommandEnvelopeErrorCode, _ message: String) {
        self.code = code
        self.message = message
    }
}

/// Pure JSON AST preserving exact distinction between bool, int and double.
enum JSONValue: Equatable {
    case null, bool(Bool), int(Int64), double(Double), string(String)
    case array([JSONValue]), object([String: JSONValue])
}

/// Strict RFC 8259 JSON parser and duplicate-key validator.
/// Checks decoded UTF-8 byte sequences at every nesting level (catching escapes
/// like `"verb"` vs `"\u0076erb"` and surrogate pairs like `"😀"` vs `"\uD83D\uDE00"`),
/// rejects non-finite constants, lone surrogates, truncated input and trailing bytes.
enum StrictJSON {
    static func parse(
        _ data: Data,
        maxBytes: Int? = CommandEnvelope.maxRequestBytes,
        maxDepth: Int? = CommandEnvelope.maxDepth,
        maxStringBytes: Int? = CommandEnvelope.maxStringBytes
    ) throws -> JSONValue {
        if let maxBytes, data.count > maxBytes {
            throw CommandEnvelopeError(.payloadTooLarge, "Payload exceeds \(maxBytes) UTF-8 bytes.")
        }
        return try run(data, maxDepth: maxDepth, maxStringBytes: maxStringBytes, decode: true, rejectNullEscape: true)
    }

    static func validateNoDuplicateKeys(_ data: Data, maxDepth: Int = 128) throws {
        _ = try run(data, maxDepth: maxDepth, maxStringBytes: nil, decode: false, rejectNullEscape: false)
    }

    private static func run(
        _ data: Data, maxDepth: Int?, maxStringBytes: Int?, decode: Bool, rejectNullEscape: Bool
    ) throws -> JSONValue {
        guard String(data: data, encoding: .utf8) != nil else {
            throw CommandEnvelopeError(.invalidJSON, "Payload is not valid UTF-8.")
        }
        let bytes = Array(data)
        if bytes.contains(0x00) {
            throw CommandEnvelopeError(.nullByte, "Payload must not contain NUL.")
        }
        var parser = Parser(bytes: bytes, maxDepth: maxDepth, maxStringBytes: maxStringBytes,
                            decodeValues: decode, rejectNullEscape: rejectNullEscape)
        let value = try parser.parseValue(depth: 0)
        parser.skipWhitespace()
        if parser.index < parser.bytes.count {
            throw CommandEnvelopeError(.invalidJSON, "Unexpected trailing characters after JSON value.")
        }
        return value
    }

    private struct Parser {
        let bytes: [UInt8]
        let maxDepth: Int?
        let maxStringBytes: Int?
        let decodeValues: Bool
        let rejectNullEscape: Bool
        var index = 0

        mutating func skipWhitespace() {
            while index < bytes.count {
                switch bytes[index] {
                case 0x20, 0x09, 0x0A, 0x0D: index += 1
                default: return
                }
            }
        }

        mutating func parseValue(depth: Int) throws -> JSONValue {
            skipWhitespace()
            guard index < bytes.count else { throw CommandEnvelopeError(.invalidJSON, "Truncated JSON input.") }
            switch bytes[index] {
            case 0x7B: return try parseObject(depth: depth)
            case 0x5B: return try parseArray(depth: depth)
            case 0x22:
                if decodeValues {
                    let utf8 = try parseStringRaw(enforceMaxBytes: true, allowNullEscape: !rejectNullEscape)
                    guard let text = String(bytes: utf8, encoding: .utf8) else {
                        throw CommandEnvelopeError(.invalidJSON, "Invalid UTF-8 JSON string.")
                    }
                    return .string(text)
                }
                _ = try parseStringRaw(enforceMaxBytes: false, allowNullEscape: !rejectNullEscape)
                return .null
            case 0x74: try expect([0x74, 0x72, 0x75, 0x65]); return .bool(true)
            case 0x66: try expect([0x66, 0x61, 0x6C, 0x73, 0x65]); return .bool(false)
            case 0x6E: try expect([0x6E, 0x75, 0x6C, 0x6C]); return .null
            case 0x4E where matches([0x4E, 0x61, 0x4E]),
                 0x49 where matches([0x49, 0x6E, 0x66, 0x69, 0x6E, 0x69, 0x74, 0x79]),
                 0x2D where matches([0x2D, 0x49, 0x6E, 0x66, 0x69, 0x6E, 0x69, 0x74, 0x79]):
                throw CommandEnvelopeError(.nonFiniteNumber, "Non-finite JSON number is not allowed.")
            case 0x2D, 0x30...0x39: return try parseNumber()
            default: throw CommandEnvelopeError(.invalidJSON, "Invalid JSON value.")
            }
        }

        private func matches(_ expected: [UInt8]) -> Bool {
            guard index + expected.count <= bytes.count else { return false }
            return (0..<expected.count).allSatisfy { bytes[index + $0] == expected[$0] }
        }

        private mutating func expect(_ expected: [UInt8]) throws {
            guard matches(expected) else { throw CommandEnvelopeError(.invalidJSON, "Invalid JSON literal.") }
            index += expected.count
        }

        private mutating func parseObject(depth: Int) throws -> JSONValue {
            let nextDepth = depth + 1
            if let maxDepth, nextDepth > maxDepth {
                throw CommandEnvelopeError(.depthExceeded, "JSON nesting exceeds \(maxDepth).")
            }
            index += 1
            var seen: Set<[UInt8]> = []
            var object: [String: JSONValue] = [:]
            skipWhitespace()
            guard index < bytes.count else { throw CommandEnvelopeError(.invalidJSON, "Truncated JSON object.") }
            if bytes[index] == 0x7D { index += 1; return .object(object) }
            while true {
                skipWhitespace()
                guard index < bytes.count, bytes[index] == 0x22 else {
                    throw CommandEnvelopeError(.invalidJSON, "JSON object key must be a string.")
                }
                let keyBytes = try parseStringRaw(enforceMaxBytes: maxStringBytes != nil,
                                                  allowNullEscape: !rejectNullEscape)
                guard seen.insert(keyBytes).inserted else {
                    throw CommandEnvelopeError(.duplicateKey, "Duplicate JSON object key.")
                }
                skipWhitespace()
                guard index < bytes.count, bytes[index] == 0x3A else {
                    throw CommandEnvelopeError(.invalidJSON, "Expected ':' in JSON object.")
                }
                index += 1
                let value = try parseValue(depth: nextDepth)
                if decodeValues {
                    guard let key = String(bytes: keyBytes, encoding: .utf8) else {
                        throw CommandEnvelopeError(.invalidJSON, "Invalid UTF-8 object key.")
                    }
                    object[key] = value
                }
                skipWhitespace()
                guard index < bytes.count else { throw CommandEnvelopeError(.invalidJSON, "Truncated JSON object.") }
                if bytes[index] == 0x2C { index += 1; continue }
                if bytes[index] == 0x7D { index += 1; return .object(object) }
                throw CommandEnvelopeError(.invalidJSON, "Expected ',' or '}' in JSON object.")
            }
        }

        private mutating func parseArray(depth: Int) throws -> JSONValue {
            let nextDepth = depth + 1
            if let maxDepth, nextDepth > maxDepth {
                throw CommandEnvelopeError(.depthExceeded, "JSON nesting exceeds \(maxDepth).")
            }
            index += 1
            var items: [JSONValue] = []
            skipWhitespace()
            guard index < bytes.count else { throw CommandEnvelopeError(.invalidJSON, "Truncated JSON array.") }
            if bytes[index] == 0x5D { index += 1; return .array(items) }
            while true {
                let value = try parseValue(depth: nextDepth)
                if decodeValues { items.append(value) }
                skipWhitespace()
                guard index < bytes.count else { throw CommandEnvelopeError(.invalidJSON, "Truncated JSON array.") }
                if bytes[index] == 0x2C { index += 1; continue }
                if bytes[index] == 0x5D { index += 1; return .array(items) }
                throw CommandEnvelopeError(.invalidJSON, "Expected ',' or ']' in JSON array.")
            }
        }

        private mutating func parseStringRaw(enforceMaxBytes: Bool, allowNullEscape: Bool) throws -> [UInt8] {
            guard index < bytes.count, bytes[index] == 0x22 else {
                throw CommandEnvelopeError(.invalidJSON, "Expected '\"' to start JSON string.")
            }
            index += 1
            var out: [UInt8] = []
            while index < bytes.count {
                let b = bytes[index]
                if b == 0x22 {
                    index += 1
                    if enforceMaxBytes, let maxStringBytes, out.count > maxStringBytes {
                        throw CommandEnvelopeError(.stringTooLong, "String exceeds \(maxStringBytes) UTF-8 bytes.")
                    }
                    return out
                }
                if b < 0x20 { throw CommandEnvelopeError(.invalidJSON, "Unescaped control character.") }
                if b == 0x5C {
                    index += 1
                    guard index < bytes.count else { throw CommandEnvelopeError(.invalidJSON, "Truncated escape.") }
                    switch bytes[index] {
                    case 0x22: out.append(0x22); index += 1
                    case 0x5C: out.append(0x5C); index += 1
                    case 0x2F: out.append(0x2F); index += 1
                    case 0x62: out.append(0x08); index += 1
                    case 0x66: out.append(0x0C); index += 1
                    case 0x6E: out.append(0x0A); index += 1
                    case 0x72: out.append(0x0D); index += 1
                    case 0x74: out.append(0x09); index += 1
                    case 0x75:
                        index += 1
                        let unit = try parseHex4()
                        if unit == 0x0000 {
                            if !allowNullEscape { throw CommandEnvelopeError(.nullByte, "String must not contain NUL.") }
                            out.append(0x00)
                        } else if (0xD800...0xDBFF).contains(unit) {
                            guard index + 2 <= bytes.count, bytes[index] == 0x5C, bytes[index + 1] == 0x75 else {
                                throw CommandEnvelopeError(.invalidJSON, "Unpaired high surrogate.")
                            }
                            index += 2
                            let low = try parseHex4()
                            guard (0xDC00...0xDFFF).contains(low),
                                  let scalar = UnicodeScalar(0x10000 + ((UInt32(unit) - 0xD800) << 10) + (UInt32(low) - 0xDC00)) else {
                                throw CommandEnvelopeError(.invalidJSON, "Invalid surrogate pair.")
                            }
                            out.append(contentsOf: String(scalar).utf8)
                        } else if (0xDC00...0xDFFF).contains(unit) {
                            throw CommandEnvelopeError(.invalidJSON, "Unpaired low surrogate.")
                        } else {
                            guard let scalar = UnicodeScalar(UInt32(unit)) else {
                                throw CommandEnvelopeError(.invalidJSON, "Invalid Unicode scalar.")
                            }
                            out.append(contentsOf: String(scalar).utf8)
                        }
                    default: throw CommandEnvelopeError(.invalidJSON, "Invalid escape sequence.")
                    }
                    continue
                }
                out.append(b)
                index += 1
            }
            throw CommandEnvelopeError(.invalidJSON, "Truncated JSON string.")
        }

        private mutating func parseHex4() throws -> UInt16 {
            guard index + 4 <= bytes.count else { throw CommandEnvelopeError(.invalidJSON, "Truncated Unicode escape.") }
            var value: UInt16 = 0
            for _ in 0..<4 {
                let b = bytes[index]
                let digit: UInt16
                if b >= 0x30 && b <= 0x39 { digit = UInt16(b - 0x30) }
                else if b >= 0x41 && b <= 0x46 { digit = UInt16(b - 0x41 + 10) }
                else if b >= 0x61 && b <= 0x66 { digit = UInt16(b - 0x61 + 10) }
                else { throw CommandEnvelopeError(.invalidJSON, "Invalid hex digit.") }
                value = (value << 4) | digit
                index += 1
            }
            return value
        }

        private mutating func parseNumber() throws -> JSONValue {
            let start = index
            if bytes[index] == 0x2D { index += 1 }
            guard index < bytes.count else { throw CommandEnvelopeError(.invalidJSON, "Truncated JSON number.") }
            if bytes[index] == 0x30 {
                index += 1
                if index < bytes.count && bytes[index] >= 0x30 && bytes[index] <= 0x39 {
                    throw CommandEnvelopeError(.invalidJSON, "Leading zero not allowed.")
                }
            } else if bytes[index] >= 0x31 && bytes[index] <= 0x39 {
                while index < bytes.count && bytes[index] >= 0x30 && bytes[index] <= 0x39 { index += 1 }
            } else {
                throw CommandEnvelopeError(.invalidJSON, "Invalid JSON number.")
            }
            var isFloat = false
            if index < bytes.count && bytes[index] == 0x2E {
                isFloat = true; index += 1
                let mark = index
                while index < bytes.count && bytes[index] >= 0x30 && bytes[index] <= 0x39 { index += 1 }
                if index == mark { throw CommandEnvelopeError(.invalidJSON, "Expected digits after decimal point.") }
            }
            if index < bytes.count && (bytes[index] == 0x65 || bytes[index] == 0x45) {
                isFloat = true; index += 1
                if index < bytes.count && (bytes[index] == 0x2B || bytes[index] == 0x2D) { index += 1 }
                let mark = index
                while index < bytes.count && bytes[index] >= 0x30 && bytes[index] <= 0x39 { index += 1 }
                if index == mark { throw CommandEnvelopeError(.invalidJSON, "Expected digits in exponent.") }
            }
            if !decodeValues {
                if isFloat {
                    let token = String(decoding: bytes[start..<index], as: UTF8.self)
                    guard let n = Double(token), n.isFinite else {
                        throw CommandEnvelopeError(.nonFiniteNumber, "Non-finite JSON number is not allowed.")
                    }
                }
                return .null
            }
            let token = String(decoding: bytes[start..<index], as: UTF8.self)
            if !isFloat, let i = Int64(token) { return .int(i) }
            guard let d = Double(token), d.isFinite else {
                throw CommandEnvelopeError(.nonFiniteNumber, "Non-finite JSON number is not allowed.")
            }
            return .double(d)
        }
    }
}

enum CommandVerb: String, CaseIterable, Equatable {
    case click, doubleClick = "double_click", rightClick = "right_click"
    case typeText = "type_text", setValue = "set_value", pressKey = "press_key", hotkey
    case scroll, drag, draw, invokeMenu = "invoke_menu", launchApp = "launch_app"
    case bringToFront = "bring_to_front", observe, navigate, batch
}

enum CommandTargetKind: String, CaseIterable, Equatable {
    case node, window, frame, app, browser, screen, none
}

struct CommandTarget: Equatable {
    let kind: CommandTargetKind
    let pid: Int64?
    let windowID: Int64?
    let elementToken: String?
    let frameID: String?
    let bundleID: String?
    let tabID: String?
}

enum ExpectedChangeKind: String, CaseIterable, Equatable {
    case none, stateChange = "state_change", windowFront = "window_front"
    case textPresent = "text_present", navigation, unknown
}

struct ExpectedChange: Equatable {
    let kind: ExpectedChangeKind
    let summary: String?
}

/// Versioned CU-07 command envelope matching `src/deskagent/contracts/command_envelope.py`.
struct CommandEnvelope: Equatable {
    static let protocolVersion: Int64 = 1
    static let maxRequestBytes = 65_536
    static let maxDepth = 12
    static let maxStringBytes = 4_096
    static let maxBatchSteps = 6
    static let maxDrawStrokes = 400
    static let minCoordinate: Double = 0.0
    static let maxCoordinate: Double = 16_384.0
    static let maxDeadlineMs: Int64 = 86_400_000

    let v: Int64
    let request: String
    let branch: String
    let generation: Int64
    let target: CommandTarget
    let revision: Int64
    let verb: CommandVerb
    let args: [String: JSONValue]
    let expectedChange: ExpectedChange?
    let deadlineMs: Int64
    let idempotencyKey: String

    /// Content-free metadata dictionary for diagnostics (never emits raw args or typed text).
    func summaryDictionary() -> [String: Any] {
        [
            "v": v, "request": request, "branch": branch, "generation": generation,
            "revision": revision, "verb": verb.rawValue, "target_kind": target.kind.rawValue,
            "deadline_ms": deadlineMs, "idempotency_key": idempotencyKey,
        ]
    }

    private static let envelopeKeys: Set<String> = [
        "v", "request", "branch", "generation", "target", "revision",
        "verb", "args", "expected_change", "deadline_ms", "idempotency_key",
    ]
    private static let targetKeys: Set<String> = [
        "kind", "pid", "window_id", "element_token", "frame_id", "bundle_id", "tab_id",
    ]
    private static let expectedChangeKeys: Set<String> = ["kind", "summary"]
    private static let stepKeys: Set<String> = ["verb", "target", "args"]
    private static let buttons: Set<String> = ["left", "right", "middle"]
    private static let directions: Set<String> = ["up", "down", "left", "right"]
    private static let scrollUnits: Set<String> = ["line", "page"]
    private static let frames: Set<String> = ["window", "desktop"]
    private static let captureModes: Set<String> = ["ax", "vision"]
    private static let clickArgKeys: Set<String> = [
        "x", "y", "button", "name", "role", "label", "ref", "count",
        "modifiers", "from_zoom", "coordinate_frame", "scope",
    ]
    static let verbArgKeys: [CommandVerb: Set<String>] = [
        .click: clickArgKeys,
        .doubleClick: clickArgKeys,
        .rightClick: clickArgKeys,
        .typeText: ["text", "x", "y", "ref", "submit", "press_enter", "coordinate_frame", "scope"],
        .setValue: ["value", "name", "role", "label", "coordinate_frame", "scope"],
        .pressKey: ["key", "modifiers", "x", "y", "coordinate_frame", "scope"],
        .hotkey: ["keys", "x", "y", "coordinate_frame", "scope"],
        .scroll: ["x", "y", "dx", "dy", "direction", "amount", "by", "from_zoom", "coordinate_frame", "scope"],
        .drag: ["from_x", "from_y", "to_x", "to_y", "from_zoom", "coordinate_frame", "scope"],
        .draw: ["strokes", "canvas", "image_size", "speed", "coordinate_frame", "scope"],
        .invokeMenu: ["path"],
        .launchApp: ["name", "bundle_id", "url", "urls"],
        .bringToFront: [],
        .observe: [
            "query", "include_screenshot", "include_accessibility_tree", "display_only", "fresh",
            "full_output", "verbose", "on_screen_only", "max_image_dimension", "max_depth",
            "max_dimension", "max_elements", "tree_format", "capture_mode", "since",
            "screenshot_out_file", "app", "x1", "y1", "x2", "y2", "source_tool",
        ],
        .navigate: ["url"],
        .batch: ["steps", "observe"],
    ]

    static func parse(_ data: Data) throws -> CommandEnvelope {
        try validate(json: StrictJSON.parse(data))
    }

    static func validate(json: JSONValue) throws -> CommandEnvelope {
        guard case .object(let data) = json else {
            throw CommandEnvelopeError(.invalidJSON, "Top-level JSON value must be an object.")
        }
        if let versionValue = data["v"] {
            guard case .int(let version) = versionValue, version == protocolVersion else {
                throw CommandEnvelopeError(.unknownVersion, "Version must be integer 1.")
            }
        }
        guard Set(data.keys) == envelopeKeys else {
            throw CommandEnvelopeError(.invalidField, "Envelope has missing or unexpected fields.")
        }
        guard case .string(let request) = data["request"]!, isRefID(request) else {
            throw CommandEnvelopeError(.invalidField, "request must be an opaque reference.")
        }
        guard case .string(let branch) = data["branch"]!, isOpaqueID(branch) else {
            throw CommandEnvelopeError(.invalidField, "branch must be an opaque identifier.")
        }
        let generation = try requireNonNegInt(data, key: "generation")
        let revision = try requireNonNegInt(data, key: "revision")
        guard case .int(let deadlineMs) = data["deadline_ms"]!,
              deadlineMs >= 1, deadlineMs <= maxDeadlineMs else {
            throw CommandEnvelopeError(.invalidField, "deadline_ms must be between 1 and \(maxDeadlineMs).")
        }
        guard case .string(let idempotencyKey) = data["idempotency_key"]!, isRefID(idempotencyKey) else {
            throw CommandEnvelopeError(.invalidField, "idempotency_key must be an opaque reference.")
        }
        let verb = try parseVerb(data["verb"]!)
        let target = try parseTarget(data["target"]!)
        let expectedChange = try parseExpectedChange(data["expected_change"]!)
        let args = try validateArgs(verb: verb, raw: data["args"]!, allowBatch: true)
        return CommandEnvelope(v: protocolVersion, request: request, branch: branch,
                               generation: generation, target: target, revision: revision,
                               verb: verb, args: args, expectedChange: expectedChange,
                               deadlineMs: deadlineMs, idempotencyKey: idempotencyKey)
    }

    static func isOpaqueID(_ value: String) -> Bool {
        guard !value.isEmpty, value.utf8.count <= 64, !value.contains("..") else { return false }
        let bytes = Array(value.utf8)
        guard isASCIIAlphaNum(bytes[0]) else { return false }
        return bytes.dropFirst().allSatisfy { isASCIIAlphaNum($0) || $0 == 0x5F || $0 == 0x2E || $0 == 0x2D }
    }

    static func isRefID(_ value: String) -> Bool {
        guard !value.isEmpty, value.utf8.count <= 128,
              !value.contains(".."), !value.contains("://") else { return false }
        let bytes = Array(value.utf8)
        guard isASCIIAlphaNum(bytes[0]) else { return false }
        return bytes.dropFirst().allSatisfy {
            isASCIIAlphaNum($0) || $0 == 0x5F || $0 == 0x2E || $0 == 0x3A || $0 == 0x2D
        }
    }

    static func checkCoordinate(
        _ value: JSONValue, label: String, allowZero: Bool = true, desktop: Bool = false
    ) throws {
        let num = try numberValue(value, label: label)
        let low = desktop ? -maxCoordinate : minCoordinate
        let tooLow = allowZero ? (num < low) : (num <= low)
        if tooLow || num > maxCoordinate {
            throw CommandEnvelopeError(.coordinateOutOfRange, "\(label) is outside the valid coordinate range.")
        }
    }

    static func checkDrawRect(
        x: JSONValue, y: JSONValue, w: JSONValue, h: JSONValue, wKey: String, hKey: String
    ) throws {
        try checkCoordinate(x, label: "canvas.x")
        try checkCoordinate(y, label: "canvas.y")
        try checkCoordinate(w, label: "canvas.\(wKey)", allowZero: false)
        try checkCoordinate(h, label: "canvas.\(hKey)", allowZero: false)
    }

    private static func isASCIIAlphaNum(_ b: UInt8) -> Bool {
        (b >= 0x41 && b <= 0x5A) || (b >= 0x61 && b <= 0x7A) || (b >= 0x30 && b <= 0x39)
    }

    private static func requireNonNegInt(_ obj: [String: JSONValue], key: String) throws -> Int64 {
        guard case .int(let value)? = obj[key], value >= 0 else {
            throw CommandEnvelopeError(.invalidField, "\(key) must be a non-negative integer.")
        }
        return value
    }

    private static func optionalNonNegInt(_ obj: [String: JSONValue], key: String) throws -> Int64? {
        switch obj[key] {
        case .null: return nil
        case .int(let v) where v >= 0: return v
        default: throw CommandEnvelopeError(.invalidField, "\(key) must be a non-negative integer or null.")
        }
    }

    private static func optionalOpaqueID(_ obj: [String: JSONValue], key: String) throws -> String? {
        switch obj[key] {
        case .null: return nil
        case .string(let v) where isOpaqueID(v): return v
        default: throw CommandEnvelopeError(.invalidField, "\(key) must be an opaque identifier or null.")
        }
    }

    private static func numberValue(_ value: JSONValue, label: String) throws -> Double {
        let num: Double
        switch value {
        case .int(let v): num = Double(v)
        case .double(let v): num = v
        default: throw CommandEnvelopeError(.invalidArgs, "\(label) must be a number.")
        }
        guard num.isFinite else { throw CommandEnvelopeError(.nonFiniteNumber, "\(label) must be finite.") }
        return num
    }

    private static func checkEnum(_ args: [String: JSONValue], key: String, allowed: Set<String>) throws {
        guard let raw = args[key] else { return }
        guard case .string(let v) = raw, allowed.contains(v) else {
            throw CommandEnvelopeError(.invalidArgs, "invalid \(key).")
        }
    }

    private static func isDesktopFrame(_ args: [String: JSONValue]) throws -> Bool {
        try checkEnum(args, key: "coordinate_frame", allowed: frames)
        try checkEnum(args, key: "scope", allowed: frames)
        return args["coordinate_frame"] == .string("desktop") || args["scope"] == .string("desktop")
    }

    private static func checkPairedCoords(_ args: [String: JSONValue], desktop: Bool) throws {
        guard (args["x"] != nil) == (args["y"] != nil) else {
            throw CommandEnvelopeError(.invalidArgs, "x and y must be provided together.")
        }
        if let x = args["x"], let y = args["y"] {
            try checkCoordinate(x, label: "x", desktop: desktop)
            try checkCoordinate(y, label: "y", desktop: desktop)
        }
    }

    private static func checkOptionalString(
        _ args: [String: JSONValue], key: String, nonEmpty: Bool = false, maxBytes: Int? = nil
    ) throws {
        guard let raw = args[key] else { return }
        guard case .string(let text) = raw, (!nonEmpty || !text.isEmpty),
              (maxBytes == nil || text.utf8.count <= maxBytes!) else {
            throw CommandEnvelopeError(.invalidArgs, "invalid \(key).")
        }
    }

    private static func checkOptionalBool(_ args: [String: JSONValue], key: String) throws {
        guard let raw = args[key] else { return }
        guard case .bool = raw else { throw CommandEnvelopeError(.invalidArgs, "\(key) must be a boolean.") }
    }

    private static func checkBoundedInt(_ args: [String: JSONValue], key: String, min: Int64, max: Int64) throws {
        guard let raw = args[key] else { return }
        guard case .int(let value) = raw, value >= min, value <= max else {
            throw CommandEnvelopeError(.invalidArgs, "\(key) out of bounds.")
        }
    }

    private static func checkStringList(
        _ value: JSONValue, label: String, minItems: Int, maxItems: Int, maxItemBytes: Int
    ) throws {
        guard case .array(let items) = value, items.count >= minItems, items.count <= maxItems else {
            throw CommandEnvelopeError(.invalidArgs, "\(label) length is out of bounds.")
        }
        for item in items {
            guard case .string(let text) = item, !text.isEmpty, text.utf8.count <= maxItemBytes else {
                throw CommandEnvelopeError(.invalidArgs, "\(label) entries must be bounded non-empty strings.")
            }
        }
    }

    private static func parseVerb(_ raw: JSONValue) throws -> CommandVerb {
        guard case .string(let name) = raw, let verb = CommandVerb(rawValue: name) else {
            throw CommandEnvelopeError(.unknownVerb, "Unknown command verb.")
        }
        return verb
    }

    private static func parseTarget(_ raw: JSONValue) throws -> CommandTarget {
        guard case .object(let obj) = raw, Set(obj.keys) == targetKeys,
              case .string(let rawKind) = obj["kind"]!,
              let kind = CommandTargetKind(rawValue: rawKind) else {
            throw CommandEnvelopeError(.invalidField, "target is invalid.")
        }
        let token: String?
        switch obj["element_token"]! {
        case .null: token = nil
        case .string(let v) where !v.isEmpty && v.utf8.count <= 128: token = v
        default: throw CommandEnvelopeError(.invalidField, "target.element_token is invalid.")
        }
        return CommandTarget(kind: kind, pid: try optionalNonNegInt(obj, key: "pid"),
                             windowID: try optionalNonNegInt(obj, key: "window_id"),
                             elementToken: token, frameID: try optionalOpaqueID(obj, key: "frame_id"),
                             bundleID: try optionalOpaqueID(obj, key: "bundle_id"),
                             tabID: try optionalOpaqueID(obj, key: "tab_id"))
    }

    private static func parseExpectedChange(_ raw: JSONValue) throws -> ExpectedChange? {
        if case .null = raw { return nil }
        guard case .object(let obj) = raw, Set(obj.keys) == expectedChangeKeys,
              case .string(let rawKind) = obj["kind"]!,
              let kind = ExpectedChangeKind(rawValue: rawKind) else {
            throw CommandEnvelopeError(.invalidField, "expected_change is invalid.")
        }
        let summary: String?
        switch obj["summary"]! {
        case .null: summary = nil
        case .string(let t) where t.utf8.count <= 256: summary = t
        default: throw CommandEnvelopeError(.invalidField, "expected_change.summary is invalid.")
        }
        return ExpectedChange(kind: kind, summary: summary)
    }

    private static func validateArgs(
        verb: CommandVerb, raw: JSONValue, allowBatch: Bool
    ) throws -> [String: JSONValue] {
        guard case .object(let args) = raw,
              let allowed = verbArgKeys[verb], Set(args.keys).isSubset(of: allowed) else {
            throw CommandEnvelopeError(.invalidArgs, "args contains unexpected keys for verb.")
        }
        switch verb {
        case .click, .doubleClick, .rightClick:
            try checkPairedCoords(args, desktop: try isDesktopFrame(args))
            try checkEnum(args, key: "button", allowed: buttons)
            for key in ["name", "role", "label"] { try checkOptionalString(args, key: key) }
            try checkOptionalString(args, key: "ref", nonEmpty: true, maxBytes: 128)
            try checkBoundedInt(args, key: "count", min: 1, max: 3)
            if let mods = args["modifiers"] {
                try checkStringList(mods, label: "modifiers", minItems: 0, maxItems: 8, maxItemBytes: 32)
            }
            try checkOptionalBool(args, key: "from_zoom")
            return args

        case .typeText:
            guard case .string? = args["text"] else {
                throw CommandEnvelopeError(.invalidArgs, "type_text requires a string text argument.")
            }
            try checkPairedCoords(args, desktop: try isDesktopFrame(args))
            try checkOptionalString(args, key: "ref", nonEmpty: true, maxBytes: 128)
            try checkOptionalBool(args, key: "submit")
            try checkOptionalBool(args, key: "press_enter")
            return args

        case .setValue:
            guard let value = args["value"] else {
                throw CommandEnvelopeError(.invalidArgs, "set_value requires a value argument.")
            }
            switch value {
            case .array, .object: throw CommandEnvelopeError(.invalidArgs, "set_value value must be a scalar.")
            default: break
            }
            _ = try isDesktopFrame(args)
            for key in ["name", "role", "label"] { try checkOptionalString(args, key: key) }
            return args

        case .pressKey:
            guard case .string(let key)? = args["key"], !key.isEmpty, key.utf8.count <= 64 else {
                throw CommandEnvelopeError(.invalidArgs, "press_key requires a non-empty key string.")
            }
            if let mods = args["modifiers"] {
                try checkStringList(mods, label: "modifiers", minItems: 0, maxItems: 8, maxItemBytes: 32)
            }
            try checkPairedCoords(args, desktop: try isDesktopFrame(args))
            return args

        case .hotkey:
            guard let keys = args["keys"] else {
                throw CommandEnvelopeError(.invalidArgs, "hotkey requires a keys array.")
            }
            try checkStringList(keys, label: "keys", minItems: 1, maxItems: 8, maxItemBytes: 32)
            try checkPairedCoords(args, desktop: try isDesktopFrame(args))
            return args

        case .scroll:
            try checkPairedCoords(args, desktop: try isDesktopFrame(args))
            for key in ["dx", "dy"] {
                if let v = args[key] { try checkCoordinate(v, label: key, desktop: true) }
            }
            try checkEnum(args, key: "direction", allowed: directions)
            try checkEnum(args, key: "by", allowed: scrollUnits)
            if let amount = args["amount"] {
                let num = try numberValue(amount, label: "amount")
                if abs(num) > 100.0 {
                    throw CommandEnvelopeError(.coordinateOutOfRange, "scroll amount is outside the valid range.")
                }
            }
            try checkOptionalBool(args, key: "from_zoom")
            return args

        case .drag:
            let desktop = try isDesktopFrame(args)
            for key in ["from_x", "from_y", "to_x", "to_y"] {
                guard let coord = args[key] else {
                    throw CommandEnvelopeError(.invalidArgs, "drag requires \(key).")
                }
                try checkCoordinate(coord, label: key, desktop: desktop)
            }
            try checkOptionalBool(args, key: "from_zoom")
            return args

        case .draw:
            _ = try isDesktopFrame(args)
            guard case .array(let strokes)? = args["strokes"], !strokes.isEmpty else {
                throw CommandEnvelopeError(.invalidArgs, "draw requires a non-empty strokes array.")
            }
            if strokes.count > maxDrawStrokes {
                throw CommandEnvelopeError(.batchTooLarge, "draw allows at most \(maxDrawStrokes) strokes.")
            }
            guard strokes.allSatisfy({ if case .object = $0 { return true }; return false }) else {
                throw CommandEnvelopeError(.invalidArgs, "draw strokes must be objects.")
            }
            if let rawCanvas = args["canvas"] {
                guard case .object(let canvas) = rawCanvas else {
                    throw CommandEnvelopeError(.invalidArgs, "canvas must be an object.")
                }
                let wKey = canvas["w"] != nil ? "w" : "width"
                let hKey = canvas["h"] != nil ? "h" : "height"
                guard let x = canvas["x"], let y = canvas["y"], let w = canvas[wKey], let h = canvas[hKey],
                      Set(canvas.keys).isSubset(of: ["x", "y", "w", "h", "width", "height"]) else {
                    throw CommandEnvelopeError(.invalidArgs, "canvas requires x, y, w/width, h/height.")
                }
                try checkDrawRect(x: x, y: y, w: w, h: h, wKey: wKey, hKey: hKey)
            }
            if let rawSize = args["image_size"] {
                guard case .array(let size) = rawSize, size.count == 2 else {
                    throw CommandEnvelopeError(.invalidArgs, "image_size must be [width, height].")
                }
                try checkCoordinate(size[0], label: "image_size[0]", allowZero: false)
                try checkCoordinate(size[1], label: "image_size[1]", allowZero: false)
            }
            try checkOptionalString(args, key: "speed", maxBytes: 32)
            return args

        case .invokeMenu:
            guard let path = args["path"] else {
                throw CommandEnvelopeError(.invalidArgs, "invoke_menu requires path.")
            }
            try checkStringList(path, label: "path", minItems: 1, maxItems: 10, maxItemBytes: 256)
            return args

        case .launchApp:
            guard args["name"] != nil || args["bundle_id"] != nil || args["url"] != nil || args["urls"] != nil else {
                throw CommandEnvelopeError(.invalidArgs, "launch_app requires name, bundle_id, url or urls.")
            }
            try checkOptionalString(args, key: "name")
            if let bundle = args["bundle_id"] {
                guard case .string(let id) = bundle, isOpaqueID(id) else {
                    throw CommandEnvelopeError(.invalidArgs, "bundle_id must be an opaque identifier.")
                }
            }
            try checkOptionalString(args, key: "url")
            if let urls = args["urls"] {
                try checkStringList(urls, label: "urls", minItems: 1, maxItems: 16, maxItemBytes: maxStringBytes)
            }
            return args

        case .bringToFront:
            return args

        case .observe:
            for key in ["query", "since", "screenshot_out_file", "app"] {
                try checkOptionalString(args, key: key)
            }
            for key in [
                "include_screenshot", "include_accessibility_tree", "display_only",
                "fresh", "full_output", "verbose", "on_screen_only",
            ] {
                try checkOptionalBool(args, key: key)
            }
            try checkBoundedInt(args, key: "max_image_dimension", min: 0, max: Int64(maxCoordinate))
            for key in ["max_depth", "max_dimension", "max_elements"] {
                try checkBoundedInt(args, key: key, min: 1, max: Int64(maxCoordinate))
            }
            try checkOptionalString(args, key: "tree_format", maxBytes: 64)
            try checkEnum(args, key: "capture_mode", allowed: captureModes)
            let zoomKeys = ["x1", "y1", "x2", "y2"]
            let presentZoom = zoomKeys.filter { args[$0] != nil }
            if !presentZoom.isEmpty {
                guard presentZoom.count == 4 else {
                    throw CommandEnvelopeError(.invalidArgs, "zoom rectangle requires x1, y1, x2 and y2 together.")
                }
                for key in zoomKeys { try checkCoordinate(args[key]!, label: key) }
            }
            if let source = args["source_tool"] {
                guard case .string(let id) = source, isOpaqueID(id) else {
                    throw CommandEnvelopeError(.invalidArgs, "source_tool must be an opaque identifier.")
                }
            }
            return args

        case .navigate:
            guard case .string(let url)? = args["url"], !url.isEmpty, url.utf8.count <= maxStringBytes else {
                throw CommandEnvelopeError(.invalidArgs, "navigate requires a non-empty url.")
            }
            return args

        case .batch:
            guard allowBatch else {
                throw CommandEnvelopeError(.invalidArgs, "Nested batch commands are not allowed.")
            }
            guard case .array(let steps)? = args["steps"], !steps.isEmpty else {
                throw CommandEnvelopeError(.invalidArgs, "batch requires a non-empty steps array.")
            }
            if steps.count > maxBatchSteps {
                throw CommandEnvelopeError(.batchTooLarge, "batch allows at most \(maxBatchSteps) steps.")
            }
            if let observe = args["observe"] {
                guard case .object = observe else {
                    throw CommandEnvelopeError(.invalidArgs, "observe must be an object.")
                }
            }
            for rawStep in steps {
                guard case .object(let stepObj) = rawStep, Set(stepObj.keys) == stepKeys else {
                    throw CommandEnvelopeError(.invalidArgs, "batch step must have verb, target and args.")
                }
                let stepVerb = try parseVerb(stepObj["verb"]!)
                _ = try parseTarget(stepObj["target"]!)
                _ = try validateArgs(verb: stepVerb, raw: stepObj["args"]!, allowBatch: false)
            }
            return args
        }
    }
}

/// Bounded FIFO + TTL idempotency cache for incoming hook commands.
/// Retains up to `maxCommands` distinct hook commands (default 512 commands)
/// for at most `ttl` seconds (default 300 s = 5 minutes), evicting oldest first.
final class BoundedKeyCache {
    enum RecordResult: Equatable {
        case accepted, duplicateRequest, duplicateKey
    }

    static let defaultCapacity = 512
    static let defaultTTL: TimeInterval = 300.0

    let maxCommands: Int
    let ttl: TimeInterval

    private struct Entry {
        let reqKey: String
        let idemKey: String?
        let expiresAt: TimeInterval
    }

    private let lock = NSLock()
    private var entries: [Entry] = []
    private var seenReq: Set<String> = []
    private var seenIdem: Set<String> = []

    init(maxEntries: Int = defaultCapacity, ttl: TimeInterval = defaultTTL) {
        self.maxCommands = max(1, maxEntries)
        self.ttl = max(0, ttl)
    }

    /// Number of remembered commands currently held in the cache.
    var count: Int {
        lock.lock()
        defer { lock.unlock() }
        return entries.count
    }

    func clear() {
        lock.lock()
        entries.removeAll()
        seenReq.removeAll()
        seenIdem.removeAll()
        lock.unlock()
    }

    func recordHook(
        eventName: String,
        requestId: String,
        toolUseID: String?,
        idempotencyKey: String?,
        now: TimeInterval
    ) -> RecordResult {
        lock.lock()
        defer { lock.unlock() }
        pruneExpired(now: now)

        let reqKey = "\(eventName):req:\(requestId)"
        let idemKey: String?
        if let key = nonEmpty(idempotencyKey) {
            idemKey = "\(eventName):idem:\(key)"
        } else if let toolID = nonEmpty(toolUseID) {
            idemKey = "\(eventName):tool:\(toolID)"
        } else {
            idemKey = nil
        }

        if seenReq.contains(reqKey) { return .duplicateRequest }
        if let idemKey, seenIdem.contains(idemKey) { return .duplicateKey }

        while entries.count >= maxCommands {
            let evicted = entries.removeFirst()
            seenReq.remove(evicted.reqKey)
            if let oldIdem = evicted.idemKey { seenIdem.remove(oldIdem) }
        }
        entries.append(Entry(reqKey: reqKey, idemKey: idemKey, expiresAt: now + ttl))
        seenReq.insert(reqKey)
        if let idemKey { seenIdem.insert(idemKey) }
        return .accepted
    }

    private func pruneExpired(now: TimeInterval) {
        guard !entries.isEmpty else { return }
        var kept: [Entry] = []
        kept.reserveCapacity(entries.count)
        for entry in entries {
            if entry.expiresAt > now {
                kept.append(entry)
            } else {
                seenReq.remove(entry.reqKey)
                if let idem = entry.idemKey { seenIdem.remove(idem) }
            }
        }
        entries = kept
    }

    private func nonEmpty(_ value: String?) -> String? {
        guard let trimmed = value?.trimmingCharacters(in: .whitespacesAndNewlines), !trimmed.isEmpty else {
            return nil
        }
        return trimmed
    }
}

/// Outcome of translating one real CLI `PreToolUse` hook into the typed envelope.
enum HookTranslation: Equatable {
    case typed(CommandEnvelope)
    case legacyUntyped(tool: String, reason: String)
    case unknownUntyped(tool: String)
    case rejected(code: CommandEnvelopeErrorCode, reason: String)
}

/// Translates real CLI `PreToolUse` tool hooks synchronously with zero I/O, zero
/// async hops and zero side effects on prefetched scene state.
///
/// Strict limits (64 KiB, 4096-byte strings, depth 12, 6 batch steps, 400 draw
/// strokes) belong to `CommandEnvelope.parse` for new planners. On the existing
/// hook path, calls that exceed a typed limit or carry unmapped keys become
/// `.legacyUntyped` and continue through every gate; only non-finite numbers and
/// out-of-range window-frame coordinates are rejected here.
enum HookEnvelopeTranslator {
    static let typedToolVerbs: [String: CommandVerb] = [
        "click": .click, "browser_click": .click, "browser_pointer": .click,
        "double_click": .doubleClick, "right_click": .rightClick,
        "type_text": .typeText, "browser_type": .typeText,
        "set_value": .setValue, "press_key": .pressKey, "hotkey": .hotkey,
        "scroll": .scroll, "drag": .drag, "draw": .draw,
        "invoke_menu": .invokeMenu, "launch_app": .launchApp, "bring_to_front": .bringToFront,
        "get_window_state": .observe, "get_desktop_state": .observe, "get_browser_state": .observe,
        "list_windows": .observe, "list_apps": .observe, "zoom": .observe,
        "verify_state": .observe, "get_guide": .observe,
        "browser_navigate": .navigate, "run_steps": .batch,
    ]

    /// Existing allowed driver tools not covered by the 16 closed typed verbs.
    static let legacyUntypedTools: Set<String> = [
        "move_cursor", "start_session", "end_session", "set_window_frame", "clipboard_write",
        "browser_select", "browser_dialog", "browser_download", "browser_set_input_files",
        "browser_prepare", "browser_motion_policy", "browser_select_tab", "browser_go_forward",
        "browser_screenshot", "browser_js", "get_config", "get_recording_state",
        "get_agent_cursor_state", "health_report", "list_sessions", "get_session",
        "get_cursor_position", "check_permissions", "get_screen_size",
        "set_agent_cursor_enabled", "set_agent_cursor_motion", "set_agent_cursor_theme",
        "parse_visual_regions",
    ]

    /// Explicit delivery-only keys that may be ignored without changing action meaning.
    static let deliveryOnlyKeys: Set<String> = [
        "session", "cursor_id", "delay_ms", "delivery_mode",
        "post_action_wait", "timeout_ms",
    ]

    private static let observeTools: Set<String> = [
        "get_window_state", "get_desktop_state", "get_browser_state",
        "list_windows", "list_apps", "zoom", "verify_state", "get_guide",
    ]
    private static let targetMetaKeys: Set<String> = [
        "pid", "window_id", "element_token", "frame_id", "bundle_id", "tab_id", "target",
    ]
    private static let nestedTargetKeys: Set<String> = ["kind", "pid", "window_id", "role", "name"]

    private enum ExtractResult {
        case typed([String: JSONValue])
        case legacy(String)
    }

    static func translate(
        tool: String,
        requestId: String,
        toolUseID: String?,
        idempotencyKey: String? = nil,
        input: [String: Any],
        taskID: String,
        generation: Int,
        revision: Int = 0,
        deadlineMs: Int = 7_000
    ) -> HookTranslation {
        if containsNonFinite(input, depth: 0) {
            return .rejected(code: .nonFiniteNumber, reason: "Non-finite number is not allowed.")
        }
        guard let verb = typedToolVerbs[tool] else {
            return legacyUntypedTools.contains(tool)
                ? .legacyUntyped(tool: tool, reason: "legacy_untyped_tool")
                : .unknownUntyped(tool: tool)
        }
        if tool == "browser_pointer", let action = input["action"], !(action is NSNull),
           (action as? String) != "click" {
            return .legacyUntyped(tool: tool, reason: "non_click_browser_pointer")
        }

        let target: CommandTarget
        let targetRoleName: [String: Any]
        let targetDesktop: Bool
        do {
            (target, targetRoleName, targetDesktop) = try extractTarget(tool: tool, from: input)
        } catch let error as CommandEnvelopeError {
            if error.code == .nonFiniteNumber { return .rejected(code: error.code, reason: error.message) }
            return .legacyUntyped(tool: tool, reason: "unmapped_argument")
        } catch {
            return .legacyUntyped(tool: tool, reason: "unmapped_argument")
        }

        let extracted: [String: JSONValue]
        do {
            switch try extractVerbArgs(
                tool: tool, verb: verb, from: input,
                targetExtras: targetRoleName, targetDesktop: targetDesktop, baseTarget: target
            ) {
            case .typed(let args): extracted = args
            case .legacy(let reason): return .legacyUntyped(tool: tool, reason: reason)
            }
        } catch let error as CommandEnvelopeError {
            if error.code == .nonFiniteNumber || error.code == .coordinateOutOfRange {
                return .rejected(code: error.code, reason: error.message)
            }
            return .legacyUntyped(tool: tool, reason: "over_typed_limit")
        } catch {
            return .legacyUntyped(tool: tool, reason: "over_typed_limit")
        }

        let req = sanitizeRefID(taskID, fallback: "task-unknown")
        let idem = sanitizeRefID(
            nonEmpty(idempotencyKey) ?? nonEmpty(toolUseID) ?? "req-\(requestId)",
            fallback: "hook-unknown"
        )
        let envelopeJSON: JSONValue = .object([
            "v": .int(CommandEnvelope.protocolVersion),
            "request": .string(req),
            "branch": .string("main"),
            "generation": .int(Int64(max(0, generation))),
            "target": targetToJSON(target),
            "revision": .int(Int64(max(0, revision))),
            "verb": .string(verb.rawValue),
            "args": .object(extracted),
            "expected_change": expectedChange(for: verb),
            "deadline_ms": .int(Int64(max(1, min(deadlineMs, Int(CommandEnvelope.maxDeadlineMs))))),
            "idempotency_key": .string(idem),
        ])

        do {
            return .typed(try CommandEnvelope.validate(json: envelopeJSON))
        } catch let error as CommandEnvelopeError {
            let desktop = extracted["coordinate_frame"] == .string("desktop")
                || extracted["scope"] == .string("desktop")
            if error.code == .nonFiniteNumber || (error.code == .coordinateOutOfRange && !desktop) {
                return .rejected(code: error.code, reason: error.message)
            }
            return .legacyUntyped(tool: tool, reason: "over_typed_limit")
        } catch {
            return .legacyUntyped(tool: tool, reason: "over_typed_limit")
        }
    }

    private static func extractVerbArgs(
        tool: String,
        verb: CommandVerb,
        from rawInput: [String: Any],
        targetExtras: [String: Any],
        targetDesktop: Bool,
        baseTarget: CommandTarget
    ) throws -> ExtractResult {
        if verb == .batch {
            return try extractBatchArgs(from: rawInput, baseTarget: baseTarget)
        }
        var input = rawInput
        if tool == "browser_pointer", (input["action"] as? String) == "click" {
            input.removeValue(forKey: "action")
        }
        if targetDesktop, input["scope"] == nil {
            input["scope"] = "desktop"
        }
        var unmapped = false
        for (k, v) in targetExtras {
            if let existing = input[k], !(existing is NSNull) {
                if let a = existing as? NSObject, let b = v as? NSObject, a.isEqual(b) { continue }
                unmapped = true
            } else {
                input[k] = v
            }
        }
        if [.click, .doubleClick, .rightClick].contains(verb),
           let mod = input.removeValue(forKey: "modifier"), !(mod is NSNull) {
            if let existing = input["modifiers"], !(existing is NSNull) { unmapped = true }
            else { input["modifiers"] = mod }
        }

        let allowed = CommandEnvelope.verbArgKeys[verb] ?? []
        var out: [String: JSONValue] = [:]
        var overLimit = false
        for (key, value) in input {
            if value is NSNull { continue }
            if (targetMetaKeys.contains(key) && !allowed.contains(key)) || deliveryOnlyKeys.contains(key) { continue }
            guard allowed.contains(key) else { unmapped = true; continue }
            do {
                out[key] = try foundationToJSON(value, depth: 0)
            } catch let error as CommandEnvelopeError where error.code == .stringTooLong
                || error.code == .depthExceeded || error.code == .nullByte {
                overLimit = true
            }
        }
        if verb == .observe, observeTools.contains(tool), CommandEnvelope.isOpaqueID(tool) {
            out["source_tool"] = .string(tool)
        }

        // Reject invalid window-frame coordinates even when unmapped/over-limit.
        let desktop = out["coordinate_frame"] == .string("desktop") || out["scope"] == .string("desktop")
        if !desktop { try checkWindowCoords(verb: verb, args: out) }

        if unmapped { return .legacy("unmapped_argument") }
        if overLimit { return .legacy("over_typed_limit") }

        switch verb {
        case .typeText where out["text"] == nil,
             .setValue where out["value"] == nil,
             .pressKey where out["key"] == nil,
             .hotkey where out["keys"] == nil,
             .invokeMenu where out["path"] == nil,
             .navigate where out["url"] == nil:
            return .legacy("incomplete_legacy_hook")
        case .drag where ["from_x", "from_y", "to_x", "to_y"].contains(where: { out[$0] == nil }):
            return .legacy("incomplete_legacy_hook")
        case .draw where out["strokes"] == nil:
            return .legacy("incomplete_legacy_hook")
        case .launchApp where out.isEmpty:
            return .legacy("incomplete_legacy_hook")
        case .launchApp:
            if case .string(let id)? = out["bundle_id"], !CommandEnvelope.isOpaqueID(id) {
                return .legacy("incomplete_legacy_hook")
            }
        default:
            break
        }
        return .typed(out)
    }

    private static func extractBatchArgs(
        from input: [String: Any], baseTarget: CommandTarget
    ) throws -> ExtractResult {
        var unmapped = false
        for (key, value) in input where !(value is NSNull) {
            if key == "steps" || key == "observe" || targetMetaKeys.contains(key) || deliveryOnlyKeys.contains(key) { continue }
            unmapped = true
        }
        guard let rawSteps = input["steps"] as? [[String: Any]], !rawSteps.isEmpty else {
            return .legacy("malformed_legacy_batch")
        }
        let overBatch = rawSteps.count > CommandEnvelope.maxBatchSteps
        var translated: [JSONValue] = []
        var sawLegacy: String? = unmapped ? "unmapped_argument" : (overBatch ? "over_typed_limit" : nil)

        for rawStep in rawSteps {
            let parsed: (name: String, args: [String: Any])
            if let stepName = rawStep["tool"] as? String, !stepName.isEmpty {
                let nested: [String: Any]
                if let explicit = rawStep["args"] {
                    guard let dict = explicit as? [String: Any] else { return .legacy("malformed_legacy_batch") }
                    nested = dict
                    let stepKeys: Set<String> = ["tool", "args", "wait_for", "expect", "timeout_ms"]
                    if !Set(rawStep.keys).isSubset(of: stepKeys) { sawLegacy = "unmapped_argument" }
                } else {
                    nested = rawStep.filter { !["tool", "args", "wait_for", "expect", "timeout_ms"].contains($0.key) }
                }
                parsed = (FrontWindowGate.shortTool(stepName), nested)
            } else {
                let keyed = rawStep.filter { !["wait_for", "expect", "timeout_ms"].contains($0.key) }
                if keyed.isEmpty {
                    guard rawStep["wait_for"] != nil || rawStep["expect"] != nil else {
                        return .legacy("malformed_legacy_batch")
                    }
                    if sawLegacy == nil { sawLegacy = "legacy_batch_step" }
                    continue
                }
                guard keyed.count == 1, let entry = keyed.first,
                      let nested = entry.value as? [String: Any] else {
                    return .legacy("malformed_legacy_batch")
                }
                parsed = (FrontWindowGate.shortTool(entry.key), nested)
            }

            // A step's checks decide whether later steps run; the envelope can't carry them yet.
            if sawLegacy == nil, rawStep["wait_for"] != nil || rawStep["expect"] != nil {
                sawLegacy = "legacy_batch_step"
            }
            // The gate decides which tools a batch may use and explains refusals.
            guard FrontWindowGate.batchStepTools.contains(parsed.name)
                    || FrontWindowGate.batchReadTools.contains(parsed.name) else {
                return .legacy("malformed_legacy_batch")
            }
            guard let stepVerb = typedToolVerbs[parsed.name] else {
                if sawLegacy == nil { sawLegacy = "legacy_batch_step" }
                continue
            }
            let stepTarget: CommandTarget
            let extras: [String: Any]
            let stepDesktop: Bool
            do {
                (stepTarget, extras, stepDesktop) = try extractTarget(
                    tool: parsed.name, from: parsed.args, fallback: baseTarget
                )
            } catch let error as CommandEnvelopeError where error.code == .nonFiniteNumber {
                throw error
            } catch {
                sawLegacy = "unmapped_argument"
                continue
            }
            switch try extractVerbArgs(
                tool: parsed.name, verb: stepVerb, from: parsed.args,
                targetExtras: extras, targetDesktop: stepDesktop, baseTarget: stepTarget
            ) {
            case .typed(let stepArgs):
                translated.append(.object([
                    "verb": .string(stepVerb.rawValue),
                    "target": targetToJSON(stepTarget),
                    "args": .object(stepArgs),
                ]))
            case .legacy(let reason):
                if sawLegacy == nil || reason == "unmapped_argument" { sawLegacy = reason }
            }
        }
        if let reason = sawLegacy { return .legacy(reason) }
        guard !translated.isEmpty else { return .legacy("malformed_legacy_batch") }
        var out: [String: JSONValue] = ["steps": .array(translated)]
        if let observe = input["observe"], !(observe is NSNull) {
            out["observe"] = try foundationToJSON(observe, depth: 0)
        }
        return .typed(out)
    }

    private static func checkWindowCoords(verb: CommandVerb, args: [String: JSONValue]) throws {
        switch verb {
        case .click, .doubleClick, .rightClick, .typeText, .pressKey, .hotkey, .scroll:
            for key in ["x", "y"] {
                if let v = args[key] { try CommandEnvelope.checkCoordinate(v, label: key) }
            }
        case .drag:
            for key in ["from_x", "from_y", "to_x", "to_y"] {
                if let v = args[key] { try CommandEnvelope.checkCoordinate(v, label: key) }
            }
        case .draw:
            if case .object(let canvas)? = args["canvas"] {
                let wKey = canvas["w"] != nil ? "w" : "width"
                let hKey = canvas["h"] != nil ? "h" : "height"
                if let x = canvas["x"], let y = canvas["y"], let w = canvas[wKey], let h = canvas[hKey] {
                    try CommandEnvelope.checkDrawRect(x: x, y: y, w: w, h: h, wKey: wKey, hKey: hKey)
                }
            }
            if case .array(let size)? = args["image_size"], size.count == 2 {
                try CommandEnvelope.checkCoordinate(size[0], label: "image_size[0]", allowZero: false)
                try CommandEnvelope.checkCoordinate(size[1], label: "image_size[1]", allowZero: false)
            }
        case .observe:
            for key in ["x1", "y1", "x2", "y2"] {
                if let v = args[key] { try CommandEnvelope.checkCoordinate(v, label: key) }
            }
        default:
            break
        }
    }

    private static func extractTarget(
        tool: String, from input: [String: Any], fallback: CommandTarget? = nil
    ) throws -> (CommandTarget, [String: Any], Bool) {
        var nestedObj: [String: Any]?
        var roleName: [String: Any] = [:]
        var isDesktop = false
        if let rawTarget = input["target"], !(rawTarget is NSNull) {
            guard let dict = rawTarget as? [String: Any],
                  Set(dict.keys).isSubset(of: nestedTargetKeys) else {
                throw CommandEnvelopeError(.invalidField, "Unmapped nested target keys.")
            }
            nestedObj = dict
            if let role = dict["role"], !(role is NSNull) { roleName["role"] = role }
            if let name = dict["name"], !(name is NSNull) { roleName["name"] = name }
            if let rawKind = dict["kind"], !(rawKind is NSNull) {
                guard let kind = rawKind as? String, ["window", "desktop"].contains(kind) else {
                    throw CommandEnvelopeError(.invalidField, "Unmapped nested target kind.")
                }
                isDesktop = kind == "desktop"
            }
            if isDesktop, let scope = input["scope"], !(scope is NSNull), (scope as? String) != "desktop" {
                throw CommandEnvelopeError(.invalidField, "Conflicting target scope.")
            }
        }
        let pid = try targetInt("pid", input, nestedObj) ?? fallback?.pid
        let windowID = try targetInt("window_id", input, nestedObj) ?? fallback?.windowID
        let token = try targetString("element_token", input) { $0.utf8.count <= 128 } ?? fallback?.elementToken
        let frameID = try targetString("frame_id", input, CommandEnvelope.isOpaqueID) ?? fallback?.frameID
        let bundleID = try targetString("bundle_id", input, CommandEnvelope.isOpaqueID) ?? fallback?.bundleID
        let tabID = try targetString("tab_id", input, CommandEnvelope.isOpaqueID) ?? fallback?.tabID

        let kind: CommandTargetKind
        if isDesktop { kind = .screen }
        else if tool.hasPrefix("browser_") || tabID != nil { kind = .browser }
        else if token != nil { kind = .node }
        else if frameID != nil { kind = .frame }
        else if windowID != nil || pid != nil { kind = .window }
        else if bundleID != nil { kind = .app }
        else { kind = .none }

        return (CommandTarget(kind: kind, pid: pid, windowID: windowID, elementToken: token,
                              frameID: frameID, bundleID: bundleID, tabID: tabID),
                roleName, isDesktop)
    }

    /// An identifier the envelope can't hold, or two that disagree, must not be
    /// dropped: the call would be typed against a different target.
    private static func targetInt(
        _ key: String, _ input: [String: Any], _ nested: [String: Any]?
    ) throws -> Int64? {
        let outer = try optionalTargetInt(input[key])
        let inner = try optionalTargetInt(nested?[key])
        if let outer, let inner, outer != inner {
            throw CommandEnvelopeError(.invalidField, "Conflicting target identifiers.")
        }
        return outer ?? inner
    }

    private static func targetString(
        _ key: String, _ input: [String: Any], _ isValid: (String) -> Bool
    ) throws -> String? {
        guard let raw = input[key], !(raw is NSNull) else { return nil }
        guard let text = raw as? String, text.isEmpty || isValid(text) else {
            throw CommandEnvelopeError(.invalidField, "Target identifier can't be represented.")
        }
        return text.isEmpty ? nil : text
    }

    private static func optionalTargetInt(_ raw: Any?) throws -> Int64? {
        guard let raw, !(raw is NSNull) else { return nil }
        guard let number = raw as? NSNumber else {
            throw CommandEnvelopeError(.invalidField, "Target identifier must be an integer.")
        }
        if CFGetTypeID(number) == CFBooleanGetTypeID() {
            throw CommandEnvelopeError(.invalidField, "Target identifier must be an integer.")
        }
        let type = String(cString: number.objCType)
        if type == "d" || type == "f" {
            if !number.doubleValue.isFinite {
                throw CommandEnvelopeError(.nonFiniteNumber, "Target identifier must be finite.")
            }
            throw CommandEnvelopeError(.invalidField, "Target identifier must be an integer.")
        }
        let value = number.int64Value
        if value < 0 { throw CommandEnvelopeError(.invalidField, "Target identifier must be non-negative.") }
        return value
    }

    private static func targetToJSON(_ target: CommandTarget) -> JSONValue {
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

    private static func expectedChange(for verb: CommandVerb) -> JSONValue {
        let kind: ExpectedChangeKind
        switch verb {
        case .observe: kind = .none
        case .launchApp, .bringToFront: kind = .windowFront
        case .navigate: kind = .navigation
        case .typeText, .setValue: kind = .textPresent
        default: kind = .stateChange
        }
        return .object(["kind": .string(kind.rawValue), "summary": .null])
    }

    private static func containsNonFinite(_ value: Any, depth: Int) -> Bool {
        if depth > 128 { return false }
        if let dict = value as? [String: Any] {
            return dict.values.contains { containsNonFinite($0, depth: depth + 1) }
        }
        if let array = value as? [Any] {
            return array.contains { containsNonFinite($0, depth: depth + 1) }
        }
        if let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID() {
            return !number.doubleValue.isFinite
        }
        return false
    }

    private static func foundationToJSON(_ value: Any, depth: Int) throws -> JSONValue {
        if depth > CommandEnvelope.maxDepth {
            throw CommandEnvelopeError(.depthExceeded, "JSON nesting exceeds \(CommandEnvelope.maxDepth).")
        }
        if value is NSNull { return .null }
        if let number = value as? NSNumber {
            if CFGetTypeID(number) == CFBooleanGetTypeID() { return .bool(number.boolValue) }
            let type = String(cString: number.objCType)
            if type == "d" || type == "f" {
                let d = number.doubleValue
                guard d.isFinite else {
                    throw CommandEnvelopeError(.nonFiniteNumber, "Non-finite number is not allowed.")
                }
                return .double(d)
            }
            return .int(number.int64Value)
        }
        if let text = value as? String {
            if text.utf8.contains(0x00) { throw CommandEnvelopeError(.nullByte, "String must not contain NUL.") }
            if text.utf8.count > CommandEnvelope.maxStringBytes {
                throw CommandEnvelopeError(.stringTooLong, "String exceeds \(CommandEnvelope.maxStringBytes) UTF-8 bytes.")
            }
            return .string(text)
        }
        if let array = value as? [Any] {
            return .array(try array.map { try foundationToJSON($0, depth: depth + 1) })
        }
        if let dict = value as? [String: Any] {
            var out: [String: JSONValue] = [:]
            for (k, v) in dict {
                if k.utf8.contains(0x00) { throw CommandEnvelopeError(.nullByte, "String must not contain NUL.") }
                if k.utf8.count > CommandEnvelope.maxStringBytes {
                    throw CommandEnvelopeError(.stringTooLong, "String exceeds \(CommandEnvelope.maxStringBytes) UTF-8 bytes.")
                }
                out[k] = try foundationToJSON(v, depth: depth + 1)
            }
            return .object(out)
        }
        throw CommandEnvelopeError(.invalidArgs, "Unsupported argument value type.")
    }

    private static func nonEmpty(_ value: String?) -> String? {
        guard let trimmed = value?.trimmingCharacters(in: .whitespacesAndNewlines), !trimmed.isEmpty else {
            return nil
        }
        return trimmed
    }

    private static func sanitizeRefID(_ raw: String, fallback: String) -> String {
        var bytes: [UInt8] = []
        bytes.reserveCapacity(min(raw.utf8.count, 128))
        for b in raw.utf8 {
            if bytes.count >= 128 { break }
            let alphaNum = (b >= 0x41 && b <= 0x5A) || (b >= 0x61 && b <= 0x7A) || (b >= 0x30 && b <= 0x39)
            let punct = b == 0x5F || b == 0x2E || b == 0x3A || b == 0x2D
            if alphaNum || (!bytes.isEmpty && punct) { bytes.append(b) }
            else if !bytes.isEmpty && bytes.last != 0x2D { bytes.append(0x2D) }
        }
        let cleaned = String(bytes: bytes, encoding: .utf8)?
            .replacingOccurrences(of: "..", with: "-")
            .replacingOccurrences(of: "://", with: "-") ?? ""
        return CommandEnvelope.isRefID(cleaned) ? cleaned : fallback
    }
}

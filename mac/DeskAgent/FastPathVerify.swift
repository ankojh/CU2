import CryptoKit
import Darwin
import Foundation
import Security

// MARK: - Receipt vocabulary (mirrors src/deskagent/state/receipts.py)

/// Mirrors `ActionState` in `src/deskagent/state/receipts.py`.
/// Named `ReceiptState` because `ActionGate.swift` already defines `struct ActionState`.
enum ReceiptState: String, Codable, CaseIterable, Equatable {
    case prepared = "PREPARED"
    case issuing = "ISSUING"
    case ack = "ACK"
    case uncertain = "UNCERTAIN"
    case verified = "VERIFIED"
    case failed = "FAILED"
    case blocked = "BLOCKED"

    static let unresolvedStates: Set<ReceiptState> = [.issuing, .ack, .uncertain, .blocked]
    static let allowedTransitions: [ReceiptState: Set<ReceiptState>] = [
        .prepared: [.issuing, .failed],
        .issuing: [.ack, .uncertain, .blocked, .verified, .failed],
        .ack: [.verified, .failed, .blocked],
        .uncertain: [.verified, .failed, .blocked],
        .blocked: [.verified, .failed],
        .verified: [],
        .failed: [],
    ]

    var isUnresolved: Bool { Self.unresolvedStates.contains(self) }
    var isTerminal: Bool { self == .verified || self == .failed }
}

enum ReceiptLane: String, Codable, Equatable {
    case browser, tool, desktop
}

enum ReceiptReason: String, Codable, Equatable {
    case abandonedOnRestart = "abandoned_on_restart"
    case preDispatchFailure = "pre_dispatch_failure"
    case refused
    case timeout
    case transportFailure = "transport_failure"
    case acknowledged
    case uncertain
    case verified
    case failed
    case manualReconciliationRequired = "manual_reconciliation_required"
    case blocked

    static let blockReasons: Set<ReceiptReason> = [.manualReconciliationRequired, .blocked]
    static let abandonReasons: Set<ReceiptReason> = [.abandonedOnRestart, .preDispatchFailure, .refused, .timeout]
}

enum ReceiptOutcome: String, Codable, Equatable {
    case refused, ack, uncertain, verified, failed, blocked
}

enum ReceiptEffect: String, Codable, Equatable {
    case none, possible, confirmed
}

struct ReceiptEvidence: Equatable {
    var evidenceRef: String? = nil
    var readBack: Bool = false
    var operatorReview: Bool = false
    var reason: ReceiptReason? = nil
    var code: String? = nil
    var effect: ReceiptEffect? = nil
    var outcome: ReceiptOutcome? = nil
}

/// Strictly content-free persisted receipt record. Never holds typed text,
/// labels, URLs, recipients, window titles, file paths, or plain hashes.
struct ReceiptRecord: Codable, Equatable {
    let id: String
    let runID: String
    let seq: Int
    let batchID: String?
    let stepIndex: Int?
    let op: String
    let lane: ReceiptLane
    let effectClass: String
    let targetRef: String
    let requestDigest: String?
    let externalKeyDigest: String?
    var state: ReceiptState
    var checkRef: String?
    var reason: ReceiptReason?
    var code: String?
    var effect: ReceiptEffect?
    var outcome: ReceiptOutcome?
    var readBack: Bool
    var operatorReview: Bool
    let startedNs: UInt64
    var endedNs: UInt64?

    var isUnresolved: Bool { state.isUnresolved }
    var isProtected: Bool { effectClass == FastPathEffectClass.protected.rawValue }

    enum CodingKeys: String, CodingKey, CaseIterable {
        case id, seq, op, lane, state, reason, code, effect, outcome
        case runID = "run_id"
        case batchID = "batch_id"
        case stepIndex = "step_index"
        case effectClass = "effect_class"
        case targetRef = "target_ref"
        case requestDigest = "request_digest"
        case externalKeyDigest = "external_key_digest"
        case checkRef = "check_ref"
        case readBack = "read_back"
        case operatorReview = "operator_review"
        case startedNs = "started_ns"
        case endedNs = "ended_ns"
    }

    static let allowedKeys: Set<String> = Set(CodingKeys.allCases.map(\.rawValue))
}

enum FastPathReceiptError: Error, Equatable {
    case invalidIdentifier(String)
    case invalidEvidence(String)
    case invalidTransition(from: ReceiptState, to: ReceiptState)
    case independentReadBackRequired
    case manualReconciliationRequired
    case conflictingUnresolvedWrite
    case stateConflict(String)
    case receiptNotFound
    case keyUnavailable
    case storageError(String)
}

// MARK: - Privacy helpers & keyed HMAC digests

enum ReceiptPrivacy {
    /// Dedicated app-only Keychain account name (never shared with the Python CLI).
    static let journalDigestKeyName = "deskagent.app.receipt_digest_key.v1"

    private static let secretPrefixes = [
        "sk-", "sk_", "pk-", "ghp_", "gho_", "ghs_", "github_pat_",
        "akia", "asia", "xoxb-", "xoxp-", "xoxa-", "bearer", "basic", "-----begin",
    ]
    private static let secretMarkers = [
        "password=", "secret=", "token=", "canary", "secret",
        "password", "passwd", "api_key", "apikey", "authorization",
    ]

    static func looksSecret(_ value: String) -> Bool {
        let lower = value.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        return secretPrefixes.contains(where: { lower.hasPrefix($0) })
            || secretMarkers.contains(where: { lower.contains($0) })
    }

    static func isSafeIdentifier(_ value: String) -> Bool {
        guard !value.isEmpty, value.utf8.count <= 128,
              !value.contains("\0"), !value.contains(".."), !value.contains("://"),
              !looksSecret(value) else { return false }
        let bytes = Array(value.utf8)
        guard isASCIIAlphaNum(bytes[0]) else { return false }
        return bytes.dropFirst().allSatisfy {
            isASCIIAlphaNum($0) || $0 == 0x5F || $0 == 0x2E || $0 == 0x3A || $0 == 0x2D
        }
    }

    static func safeToken(_ raw: String, fallback: String = "unknown") -> String {
        let cleaned = raw.lowercased().filter {
            ($0 >= "a" && $0 <= "z") || ($0 >= "0" && $0 <= "9") || $0 == "_" || $0 == "-"
        }
        let limited = String(cleaned.prefix(40))
        return (!limited.isEmpty && !looksSecret(limited)) ? limited : fallback
    }

    static func hmacHex(key: Data, prefix: String, material: Data) -> String {
        var payload = Data(prefix.utf8)
        payload.append(material)
        let mac = HMAC<SHA256>.authenticationCode(for: payload, using: SymmetricKey(data: key))
        return mac.map { String(format: "%02x", $0) }.joined()
    }

    /// Lasting intent only: excludes volatile per-attempt fields (generation,
    /// revision, deadline_ms, expected_change, pid, window_id, element_token, frame_id)
    /// so a retry after a proven-absent read shares the same digest.
    static func lastingIntentJSON(_ envelope: CommandEnvelope) -> JSONValue {
        .object([
            "request": .string(envelope.request),
            "branch": .string(envelope.branch),
            "idempotency_key": .string(envelope.idempotencyKey),
            "verb": .string(envelope.verb.rawValue),
            "args": .object(envelope.args),
            "target": lastingTargetJSON(envelope.target),
        ])
    }

    static func lastingTargetJSON(_ target: CommandTarget) -> JSONValue {
        .object([
            "kind": .string(target.kind.rawValue),
            "bundle_id": target.bundleID.map(JSONValue.string) ?? .null,
            "tab_id": target.tabID.map(JSONValue.string) ?? .null,
        ])
    }

    private static func isASCIIAlphaNum(_ b: UInt8) -> Bool {
        (b >= 0x41 && b <= 0x5A) || (b >= 0x61 && b <= 0x7A) || (b >= 0x30 && b <= 0x39)
    }
}

// MARK: - Keychain storage for receipt HMAC key

enum ReceiptKeyStoreError: Error {
    case unavailable(String)
}

protocol ReceiptKeyStore: AnyObject {
    func get(name: String) throws -> Data?
    func set(name: String, value: Data) throws
}

/// Create-only macOS Keychain backend using the app's own service name so it
/// never touches items created by the Python CLI (avoiding ACL prompts).
final class KeychainReceiptKeyStore: ReceiptKeyStore {
    static let service = "local.deskagent.app.receipts"
    private let lock = NSLock()

    func get(name: String) throws -> Data? {
        lock.lock()
        defer { lock.unlock() }
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: Self.service,
            kSecAttrAccount as String: name,
            kSecReturnData as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne,
        ]
        var result: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &result)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess, let data = result as? Data, !data.isEmpty else {
            throw ReceiptKeyStoreError.unavailable("OSStatus \(status)")
        }
        return data
    }

    func set(name: String, value: Data) throws {
        guard !value.isEmpty else { throw ReceiptKeyStoreError.unavailable("empty key") }
        lock.lock()
        defer { lock.unlock() }
        let attrs: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: Self.service,
            kSecAttrAccount as String: name,
            kSecValueData as String: value,
            kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
        ]
        let status = SecItemAdd(attrs as CFDictionary, nil)
        guard status == errSecSuccess else {
            throw ReceiptKeyStoreError.unavailable("OSStatus \(status)")
        }
    }
}

// MARK: - Durable content-free receipt journal

/// Append-only NDJSON receipt journal with owner-only permissions (0700/0600),
/// `O_NOFOLLOW`, `fsync` on every write, torn-tail truncation on reload and
/// rollback on write/fsync failure. Refuses to begin without a digest key.
final class FastPathReceiptStore {
    static let defaultFilename = "journal.jsonl"

    let directoryURL: URL
    let fileURL: URL
    let keyAvailable: Bool
    var beforePersist: (() throws -> Void)?

    private let lock = NSLock()
    private let digestKey: Data?
    private let monoNs: () -> UInt64
    private var recordsByID: [String: ReceiptRecord] = [:]
    private var orderedIDs: [String] = []

    static func defaultDirectoryURL() -> URL {
        let base = (try? ApplicationSupportDirectory.ensure())
            ?? URL(fileURLWithPath: NSHomeDirectory())
                .appendingPathComponent("Library/Application Support/DeskAgent", isDirectory: true)
        return base.appendingPathComponent("receipts", isDirectory: true)
    }

    init(
        directoryURL: URL = FastPathReceiptStore.defaultDirectoryURL(),
        filename: String = FastPathReceiptStore.defaultFilename,
        keyStore: ReceiptKeyStore? = KeychainReceiptKeyStore(),
        monoNs: @escaping () -> UInt64 = {
            UInt64(max(0, ProcessInfo.processInfo.systemUptime * 1_000_000_000.0))
        },
        beforePersist: (() throws -> Void)? = nil
    ) throws {
        guard !filename.isEmpty, !filename.contains("/"), !filename.contains("..") else {
            throw FastPathReceiptError.storageError("invalid receipt filename")
        }
        self.directoryURL = directoryURL
        self.fileURL = directoryURL.appendingPathComponent(filename)
        self.monoNs = monoNs
        self.beforePersist = beforePersist
        let loadedKey = Self.loadDigestKey(keyStore: keyStore)
        self.digestKey = loadedKey
        self.keyAvailable = loadedKey != nil
        try reload()
    }

    private static func loadDigestKey(keyStore: ReceiptKeyStore?) -> Data? {
        guard let store = keyStore else { return nil }
        do {
            if let existing = try store.get(name: ReceiptPrivacy.journalDigestKeyName) {
                return existing.count >= 8 ? existing : nil
            }
            var bytes = [UInt8](repeating: 0, count: 32)
            guard SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes) == errSecSuccess else { return nil }
            let fresh = Data(bytes)
            try store.set(name: ReceiptPrivacy.journalDigestKeyName, value: fresh)
            return fresh
        } catch {
            return nil
        }
    }

    func reload() throws {
        lock.lock()
        defer { lock.unlock() }
        recordsByID.removeAll()
        orderedIDs.removeAll()
        try ensureDirectoryExistsAndSafe(createIfMissing: false)
        var info = stat()
        guard lstat(fileURL.path, &info) == 0 else {
            if errno == ENOENT { return }
            throw FastPathReceiptError.storageError("unable to stat receipt journal")
        }
        guard (info.st_mode & S_IFMT) == S_IFREG, info.st_uid == getuid() else {
            throw FastPathReceiptError.storageError("receipt journal must be an owner-owned regular file")
        }
        let fd = Darwin.open(fileURL.path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW)
        guard fd >= 0 else { throw FastPathReceiptError.storageError("unable to open receipt journal") }
        var data = Data()
        var buffer = [UInt8](repeating: 0, count: 8192)
        while true {
            let n = Darwin.read(fd, &buffer, buffer.count)
            if n < 0 {
                if errno == EINTR { continue }
                _ = Darwin.close(fd)
                throw FastPathReceiptError.storageError("unable to read receipt journal")
            }
            if n == 0 { break }
            data.append(buffer, count: n)
        }
        _ = Darwin.close(fd)
        guard !data.isEmpty else { return }

        var start = 0
        var lastCompleteEnd = 0
        var lines: [(bytes: Data, complete: Bool)] = []
        for idx in 0..<data.count where data[idx] == 0x0A {
            if idx > start { lines.append((Data(data[start..<idx]), true)) }
            start = idx + 1
            lastCompleteEnd = start
        }
        let hasTrailingPartial = start < data.count
        if hasTrailingPartial {
            lines.append((Data(data[start..<data.count]), false))
        }

        let decoder = JSONDecoder()
        var needsTruncate = false
        for entry in lines {
            guard let parsed = try? StrictJSON.parse(entry.bytes),
                  case .object(let obj) = parsed,
                  Set(obj.keys).isSubset(of: ReceiptRecord.allowedKeys),
                  let record = try? decoder.decode(ReceiptRecord.self, from: entry.bytes),
                  validateLoadedRecord(record) else {
                if !entry.complete {
                    needsTruncate = true
                    continue
                }
                throw FastPathReceiptError.storageError("receipt journal contains corrupted record")
            }
            if !entry.complete { needsTruncate = true; continue }
            if recordsByID[record.id] == nil { orderedIDs.append(record.id) }
            recordsByID[record.id] = record
        }

        // Truncate any torn trailing fragment so subsequent appends start cleanly on a newline.
        if needsTruncate {
            let wfd = Darwin.open(fileURL.path, O_WRONLY | O_CLOEXEC | O_NOFOLLOW)
            guard wfd >= 0 else {
                throw FastPathReceiptError.storageError("unable to truncate partial receipt tail")
            }
            defer { _ = Darwin.close(wfd) }
            guard ftruncate(wfd, off_t(lastCompleteEnd)) == 0, Darwin.fsync(wfd) == 0 else {
                throw FastPathReceiptError.storageError("failed to truncate partial receipt tail")
            }
        }
    }

    private func validateLoadedRecord(_ record: ReceiptRecord) -> Bool {
        guard ReceiptPrivacy.isSafeIdentifier(record.id),
              ReceiptPrivacy.isSafeIdentifier(record.runID),
              ReceiptPrivacy.isSafeIdentifier(record.targetRef),
              record.seq >= 1 else { return false }
        if let batchID = record.batchID, !ReceiptPrivacy.isSafeIdentifier(batchID) { return false }
        if let ref = record.checkRef, !ReceiptPrivacy.isSafeIdentifier(ref) { return false }
        if let code = record.code, !ReceiptPrivacy.isSafeIdentifier(code) { return false }
        if let ext = record.externalKeyDigest, !ReceiptPrivacy.isSafeIdentifier(ext) { return false }
        if let d = record.requestDigest, d.isEmpty || !d.allSatisfy({ $0.isHexDigit }) { return false }
        return true
    }

    func requestDigest(for envelope: CommandEnvelope) -> String? {
        guard let canonical = FastPathCanonical.encode(ReceiptPrivacy.lastingIntentJSON(envelope)) else {
            return nil
        }
        return semanticDigest(for: canonical)
    }

    func semanticDigest(for material: Data) -> String? {
        guard let key = digestKey else { return nil }
        return ReceiptPrivacy.hmacHex(key: key, prefix: "deskagent.intent.v1\0", material: material)
    }

    func keyDigest(for idempotencyKey: String) -> String? {
        guard let key = digestKey else { return nil }
        let hex = ReceiptPrivacy.hmacHex(key: key, prefix: "deskagent.idem.v1\0", material: Data(idempotencyKey.utf8))
        return "idem:\(hex.prefix(32))"
    }

    func batchID(for parentIdempotencyKey: String) -> String? {
        guard let key = digestKey else { return nil }
        let hex = ReceiptPrivacy.hmacHex(key: key, prefix: "deskagent.batch.v1\0", material: Data(parentIdempotencyKey.utf8))
        return "batch:\(hex.prefix(24))"
    }

    func runID(for request: String) -> String? {
        guard let key = digestKey else { return nil }
        let hex = ReceiptPrivacy.hmacHex(key: key, prefix: "deskagent.run.v1\0", material: Data(request.utf8))
        return "run:\(hex.prefix(24))"
    }

    func targetRef(for target: CommandTarget) -> String? {
        guard let key = digestKey,
              let encoded = FastPathCanonical.encode(ReceiptPrivacy.lastingTargetJSON(target)) else {
            return nil
        }
        let hex = ReceiptPrivacy.hmacHex(key: key, prefix: "deskagent.target.v1\0", material: encoded)
        return "target:\(hex.prefix(24))"
    }

    static func lane(for envelope: CommandEnvelope) -> ReceiptLane {
        if envelope.verb == .navigate || envelope.target.kind == .browser || envelope.target.tabID != nil {
            return .browser
        }
        return envelope.verb == .observe ? .tool : .desktop
    }

    /// Durably persists a `PREPARED` receipt before any external dispatch.
    /// Fails closed if the digest key is unavailable, if any unresolved write
    /// exists in the same run, or if persistence fails.
    func begin(
        envelope: CommandEnvelope,
        actionID: String = UUID().uuidString.lowercased(),
        runID explicitRunID: String? = nil,
        isProtected: Bool,
        batchID: String? = nil,
        stepIndex: Int? = nil,
        requestDigestOverride: String? = nil
    ) throws -> ReceiptRecord {
        guard digestKey != nil else { throw FastPathReceiptError.keyUnavailable }
        guard ReceiptPrivacy.isSafeIdentifier(actionID) else {
            throw FastPathReceiptError.invalidIdentifier("action_id")
        }
        guard let resolvedRunID = explicitRunID ?? runID(for: envelope.request),
              ReceiptPrivacy.isSafeIdentifier(resolvedRunID) else {
            throw FastPathReceiptError.invalidIdentifier("run_id")
        }
        if let batchID, !ReceiptPrivacy.isSafeIdentifier(batchID) {
            throw FastPathReceiptError.invalidIdentifier("batch_id")
        }
        if let stepIndex, stepIndex < 0 {
            throw FastPathReceiptError.invalidIdentifier("step_index")
        }
        if let override = requestDigestOverride,
           override.isEmpty || !override.allSatisfy({ $0.isHexDigit }) {
            throw FastPathReceiptError.invalidIdentifier("request_digest")
        }
        guard let target = targetRef(for: envelope.target),
              let reqDigest = requestDigestOverride ?? requestDigest(for: envelope),
              let extDigest = keyDigest(for: envelope.idempotencyKey) else {
            throw FastPathReceiptError.keyUnavailable
        }
        let lane = Self.lane(for: envelope)

        lock.lock()
        defer { lock.unlock() }

        if let existing = recordsByID[actionID] {
            if existing.runID != resolvedRunID || existing.op != envelope.verb.rawValue
                || existing.lane != lane || existing.targetRef != target
                || (existing.requestDigest != nil && existing.requestDigest != reqDigest) {
                throw FastPathReceiptError.stateConflict("action_id reused with different request")
            }
            return existing
        }

        let runRecords = orderedIDs.compactMap { recordsByID[$0] }.filter { $0.runID == resolvedRunID }

        if let latest = runRecords.filter({ $0.externalKeyDigest == extDigest }).sorted(by: { $0.seq < $1.seq }).last {
            if latest.requestDigest != nil && latest.requestDigest != reqDigest {
                throw FastPathReceiptError.stateConflict("idempotency key used for different request")
            }
            if latest.state == .verified { return latest }
            if latest.isUnresolved { throw FastPathReceiptError.conflictingUnresolvedWrite }
        }

        // Any unresolved receipt in the same run blocks every new write until reconciled.
        if runRecords.contains(where: \.isUnresolved) {
            throw FastPathReceiptError.conflictingUnresolvedWrite
        }

        let nextSeq = (runRecords.map(\.seq).max() ?? 0) + 1
        let effectClass = isProtected
            ? FastPathEffectClass.protected.rawValue
            : FastPathEffectClass.reversibleDraft.rawValue
        let record = ReceiptRecord(
            id: actionID, runID: resolvedRunID, seq: nextSeq,
            batchID: batchID, stepIndex: stepIndex, op: envelope.verb.rawValue,
            lane: lane, effectClass: effectClass, targetRef: target,
            requestDigest: reqDigest, externalKeyDigest: extDigest,
            state: .prepared, checkRef: nil, reason: nil, code: nil,
            effect: nil, outcome: nil, readBack: false, operatorReview: false,
            startedNs: monoNs(), endedNs: nil
        )
        try persistLocked(record, isNew: true)
        return record
    }

    func advance(
        id: String,
        expected: ReceiptState,
        to nextState: ReceiptState,
        evidence: ReceiptEvidence = ReceiptEvidence()
    ) throws -> ReceiptRecord {
        guard ReceiptPrivacy.isSafeIdentifier(id) else {
            throw FastPathReceiptError.invalidIdentifier("action_id")
        }
        if let ref = evidence.evidenceRef, !ReceiptPrivacy.isSafeIdentifier(ref) {
            throw FastPathReceiptError.invalidEvidence("evidence_ref must be an opaque local reference")
        }
        if let code = evidence.code, !ReceiptPrivacy.isSafeIdentifier(code) {
            throw FastPathReceiptError.invalidEvidence("code must be a safe identifier")
        }
        try validateTransition(from: expected, to: nextState, evidence: evidence)

        lock.lock()
        defer { lock.unlock() }
        guard var updated = recordsByID[id] else { throw FastPathReceiptError.receiptNotFound }
        guard updated.state == expected else {
            throw FastPathReceiptError.stateConflict("receipt is \(updated.state.rawValue), expected \(expected.rawValue)")
        }
        updated.state = nextState
        updated.checkRef = evidence.evidenceRef ?? updated.checkRef
        updated.reason = evidence.reason ?? updated.reason
        updated.code = evidence.code ?? updated.code
        updated.effect = evidence.effect ?? updated.effect
        updated.outcome = evidence.outcome ?? updated.outcome
        updated.readBack = evidence.readBack || updated.readBack
        updated.operatorReview = evidence.operatorReview || updated.operatorReview
        if nextState.isTerminal { updated.endedNs = monoNs() }
        try persistLocked(updated, isNew: false)
        return updated
    }

    func getReceipt(id: String) -> ReceiptRecord? {
        lock.lock()
        defer { lock.unlock() }
        return recordsByID[id]
    }

    func listReceipts(runID: String? = nil) -> [ReceiptRecord] {
        lock.lock()
        defer { lock.unlock() }
        return orderedIDs.compactMap { recordsByID[$0] }
            .filter { runID == nil || $0.runID == runID }
            .sorted { $0.seq < $1.seq }
    }

    func latestReceipt(batchID: String, stepIndex: Int) -> ReceiptRecord? {
        lock.lock()
        defer { lock.unlock() }
        return orderedIDs.compactMap { recordsByID[$0] }
            .filter { $0.batchID == batchID && $0.stepIndex == stepIndex }
            .sorted { $0.seq < $1.seq }
            .last
    }

    func unresolved(runID: String? = nil) -> [ReceiptRecord] {
        listReceipts(runID: runID).filter(\.isUnresolved)
    }

    func recover(runID: String? = nil) throws -> (abandoned: [ReceiptRecord], unresolved: [ReceiptRecord]) {
        lock.lock()
        defer { lock.unlock() }
        var abandoned: [ReceiptRecord] = []
        let prepared = orderedIDs.compactMap { recordsByID[$0] }
            .filter { (runID == nil || $0.runID == runID) && $0.state == .prepared }
            .sorted { $0.seq < $1.seq }
        for var updated in prepared {
            updated.state = .failed
            updated.reason = .abandonedOnRestart
            updated.code = "abandoned_on_restart"
            updated.effect = ReceiptEffect.none
            updated.outcome = .failed
            updated.endedNs = monoNs()
            try persistLocked(updated, isNew: false)
            abandoned.append(updated)
        }
        let stillUnresolved = orderedIDs.compactMap { recordsByID[$0] }
            .filter { (runID == nil || $0.runID == runID) && $0.isUnresolved }
            .sorted { $0.seq < $1.seq }
        return (abandoned, stillUnresolved)
    }

    private func validateTransition(
        from current: ReceiptState,
        to nextState: ReceiptState,
        evidence: ReceiptEvidence
    ) throws {
        guard let allowed = ReceiptState.allowedTransitions[current], allowed.contains(nextState) else {
            throw FastPathReceiptError.invalidTransition(from: current, to: nextState)
        }
        if current == .prepared && nextState == .failed {
            if let reason = evidence.reason, !ReceiptReason.abandonReasons.contains(reason) {
                throw FastPathReceiptError.invalidEvidence("PREPARED abandonment reason is not allowlisted")
            }
            return
        }
        if nextState == .blocked {
            if let reason = evidence.reason, !ReceiptReason.blockReasons.contains(reason) {
                throw FastPathReceiptError.invalidEvidence("BLOCKED reason must require manual reconciliation")
            }
            return
        }
        if nextState.isTerminal {
            if current == .blocked {
                guard evidence.evidenceRef != nil && evidence.operatorReview else {
                    throw FastPathReceiptError.manualReconciliationRequired
                }
            } else if current == .issuing || current == .ack || current == .uncertain {
                guard evidence.evidenceRef != nil && evidence.readBack else {
                    throw FastPathReceiptError.independentReadBackRequired
                }
            }
        }
    }

    private func persistLocked(_ record: ReceiptRecord, isNew: Bool) throws {
        if let beforePersist {
            do { try beforePersist() } catch {
                throw FastPathReceiptError.storageError("receipt persistence blocked")
            }
        }
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys]
        var line = try encoder.encode(record)
        line.append(0x0A)
        try ensureDirectoryExistsAndSafe(createIfMissing: true)

        var existed = false
        var info = stat()
        if lstat(fileURL.path, &info) == 0 {
            existed = true
            guard (info.st_mode & S_IFMT) == S_IFREG, info.st_uid == getuid() else {
                throw FastPathReceiptError.storageError("receipt journal path is unsafe")
            }
        }
        let fd = Darwin.open(fileURL.path, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC | O_NOFOLLOW, 0o600)
        guard fd >= 0 else {
            throw FastPathReceiptError.storageError("unable to open receipt journal for write")
        }
        defer { _ = Darwin.close(fd) }
        guard fstat(fd, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG, info.st_uid == getuid() else {
            throw FastPathReceiptError.storageError("receipt journal verification failed")
        }
        let originalSize = info.st_size
        _ = fchmod(fd, 0o600)

        var written = 0
        let total = line.count
        let writeOK = line.withUnsafeBytes { raw -> Bool in
            guard let base = raw.bindMemory(to: UInt8.self).baseAddress else { return false }
            while written < total {
                let n = Darwin.write(fd, base + written, total - written)
                if n < 0 {
                    if errno == EINTR { continue }
                    return false
                }
                if n == 0 { return false }
                written += n
            }
            return true
        }
        if !writeOK || written != total || Darwin.fsync(fd) != 0 {
            _ = ftruncate(fd, originalSize)
            _ = Darwin.fsync(fd)
            throw FastPathReceiptError.storageError("receipt journal write or fsync failed")
        }
        if !existed {
            let dirFD = Darwin.open(directoryURL.path, O_RDONLY | O_DIRECTORY | O_CLOEXEC)
            if dirFD >= 0 {
                _ = Darwin.fsync(dirFD)
                _ = Darwin.close(dirFD)
            }
        }
        if isNew && recordsByID[record.id] == nil { orderedIDs.append(record.id) }
        recordsByID[record.id] = record
    }

    private func ensureDirectoryExistsAndSafe(createIfMissing: Bool) throws {
        var info = stat()
        if lstat(directoryURL.path, &info) != 0 {
            guard errno == ENOENT else {
                throw FastPathReceiptError.storageError("unable to stat receipt directory")
            }
            guard createIfMissing else { return }
            do {
                try FileManager.default.createDirectory(
                    at: directoryURL, withIntermediateDirectories: true,
                    attributes: [.posixPermissions: 0o700]
                )
                try FileManager.default.setAttributes(
                    [.posixPermissions: 0o700], ofItemAtPath: directoryURL.path
                )
            } catch {
                throw FastPathReceiptError.storageError("unable to create receipt directory")
            }
            guard lstat(directoryURL.path, &info) == 0 else {
                throw FastPathReceiptError.storageError("unable to verify receipt directory")
            }
        }
        guard (info.st_mode & S_IFMT) == S_IFDIR,
              info.st_uid == getuid(),
              (info.st_mode & 0o777) == 0o700 else {
            throw FastPathReceiptError.storageError("receipt directory must be owner-owned 0700 and not a symlink")
        }
    }
}

// MARK: - Independent verification (mirrors src/deskagent/runtime/verify.py)

enum VerificationCheckOp: String, Equatable { case eq, exists, absent, contains }
enum VerificationReaderKind: String, Equatable { case ax, browser, fixture }
enum VerificationVerdictState: String, Equatable { case pass, fail, unknown }

struct VerificationCheck: Equatable {
    let readerKind: VerificationReaderKind
    let readerID: String
    let subject: String
    let field: String
    let op: VerificationCheckOp

    var checkID: String { FastPathVerifier.expectedCheckID(readerID: readerID, field: field) }
    var isImageOnly: Bool { FastPathVerifier.isImageOnly(readerID: readerID, field: field) }
    var isNavigation: Bool { FastPathVerifier.isNavigation(check: self) }
}

struct VerificationVerdict: Equatable {
    let state: VerificationVerdictState
    let checkID: String
    let evidenceRef: String?
    let observedNs: UInt64
    let provenAbsent: Bool

    init(
        state: VerificationVerdictState,
        checkID: String,
        evidenceRef: String?,
        observedNs: UInt64,
        provenAbsent: Bool = false
    ) {
        self.state = state
        self.checkID = checkID
        self.evidenceRef = evidenceRef
        self.observedNs = observedNs
        self.provenAbsent = provenAbsent
    }
}

protocol IndependentStateReader: AnyObject {
    var kind: VerificationReaderKind { get }
    var readerID: String { get }
    var supportedFields: Set<String> { get }
    func read(check: VerificationCheck, notBeforeNs: UInt64, deadlineNs: UInt64) -> VerificationVerdict?
}

struct VerificationResult: Equatable {
    let ok: Bool
    let state: String
    let reason: String
    let verdicts: [VerificationVerdict]
    let attempts: Int
    let errors: [String]
    let evidenceRefs: [String]
    let provenAbsent: Bool
    let wakeSource: VerificationWakeSource
    let elapsedMs: Double

    init(
        ok: Bool,
        state: String,
        reason: String,
        verdicts: [VerificationVerdict],
        attempts: Int,
        errors: [String],
        evidenceRefs: [String],
        provenAbsent: Bool,
        wakeSource: VerificationWakeSource = .none,
        elapsedMs: Double = 0
    ) {
        self.ok = ok
        self.state = state
        self.reason = reason
        self.verdicts = verdicts
        self.attempts = attempts
        self.errors = errors
        self.evidenceRefs = evidenceRefs
        self.provenAbsent = provenAbsent
        self.wakeSource = wakeSource
        self.elapsedMs = elapsedMs
    }
}

enum FastPathVerifier {
    static let pollDelaysMs: [UInt64] = [50, 100, 200, 400]
    static let verifyWaitNs: UInt64 = 2_000_000_000
    static let navigationWaitNs: UInt64 = 5_000_000_000

    static let imageOnlyFields: Set<String> = [
        "image", "image_hash", "screenshot", "screenshot_hash",
        "visual_hash", "pixel_hash", "frame_hash", "phash", "ssim",
    ]
    private static let navigationTokens = [
        "nav", "url", "route", "location", "href", "page", "title", "path", "window",
    ]

    static func expectedCheckID(readerID: String, field: String) -> String {
        let candidate = "\(readerID).\(field)"
        if CommandEnvelope.isOpaqueID(candidate) { return candidate }
        return "check.\(FastPathCanonical.sha256Hex(Data(candidate.utf8)).prefix(16))"
    }

    static func isImageOnly(readerID: String, field: String) -> Bool {
        let names = Set([readerID.lowercased(), field.lowercased()])
        if !names.isDisjoint(with: imageOnlyFields) { return true }
        var tokens: Set<String> = []
        for value in names {
            tokens.formUnion(value.replacingOccurrences(of: "-", with: "_").split(separator: "_").map(String.init))
        }
        let markers: Set<String> = ["image", "screenshot", "pixel", "visual", "frame", "hash"]
        return !tokens.isDisjoint(with: imageOnlyFields) && !tokens.isDisjoint(with: markers)
    }

    static func isNavigation(check: VerificationCheck) -> Bool {
        let haystack = "\(check.readerID) \(check.field) \(check.subject) \(check.op.rawValue)".lowercased()
        return navigationTokens.contains(where: { haystack.contains($0) })
    }

    static func validateCheck(_ check: VerificationCheck, readers: [String: IndependentStateReader]) -> String? {
        if check.isImageOnly { return "image_hash_is_not_evidence" }
        guard CommandEnvelope.isOpaqueID(check.readerID),
              CommandEnvelope.isOpaqueID(check.field),
              ReceiptPrivacy.isSafeIdentifier(check.subject) else { return "invalid_check" }
        guard let reader = readers[check.readerID] else { return "check_reader_not_registered" }
        guard reader.kind == check.readerKind else { return "check_reader_kind_mismatch" }
        guard reader.supportedFields.contains(check.field) else { return "check_field_not_registered" }
        return nil
    }

    static func validateVerdict(
        _ verdict: VerificationVerdict?,
        for check: VerificationCheck,
        notBeforeNs: UInt64?,
        nowNs: UInt64
    ) -> (ok: Bool, reason: String) {
        guard let verdict else { return (false, "reader_invalid_verdict") }
        guard verdict.checkID == check.checkID else { return (false, "verdict_check_id_mismatch") }
        if let notBeforeNs, verdict.observedNs < notBeforeNs { return (false, "stale_verdict") }
        if verdict.observedNs > nowNs { return (false, "future_verdict") }
        if check.isImageOnly { return (false, "image_hash_is_not_evidence") }
        if verdict.state != .pass { return (false, "reader_\(verdict.state.rawValue)") }
        guard let ref = verdict.evidenceRef, ReceiptPrivacy.isSafeIdentifier(ref) else {
            return (false, "verdict_missing_evidence_ref")
        }
        return (true, "ok")
    }

    private static func evaluateOnce(
        checks: [VerificationCheck],
        readers: [String: IndependentStateReader],
        clockNs: () -> UInt64,
        notBeforeNs: UInt64?,
        readDeadline: UInt64,
        attempt: Int
    ) -> VerificationResult {
        var verdicts: [VerificationVerdict] = []
        var errors: [String] = []
        var refs: [String] = []
        var allPass = true
        var allAbsent = true
        var anyFail = false
        var anyUnknown = false

        for check in checks {
            guard let reader = readers[check.readerID] else {
                allPass = false; allAbsent = false; anyUnknown = true
                errors.append("reader_unavailable")
                continue
            }
            let raw = reader.read(check: check, notBeforeNs: notBeforeNs ?? 0, deadlineNs: readDeadline)
            let checkNow = clockNs()
            let checkResult = validateVerdict(raw, for: check, notBeforeNs: notBeforeNs, nowNs: checkNow)
            if let raw { verdicts.append(raw) }
            if checkResult.ok, let ref = raw?.evidenceRef {
                refs.append(ref)
                allAbsent = false
                continue
            }
            allPass = false
            errors.append(checkResult.reason)
            if let raw, raw.state == .fail, raw.provenAbsent, raw.checkID == check.checkID,
               (notBeforeNs == nil || raw.observedNs >= notBeforeNs!), raw.observedNs <= checkNow,
               let ref = raw.evidenceRef, ReceiptPrivacy.isSafeIdentifier(ref) {
                refs.append(ref)
                anyFail = true
            } else {
                allAbsent = false
                if checkResult.reason == "reader_fail" { anyFail = true } else { anyUnknown = true }
            }
        }
        if allPass && verdicts.count == checks.count {
            return VerificationResult(
                ok: true, state: "pass", reason: "verified", verdicts: verdicts,
                attempts: attempt, errors: [], evidenceRefs: refs, provenAbsent: false
            )
        }
        if allAbsent && verdicts.count == checks.count {
            return VerificationResult(
                ok: false, state: "fail", reason: "reader_fail", verdicts: verdicts,
                attempts: attempt, errors: errors, evidenceRefs: refs, provenAbsent: true
            )
        }
        if anyFail && !anyUnknown {
            return VerificationResult(
                ok: false, state: "fail", reason: errors.first ?? "verification_failed",
                verdicts: verdicts, attempts: attempt, errors: errors, evidenceRefs: [], provenAbsent: false
            )
        }
        return VerificationResult(
            ok: false, state: "unknown", reason: errors.first ?? "verification_unknown",
            verdicts: verdicts, attempts: attempt, errors: errors, evidenceRefs: [], provenAbsent: false
        )
    }

    static func preflight(
        checks: [VerificationCheck],
        readers: [String: IndependentStateReader]
    ) -> VerificationResult? {
        guard !checks.isEmpty else {
            return VerificationResult(
                ok: false, state: "unknown", reason: "no_verification_checks",
                verdicts: [], attempts: 0, errors: ["no_verification_checks"],
                evidenceRefs: [], provenAbsent: false
            )
        }
        let invalid = checks.compactMap { validateCheck($0, readers: readers) }
        if let first = invalid.first {
            return VerificationResult(
                ok: false, state: "invalid", reason: first, verdicts: [],
                attempts: 0, errors: invalid, evidenceRefs: [], provenAbsent: false
            )
        }
        return nil
    }

    /// Single read attempt (used by recovery reconciliation). Readers still get
    /// a real time window, so a deadline-aware reader does not give up at once.
    static func verifyOnce(
        _ checks: [VerificationCheck],
        readers: [String: IndependentStateReader],
        clockNs: () -> UInt64,
        notBeforeNs: UInt64?
    ) -> VerificationResult {
        if let invalid = preflight(checks: checks, readers: readers) { return invalid }
        let now = clockNs()
        return evaluateOnce(
            checks: checks, readers: readers, clockNs: clockNs,
            notBeforeNs: notBeforeNs, readDeadline: now &+ verifyWaitNs, attempt: 1
        )
    }

    /// Asynchronous verifier: reads immediately, wakes on scoped change signals
    /// when `signalRelay` is provided, and keeps deadline-limited polling as the
    /// fallback. Signals never consume polling attempts or move the deadline.
    /// Checks `isStopped` / `isPaused` on `mainQueue` before each attempt and
    /// after each wait; runs reader I/O on `workQueue`.
    static func verifyChecksAsync(
        _ checks: [VerificationCheck],
        readers: [String: IndependentStateReader],
        clockNs: @escaping () -> UInt64,
        notBeforeNs: UInt64?,
        waitNs: UInt64 = verifyWaitNs,
        pollDelaysMs: [UInt64] = pollDelaysMs,
        attemptOnce: Bool = false,
        workQueue: DispatchQueue,
        isStopped: @escaping () -> Bool,
        isPaused: @escaping () -> Bool,
        signalRelay: ChangeSignalRelay? = nil,
        maxSignalReads: Int = ChangeSignalDefaults.maxSignalReads,
        minSignalReadIntervalNs: UInt64 = ChangeSignalDefaults.minSignalReadIntervalNs,
        completion: @escaping (VerificationResult) -> Void
    ) {
        if let invalid = preflight(checks: checks, readers: readers) {
            signalRelay?.cancel()
            completion(invalid)
            return
        }
        let nav = checks.contains(where: \.isNavigation)
        let effectiveWait: UInt64 = attemptOnce ? 0 : (nav ? max(waitNs, navigationWaitNs) : waitNs)
        let startNs = clockNs()
        let endNs = startNs &+ effectiveWait
        let readEndNs = startNs &+ max(effectiveWait, waitNs)
        let delays = pollDelaysMs.isEmpty ? [50] : pollDelaysMs
        let maxAttempts = attemptOnce ? 1 : maxAttemptsCount(waitNs: effectiveWait, delays: delays)
        let completionLock = NSLock()
        var completed = false

        func elapsedMilliseconds() -> Double {
            let now = clockNs()
            return now >= startNs ? Double(now - startNs) / 1_000_000.0 : 0.0
        }

        func finish(_ result: VerificationResult, wakeSource: VerificationWakeSource) {
            completionLock.lock()
            if completed {
                completionLock.unlock()
                return
            }
            completed = true
            completionLock.unlock()
            signalRelay?.cancel()
            let finalWake: VerificationWakeSource = result.ok ? wakeSource : .none
            completion(VerificationResult(
                ok: result.ok,
                state: result.state,
                reason: result.reason,
                verdicts: result.verdicts,
                attempts: result.attempts,
                errors: result.errors,
                evidenceRefs: result.evidenceRefs,
                provenAbsent: result.provenAbsent,
                wakeSource: finalWake,
                elapsedMs: elapsedMilliseconds()
            ))
        }

        func step(
            attempt: Int,
            pollIndex: Int,
            signalReads: Int,
            lastSignalReadNs: UInt64?,
            wakeSource: VerificationWakeSource,
            last: VerificationResult?
        ) {
            DispatchQueue.main.async {
                if isStopped() || isPaused() {
                    finish(
                        VerificationResult(
                            ok: false, state: "unknown", reason: "interrupted",
                            verdicts: last?.verdicts ?? [], attempts: attempt,
                            errors: ["interrupted"], evidenceRefs: [], provenAbsent: false
                        ),
                        wakeSource: .none
                    )
                    return
                }
                workQueue.async {
                    let currentLastSignalNs: UInt64? = wakeSource == .signal ? clockNs() : lastSignalReadNs
                    let result = evaluateOnce(
                        checks: checks, readers: readers, clockNs: clockNs,
                        notBeforeNs: notBeforeNs, readDeadline: max(clockNs(), readEndNs), attempt: attempt + 1
                    )
                    if result.ok || attemptOnce {
                        finish(result, wakeSource: wakeSource)
                        return
                    }
                    let nextPollIndex = attempt == 0 ? 1 : pollIndex
                    let now = clockNs()
                    if now >= endNs || nextPollIndex >= maxAttempts {
                        finish(result, wakeSource: .none)
                        return
                    }
                    let delayIndex = max(0, nextPollIndex - 1)
                    let delayMs = delays[min(delayIndex, delays.count - 1)]
                    let delayNs = min(delayMs * 1_000_000, endNs - now)

                    let stepLock = NSLock()
                    var advanced = false
                    func advance(wokeBySignal: Bool, cancelled: Bool) {
                        stepLock.lock()
                        if advanced {
                            stepLock.unlock()
                            return
                        }
                        advanced = true
                        stepLock.unlock()
                        if cancelled {
                            // Re-check Stop/pause on main immediately; if the relay
                            // was cancelled by a dead app instead, fall back to polling.
                            DispatchQueue.main.async {
                                if isStopped() || isPaused() {
                                    finish(
                                        VerificationResult(
                                            ok: false, state: "unknown", reason: "interrupted",
                                            verdicts: result.verdicts, attempts: attempt + 1,
                                            errors: ["interrupted"], evidenceRefs: [], provenAbsent: false
                                        ),
                                        wakeSource: .none
                                    )
                                    return
                                }
                                let remNow = clockNs()
                                if remNow >= endNs {
                                    finish(result, wakeSource: .none)
                                    return
                                }
                                let remNs = min(delayMs * 1_000_000, endNs - remNow)
                                workQueue.asyncAfter(deadline: .now() + .nanoseconds(Int(clamping: remNs))) {
                                    step(
                                        attempt: attempt + 1,
                                        pollIndex: nextPollIndex + 1,
                                        signalReads: signalReads,
                                        lastSignalReadNs: currentLastSignalNs,
                                        wakeSource: .poll,
                                        last: result
                                    )
                                }
                            }
                            return
                        }
                        if wokeBySignal {
                            step(
                                attempt: attempt + 1,
                                pollIndex: nextPollIndex,
                                signalReads: signalReads + 1,
                                lastSignalReadNs: currentLastSignalNs,
                                wakeSource: .signal,
                                last: result
                            )
                        } else {
                            step(
                                attempt: attempt + 1,
                                pollIndex: nextPollIndex + 1,
                                signalReads: signalReads,
                                lastSignalReadNs: currentLastSignalNs,
                                wakeSource: .poll,
                                last: result
                            )
                        }
                    }

                    guard let signalRelay, signalReads < maxSignalReads else {
                        workQueue.asyncAfter(deadline: .now() + .nanoseconds(Int(clamping: delayNs))) {
                            advance(wokeBySignal: false, cancelled: false)
                        }
                        return
                    }

                    func wakeWithThrottle() {
                        // First signal reads immediately; subsequent signal reads
                        // wait at least `minSignalReadIntervalNs` apart.
                        guard let prevNs = currentLastSignalNs, minSignalReadIntervalNs > 0 else {
                            advance(wokeBySignal: true, cancelled: false)
                            return
                        }
                        let cur = clockNs()
                        let elapsed = cur >= prevNs ? cur - prevNs : 0
                        if elapsed >= minSignalReadIntervalNs {
                            advance(wokeBySignal: true, cancelled: false)
                            return
                        }
                        let waitThrottle = min(minSignalReadIntervalNs - elapsed, delayNs)
                        if waitThrottle == 0 {
                            advance(wokeBySignal: true, cancelled: false)
                            return
                        }
                        let throttleItem = DispatchWorkItem { [weak signalRelay] in
                            signalRelay?.disarmWait()
                            advance(wokeBySignal: true, cancelled: false)
                        }
                        signalRelay.registerCancelWake {
                            throttleItem.cancel()
                            advance(wokeBySignal: false, cancelled: true)
                        }
                        workQueue.asyncAfter(
                            deadline: .now() + .nanoseconds(Int(clamping: waitThrottle)),
                            execute: throttleItem
                        )
                    }

                    let timerItem = DispatchWorkItem { [weak signalRelay] in
                        signalRelay?.disarmWait()
                        advance(wokeBySignal: false, cancelled: false)
                    }
                    let arm = signalRelay.armWait(
                        onWake: {
                            timerItem.cancel()
                            wakeWithThrottle()
                        },
                        onCancel: {
                            timerItem.cancel()
                            advance(wokeBySignal: false, cancelled: true)
                        }
                    )
                    switch arm {
                    case .wakeNow:
                        wakeWithThrottle()
                    case .armed:
                        workQueue.asyncAfter(deadline: .now() + .nanoseconds(Int(clamping: delayNs)), execute: timerItem)
                    case .unavailable:
                        workQueue.asyncAfter(deadline: .now() + .nanoseconds(Int(clamping: delayNs))) {
                            advance(wokeBySignal: false, cancelled: false)
                        }
                    }
                }
            }
        }
        step(
            attempt: 0,
            pollIndex: 0,
            signalReads: 0,
            lastSignalReadNs: nil,
            wakeSource: .immediate,
            last: nil
        )
    }

    private static func maxAttemptsCount(waitNs: UInt64, delays: [UInt64]) -> Int {
        let targetMs = (waitNs + 999_999) / 1_000_000
        var elapsedMs: UInt64 = 0
        var attempt = 1
        while elapsedMs < targetMs {
            elapsedMs += delays[min(attempt - 1, delays.count - 1)]
            attempt += 1
        }
        return attempt
    }
}

// MARK: - Operator notice & execution outcomes

struct FastPathOperatorNotice: Equatable {
    let code: String
    let receiptID: String?
    let stepIndex: Int?
    let isProtected: Bool
    let plainMessage: String

    static func unresolved(receipt: ReceiptRecord, code: String, stepIndex: Int? = nil) -> FastPathOperatorNotice {
        let prefix = stepIndex.map { "Stopped at step \($0 + 1): " } ?? ""
        let text: String
        if code == "no_verification_checks" || code == "check_reader_not_registered" || code == "image_hash_is_not_evidence" {
            text = "\(prefix)I couldn't verify whether that action took effect because there's no check for it, so I didn't mark it done."
        } else if code == "batch_plan_mismatch" {
            text = "\(prefix)The planned step changed after the previous attempt, so I stopped instead of skipping or repeating it."
        } else if code == "reader_fail" && receipt.state == .blocked {
            text = "\(prefix)The app accepted the action, but I didn't see the expected change, so I didn't mark it done. Please check the app."
        } else if receipt.isProtected {
            text = "\(prefix)I couldn't confirm whether that action went through, so I didn't repeat it. Please check the app before trying again."
        } else {
            text = "\(prefix)I couldn't confirm whether that step went through, so I stopped instead of repeating it. Please check the app."
        }
        return FastPathOperatorNotice(
            code: code, receiptID: receipt.id, stepIndex: stepIndex,
            isProtected: receipt.isProtected, plainMessage: text
        )
    }
}

enum FastPathExecutionOutcome: Equatable {
    case confirmed(receipt: ReceiptRecord, evidenceRef: String)
    case rejected(receipt: ReceiptRecord?, code: String, reason: String, canRetry: Bool)
    case unknown(receipt: ReceiptRecord, code: String, reason: String)

    func summaryDictionary() -> [String: Any] {
        switch self {
        case .confirmed(let receipt, let ref):
            return ["outcome": "confirmed", "state": receipt.state.rawValue, "receipt_id": receipt.id, "evidence_ref": ref]
        case .rejected(let receipt, let code, let reason, let canRetry):
            var out: [String: Any] = ["outcome": "rejected", "code": code, "reason": reason, "can_retry": canRetry]
            if let receipt { out["state"] = receipt.state.rawValue; out["receipt_id"] = receipt.id }
            return out
        case .unknown(let receipt, let code, let reason):
            return ["outcome": "unknown", "state": receipt.state.rawValue, "receipt_id": receipt.id, "code": code, "reason": reason]
        }
    }
}

// MARK: - Crash recovery & reconciliation (mirrors src/deskagent/runtime/recover.py)

struct FastPathRecoveryIssue: Equatable {
    let receiptID: String
    let runID: String
    let state: ReceiptState
    let code: String
    let reason: String
    let evidenceRef: String?
    let requiresReview: Bool
    let disposition: String

    func summaryDictionary() -> [String: Any] {
        var out: [String: Any] = [
            "receipt_id": receiptID, "run_id": runID, "state": state.rawValue,
            "code": code, "reason": reason, "requires_review": requiresReview,
            "disposition": disposition,
        ]
        if let evidenceRef { out["evidence_ref"] = evidenceRef }
        return out
    }
}

struct FastPathRecoveryResult: Equatable {
    let abandoned: [String]
    let resolved: [FastPathRecoveryIssue]
    let issues: [FastPathRecoveryIssue]
    let notices: [FastPathOperatorNotice]
    let skippedDueToStop: Bool
}

enum FastPathRecovery {
    /// Never replays a write. Abandons `PREPARED`, checks live state using a
    /// fresh timestamp captured when reconciliation starts (never `startedNs`,
    /// which resets on reboot), and keeps uncertain protected actions `BLOCKED`.
    static func recover(
        store: FastPathReceiptStore,
        runID: String? = nil,
        checksByReceipt: [String: [VerificationCheck]] = [:],
        readers: [String: IndependentStateReader] = [:],
        clockNs: () -> UInt64 = {
            UInt64(max(0, ProcessInfo.processInfo.systemUptime * 1_000_000_000.0))
        },
        isStopped: () -> Bool = { false },
        operatorReview: Bool = false,
        operatorReport: ((FastPathOperatorNotice) -> Void)? = nil
    ) throws -> FastPathRecoveryResult {
        if isStopped() {
            let issues = store.unresolved(runID: runID).map {
                FastPathRecoveryIssue(
                    receiptID: $0.id, runID: $0.runID, state: $0.state,
                    code: "interrupted", reason: "recovery_after_cancellation",
                    evidenceRef: $0.checkRef, requiresReview: true,
                    disposition: "skipped_due_to_stop"
                )
            }
            return FastPathRecoveryResult(
                abandoned: [], resolved: [], issues: issues, notices: [], skippedDueToStop: true
            )
        }
        let report = try store.recover(runID: runID)
        var resolved: [FastPathRecoveryIssue] = []
        var issues: [FastPathRecoveryIssue] = []
        var notices: [FastPathOperatorNotice] = []
        for receipt in report.unresolved {
            if isStopped() {
                issues.append(FastPathRecoveryIssue(
                    receiptID: receipt.id, runID: receipt.runID, state: receipt.state,
                    code: "interrupted", reason: "recovery_after_cancellation",
                    evidenceRef: receipt.checkRef, requiresReview: true,
                    disposition: "skipped_due_to_stop"
                ))
                continue
            }
            switch reconcileOne(
                store: store, receipt: receipt, checks: checksByReceipt[receipt.id] ?? [],
                readers: readers, clockNs: clockNs, isStopped: isStopped, operatorReview: operatorReview
            ) {
            case .resolved(let item):
                resolved.append(item)
            case .unresolved(let item, let notice):
                issues.append(item)
                if let notice {
                    notices.append(notice)
                    operatorReport?(notice)
                }
            }
        }
        return FastPathRecoveryResult(
            abandoned: report.abandoned.map(\.id), resolved: resolved,
            issues: issues, notices: notices, skippedDueToStop: false
        )
    }

    enum ReconcileOutcome: Equatable {
        case resolved(FastPathRecoveryIssue)
        case unresolved(FastPathRecoveryIssue, FastPathOperatorNotice?)
    }

    static func reconcileOne(
        store: FastPathReceiptStore,
        receipt: ReceiptRecord,
        checks: [VerificationCheck],
        readers: [String: IndependentStateReader],
        clockNs: () -> UInt64,
        isStopped: () -> Bool = { false },
        operatorReview: Bool = false
    ) -> ReconcileOutcome {
        let current = store.getReceipt(id: receipt.id) ?? receipt
        if current.state == .blocked && !operatorReview {
            let notice = FastPathOperatorNotice.unresolved(
                receipt: current, code: "manual_reconciliation_required", stepIndex: current.stepIndex
            )
            return .unresolved(
                FastPathRecoveryIssue(
                    receiptID: current.id, runID: current.runID, state: .blocked,
                    code: "blocked", reason: "manual_reconciliation_required",
                    evidenceRef: current.checkRef, requiresReview: true, disposition: "requires_review"
                ),
                notice
            )
        }
        if isStopped() {
            return .unresolved(
                FastPathRecoveryIssue(
                    receiptID: current.id, runID: current.runID, state: current.state,
                    code: "interrupted", reason: "recovery_after_cancellation",
                    evidenceRef: current.checkRef, requiresReview: true, disposition: "skipped_due_to_stop"
                ),
                nil
            )
        }
        // Use the time reconciliation starts (never startedNs across restarts/reboots).
        let reconcileStartNs = clockNs()
        let checkResult = FastPathVerifier.verifyOnce(
            checks, readers: readers, clockNs: clockNs, notBeforeNs: reconcileStartNs
        )
        if checkResult.ok, let ref = checkResult.evidenceRefs.first {
            let ev = ReceiptEvidence(
                evidenceRef: ref, readBack: true, operatorReview: current.state == .blocked && operatorReview,
                reason: .verified, code: "ok", effect: .confirmed, outcome: .verified
            )
            if let updated = try? store.advance(id: current.id, expected: current.state, to: .verified, evidence: ev) {
                return .resolved(FastPathRecoveryIssue(
                    receiptID: updated.id, runID: updated.runID, state: .verified,
                    code: "ok", reason: "reconciled_complete", evidenceRef: ref,
                    requiresReview: false, disposition: "verified"
                ))
            }
        } else if checkResult.provenAbsent, let ref = checkResult.evidenceRefs.first,
                  !current.isProtected, current.state != .blocked {
            let ev = ReceiptEvidence(
                evidenceRef: ref, readBack: true, reason: .failed,
                code: "ok", effect: ReceiptEffect.none, outcome: .failed
            )
            if let updated = try? store.advance(id: current.id, expected: current.state, to: .failed, evidence: ev) {
                return .resolved(FastPathRecoveryIssue(
                    receiptID: updated.id, runID: updated.runID, state: .failed,
                    code: "ok", reason: "reconciled_absent", evidenceRef: ref,
                    requiresReview: false, disposition: "proven_absent"
                ))
            }
        }
        if isStopped() {
            return .unresolved(
                FastPathRecoveryIssue(
                    receiptID: current.id, runID: current.runID, state: current.state,
                    code: "interrupted", reason: "recovery_after_cancellation",
                    evidenceRef: current.checkRef, requiresReview: true, disposition: "skipped_due_to_stop"
                ),
                nil
            )
        }
        var finalRecord = current
        let noticeCode = (current.isProtected && checkResult.provenAbsent)
            ? "protected_action_uncertain"
            : checkResult.reason
        if current.state == .issuing || current.state == .ack || current.state == .uncertain {
            let ev = ReceiptEvidence(
                reason: .manualReconciliationRequired,
                code: ReceiptPrivacy.safeToken(noticeCode),
                outcome: .blocked
            )
            if let blocked = try? store.advance(id: current.id, expected: current.state, to: .blocked, evidence: ev) {
                finalRecord = blocked
            }
        }
        let notice = FastPathOperatorNotice.unresolved(
            receipt: finalRecord, code: noticeCode, stepIndex: finalRecord.stepIndex
        )
        return .unresolved(
            FastPathRecoveryIssue(
                receiptID: finalRecord.id, runID: finalRecord.runID, state: finalRecord.state,
                code: "blocked", reason: "manual_reconciliation_required",
                evidenceRef: finalRecord.checkRef, requiresReview: true, disposition: "requires_review"
            ),
            notice
        )
    }
}

// MARK: - Asynchronous verified execution & batch prefix runner

struct FastPathBatchProgress: Equatable {
    let verifiedPrefix: [Int]
    let currentStepIndex: Int
    let currentReceiptID: String?
}

/// Thread-safe single source of truth for a running batch's verified prefix,
/// active step index, and active receipt ID across resume, reconciliation,
/// execution, and cancellation.
final class FastPathBatchTracker {
    private let lock = NSLock()
    private var verifiedPrefix: [Int] = []
    private var currentStepIndex: Int = 0
    private var currentReceiptID: String?

    func setStep(_ index: Int, receiptID: String? = nil) {
        lock.lock()
        currentStepIndex = index
        currentReceiptID = receiptID
        lock.unlock()
    }

    func setReceiptID(_ receiptID: String?) {
        lock.lock()
        currentReceiptID = receiptID
        lock.unlock()
    }

    func appendVerified(_ index: Int) {
        lock.lock()
        if !verifiedPrefix.contains(index) {
            verifiedPrefix.append(index)
        }
        if currentStepIndex <= index {
            currentStepIndex = index + 1
        }
        currentReceiptID = nil
        lock.unlock()
    }

    func snapshot() -> FastPathBatchProgress {
        lock.lock()
        defer { lock.unlock() }
        return FastPathBatchProgress(
            verifiedPrefix: verifiedPrefix,
            currentStepIndex: currentStepIndex,
            currentReceiptID: currentReceiptID
        )
    }
}

struct FastPathBatchResult: Equatable {
    let batchID: String
    let verifiedPrefix: [Int]
    let stoppedAtStep: Int?
    let outcomes: [FastPathExecutionOutcome]
    let notice: FastPathOperatorNotice?
}

enum FastPathExecutor {
    static let defaultWorkQueue = DispatchQueue(label: "local.deskagent.fastpath.verify", qos: .userInitiated)

    /// Returns true only for read-only `observe` calls that write no screenshot file.
    static func isPureRead(_ envelope: CommandEnvelope) -> Bool {
        guard envelope.verb == .observe else { return false }
        if let outFile = envelope.args["screenshot_out_file"], outFile != .null { return false }
        return true
    }

    private static func batchWritesFile(_ envelope: CommandEnvelope) -> Bool {
        if case .object(let observe)? = envelope.args["observe"],
           let outFile = observe["screenshot_out_file"], outFile != .null {
            return true
        }
        return false
    }

    /// Runs a single non-batch envelope asynchronously: receipt writes and slow
    /// verification polling run off the main thread; CU-08 dispatch, Stop/pause
    /// re-checks, operator notices, and completion run on the main thread.
    /// Protection is derived from `grant != nil` (never caller-supplied).
    static func executeStep(
        envelope: CommandEnvelope,
        dispatcher: FastPathDispatcher,
        receiptStore: FastPathReceiptStore,
        checks: [VerificationCheck],
        readers: [String: IndependentStateReader],
        status: FastPathEnvelopeStatus = .typed,
        grant: FastPathGrant? = nil,
        startedAt: TimeInterval? = nil,
        deadlineAt: TimeInterval? = nil,
        batchID: String? = nil,
        stepIndex: Int? = nil,
        actionID: String = UUID().uuidString.lowercased(),
        runID: String? = nil,
        requestDigestOverride: String? = nil,
        isStopped: @escaping () -> Bool = { false },
        isPaused: @escaping () -> Bool = { false },
        clockNs: @escaping () -> UInt64 = {
            UInt64(max(0, ProcessInfo.processInfo.systemUptime * 1_000_000_000.0))
        },
        waitNs: UInt64 = FastPathVerifier.verifyWaitNs,
        pollDelaysMs: [UInt64] = FastPathVerifier.pollDelaysMs,
        attemptOnce: Bool = false,
        workQueue: DispatchQueue = defaultWorkQueue,
        useAsyncDispatch: Bool = false,
        signalSource: ChangeSignalSource? = nil,
        signalScope: ChangeSignalScope? = nil,
        subscribeTimeoutNs: UInt64 = ChangeSignalDefaults.subscribeTimeoutNs,
        onVerifyMetrics: ((VerificationResult) -> Void)? = nil,
        onSignalRelay: ((ChangeSignalRelay) -> Void)? = nil,
        onReceipt: ((String) -> Void)? = nil,
        operatorReport: ((FastPathOperatorNotice) -> Void)? = nil,
        completion: @escaping (FastPathExecutionOutcome) -> Void
    ) {
        let signalRelay: ChangeSignalRelay?
        if let signalSource, let signalScope, envelope.verb != .batch, !isPureRead(envelope) {
            let relay = ChangeSignalRelay(scope: signalScope)
            signalRelay = relay
            onSignalRelay?(relay)
            relay.startSubscribe(source: signalSource)
        } else {
            signalRelay = nil
        }

        func finishOnMain(_ outcome: FastPathExecutionOutcome, notice: FastPathOperatorNotice? = nil) {
            signalRelay?.cancel()
            DispatchQueue.main.async {
                if let notice { operatorReport?(notice) }
                completion(outcome)
            }
        }
        func rejectAndDiscard(_ code: String, _ reason: String, receipt: ReceiptRecord? = nil) {
            signalRelay?.cancel()
            DispatchQueue.main.async {
                dispatcher.discardGrant(grant)
                completion(.rejected(receipt: receipt, code: code, reason: reason, canRetry: false))
            }
        }

        // Batches must go through executeBatch so every step gets its own receipt.
        if envelope.verb == .batch {
            rejectAndDiscard("batch_not_allowed", "Run batches through executeBatch.")
            return
        }

        // Pure reads skip mutating receipts; observe with screenshot_out_file writes a file and does not.
        if isPureRead(envelope) {
            DispatchQueue.main.async {
                let outcome = dispatcher.dispatchWithOutcome(
                    envelope: envelope, status: status, grant: grant,
                    startedAt: startedAt, deadlineAt: deadlineAt
                )
                switch outcome {
                case .acknowledged:
                    let r = ReceiptRecord(
                        id: actionID, runID: "obs", seq: 0, batchID: batchID, stepIndex: stepIndex,
                        op: envelope.verb.rawValue, lane: .tool, effectClass: FastPathEffectClass.read.rawValue,
                        targetRef: "obs:read", requestDigest: nil, externalKeyDigest: nil,
                        state: .verified, checkRef: "obs:read", reason: .verified, code: "ok",
                        effect: ReceiptEffect.none, outcome: .verified, readBack: true, operatorReview: false,
                        startedNs: clockNs(), endedNs: clockNs()
                    )
                    completion(.confirmed(receipt: r, evidenceRef: "obs:read"))
                case .denied(let code, let reason):
                    completion(.rejected(receipt: nil, code: code, reason: reason, canRetry: false))
                case .rejected(let code, let reason, _):
                    completion(.rejected(receipt: nil, code: code, reason: reason, canRetry: true))
                case .noReply(let code, _):
                    let r = ReceiptRecord(
                        id: actionID, runID: "obs", seq: 0, batchID: batchID, stepIndex: stepIndex,
                        op: envelope.verb.rawValue, lane: .tool, effectClass: FastPathEffectClass.read.rawValue,
                        targetRef: "obs:read", requestDigest: nil, externalKeyDigest: nil,
                        state: .uncertain, checkRef: nil, reason: .uncertain, code: ReceiptPrivacy.safeToken(code),
                        effect: .possible, outcome: .uncertain, readBack: false, operatorReview: false,
                        startedNs: clockNs(), endedNs: nil
                    )
                    completion(.unknown(receipt: r, code: code, reason: "Read timed out."))
                }
            }
            return
        }

        // Phase 1 & 2 (off main): durably persist PREPARED then ISSUING BEFORE entering CU-08.
        // Stop, pause, and revoked grants occurring while saving still win inside CU-08.
        let isProtected = grant != nil
        workQueue.async {
            guard let resolvedRunID = runID ?? receiptStore.runID(for: envelope.request) else {
                rejectAndDiscard("receipt_key_unavailable", "Could not access the receipt key, so the action was not run.")
                return
            }
            let prepared: ReceiptRecord
            do {
                prepared = try receiptStore.begin(
                    envelope: envelope, actionID: actionID, runID: resolvedRunID,
                    isProtected: isProtected, batchID: batchID, stepIndex: stepIndex,
                    requestDigestOverride: requestDigestOverride
                )
            } catch FastPathReceiptError.conflictingUnresolvedWrite {
                signalRelay?.cancel()
                DispatchQueue.main.async {
                    dispatcher.discardGrant(grant)
                    if let existing = receiptStore.unresolved(runID: resolvedRunID).first {
                        let notice = FastPathOperatorNotice.unresolved(
                            receipt: existing, code: "conflicting_unresolved_write", stepIndex: stepIndex
                        )
                        operatorReport?(notice)
                        completion(.unknown(receipt: existing, code: "conflicting_unresolved_write", reason: notice.plainMessage))
                    } else {
                        completion(.rejected(
                            receipt: nil, code: "conflicting_unresolved_write",
                            reason: "An unresolved action must be checked before trying again.", canRetry: false
                        ))
                    }
                }
                return
            } catch FastPathReceiptError.keyUnavailable {
                rejectAndDiscard("receipt_key_unavailable", "Could not access the receipt key, so the action was not run.")
                return
            } catch {
                rejectAndDiscard("receipt_save_failed", "Could not save the pending receipt, so the action was not run.")
                return
            }

            if prepared.state == .verified {
                signalRelay?.cancel()
                DispatchQueue.main.async {
                    dispatcher.discardGrant(grant)
                    completion(.confirmed(receipt: prepared, evidenceRef: prepared.checkRef ?? "verified"))
                }
                return
            }
            onReceipt?(prepared.id)

            let issuing: ReceiptRecord
            do {
                issuing = try receiptStore.advance(id: prepared.id, expected: .prepared, to: .issuing)
            } catch {
                _ = try? receiptStore.advance(
                    id: prepared.id, expected: .prepared, to: .failed,
                    evidence: ReceiptEvidence(reason: .preDispatchFailure, code: "receipt_save_failed", effect: ReceiptEffect.none, outcome: .failed)
                )
                rejectAndDiscard("receipt_save_failed", "Could not save the pending receipt, so the action was not run.", receipt: prepared)
                return
            }

            // Phase 3 (main thread): CU-08 single choke point (zero disk writes inside).
            // Wait (bounded, non-blocking) for any in-flight signal subscription before dispatch.
            let enterDispatchPhase = {
                DispatchQueue.main.async {
                    let dispatchBoundaryNs = clockNs()
                    let handleDispatchOutcome: (FastPathDispatchOutcome) -> Void = { dispatchOutcome in
                        workQueue.async {
                            switch dispatchOutcome {
                            case .denied(let code, let reason):
                                signalRelay?.cancel()
                                let safeCode = ReceiptPrivacy.safeToken(code)
                                let failed = (try? receiptStore.advance(
                                    id: issuing.id, expected: issuing.state, to: .failed,
                                    evidence: ReceiptEvidence(
                                        evidenceRef: "gate:\(safeCode)", readBack: true,
                                        reason: .refused, code: safeCode, effect: ReceiptEffect.none, outcome: .refused
                                    )
                                )) ?? issuing
                                finishOnMain(.rejected(receipt: failed, code: code, reason: reason, canRetry: false))

                            case .rejected(let code, let reason, _):
                                signalRelay?.cancel()
                                let safeCode = ReceiptPrivacy.safeToken(code)
                                let failed = (try? receiptStore.advance(
                                    id: issuing.id, expected: issuing.state, to: .failed,
                                    evidence: ReceiptEvidence(
                                        evidenceRef: "drv:\(safeCode)", readBack: true,
                                        reason: .refused, code: safeCode, effect: ReceiptEffect.none, outcome: .refused
                                    )
                                )) ?? issuing
                                finishOnMain(.rejected(receipt: failed, code: code, reason: reason, canRetry: true))

                            case .acknowledged, .noReply:
                                let fromAck: Bool
                                let targetState: ReceiptState
                                let transitionEvidence: ReceiptEvidence
                                if case .noReply(let code, _) = dispatchOutcome {
                                    fromAck = false
                                    targetState = .uncertain
                                    transitionEvidence = ReceiptEvidence(
                                        reason: code == "timeout" ? .timeout : .transportFailure,
                                        code: ReceiptPrivacy.safeToken(code), effect: .possible, outcome: .uncertain
                                    )
                                } else {
                                    fromAck = true
                                    targetState = .ack
                                    transitionEvidence = ReceiptEvidence(reason: .acknowledged, code: "ack", outcome: .ack)
                                }
                                let current = (try? receiptStore.advance(
                                    id: issuing.id, expected: issuing.state, to: targetState, evidence: transitionEvidence
                                )) ?? issuing

                                FastPathVerifier.verifyChecksAsync(
                                    checks, readers: readers, clockNs: clockNs,
                                    notBeforeNs: dispatchBoundaryNs, waitNs: waitNs,
                                    pollDelaysMs: pollDelaysMs, attemptOnce: attemptOnce,
                                    workQueue: workQueue, isStopped: isStopped, isPaused: isPaused,
                                    signalRelay: signalRelay
                                ) { checkResult in
                                    onVerifyMetrics?(checkResult)
                                    // Stop or pause during verification leaves the receipt unresolved.
                                    if checkResult.reason == "interrupted" {
                                        finishOnMain(.unknown(
                                            receipt: current, code: "interrupted",
                                            reason: "Stopped while checking whether the action went through."
                                        ))
                                        return
                                    }
                                    if checkResult.ok, let ref = checkResult.evidenceRefs.first {
                                        let verified = (try? receiptStore.advance(
                                            id: current.id, expected: current.state, to: .verified,
                                            evidence: ReceiptEvidence(
                                                evidenceRef: ref, readBack: true,
                                                reason: .verified, code: "ok", effect: .confirmed, outcome: .verified
                                            )
                                        )) ?? current
                                        finishOnMain(.confirmed(receipt: verified, evidenceRef: ref))
                                        return
                                    }
                                    if !fromAck, checkResult.provenAbsent, !current.isProtected,
                                       let ref = checkResult.evidenceRefs.first {
                                        let failed = (try? receiptStore.advance(
                                            id: current.id, expected: current.state, to: .failed,
                                            evidence: ReceiptEvidence(
                                                evidenceRef: ref, readBack: true,
                                                reason: .failed, code: "proven_absent", effect: ReceiptEffect.none, outcome: .failed
                                            )
                                        )) ?? current
                                        finishOnMain(.rejected(
                                            receipt: failed, code: "proven_absent",
                                            reason: "Confirmed the action was not applied.", canRetry: true
                                        ))
                                        return
                                    }
                                    let noticeCode = (!fromAck && current.isProtected && checkResult.provenAbsent)
                                        ? "protected_action_uncertain"
                                        : checkResult.reason
                                    let blocked = (try? receiptStore.advance(
                                        id: current.id, expected: current.state, to: .blocked,
                                        evidence: ReceiptEvidence(
                                            reason: .manualReconciliationRequired,
                                            code: ReceiptPrivacy.safeToken(noticeCode),
                                            effect: .possible, outcome: .blocked
                                        )
                                    )) ?? current
                                    let notice = FastPathOperatorNotice.unresolved(
                                        receipt: blocked, code: noticeCode, stepIndex: stepIndex
                                    )
                                    finishOnMain(.unknown(receipt: blocked, code: noticeCode, reason: notice.plainMessage), notice: notice)
                                }
                            }
                        }
                    }
                    if useAsyncDispatch {
                        dispatcher.dispatchWithOutcomeAsync(
                            envelope: envelope, status: status, grant: grant,
                            startedAt: startedAt, deadlineAt: deadlineAt,
                            completion: handleDispatchOutcome
                        )
                    } else {
                        let dispatchOutcome = dispatcher.dispatchWithOutcome(
                            envelope: envelope, status: status, grant: grant,
                            startedAt: startedAt, deadlineAt: deadlineAt
                        )
                        handleDispatchOutcome(dispatchOutcome)
                    }
                }
            }
            if let signalRelay {
                signalRelay.waitForSubscribe(timeoutNs: subscribeTimeoutNs, onReady: enterDispatchPhase)
            } else {
                enterDispatchPhase()
            }
        }
    }

    /// Result of preparing one step right before execution in `executeLateBoundBatch`.
    enum LateBoundStepPreparation {
        case ready(
            envelope: CommandEnvelope,
            checks: [VerificationCheck],
            grant: FastPathGrant? = nil,
            requestDigestOverride: String? = nil
        )
        case stop(code: String, isProtected: Bool, message: String)
    }

    /// Executes a `.batch` envelope by expanding it with `expandedBatchSteps()`
    /// so recorded steps can never diverge from the batch. Verifies the saved
    /// intent digest for every step in the prefix before skipping it.
    static func executeBatch(
        batchEnvelope: CommandEnvelope,
        dispatcher: FastPathDispatcher,
        receiptStore: FastPathReceiptStore,
        checksByStep: [Int: [VerificationCheck]],
        readers: [String: IndependentStateReader],
        stepGrants: [Int: FastPathGrant] = [:],
        status: FastPathEnvelopeStatus = .typed,
        isStopped: @escaping () -> Bool = { false },
        isPaused: @escaping () -> Bool = { false },
        clockNs: @escaping () -> UInt64 = {
            UInt64(max(0, ProcessInfo.processInfo.systemUptime * 1_000_000_000.0))
        },
        waitNs: UInt64 = FastPathVerifier.verifyWaitNs,
        pollDelaysMs: [UInt64] = FastPathVerifier.pollDelaysMs,
        attemptOnce: Bool = false,
        workQueue: DispatchQueue = defaultWorkQueue,
        operatorReport: ((FastPathOperatorNotice) -> Void)? = nil,
        completion: @escaping (FastPathBatchResult) -> Void
    ) {
        func discardAllGrants(from index: Int = 0) {
            for (k, g) in stepGrants where k >= index { dispatcher.discardGrant(g) }
        }
        guard batchEnvelope.verb == .batch,
              !batchWritesFile(batchEnvelope),
              let steps = batchEnvelope.expandedBatchSteps(), !steps.isEmpty else {
            DispatchQueue.main.async {
                discardAllGrants()
                completion(FastPathBatchResult(
                    batchID: "invalid", verifiedPrefix: [], stoppedAtStep: 0, outcomes: [],
                    notice: FastPathOperatorNotice(
                        code: "invalid_batch", receiptID: nil, stepIndex: 0, isProtected: false,
                        plainMessage: "Stopped at step 1: This batch cannot run on the fast path."
                    )
                ))
            }
            return
        }
        executeBatchCore(
            batchIDProvider: { receiptStore.batchID(for: batchEnvelope.idempotencyKey) },
            runIDProvider: { receiptStore.runID(for: batchEnvelope.request) },
            stepVerbs: steps.map { $0.verb.rawValue },
            stepDigestsProvider: { steps.map { receiptStore.requestDigest(for: $0) } },
            dispatcher: dispatcher,
            receiptStore: receiptStore,
            checksByStep: checksByStep,
            readers: readers,
            status: status,
            useAsyncDispatch: false,
            isStopped: isStopped,
            isPaused: isPaused,
            clockNs: clockNs,
            waitNs: waitNs,
            pollDelaysMs: pollDelaysMs,
            attemptOnce: attemptOnce,
            workQueue: workQueue,
            discardRemainingGrants: discardAllGrants,
            prepareStep: { index, ready in
                ready(.ready(
                    envelope: steps[index],
                    checks: checksByStep[index] ?? [],
                    grant: stepGrants[index],
                    requestDigestOverride: nil
                ))
            },
            afterStepVerified: nil,
            progressTracker: nil,
            signalSource: nil,
            signalScopeForStep: nil,
            subscribeTimeoutNs: ChangeSignalDefaults.subscribeTimeoutNs,
            onVerifyMetrics: nil,
            onSignalRelay: nil,
            operatorReport: operatorReport,
            completion: completion
        )
    }

    /// Runs a sequence of steps whose envelopes and element tokens are grounded
    /// just before each step runs, sharing the exact receipt-resume, reconciliation,
    /// and prefix-stop loop with `executeBatch`. Guarantees `completion` fires once.
    static func executeLateBoundBatch(
        batchID: String,
        runID: String,
        stepVerbs: [String],
        stepDigests: [String?],
        dispatcher: FastPathDispatcher,
        receiptStore: FastPathReceiptStore,
        checksByStep: [Int: [VerificationCheck]],
        readers: [String: IndependentStateReader],
        status: FastPathEnvelopeStatus = .typed,
        useAsyncDispatch: Bool = true,
        isStopped: @escaping () -> Bool = { false },
        isPaused: @escaping () -> Bool = { false },
        clockNs: @escaping () -> UInt64 = {
            UInt64(max(0, ProcessInfo.processInfo.systemUptime * 1_000_000_000.0))
        },
        waitNs: UInt64 = FastPathVerifier.verifyWaitNs,
        pollDelaysMs: [UInt64] = FastPathVerifier.pollDelaysMs,
        attemptOnce: Bool = false,
        workQueue: DispatchQueue = defaultWorkQueue,
        progressTracker: FastPathBatchTracker? = nil,
        signalSource: ChangeSignalSource? = nil,
        signalScopeForStep: ((CommandEnvelope, [VerificationCheck]) -> ChangeSignalScope?)? = nil,
        subscribeTimeoutNs: UInt64 = ChangeSignalDefaults.subscribeTimeoutNs,
        onVerifyMetrics: ((VerificationResult) -> Void)? = nil,
        onSignalRelay: ((ChangeSignalRelay) -> Void)? = nil,
        prepareStep: @escaping (Int, @escaping (LateBoundStepPreparation) -> Void) -> Void,
        afterStepVerified: ((Int, @escaping (String?) -> Void) -> Void)? = nil,
        operatorReport: ((FastPathOperatorNotice) -> Void)? = nil,
        completion: @escaping (FastPathBatchResult) -> Void
    ) {
        executeBatchCore(
            batchIDProvider: { batchID },
            runIDProvider: { runID },
            stepVerbs: stepVerbs,
            stepDigestsProvider: { stepDigests },
            dispatcher: dispatcher,
            receiptStore: receiptStore,
            checksByStep: checksByStep,
            readers: readers,
            status: status,
            useAsyncDispatch: useAsyncDispatch,
            isStopped: isStopped,
            isPaused: isPaused,
            clockNs: clockNs,
            waitNs: waitNs,
            pollDelaysMs: pollDelaysMs,
            attemptOnce: attemptOnce,
            workQueue: workQueue,
            discardRemainingGrants: { _ in },
            prepareStep: prepareStep,
            afterStepVerified: afterStepVerified,
            progressTracker: progressTracker,
            signalSource: signalSource,
            signalScopeForStep: signalScopeForStep,
            subscribeTimeoutNs: subscribeTimeoutNs,
            onVerifyMetrics: onVerifyMetrics,
            onSignalRelay: onSignalRelay,
            operatorReport: operatorReport,
            completion: completion
        )
    }

    private static func executeBatchCore(
        batchIDProvider: @escaping () -> String?,
        runIDProvider: @escaping () -> String?,
        stepVerbs: [String],
        stepDigestsProvider: @escaping () -> [String?],
        dispatcher: FastPathDispatcher,
        receiptStore: FastPathReceiptStore,
        checksByStep: [Int: [VerificationCheck]],
        readers: [String: IndependentStateReader],
        status: FastPathEnvelopeStatus,
        useAsyncDispatch: Bool,
        isStopped: @escaping () -> Bool,
        isPaused: @escaping () -> Bool,
        clockNs: @escaping () -> UInt64,
        waitNs: UInt64,
        pollDelaysMs: [UInt64],
        attemptOnce: Bool,
        workQueue: DispatchQueue,
        discardRemainingGrants: @escaping (Int) -> Void,
        prepareStep: @escaping (Int, @escaping (LateBoundStepPreparation) -> Void) -> Void,
        afterStepVerified: ((Int, @escaping (String?) -> Void) -> Void)?,
        progressTracker: FastPathBatchTracker?,
        signalSource: ChangeSignalSource?,
        signalScopeForStep: ((CommandEnvelope, [VerificationCheck]) -> ChangeSignalScope?)?,
        subscribeTimeoutNs: UInt64,
        onVerifyMetrics: ((VerificationResult) -> Void)?,
        onSignalRelay: ((ChangeSignalRelay) -> Void)?,
        operatorReport: ((FastPathOperatorNotice) -> Void)?,
        completion: @escaping (FastPathBatchResult) -> Void
    ) {
        var didComplete = false
        func finish(_ result: FastPathBatchResult, notice: FastPathOperatorNotice? = nil) {
            DispatchQueue.main.async {
                guard !didComplete else { return }
                didComplete = true
                if let notice { operatorReport?(notice) }
                completion(result)
            }
        }
        func finishAlreadyOnMain(_ result: FastPathBatchResult) {
            guard !didComplete else { return }
            didComplete = true
            completion(result)
        }

        guard !stepVerbs.isEmpty else {
            finish(FastPathBatchResult(
                batchID: "invalid", verifiedPrefix: [], stoppedAtStep: 0, outcomes: [],
                notice: FastPathOperatorNotice(
                    code: "invalid_batch", receiptID: nil, stepIndex: 0, isProtected: false,
                    plainMessage: "Stopped at step 1: This batch cannot run on the fast path."
                )
            ))
            return
        }

        workQueue.async {
            guard let batchID = batchIDProvider(),
                  let runID = runIDProvider() else {
                DispatchQueue.main.async {
                    discardRemainingGrants(0)
                    finishAlreadyOnMain(FastPathBatchResult(
                        batchID: "unavailable", verifiedPrefix: [], stoppedAtStep: 0, outcomes: [],
                        notice: FastPathOperatorNotice(
                            code: "receipt_key_unavailable", receiptID: nil, stepIndex: 0, isProtected: false,
                            plainMessage: "Stopped at step 1: Could not access the receipt key, so the batch was not run."
                        )
                    ))
                }
                return
            }

            let tracker = progressTracker ?? FastPathBatchTracker()
            let stepDigests = stepDigestsProvider()
            var outcomes: [FastPathExecutionOutcome] = []
            var startIndex = 0

            while startIndex < stepVerbs.count {
                guard let existing = receiptStore.latestReceipt(batchID: batchID, stepIndex: startIndex) else {
                    tracker.setStep(startIndex, receiptID: nil)
                    break
                }
                tracker.setStep(startIndex, receiptID: existing.id)
                guard startIndex < stepDigests.count,
                      let expectedDigest = stepDigests[startIndex],
                      existing.requestDigest == expectedDigest,
                      existing.op == stepVerbs[startIndex] else {
                    let notice = FastPathOperatorNotice.unresolved(
                        receipt: existing, code: "batch_plan_mismatch", stepIndex: startIndex
                    )
                    outcomes.append(.unknown(receipt: existing, code: "batch_plan_mismatch", reason: notice.plainMessage))
                    DispatchQueue.main.async { discardRemainingGrants(startIndex) }
                    finish(FastPathBatchResult(
                        batchID: batchID, verifiedPrefix: tracker.snapshot().verifiedPrefix,
                        stoppedAtStep: startIndex, outcomes: outcomes, notice: notice
                    ), notice: notice)
                    return
                }
                if existing.state == .verified {
                    tracker.appendVerified(startIndex)
                    outcomes.append(.confirmed(receipt: existing, evidenceRef: existing.checkRef ?? "verified"))
                    startIndex += 1
                    continue
                }
                if existing.state == .prepared {
                    _ = try? receiptStore.advance(
                        id: existing.id, expected: .prepared, to: .failed,
                        evidence: ReceiptEvidence(reason: .abandonedOnRestart, code: "abandoned_on_restart", effect: ReceiptEffect.none, outcome: .failed)
                    )
                    tracker.setStep(startIndex, receiptID: nil)
                    break
                }
                if existing.isUnresolved {
                    let stoppedOnMain: () -> Bool = {
                        Thread.isMainThread ? isStopped() : DispatchQueue.main.sync(execute: isStopped)
                    }
                    let rec = FastPathRecovery.reconcileOne(
                        store: receiptStore, receipt: existing,
                        checks: checksByStep[startIndex] ?? [], readers: readers,
                        clockNs: clockNs, isStopped: stoppedOnMain
                    )
                    switch rec {
                    case .resolved(let item) where item.state == .verified:
                        let updated = receiptStore.getReceipt(id: existing.id) ?? existing
                        tracker.appendVerified(startIndex)
                        outcomes.append(.confirmed(receipt: updated, evidenceRef: item.evidenceRef ?? "verified"))
                        startIndex += 1
                        continue
                    case .resolved(let item) where item.state == .failed && !existing.isProtected:
                        tracker.setStep(startIndex, receiptID: nil)
                        break
                    case .resolved:
                        let updated = receiptStore.getReceipt(id: existing.id) ?? existing
                        let notice = FastPathOperatorNotice.unresolved(
                            receipt: updated, code: "protected_action_uncertain", stepIndex: startIndex
                        )
                        outcomes.append(.unknown(receipt: updated, code: "protected_action_uncertain", reason: notice.plainMessage))
                        DispatchQueue.main.async { discardRemainingGrants(startIndex) }
                        finish(FastPathBatchResult(
                            batchID: batchID, verifiedPrefix: tracker.snapshot().verifiedPrefix,
                            stoppedAtStep: startIndex, outcomes: outcomes, notice: notice
                        ), notice: notice)
                        return
                    case .unresolved(let item, let notice):
                        let updated = receiptStore.getReceipt(id: existing.id) ?? existing
                        let reason = notice?.plainMessage ?? item.reason
                        outcomes.append(.unknown(receipt: updated, code: item.reason, reason: reason))
                        DispatchQueue.main.async { discardRemainingGrants(startIndex) }
                        finish(FastPathBatchResult(
                            batchID: batchID, verifiedPrefix: tracker.snapshot().verifiedPrefix,
                            stoppedAtStep: startIndex, outcomes: outcomes, notice: notice
                        ), notice: notice)
                        return
                    }
                }
                tracker.setStep(startIndex, receiptID: nil)
                break
            }

            func runNext(_ index: Int) {
                guard index < stepVerbs.count else {
                    let result = FastPathBatchResult(
                        batchID: batchID, verifiedPrefix: tracker.snapshot().verifiedPrefix,
                        stoppedAtStep: nil, outcomes: outcomes, notice: nil
                    )
                    if Thread.isMainThread {
                        finishAlreadyOnMain(result)
                    } else {
                        finish(result)
                    }
                    return
                }
                tracker.setStep(index, receiptID: nil)
                DispatchQueue.main.async {
                    guard !didComplete else { return }
                    if isStopped() || isPaused() {
                        discardRemainingGrants(index)
                        finishAlreadyOnMain(FastPathBatchResult(
                            batchID: batchID, verifiedPrefix: tracker.snapshot().verifiedPrefix,
                            stoppedAtStep: index, outcomes: outcomes, notice: nil
                        ))
                        return
                    }
                    prepareStep(index) { prep in
                        DispatchQueue.main.async {
                            guard !didComplete else { return }
                            if isStopped() || isPaused() {
                                if case .ready(_, _, let grant, _) = prep {
                                    dispatcher.discardGrant(grant)
                                }
                                discardRemainingGrants(index)
                                finishAlreadyOnMain(FastPathBatchResult(
                                    batchID: batchID, verifiedPrefix: tracker.snapshot().verifiedPrefix,
                                    stoppedAtStep: index, outcomes: outcomes, notice: nil
                                ))
                                return
                            }
                            switch prep {
                            case .stop(let code, let isProtected, let message):
                                discardRemainingGrants(index)
                                let notice = FastPathOperatorNotice(
                                    code: code, receiptID: nil, stepIndex: index,
                                    isProtected: isProtected, plainMessage: message
                                )
                                finishAlreadyOnMain(FastPathBatchResult(
                                    batchID: batchID, verifiedPrefix: tracker.snapshot().verifiedPrefix,
                                    stoppedAtStep: index, outcomes: outcomes, notice: notice
                                ))
                            case .ready(let envelope, let checks, let grant, let digestOverride):
                                executeStep(
                                    envelope: envelope, dispatcher: dispatcher, receiptStore: receiptStore,
                                    checks: checks, readers: readers, status: status,
                                    grant: grant, batchID: batchID, stepIndex: index, runID: runID,
                                    requestDigestOverride: digestOverride,
                                    isStopped: isStopped, isPaused: isPaused, clockNs: clockNs,
                                    waitNs: waitNs, pollDelaysMs: pollDelaysMs, attemptOnce: attemptOnce,
                                    workQueue: workQueue, useAsyncDispatch: useAsyncDispatch,
                                    signalSource: signalSource,
                                    signalScope: signalScopeForStep?(envelope, checks),
                                    subscribeTimeoutNs: subscribeTimeoutNs,
                                    onVerifyMetrics: onVerifyMetrics,
                                    onSignalRelay: onSignalRelay,
                                    onReceipt: { receiptID in
                                        tracker.setReceiptID(receiptID)
                                    },
                                    operatorReport: operatorReport
                                ) { outcome in
                                    guard !didComplete else { return }
                                    outcomes.append(outcome)
                                    switch outcome {
                                    case .confirmed:
                                        tracker.appendVerified(index)
                                        if let afterStepVerified, index + 1 < stepVerbs.count {
                                            afterStepVerified(index) { stopCode in
                                                DispatchQueue.main.async {
                                                    guard !didComplete else { return }
                                                    if let stopCode {
                                                        discardRemainingGrants(index + 1)
                                                        let stopIndex = index + 1
                                                        let notice = FastPathOperatorNotice(
                                                            code: stopCode, receiptID: nil, stepIndex: stopIndex,
                                                            isProtected: false,
                                                            plainMessage: "Stopped after step \(index + 1): \(stopCode)."
                                                        )
                                                        finishAlreadyOnMain(FastPathBatchResult(
                                                            batchID: batchID, verifiedPrefix: tracker.snapshot().verifiedPrefix,
                                                            stoppedAtStep: stopIndex, outcomes: outcomes, notice: notice
                                                        ))
                                                        return
                                                    }
                                                    runNext(index + 1)
                                                }
                                            }
                                        } else {
                                            runNext(index + 1)
                                        }
                                    case .rejected(let receipt, let code, let reason, _):
                                        discardRemainingGrants(index + 1)
                                        let notice = FastPathOperatorNotice(
                                            code: code, receiptID: receipt?.id, stepIndex: index,
                                            isProtected: grant != nil,
                                            plainMessage: "Stopped at step \(index + 1): \(reason)"
                                        )
                                        finishAlreadyOnMain(FastPathBatchResult(
                                            batchID: batchID, verifiedPrefix: tracker.snapshot().verifiedPrefix,
                                            stoppedAtStep: index, outcomes: outcomes, notice: notice
                                        ))
                                    case .unknown(let receipt, let code, let reason):
                                        discardRemainingGrants(index + 1)
                                        let notice = FastPathOperatorNotice(
                                            code: code, receiptID: receipt.id, stepIndex: index,
                                            isProtected: receipt.isProtected, plainMessage: reason
                                        )
                                        finishAlreadyOnMain(FastPathBatchResult(
                                            batchID: batchID, verifiedPrefix: tracker.snapshot().verifiedPrefix,
                                            stoppedAtStep: index, outcomes: outcomes, notice: notice
                                        ))
                                    }
                                }
                            }
                        }
                    }
                }
            }
            runNext(startIndex)
        }
    }
}

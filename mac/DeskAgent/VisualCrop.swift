import CoreFoundation
import CoreGraphics
import CryptoKit
import Darwin
import Foundation
import ImageIO
import UniformTypeIdentifiers

// MARK: - Limits & error type

/// Limits for a single redacted visual crop.
/// - `maxElements` raises driver 0.55.0's default 250-node walk so large windows are not
///   needlessly refused as truncated before redaction completeness can be proven.
/// - `maxSourcePixels` / `maxSourceEncodedBytes` cap pre-decode input to bound memory
///   against decompression bombs (matching `src/deskagent/drivers/desktop/frames.py`).
/// - `maxCropWidth` / `maxCropHeight` (1280px) keep one crop readable without oversized
///   pixel payloads; `maxEncodedBytes` (512 KiB) bounds the final PNG after encoding.
/// - `maxDownscaleSteps` (5) at `downscaleFactor` (0.75) lets an oversized PNG shrink
///   down while never letting half a crop pixel exceed 1.0 logical point on either axis.
/// - `maxLedgerEntries` (128) bounds the in-memory upload-suppression ledger, and
///   `inFlightTimeoutSeconds` (30s) lets abandoned upload tickets lapse safely.
/// - `maxScaleAxisDrift` / `maxScaleAxisSkew` (5%) allow minor integer rounding on
///   fractional window frames while rejecting 1x/2x mismatches and anisotropic scaling.
enum VisualCropLimits {
    static let maxElements = 2_000
    static let maxSourcePixels = 16_000_000
    static let maxSourceEncodedBytes = 24 * 1024 * 1024
    static let maxCropWidth = 1_280
    static let maxCropHeight = 1_280
    static let maxEncodedBytes = 512 * 1024
    static let maxDownscaleSteps = 5
    static let downscaleFactor = 0.75
    static let maxLedgerEntries = 128
    static let inFlightTimeoutSeconds: TimeInterval = 30.0
    static let maxScaleAxisDrift = 0.05
    static let maxScaleAxisSkew = 0.05
    static let maxStoredCropMetadata = 64
}

/// Typed failure used with `Result` across CU-12 (no global `String: Error` conformance).
struct VisualCropFailure: Error, Equatable {
    let code: String
    let maskCount: Int

    init(_ code: String, maskCount: Int = 0) {
        self.code = code
        self.maskCount = maskCount
    }
}

// MARK: - Trigger & transform

/// Explicit trigger binding a CU-11 `.visualNeeded` outcome to the exact window it came from.
struct VisualCropTrigger: Equatable {
    let result: GroundingResult
    let pid: pid_t
    let windowID: Int

    init(result: GroundingResult, pid: pid_t, windowID: Int) {
        self.result = result
        self.pid = pid
        self.windowID = windowID
    }
}

/// One crop pixel mapped into all three coordinate spaces without double-applying DPI.
struct VisualCropPoint: Equatable {
    /// Window-local screenshot pixels (what `cua-driver 0.55.0` click `x`/`y` expects).
    let windowPixelX: Int
    let windowPixelY: Int
    /// Window-local logical points (`windowPixelCenter / pixelsPerPoint`).
    let windowPointX: Double
    let windowPointY: Double
    /// Global Quartz screen points (top-left origin; may be negative on secondary displays).
    let globalPointX: Double
    let globalPointY: Double
}

/// Immutable transform for one encoded crop image.
///
/// Mirrors `src/deskagent/drivers/desktop/frames.py`:
/// - Three separate spaces: encoded crop pixels `(encodedWidth, encodedHeight)`,
///   window screenshot pixels `(sourceWidth, sourceHeight)` with crop rect
///   `(cropX, cropY, cropWidth, cropHeight)`, and logical window/global points.
/// - Pixel-center forward mapping:
///   `px = cropX + (x + 0.5) * cropWidth / encodedWidth`
///   with integer floor for driver click coordinates.
/// - `pixelsPerPointX` and `pixelsPerPointY` are derived from the decoded image size
///   and the window bounds per axis; DPI is never applied a second time.
/// - Points outside the crop are refused (`nil`), never clamped.
struct VisualCropTransform: Equatable {
    let sourceWidth: Int
    let sourceHeight: Int
    let cropX: Int
    let cropY: Int
    let cropWidth: Int
    let cropHeight: Int
    let encodedWidth: Int
    let encodedHeight: Int
    let windowBounds: SceneGeometry
    let expectedScale: Double
    let pixelsPerPointX: Double
    let pixelsPerPointY: Double

    static func validated(
        sourceWidth: Int,
        sourceHeight: Int,
        cropX: Int,
        cropY: Int,
        cropWidth: Int,
        cropHeight: Int,
        encodedWidth: Int,
        encodedHeight: Int,
        windowBounds: SceneGeometry,
        expectedScale: Double
    ) -> Result<VisualCropTransform, VisualCropFailure> {
        guard sourceWidth > 0, sourceHeight > 0,
              cropWidth > 0, cropHeight > 0,
              encodedWidth > 0, encodedHeight > 0 else {
            return .failure(VisualCropFailure("invalid_image_dimensions"))
        }
        guard cropX >= 0, cropY >= 0,
              cropX + cropWidth <= sourceWidth,
              cropY + cropHeight <= sourceHeight else {
            return .failure(VisualCropFailure("crop_out_of_bounds"))
        }
        guard windowBounds.isValid, windowBounds.width > 0, windowBounds.height > 0 else {
            return .failure(VisualCropFailure("invalid_window_bounds"))
        }
        guard expectedScale.isFinite, expectedScale > 0 else {
            return .failure(VisualCropFailure("invalid_scale"))
        }
        let pppX = Double(sourceWidth) / windowBounds.width
        let pppY = Double(sourceHeight) / windowBounds.height
        guard pppX.isFinite, pppY.isFinite, pppX > 0, pppY > 0 else {
            return .failure(VisualCropFailure("invalid_scale"))
        }
        let maxPPP = max(pppX, pppY)
        if abs(pppX - pppY) / maxPPP > VisualCropLimits.maxScaleAxisSkew {
            return .failure(VisualCropFailure("inconsistent_scale"))
        }
        if abs(pppX - expectedScale) / expectedScale > VisualCropLimits.maxScaleAxisDrift
            || abs(pppY - expectedScale) / expectedScale > VisualCropLimits.maxScaleAxisDrift {
            return .failure(VisualCropFailure("scale_mismatch"))
        }
        return .success(VisualCropTransform(
            sourceWidth: sourceWidth,
            sourceHeight: sourceHeight,
            cropX: cropX,
            cropY: cropY,
            cropWidth: cropWidth,
            cropHeight: cropHeight,
            encodedWidth: encodedWidth,
            encodedHeight: encodedHeight,
            windowBounds: windowBounds,
            expectedScale: expectedScale,
            pixelsPerPointX: pppX,
            pixelsPerPointY: pppY
        ))
    }

    /// Maps an encoded crop pixel to window screenshot pixels, window points, and global points.
    /// Returns `nil` for any coordinate outside `[0, encodedWidth) x [0, encodedHeight)`.
    func mapPixel(x: Int, y: Int) -> VisualCropPoint? {
        guard x >= 0, x < encodedWidth, y >= 0, y < encodedHeight else {
            return nil
        }
        let numX = Int64(cropX) * 2 * Int64(encodedWidth) + (2 * Int64(x) + 1) * Int64(cropWidth)
        let denX = 2 * Int64(encodedWidth)
        let winPxX = Int(numX / denX)

        let numY = Int64(cropY) * 2 * Int64(encodedHeight) + (2 * Int64(y) + 1) * Int64(cropHeight)
        let denY = 2 * Int64(encodedHeight)
        let winPxY = Int(numY / denY)

        let fracPxX = Double(cropX) + (Double(x) + 0.5) * Double(cropWidth) / Double(encodedWidth)
        let fracPxY = Double(cropY) + (Double(y) + 0.5) * Double(cropHeight) / Double(encodedHeight)
        let winPtX = fracPxX / pixelsPerPointX
        let winPtY = fracPxY / pixelsPerPointY
        let globalPtX = windowBounds.x + winPtX
        let globalPtY = windowBounds.y + winPtY

        guard winPxX >= cropX, winPxX < cropX + cropWidth,
              winPxY >= cropY, winPxY < cropY + cropHeight,
              winPxX >= 0, winPxX < sourceWidth,
              winPxY >= 0, winPxY < sourceHeight,
              winPtX.isFinite, winPtY.isFinite,
              globalPtX.isFinite, globalPtY.isFinite else {
            return nil
        }
        return VisualCropPoint(
            windowPixelX: winPxX,
            windowPixelY: winPxY,
            windowPointX: winPtX,
            windowPointY: winPtY,
            globalPointX: globalPtX,
            globalPointY: globalPtY
        )
    }

    /// Maps a window screenshot pixel back into encoded crop pixels, refusing out-of-crop points.
    func cropPixel(forWindowPixelX wx: Int, windowPixelY wy: Int) -> (x: Int, y: Int)? {
        guard wx >= cropX, wx < cropX + cropWidth,
              wy >= cropY, wy < cropY + cropHeight else {
            return nil
        }
        let encX = Int((Int64(wx - cropX) * Int64(encodedWidth)) / Int64(cropWidth))
        let encY = Int((Int64(wy - cropY) * Int64(encodedHeight)) / Int64(cropHeight))
        guard encX >= 0, encX < encodedWidth, encY >= 0, encY < encodedHeight else {
            return nil
        }
        return (encX, encY)
    }

    /// Global Quartz point corresponding to a window screenshot pixel inside this crop.
    /// Returns `nil` if the pixel lies outside the crop rectangle.
    func globalPoint(forWindowPixelX wx: Int, windowPixelY wy: Int) -> CGPoint? {
        guard wx >= cropX, wx < cropX + cropWidth,
              wy >= cropY, wy < cropY + cropHeight,
              wx >= 0, wx < sourceWidth,
              wy >= 0, wy < sourceHeight else {
            return nil
        }
        let gx = windowBounds.x + (Double(wx) + 0.5) / pixelsPerPointX
        let gy = windowBounds.y + (Double(wy) + 0.5) / pixelsPerPointY
        guard gx.isFinite, gy.isFinite else { return nil }
        return CGPoint(x: gx, y: gy)
    }

    /// Maps a global Quartz point back into encoded crop pixels, refusing out-of-crop points.
    func cropPixel(forGlobalPoint point: CGPoint) -> (x: Int, y: Int)? {
        guard point.x.isFinite, point.y.isFinite else { return nil }
        let localPtX = Double(point.x) - windowBounds.x
        let localPtY = Double(point.y) - windowBounds.y
        let pxX = localPtX * pixelsPerPointX
        let pxY = localPtY * pixelsPerPointY
        guard pxX.isFinite, pxY.isFinite else { return nil }
        let encX = Int(floor((pxX - Double(cropX)) * Double(encodedWidth) / Double(cropWidth)))
        let encY = Int(floor((pxY - Double(cropY)) * Double(encodedHeight) / Double(cropHeight)))
        guard encX >= 0, encX < encodedWidth, encY >= 0, encY < encodedHeight else {
            return nil
        }
        return (encX, encY)
    }

    /// Canonical geometry string hashed into the upload-suppression digest.
    func canonicalGeometryString() -> String {
        [
            String(format: "%.6f", windowBounds.x),
            String(format: "%.6f", windowBounds.y),
            String(format: "%.6f", windowBounds.width),
            String(format: "%.6f", windowBounds.height),
            String(format: "%.6f", expectedScale),
            "\(sourceWidth)x\(sourceHeight)",
            "\(cropX),\(cropY),\(cropWidth),\(cropHeight)",
            "\(encodedWidth)x\(encodedHeight)",
        ].joined(separator: "|")
    }
}

// MARK: - Binding & prepared output

/// Identity and geometry snapshot bound to a prepared visual crop.
struct VisualCropBinding: Equatable {
    let pid: pid_t
    let processStartNs: Int
    let windowID: Int
    let bundleID: String
    let windowBounds: SceneGeometry
    let scale: Double
    let sessionEpoch: Int
    let snapshotID: String
    let observationRevision: UInt64
    let turnID: Int
}

/// Scope key partitioning the upload-once ledger by task, provider, user, and window.
struct VisualCropScopeKey: Hashable {
    let taskID: String
    let provider: String
    let userID: String
    let pid: pid_t
    let windowID: Int

    var isValid: Bool {
        !taskID.isEmpty && !provider.isEmpty && !userID.isEmpty && pid > 0 && windowID > 0
    }
}

/// Opaque ticket returned by `prepare` so callers separate "prepared" from "sent".
/// Only `markSent(ticket)` before expiry commits `(digest, revision)` as uploaded;
/// failure, cancellation, or timeout releases the in-flight slot so a retry is not suppressed.
struct VisualCropUploadTicket: Equatable {
    fileprivate let id: UUID
    let scope: VisualCropScopeKey
    let digest: String
    let frameRevision: UInt64
    let frameID: String
}

/// Masked crop ready for one upload, paired with its exact transform and identity binding.
struct VisualCropPrepared: Equatable {
    let frameID: String
    let frameRevision: UInt64
    let digest: String
    let imageData: Data
    let mimeType: String
    let transform: VisualCropTransform
    let binding: VisualCropBinding
    let maskCount: Int

    var pixelWidth: Int { transform.encodedWidth }
    var pixelHeight: Int { transform.encodedHeight }
    var byteCount: Int { imageData.count }
}

/// Exhaustive outcome of one visual crop request.
enum VisualCropResult: Equatable {
    case prepared(VisualCropPrepared, ticket: VisualCropUploadTicket)
    case unchanged(frameID: String, frameRevision: UInt64, maskCount: Int)
    case refused(code: String, maskCount: Int)

    var outcomeName: String {
        switch self {
        case .prepared: return "prepared"
        case .unchanged: return "unchanged"
        case .refused: return "refused"
        }
    }

    var code: String {
        switch self {
        case .prepared: return "prepared"
        case .unchanged: return "unchanged"
        case .refused(let code, _): return code
        }
    }

    var maskCount: Int {
        switch self {
        case .prepared(let crop, _): return crop.maskCount
        case .unchanged(_, _, let count): return count
        case .refused(_, let count): return count
        }
    }

    var byteCount: Int {
        switch self {
        case .prepared(let crop, _): return crop.byteCount
        case .unchanged, .refused: return 0
        }
    }

    var pixelWidth: Int {
        switch self {
        case .prepared(let crop, _): return crop.pixelWidth
        case .unchanged, .refused: return 0
        }
    }

    var pixelHeight: Int {
        switch self {
        case .prepared(let crop, _): return crop.pixelHeight
        case .unchanged, .refused: return 0
        }
    }
}

// MARK: - Upload-once ledger

/// Thread-safe, bounded LRU ledger suppressing unchanged frames per `(task, provider, user, window)`.
///
/// Definition of `revision`:
/// A counter that incremented on every read would give identical frames new revisions and
/// defeat suppression. Instead, `frameRevision` is the per-scope **content-and-geometry
/// revision**: it starts at `1` for the first committed frame in a scope, stays unchanged
/// when the SHA-256 digest of `(maskedImageBytes, canonicalGeometry, maskCount)` matches
/// the last committed (`sent`) frame, and increments by `1` only when a frame with a new
/// digest is prepared and committed via `markSent`.
///
/// `prepared` and `sent` are strictly separated:
/// - While an upload is in flight (before `inFlightTimeout`), a second request for the same
///   scope returns `inFlight` so two concurrent callers never both upload.
/// - Abandoned in-flight reservations lapse after `inFlightTimeout`; a late `markSent` from
///   a lapsed ticket does nothing and returns `false`.
/// - `markFailed` / `markCancelled` releases the in-flight reservation without updating
///   `lastSent`, so the retry is not suppressed.
/// - Only an active `markSent` commits `(digest, frameRevision)` as uploaded.
final class VisualCropUploadLedger {
    enum ReserveOutcome: Equatable {
        case prepared(VisualCropUploadTicket)
        case unchanged(frameID: String, frameRevision: UInt64)
        case inFlight
        case invalidScope
    }

    private struct SentState {
        let digest: String
        let frameRevision: UInt64
        let frameID: String
    }

    private struct InFlightState {
        let id: UUID
        let digest: String
        let frameRevision: UInt64
        let frameID: String
        let expiresAt: TimeInterval
    }

    private struct ScopeEntry {
        var lastSent: SentState?
        var inFlight: InFlightState?
        var lastUsedSeq: UInt64
    }

    private let lock = NSLock()
    private let capacity: Int
    private let inFlightTimeout: TimeInterval
    private let now: () -> TimeInterval
    private var entries: [VisualCropScopeKey: ScopeEntry] = [:]
    private var usageSeq: UInt64 = 0

    init(
        capacity: Int = VisualCropLimits.maxLedgerEntries,
        inFlightTimeout: TimeInterval = VisualCropLimits.inFlightTimeoutSeconds,
        now: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }
    ) {
        self.capacity = max(1, capacity)
        self.inFlightTimeout = max(0.001, inFlightTimeout)
        self.now = now
    }

    static func computeDigest(
        imageData: Data,
        transform: VisualCropTransform,
        maskCount: Int
    ) -> String {
        var hasher = SHA256()
        let header = "cu12-v1|\(transform.canonicalGeometryString())|masks=\(maskCount)|len=\(imageData.count)|"
        hasher.update(data: Data(header.utf8))
        hasher.update(data: imageData)
        return hasher.finalize().map { String(format: "%02x", $0) }.joined()
    }

    static func frameID(for scope: VisualCropScopeKey, digest: String, frameRevision: UInt64) -> String {
        let material = "\(scope.taskID)|\(scope.provider)|\(scope.userID)|\(scope.pid)|\(scope.windowID)|\(frameRevision)|\(digest)"
        let hash = SHA256.hash(data: Data(material.utf8))
        let hex = hash.prefix(8).map { String(format: "%02x", $0) }.joined()
        return "vf_\(hex)"
    }

    func reserve(scope: VisualCropScopeKey, digest: String) -> ReserveOutcome {
        guard scope.isValid, !digest.isEmpty else {
            return .invalidScope
        }
        lock.lock()
        defer { lock.unlock() }
        let current = now()
        usageSeq &+= 1
        if var existing = entries[scope] {
            existing.lastUsedSeq = usageSeq
            if let pending = existing.inFlight, current >= pending.expiresAt {
                existing.inFlight = nil
            }
            if let sent = existing.lastSent, sent.digest == digest {
                entries[scope] = existing
                return .unchanged(frameID: sent.frameID, frameRevision: sent.frameRevision)
            }
            if existing.inFlight != nil {
                entries[scope] = existing
                return .inFlight
            }
            let nextRevision = (existing.lastSent?.frameRevision ?? 0) &+ 1
            let fid = Self.frameID(for: scope, digest: digest, frameRevision: nextRevision)
            let ticket = VisualCropUploadTicket(
                id: UUID(),
                scope: scope,
                digest: digest,
                frameRevision: nextRevision,
                frameID: fid
            )
            existing.inFlight = InFlightState(
                id: ticket.id,
                digest: digest,
                frameRevision: nextRevision,
                frameID: fid,
                expiresAt: current + inFlightTimeout
            )
            entries[scope] = existing
            return .prepared(ticket)
        }

        evictIfNeeded(currentTime: current)
        let revision: UInt64 = 1
        let fid = Self.frameID(for: scope, digest: digest, frameRevision: revision)
        let ticket = VisualCropUploadTicket(
            id: UUID(),
            scope: scope,
            digest: digest,
            frameRevision: revision,
            frameID: fid
        )
        entries[scope] = ScopeEntry(
            lastSent: nil,
            inFlight: InFlightState(
                id: ticket.id,
                digest: digest,
                frameRevision: revision,
                frameID: fid,
                expiresAt: current + inFlightTimeout
            ),
            lastUsedSeq: usageSeq
        )
        return .prepared(ticket)
    }

    @discardableResult
    func markSent(_ ticket: VisualCropUploadTicket) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        let current = now()
        guard var entry = entries[ticket.scope],
              let pending = entry.inFlight,
              pending.id == ticket.id else {
            return false
        }
        if current >= pending.expiresAt {
            entry.inFlight = nil
            entries[ticket.scope] = entry
            return false
        }
        usageSeq &+= 1
        entry.inFlight = nil
        entry.lastSent = SentState(
            digest: pending.digest,
            frameRevision: pending.frameRevision,
            frameID: pending.frameID
        )
        entry.lastUsedSeq = usageSeq
        entries[ticket.scope] = entry
        return true
    }

    @discardableResult
    func markFailed(_ ticket: VisualCropUploadTicket) -> Bool {
        releaseInFlight(ticket)
    }

    @discardableResult
    func markCancelled(_ ticket: VisualCropUploadTicket) -> Bool {
        releaseInFlight(ticket)
    }

    private func releaseInFlight(_ ticket: VisualCropUploadTicket) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        guard var entry = entries[ticket.scope],
              let pending = entry.inFlight,
              pending.id == ticket.id else {
            return false
        }
        usageSeq &+= 1
        entry.inFlight = nil
        entry.lastUsedSeq = usageSeq
        entries[ticket.scope] = entry
        return true
    }

    func clear() {
        lock.lock()
        entries.removeAll()
        lock.unlock()
    }

    var count: Int {
        lock.lock()
        defer { lock.unlock() }
        return entries.count
    }

    private func evictIfNeeded(currentTime: TimeInterval) {
        while entries.count >= capacity {
            let idleVictim = entries
                .filter {
                    guard let pending = $0.value.inFlight else { return true }
                    return currentTime >= pending.expiresAt
                }
                .min(by: { $0.value.lastUsedSeq < $1.value.lastUsedSeq })?.key
            let victim = idleVictim
                ?? entries.min(by: { $0.value.lastUsedSeq < $1.value.lastUsedSeq })?.key
            guard let victim else { break }
            entries.removeValue(forKey: victim)
        }
    }
}

// MARK: - Metadata-only store for pre-action validation (never stores image bytes)

struct VisualCropRecord: Equatable {
    let frameID: String
    let binding: VisualCropBinding
    let transform: VisualCropTransform
}

/// Keeps only geometry/binding metadata (never image bytes) for `FastPathDispatcher`
/// validation of `branch == "visual_crop"` pixel clicks.
final class VisualCropStore {
    private let lock = NSLock()
    private let capacity: Int
    private var records: [String: VisualCropRecord] = [:]
    private var order: [String] = []

    init(capacity: Int = VisualCropLimits.maxStoredCropMetadata) {
        self.capacity = max(1, capacity)
    }

    func record(frameID: String, binding: VisualCropBinding, transform: VisualCropTransform) {
        guard !frameID.isEmpty else { return }
        lock.lock()
        defer { lock.unlock() }
        records[frameID] = VisualCropRecord(frameID: frameID, binding: binding, transform: transform)
        order.removeAll { $0 == frameID }
        order.append(frameID)
        while order.count > capacity {
            let oldest = order.removeFirst()
            records.removeValue(forKey: oldest)
        }
    }

    func record(for frameID: String) -> VisualCropRecord? {
        lock.lock()
        defer { lock.unlock() }
        return records[frameID]
    }

    func invalidateWindow(pid: pid_t, windowID: Int) {
        lock.lock()
        defer { lock.unlock() }
        let removed = Set(records.values.filter {
            $0.binding.pid == pid && $0.binding.windowID == windowID
        }.map(\.frameID))
        for fid in removed {
            records.removeValue(forKey: fid)
        }
        order.removeAll { removed.contains($0) }
    }

    func clear() {
        lock.lock()
        records.removeAll()
        order.removeAll()
        lock.unlock()
    }
}

// MARK: - Strict parser for combined `get_window_state` reply (cua-driver 0.55.0)

/// Both raw frame spaces exposed by `cua-driver 0.55.0`:
/// - `screenshotFrame`: pixels of the screenshot in this response (click `x`/`y` space).
/// - `screenFrame`: global screen coordinates in logical points.
struct VisualCropRowFrames: Equatable {
    let screenFrame: CGRect?
    let screenshotFrame: CGRect?
    let hasMalformedFrame: Bool
}

/// Sensitive row extracted strictly in memory without retaining raw text or values.
struct VisualCropSensitiveElement: Equatable {
    let elementIndex: Int
    let isSecure: Bool
    let frames: VisualCropRowFrames
}

struct VisualCropParsedReply {
    let observation: GroundingObservation
    let sensitiveElements: [VisualCropSensitiveElement]
    let elementFramesByIndex: [Int: VisualCropRowFrames]
    let replyWindowBounds: SceneGeometry?
    let screenshotData: Data?
    let screenshotUnavailableCode: String?
    let parseErrorCode: String?
    let reportedPixelWidth: Int?
    let reportedPixelHeight: Int?
    let hasMalformedReportedSize: Bool
    let reportedFrameScale: Double?
    let hasMalformedFrameScale: Bool
    let coordinateFrameValid: Bool
    let screenshotFrameValid: Bool
}

enum VisualCropParser {
    private static let screenshotOmissionCodes: Set<String> = [
        "px_frame_mismatch",
        "px_capture_unavailable",
        "screen_locked",
    ]
    private static let secureFlagKeys: [String] = [
        "secure", "is_secure", "is_password", "password", "secret",
    ]
    /// Non-text / identifier / geometry / flag keys skipped when scanning row text fields.
    private static let nonTextKeys: Set<String> = [
        "element_token", "token", "element_index", "parent_index",
        "tab_id", "snapshot_id", "id", "uid", "ref",
        "frame", "screenshot_frame", "role", "subrole", "actions",
        "depth", "enabled", "is_enabled", "disabled", "visible", "focused",
        "secure", "is_secure", "is_password", "password", "secret", "is_form_submit",
    ]

    /// Builds `get_window_state` arguments for one combined tree + native-resolution window capture.
    /// Never requests `screenshot_out_file` or `zoom`.
    static func captureArguments(pid: pid_t, windowID: Int, timeout: TimeInterval) -> [String: Any] {
        [
            "pid": Int(pid),
            "window_id": windowID,
            "include_screenshot": true,
            "tree_format": "elements",
            "max_elements": VisualCropLimits.maxElements,
            "max_image_dimension": 0,
            "screenshot_format": "png",
            "timeout_ms": max(100, Int((timeout * 1_000.0).rounded())),
        ]
    }

    /// Parses one combined `get_window_state` reply strictly against driver 0.55.0's schema:
    /// - Reuses `GroundingTreeParser.parse` for structural tree fields (drops `value`).
    /// - Scans both `elements` and `observations`; refuses if either array is malformed or truncated.
    /// - Checks `is_password`, `password`, `secret`, `secure`, `is_secure`, role/subrole, and every
    ///   text field (including `label`, `value`, `title`, `description`, `placeholder`, `help`),
    ///   skipping identifiers such as tokens. Raw text is never retained or logged.
    /// - Requires `coordinate_frame == "window"`, `screenshot_frame_valid == true`, matching
    ///   `window_bounds`, valid `frame_scale` (when present), and exactly one MCP `image/png` block.
    static func parse(
        reply: DriverToolReply,
        pid: pid_t,
        windowID: Int,
        bundleID: String,
        processStartNs: Int,
        sessionEpoch: Int,
        revision: UInt64,
        isDocumentApp: Bool = false,
        documentHasText: Bool? = nil,
        isProtectedOSApp: Bool = false,
        isOwnPanel: Bool = false
    ) -> VisualCropParsedReply {
        let observation = GroundingTreeParser.parse(
            reply: reply,
            pid: pid,
            windowID: windowID,
            bundleID: bundleID,
            processStartNs: processStartNs,
            sessionEpoch: sessionEpoch,
            revision: revision,
            query: nil,
            isDocumentApp: isDocumentApp,
            documentHasText: documentHasText,
            isProtectedOSApp: isProtectedOSApp,
            isOwnPanel: isOwnPanel
        )

        func empty(_ code: String?, parseError: String? = nil) -> VisualCropParsedReply {
            VisualCropParsedReply(
                observation: observation,
                sensitiveElements: [],
                elementFramesByIndex: [:],
                replyWindowBounds: nil,
                screenshotData: nil,
                screenshotUnavailableCode: code,
                parseErrorCode: parseError,
                reportedPixelWidth: nil,
                reportedPixelHeight: nil,
                hasMalformedReportedSize: false,
                reportedFrameScale: nil,
                hasMalformedFrameScale: false,
                coordinateFrameValid: false,
                screenshotFrameValid: false
            )
        }

        if let unavailable = observation.unavailableCode {
            return empty(unavailable)
        }

        guard case .result(let optDict) = reply, let topDict = optDict else {
            return empty("no_reply")
        }
        let payload = (topDict["structuredContent"] as? [String: Any]) ?? topDict

        let rawCoordFrame = (payload["coordinate_frame"] as? String)
            ?? (topDict["coordinate_frame"] as? String)
        let coordinateFrameValid = (rawCoordFrame == "window")

        let rawValidFlag = payload["screenshot_frame_valid"] ?? topDict["screenshot_frame_valid"]
        let screenshotFrameValid = (rawValidFlag as? Bool) == true

        let rawWinBounds = payload["window_bounds"] ?? topDict["window_bounds"]
        let replyWindowBounds: SceneGeometry?
        if let parsedBounds = GroundingTreeParser.parseFrame(rawWinBounds),
           parsedBounds.width > 0, parsedBounds.height > 0 {
            replyWindowBounds = SceneGeometry(parsedBounds)
        } else {
            replyWindowBounds = nil
        }

        let (reportedFrameScale, hasMalformedFrameScale) = parseOptionalFiniteDouble(
            payload["frame_scale"] ?? topDict["frame_scale"]
        )

        let (reportedPixelWidth, badW) = parseOptionalPositiveInt(
            payload["screenshot_width"] ?? topDict["screenshot_width"]
        )
        let (reportedPixelHeight, badH) = parseOptionalPositiveInt(
            payload["screenshot_height"] ?? topDict["screenshot_height"]
        )
        let hasMalformedReportedSize = badW || badH

        // Check observation-specific truncation flags.
        let obsTruncated = (payload["observations_truncated"] as? Bool) == true
            || (topDict["observations_truncated"] as? Bool) == true
            || (payload["observations_complete"] as? Bool) == false
            || (topDict["observations_complete"] as? Bool) == false
            || !(((payload["observations_truncation_reason"] as? String)
                  ?? (topDict["observations_truncation_reason"] as? String)
                  ?? "").isEmpty)
        if obsTruncated {
            return empty(nil, parseError: "truncated_tree")
        }

        // Validate and load `elements` and `observations` strictly.
        // A reply without `elements` proves nothing about what needs masking.
        let hasElements = (payload["elements"] ?? topDict["elements"]).map { !($0 is NSNull) } ?? false
        guard hasElements else { return empty(nil, parseError: "malformed_elements") }
        let rawElements: [[String: Any]]
        switch extractRowArray(payload: payload, topDict: topDict, key: "elements", errorCode: "malformed_elements") {
        case .success(let list): rawElements = list
        case .failure(let err): return empty(nil, parseError: err.code)
        }
        let rawObservations: [[String: Any]]
        switch extractRowArray(payload: payload, topDict: topDict, key: "observations", errorCode: "malformed_observations") {
        case .success(let list): rawObservations = list
        case .failure(let err): return empty(nil, parseError: err.code)
        }

        var elementFramesByIndex: [Int: VisualCropRowFrames] = [:]
        var sensitive: [VisualCropSensitiveElement] = []

        func inspectRow(_ item: [String: Any], recordElementFrames: Bool) {
            let index = GroundingTreeParser.intValue(item["element_index"]) ?? -1
            let frames = parseRowFrames(item)
            if recordElementFrames && index >= 0 {
                elementFramesByIndex[index] = frames
            }
            let role = ((item["role"] as? String) ?? "").lowercased()
            let subrole = ((item["subrole"] as? String) ?? "").lowercased()
            let flagSecure = secureFlagKeys.contains { (item[$0] as? Bool) == true }
            let isSecure = flagSecure
                || role.contains("securetextfield")
                || subrole.contains("securetextfield")
                || role.contains("password")
                || subrole.contains("password")

            var textSensitive = false
            for (key, value) in item where !nonTextKeys.contains(key) {
                if containsSensitiveJSONValue(value) {
                    textSensitive = true
                    break
                }
            }
            if isSecure || textSensitive {
                sensitive.append(VisualCropSensitiveElement(
                    elementIndex: index,
                    isSecure: isSecure,
                    frames: frames
                ))
            }
        }

        for item in rawElements {
            inspectRow(item, recordElementFrames: true)
        }
        for item in rawObservations {
            inspectRow(item, recordElementFrames: false)
        }

        if let explicitOmission = extractScreenshotOmissionCode(payload: payload, topDict: topDict) {
            return VisualCropParsedReply(
                observation: observation,
                sensitiveElements: sensitive,
                elementFramesByIndex: elementFramesByIndex,
                replyWindowBounds: replyWindowBounds,
                screenshotData: nil,
                screenshotUnavailableCode: explicitOmission,
                parseErrorCode: nil,
                reportedPixelWidth: reportedPixelWidth,
                reportedPixelHeight: reportedPixelHeight,
                hasMalformedReportedSize: hasMalformedReportedSize,
                reportedFrameScale: reportedFrameScale,
                hasMalformedFrameScale: hasMalformedFrameScale,
                coordinateFrameValid: coordinateFrameValid,
                screenshotFrameValid: screenshotFrameValid
            )
        }

        if let rawMetaMime = payload["screenshot_mime_type"] ?? topDict["screenshot_mime_type"],
           !(rawMetaMime is NSNull) {
            guard let mime = rawMetaMime as? String,
                  mime.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() == "image/png" else {
                return VisualCropParsedReply(
                    observation: observation,
                    sensitiveElements: sensitive,
                    elementFramesByIndex: elementFramesByIndex,
                    replyWindowBounds: replyWindowBounds,
                    screenshotData: nil,
                    screenshotUnavailableCode: "unsupported_image_format",
                    parseErrorCode: nil,
                    reportedPixelWidth: reportedPixelWidth,
                    reportedPixelHeight: reportedPixelHeight,
                    hasMalformedReportedSize: hasMalformedReportedSize,
                    reportedFrameScale: reportedFrameScale,
                    hasMalformedFrameScale: hasMalformedFrameScale,
                    coordinateFrameValid: coordinateFrameValid,
                    screenshotFrameValid: screenshotFrameValid
                )
            }
        }

        let extracted = extractMCPImagePNG(topDict: topDict)
        switch extracted {
        case .failure(let err):
            return VisualCropParsedReply(
                observation: observation,
                sensitiveElements: sensitive,
                elementFramesByIndex: elementFramesByIndex,
                replyWindowBounds: replyWindowBounds,
                screenshotData: nil,
                screenshotUnavailableCode: err.code,
                parseErrorCode: nil,
                reportedPixelWidth: reportedPixelWidth,
                reportedPixelHeight: reportedPixelHeight,
                hasMalformedReportedSize: hasMalformedReportedSize,
                reportedFrameScale: reportedFrameScale,
                hasMalformedFrameScale: hasMalformedFrameScale,
                coordinateFrameValid: coordinateFrameValid,
                screenshotFrameValid: screenshotFrameValid
            )
        case .success(let imageData):
            return VisualCropParsedReply(
                observation: observation,
                sensitiveElements: sensitive,
                elementFramesByIndex: elementFramesByIndex,
                replyWindowBounds: replyWindowBounds,
                screenshotData: imageData,
                screenshotUnavailableCode: nil,
                parseErrorCode: nil,
                reportedPixelWidth: reportedPixelWidth,
                reportedPixelHeight: reportedPixelHeight,
                hasMalformedReportedSize: hasMalformedReportedSize,
                reportedFrameScale: reportedFrameScale,
                hasMalformedFrameScale: hasMalformedFrameScale,
                coordinateFrameValid: coordinateFrameValid,
                screenshotFrameValid: screenshotFrameValid
            )
        }
    }

    private static func extractRowArray(
        payload: [String: Any],
        topDict: [String: Any],
        key: String,
        errorCode: String
    ) -> Result<[[String: Any]], VisualCropFailure> {
        let raw = payload[key] ?? topDict[key]
        guard let raw, !(raw is NSNull) else {
            return .success([])
        }
        guard let list = raw as? [Any] else {
            return .failure(VisualCropFailure(errorCode))
        }
        var out: [[String: Any]] = []
        out.reserveCapacity(list.count)
        for entry in list {
            guard let dict = entry as? [String: Any] else {
                return .failure(VisualCropFailure(errorCode))
            }
            out.append(dict)
        }
        return .success(out)
    }

    private static func parseRowFrames(_ item: [String: Any]) -> VisualCropRowFrames {
        var malformed = false
        let screenFrame: CGRect?
        if let raw = item["frame"], !(raw is NSNull) {
            if let rect = GroundingTreeParser.parseFrame(raw), rect.width > 0, rect.height > 0 {
                screenFrame = rect
            } else {
                screenFrame = nil
                malformed = true
            }
        } else {
            screenFrame = nil
        }

        let screenshotFrame: CGRect?
        if let raw = item["screenshot_frame"], !(raw is NSNull) {
            if let rect = GroundingTreeParser.parseFrame(raw), rect.width > 0, rect.height > 0 {
                screenshotFrame = rect
            } else {
                screenshotFrame = nil
                malformed = true
            }
        } else {
            screenshotFrame = nil
        }

        return VisualCropRowFrames(
            screenFrame: screenFrame,
            screenshotFrame: screenshotFrame,
            hasMalformedFrame: malformed
        )
    }

    private static func parseOptionalFiniteDouble(_ raw: Any?) -> (Double?, Bool) {
        guard let raw, !(raw is NSNull) else { return (nil, false) }
        guard let value = GroundingTreeParser.doubleValue(raw), value.isFinite else {
            return (nil, true)
        }
        return (value, false)
    }

    private static func parseOptionalPositiveInt(_ raw: Any?) -> (Int?, Bool) {
        guard let raw, !(raw is NSNull) else { return (nil, false) }
        guard let number = raw as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID() else {
            return (nil, true)
        }
        let d = number.doubleValue
        guard d.isFinite, d == floor(d), let i = Int(exactly: d), i > 0 else {
            return (nil, true)
        }
        return (i, false)
    }

    private static func containsSensitiveJSONValue(_ raw: Any?) -> Bool {
        guard let raw else { return false }
        if let text = raw as? String {
            return !text.isEmpty && CloudPrivacy.containsSensitiveOrIncomplete(text)
        }
        if let array = raw as? [Any] {
            return array.contains { containsSensitiveJSONValue($0) }
        }
        if let dict = raw as? [String: Any] {
            return dict.values.contains { containsSensitiveJSONValue($0) }
        }
        return false
    }

    private static func extractScreenshotOmissionCode(
        payload: [String: Any],
        topDict: [String: Any]
    ) -> String? {
        let keys = [
            "screenshot_error", "screenshot_unavailable_reason",
            "screenshot_reason", "screenshot_status", "degraded_reason",
        ]
        for dict in [payload, topDict] {
            for key in keys {
                if let text = dict[key] as? String {
                    let clean = ControlGroundingNormalizer.sanitizeCode(text, fallback: "")
                    if screenshotOmissionCodes.contains(clean) {
                        return clean
                    }
                    if key == "screenshot_error", !clean.isEmpty {
                        return clean
                    }
                }
            }
        }
        return nil
    }

    /// Accepts strictly one MCP `content` image block with MIME type `image/png`.
    private static func extractMCPImagePNG(topDict: [String: Any]) -> Result<Data, VisualCropFailure> {
        guard let content = topDict["content"] as? [[String: Any]] else {
            return .failure(VisualCropFailure("missing_screenshot"))
        }
        var images: [Data] = []
        for entry in content {
            guard (entry["type"] as? String) == "image" else { continue }
            guard let mime = (entry["mimeType"] as? String) ?? (entry["mime_type"] as? String),
                  mime.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() == "image/png" else {
                return .failure(VisualCropFailure("unsupported_image_format"))
            }
            guard let b64 = entry["data"] as? String else {
                return .failure(VisualCropFailure("invalid_screenshot_encoding"))
            }
            switch decodeBase64Strict(b64) {
            case .failure(let err):
                return .failure(err)
            case .success(let data):
                images.append(data)
            }
        }
        if images.isEmpty {
            return .failure(VisualCropFailure("missing_screenshot"))
        }
        if images.count > 1 {
            return .failure(VisualCropFailure("ambiguous_screenshot"))
        }
        return .success(images[0])
    }

    private static func decodeBase64Strict(_ raw: String) -> Result<Data, VisualCropFailure> {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            return .failure(VisualCropFailure("missing_screenshot"))
        }
        var compact = ""
        compact.reserveCapacity(trimmed.count)
        for ch in trimmed.unicodeScalars {
            if ch == " " || ch == "\n" || ch == "\r" || ch == "\t" {
                continue
            }
            let v = ch.value
            let ok = (v >= 0x41 && v <= 0x5A)
                || (v >= 0x61 && v <= 0x7A)
                || (v >= 0x30 && v <= 0x39)
                || v == 0x2B || v == 0x2F || v == 0x3D
            guard ok else {
                return .failure(VisualCropFailure("invalid_screenshot_encoding"))
            }
            compact.unicodeScalars.append(ch)
        }
        guard !compact.isEmpty, let data = Data(base64Encoded: compact), !data.isEmpty else {
            return .failure(VisualCropFailure("invalid_screenshot_encoding"))
        }
        guard data.count <= VisualCropLimits.maxSourceEncodedBytes else {
            return .failure(VisualCropFailure("source_image_too_large"))
        }
        return .success(data)
    }
}

// MARK: - Fail-closed masking, crop, precision-bounded downscale, metadata-free PNG encode

struct VisualCropEncodedImage {
    let pngData: Data
    let transform: VisualCropTransform
    let maskCount: Int
}

private struct PixelRect: Equatable {
    let x: Int
    let y: Int
    let width: Int
    let height: Int
    var maxX: Int { x + width }
    var maxY: Int { y + height }
}

enum VisualCropImageProcessor {
    static func process(
        parsed: VisualCropParsedReply,
        triggerCode: String,
        windowBounds: SceneGeometry,
        expectedScale: Double,
        regionOfInterestPoints: CGRect? = nil,
        maxCropWidth: Int = VisualCropLimits.maxCropWidth,
        maxCropHeight: Int = VisualCropLimits.maxCropHeight,
        maxEncodedBytes: Int = VisualCropLimits.maxEncodedBytes,
        maxDownscaleSteps: Int = VisualCropLimits.maxDownscaleSteps
    ) -> Result<VisualCropEncodedImage, VisualCropFailure> {
        let obs = parsed.observation
        if let unavailable = obs.unavailableCode {
            return .failure(VisualCropFailure(unavailable))
        }
        if obs.isTruncated {
            return .failure(VisualCropFailure("truncated_tree"))
        }
        if let parseErr = parsed.parseErrorCode {
            return .failure(VisualCropFailure(parseErr))
        }
        if let omission = parsed.screenshotUnavailableCode {
            return .failure(VisualCropFailure(omission))
        }
        guard parsed.coordinateFrameValid else {
            return .failure(VisualCropFailure("unknown_coordinate_frame"))
        }
        guard parsed.screenshotFrameValid else {
            return .failure(VisualCropFailure("screenshot_frame_invalid"))
        }
        guard windowBounds.isValid, windowBounds.width > 0, windowBounds.height > 0 else {
            return .failure(VisualCropFailure("invalid_window_bounds"))
        }
        guard expectedScale.isFinite, expectedScale > 0 else {
            return .failure(VisualCropFailure("invalid_scale"))
        }
        guard let replyBounds = parsed.replyWindowBounds else {
            return .failure(VisualCropFailure("missing_window_bounds"))
        }
        guard replyBounds == windowBounds else {
            return .failure(VisualCropFailure("window_bounds_mismatch"))
        }
        if parsed.hasMalformedFrameScale {
            return .failure(VisualCropFailure("invalid_frame_scale"))
        }
        if let fs = parsed.reportedFrameScale,
           abs(fs - 1.0) > 1e-6 && abs(fs - expectedScale) > 1e-6 {
            return .failure(VisualCropFailure("invalid_frame_scale"))
        }
        if parsed.hasMalformedReportedSize {
            return .failure(VisualCropFailure("image_size_mismatch"))
        }
        guard let rawImageData = parsed.screenshotData, !rawImageData.isEmpty else {
            return .failure(VisualCropFailure("missing_screenshot"))
        }
        guard rawImageData.count <= VisualCropLimits.maxSourceEncodedBytes else {
            return .failure(VisualCropFailure("source_image_too_large"))
        }

        // Decode image strictly using ImageIO and trust ONLY decoded pixel dimensions.
        guard let cgImage = decodeImageStrict(rawImageData) else {
            return .failure(VisualCropFailure("invalid_image_data"))
        }
        let sourceWidth = cgImage.width
        let sourceHeight = cgImage.height
        guard sourceWidth > 0, sourceHeight > 0 else {
            return .failure(VisualCropFailure("invalid_image_dimensions"))
        }
        guard sourceWidth <= VisualCropLimits.maxSourcePixels / sourceHeight else {
            return .failure(VisualCropFailure("source_image_too_large"))
        }
        if let repW = parsed.reportedPixelWidth, repW != sourceWidth {
            return .failure(VisualCropFailure("image_size_mismatch"))
        }
        if let repH = parsed.reportedPixelHeight, repH != sourceHeight {
            return .failure(VisualCropFailure("image_size_mismatch"))
        }

        // Validate scale per axis before building any masks or crops.
        let baseTransform: VisualCropTransform
        switch VisualCropTransform.validated(
            sourceWidth: sourceWidth,
            sourceHeight: sourceHeight,
            cropX: 0,
            cropY: 0,
            cropWidth: sourceWidth,
            cropHeight: sourceHeight,
            encodedWidth: sourceWidth,
            encodedHeight: sourceHeight,
            windowBounds: windowBounds,
            expectedScale: expectedScale
        ) {
        case .success(let transform):
            baseTransform = transform
        case .failure(let err):
            return .failure(err)
        }

        // Map all sensitive rows outward to whole pixels; fail closed if any cannot be masked
        // or if `frame` (screen points) and `screenshot_frame` (pixels) disagree.
        var maskRects: [PixelRect] = []
        maskRects.reserveCapacity(parsed.sensitiveElements.count)
        for sensitive in parsed.sensitiveElements {
            let fallbackCode = sensitive.isSecure ? "unmaskable_secure_element" : "unmaskable_sensitive_element"
            switch resolveElementPixelRect(
                sensitive.frames,
                windowBounds: windowBounds,
                pixelsPerPointX: baseTransform.pixelsPerPointX,
                pixelsPerPointY: baseTransform.pixelsPerPointY,
                sourceWidth: sourceWidth,
                sourceHeight: sourceHeight,
                missingCode: fallbackCode
            ) {
            case .success(let mapped):
                maskRects.append(mapped)
            case .failure(let err):
                return .failure(VisualCropFailure(err.code, maskCount: maskRects.count))
            }
        }

        // Choose crop region: caller ROI (window-local points) -> opaque_region leaf -> full window.
        let cropRect: PixelRect
        if let roi = regionOfInterestPoints {
            guard let mapped = clipOutward(
                pxX: Double(roi.origin.x) * baseTransform.pixelsPerPointX,
                pxY: Double(roi.origin.y) * baseTransform.pixelsPerPointY,
                pxW: Double(roi.size.width) * baseTransform.pixelsPerPointX,
                pxH: Double(roi.size.height) * baseTransform.pixelsPerPointY,
                sourceWidth: sourceWidth,
                sourceHeight: sourceHeight
            ) else {
                return .failure(VisualCropFailure("invalid_region", maskCount: maskRects.count))
            }
            cropRect = mapped
        } else if triggerCode == "opaque_region",
                  let leaf = GroundingCoverage.largestOpaqueLeaf(in: obs) {
            let leafFrames = parsed.elementFramesByIndex[leaf.elementIndex]
                ?? VisualCropRowFrames(screenFrame: leaf.frame, screenshotFrame: nil, hasMalformedFrame: false)
            switch resolveElementPixelRect(
                leafFrames,
                windowBounds: windowBounds,
                pixelsPerPointX: baseTransform.pixelsPerPointX,
                pixelsPerPointY: baseTransform.pixelsPerPointY,
                sourceWidth: sourceWidth,
                sourceHeight: sourceHeight,
                missingCode: "invalid_region"
            ) {
            case .success(let mapped):
                cropRect = mapped
            case .failure(let err):
                if err.code == "frame_mismatch" {
                    return .failure(VisualCropFailure("frame_mismatch", maskCount: maskRects.count))
                }
                cropRect = PixelRect(x: 0, y: 0, width: sourceWidth, height: sourceHeight)
            }
        } else {
            cropRect = PixelRect(x: 0, y: 0, width: sourceWidth, height: sourceHeight)
        }

        // Enforce 1-logical-point precision floor: half a crop pixel must not exceed 1.0 pt
        // on either axis. If even the initial pixel-limit clamp fails, return a distinct code
        // so the caller can pass a smaller region of interest.
        let cropPointWidth = Double(cropRect.width) / baseTransform.pixelsPerPointX
        let cropPointHeight = Double(cropRect.height) / baseTransform.pixelsPerPointY
        func meetsPrecision(encodedWidth: Int, encodedHeight: Int) -> Bool {
            guard encodedWidth > 0, encodedHeight > 0 else { return false }
            let halfPxPtX = cropPointWidth / (2.0 * Double(encodedWidth))
            let halfPxPtY = cropPointHeight / (2.0 * Double(encodedHeight))
            return halfPxPtX <= 1.0 + 1e-9 && halfPxPtY <= 1.0 + 1e-9
        }

        let clampedMaxW = max(1, maxCropWidth)
        let clampedMaxH = max(1, maxCropHeight)
        var targetW = cropRect.width
        var targetH = cropRect.height
        if targetW > clampedMaxW || targetH > clampedMaxH {
            let factor = min(Double(clampedMaxW) / Double(targetW), Double(clampedMaxH) / Double(targetH))
            targetW = max(1, min(clampedMaxW, Int((Double(targetW) * factor).rounded(.down))))
            targetH = max(1, min(clampedMaxH, Int((Double(targetH) * factor).rounded(.down))))
        }
        guard meetsPrecision(encodedWidth: targetW, encodedHeight: targetH) else {
            return .failure(VisualCropFailure("region_too_large_for_precision", maskCount: maskRects.count))
        }

        // Render source image into a fresh DeviceRGB RGBA buffer (opaque black fill),
        // then paint solid opaque black over every sensitive rect BEFORE cropping or resizing.
        guard var sourceRGBA = renderToRGBA(cgImage: cgImage, width: sourceWidth, height: sourceHeight) else {
            return .failure(VisualCropFailure("image_decode_failed", maskCount: maskRects.count))
        }
        for rect in maskRects {
            paintBlack(&sourceRGBA, width: sourceWidth, height: sourceHeight, rect: rect)
        }

        // Extract cropped masked buffer in top-left pixel coordinates and drop full source buffer.
        let croppedRGBA = cropRGBA(sourceRGBA, sourceWidth: sourceWidth, rect: cropRect)
        sourceRGBA.removeAll(keepingCapacity: false)

        // Encode from the masked pixels only (no source metadata), checking byte limit AFTER encoding.
        let steps = max(0, maxDownscaleSteps)
        for step in 0...steps {
            let resized = (targetW == cropRect.width && targetH == cropRect.height)
                ? croppedRGBA
                : resizeNearestNeighbor(
                    croppedRGBA,
                    sourceWidth: cropRect.width,
                    sourceHeight: cropRect.height,
                    targetWidth: targetW,
                    targetHeight: targetH
                )
            guard let pngData = encodeMetadataFreePNG(rgba: resized, width: targetW, height: targetH) else {
                return .failure(VisualCropFailure("image_encode_failed", maskCount: maskRects.count))
            }
            if pngData.count <= maxEncodedBytes {
                guard case .success(let transform) = VisualCropTransform.validated(
                    sourceWidth: sourceWidth,
                    sourceHeight: sourceHeight,
                    cropX: cropRect.x,
                    cropY: cropRect.y,
                    cropWidth: cropRect.width,
                    cropHeight: cropRect.height,
                    encodedWidth: targetW,
                    encodedHeight: targetH,
                    windowBounds: windowBounds,
                    expectedScale: expectedScale
                ) else {
                    return .failure(VisualCropFailure("invalid_transform", maskCount: maskRects.count))
                }
                return .success(VisualCropEncodedImage(
                    pngData: pngData,
                    transform: transform,
                    maskCount: maskRects.count
                ))
            }
            if step == steps {
                return .failure(VisualCropFailure("image_too_large", maskCount: maskRects.count))
            }
            let nextW = max(1, Int((Double(targetW) * VisualCropLimits.downscaleFactor).rounded(.down)))
            let nextH = max(1, Int((Double(targetH) * VisualCropLimits.downscaleFactor).rounded(.down)))
            if (nextW == targetW && nextH == targetH)
                || !meetsPrecision(encodedWidth: nextW, encodedHeight: nextH) {
                return .failure(VisualCropFailure("image_too_large", maskCount: maskRects.count))
            }
            targetW = nextW
            targetH = nextH
        }
        return .failure(VisualCropFailure("image_too_large", maskCount: maskRects.count))
    }

    /// Resolves a row's pixel rect from `screenshot_frame` (pixels) and/or `frame` (screen points
    /// minus the window origin). Refuses if both exist and disagree beyond a small rounding
    /// tolerance, or if neither is usable / either is malformed.
    private static func resolveElementPixelRect(
        _ frames: VisualCropRowFrames,
        windowBounds: SceneGeometry,
        pixelsPerPointX: Double,
        pixelsPerPointY: Double,
        sourceWidth: Int,
        sourceHeight: Int,
        missingCode: String
    ) -> Result<PixelRect, VisualCropFailure> {
        if frames.hasMalformedFrame {
            return .failure(VisualCropFailure(missingCode))
        }
        let fromScreenshot: (x: Double, y: Double, w: Double, h: Double)? = frames.screenshotFrame.flatMap { rect in
            let x = Double(rect.origin.x), y = Double(rect.origin.y)
            let w = Double(rect.size.width), h = Double(rect.size.height)
            guard x.isFinite, y.isFinite, w.isFinite, h.isFinite, w > 0, h > 0 else { return nil }
            return (x, y, w, h)
        }
        let fromScreen: (x: Double, y: Double, w: Double, h: Double)? = frames.screenFrame.flatMap { rect in
            let x = (Double(rect.origin.x) - windowBounds.x) * pixelsPerPointX
            let y = (Double(rect.origin.y) - windowBounds.y) * pixelsPerPointY
            let w = Double(rect.size.width) * pixelsPerPointX
            let h = Double(rect.size.height) * pixelsPerPointY
            guard x.isFinite, y.isFinite, w.isFinite, h.isFinite, w > 0, h > 0 else { return nil }
            return (x, y, w, h)
        }

        let combined: (x: Double, y: Double, w: Double, h: Double)
        switch (fromScreenshot, fromScreen) {
        case (let s?, let f?):
            let tolerance = max(2.0, 1.5 * max(pixelsPerPointX, pixelsPerPointY))
            let diff = max(
                abs(s.x - f.x),
                abs(s.y - f.y),
                abs((s.x + s.w) - (f.x + f.w)),
                abs((s.y + s.h) - (f.y + f.h))
            )
            if diff > tolerance {
                return .failure(VisualCropFailure("frame_mismatch"))
            }
            // Union outward so any rounding sliver on either rect is still covered.
            let minX = min(s.x, f.x)
            let minY = min(s.y, f.y)
            let maxX = max(s.x + s.w, f.x + f.w)
            let maxY = max(s.y + s.h, f.y + f.h)
            combined = (minX, minY, maxX - minX, maxY - minY)
        case (let s?, nil):
            combined = s
        case (nil, let f?):
            combined = f
        case (nil, nil):
            return .failure(VisualCropFailure(missingCode))
        }

        guard let clipped = clipOutward(
            pxX: combined.x,
            pxY: combined.y,
            pxW: combined.w,
            pxH: combined.h,
            sourceWidth: sourceWidth,
            sourceHeight: sourceHeight
        ) else {
            return .failure(VisualCropFailure(missingCode))
        }
        return .success(clipped)
    }

    private static func clipOutward(
        pxX: Double,
        pxY: Double,
        pxW: Double,
        pxH: Double,
        sourceWidth: Int,
        sourceHeight: Int
    ) -> PixelRect? {
        guard pxX.isFinite, pxY.isFinite, pxW.isFinite, pxH.isFinite, pxW > 0, pxH > 0 else {
            return nil
        }
        let minX = Int(floor(pxX))
        let minY = Int(floor(pxY))
        let maxX = Int(ceil(pxX + pxW))
        let maxY = Int(ceil(pxY + pxH))
        let clipX0 = max(0, minX)
        let clipY0 = max(0, minY)
        let clipX1 = min(sourceWidth, maxX)
        let clipY1 = min(sourceHeight, maxY)
        guard clipX1 > clipX0, clipY1 > clipY0 else {
            return nil
        }
        return PixelRect(x: clipX0, y: clipY0, width: clipX1 - clipX0, height: clipY1 - clipY0)
    }

    private static func decodeImageStrict(_ data: Data) -> CGImage? {
        guard let source = CGImageSourceCreateWithData(data as CFData, nil) else {
            return nil
        }
        let propOptions = [kCGImageSourceShouldCache: false] as CFDictionary
        guard let props = CGImageSourceCopyPropertiesAtIndex(source, 0, propOptions) as? [CFString: Any],
              let wNum = props[kCGImagePropertyPixelWidth] as? NSNumber,
              let hNum = props[kCGImagePropertyPixelHeight] as? NSNumber else {
            return nil
        }
        let w = wNum.intValue
        let h = hNum.intValue
        guard w > 0, h > 0, w <= VisualCropLimits.maxSourcePixels / h else {
            return nil
        }
        let decodeOptions = [kCGImageSourceShouldCache: false] as CFDictionary
        return CGImageSourceCreateImageAtIndex(source, 0, decodeOptions)
    }

    private static func renderToRGBA(cgImage: CGImage, width: Int, height: Int) -> [UInt8]? {
        let bytesPerRow = width * 4
        var rgba = [UInt8](repeating: 0, count: bytesPerRow * height)
        let colorSpace = CGColorSpaceCreateDeviceRGB()
        let bitmapInfo = CGImageAlphaInfo.premultipliedLast.rawValue | CGBitmapInfo.byteOrder32Big.rawValue
        let ok: Bool = rgba.withUnsafeMutableBytes { raw in
            guard let base = raw.baseAddress,
                  let ctx = CGContext(
                      data: base,
                      width: width,
                      height: height,
                      bitsPerComponent: 8,
                      bytesPerRow: bytesPerRow,
                      space: colorSpace,
                      bitmapInfo: bitmapInfo
                  ) else {
                return false
            }
            ctx.setFillColor(red: 0, green: 0, blue: 0, alpha: 1)
            ctx.fill(CGRect(x: 0, y: 0, width: width, height: height))
            ctx.interpolationQuality = .none
            ctx.draw(cgImage, in: CGRect(x: 0, y: 0, width: width, height: height))
            return true
        }
        return ok ? rgba : nil
    }

    private static func paintBlack(_ rgba: inout [UInt8], width: Int, height: Int, rect: PixelRect) {
        let x0 = max(0, rect.x)
        let y0 = max(0, rect.y)
        let x1 = min(width, rect.maxX)
        let y1 = min(height, rect.maxY)
        guard x1 > x0, y1 > y0 else { return }
        let stride = width * 4
        for py in y0..<y1 {
            let rowStart = py * stride
            for px in x0..<x1 {
                let offset = rowStart + px * 4
                rgba[offset] = 0
                rgba[offset + 1] = 0
                rgba[offset + 2] = 0
                rgba[offset + 3] = 255
            }
        }
    }

    private static func cropRGBA(_ source: [UInt8], sourceWidth: Int, rect: PixelRect) -> [UInt8] {
        let srcStride = sourceWidth * 4
        let dstStride = rect.width * 4
        var out = [UInt8](repeating: 0, count: dstStride * rect.height)
        for row in 0..<rect.height {
            let sStart = (rect.y + row) * srcStride + rect.x * 4
            let dStart = row * dstStride
            out[dStart..<(dStart + dstStride)] = source[sStart..<(sStart + dstStride)]
        }
        return out
    }

    /// Nearest-neighbor downscale matching `frames.py`: preserves solid black masks without bleeding.
    private static func resizeNearestNeighbor(
        _ source: [UInt8],
        sourceWidth: Int,
        sourceHeight: Int,
        targetWidth: Int,
        targetHeight: Int
    ) -> [UInt8] {
        let srcStride = sourceWidth * 4
        let dstStride = targetWidth * 4
        var out = [UInt8](repeating: 0, count: dstStride * targetHeight)
        for y in 0..<targetHeight {
            let srcY = min(sourceHeight - 1, (y * sourceHeight) / targetHeight)
            let sRow = srcY * srcStride
            let dRow = y * dstStride
            for x in 0..<targetWidth {
                let srcX = min(sourceWidth - 1, (x * sourceWidth) / targetWidth)
                let s = sRow + srcX * 4
                let d = dRow + x * 4
                out[d] = source[s]
                out[d + 1] = source[s + 1]
                out[d + 2] = source[s + 2]
                out[d + 3] = source[s + 3]
            }
        }
        return out
    }

    /// Encodes raw DeviceRGB RGBA pixels to PNG with zero source metadata or display profiles.
    private static func encodeMetadataFreePNG(rgba: [UInt8], width: Int, height: Int) -> Data? {
        let bytesPerRow = width * 4
        let cfData = Data(rgba) as CFData
        guard let provider = CGDataProvider(data: cfData) else { return nil }
        let colorSpace = CGColorSpaceCreateDeviceRGB()
        let bitmapInfo = CGBitmapInfo(
            rawValue: CGImageAlphaInfo.premultipliedLast.rawValue | CGBitmapInfo.byteOrder32Big.rawValue
        )
        guard let image = CGImage(
            width: width,
            height: height,
            bitsPerComponent: 8,
            bitsPerPixel: 32,
            bytesPerRow: bytesPerRow,
            space: colorSpace,
            bitmapInfo: bitmapInfo,
            provider: provider,
            decode: nil,
            shouldInterpolate: false,
            intent: .defaultIntent
        ) else {
            return nil
        }
        let output = NSMutableData()
        guard let dest = CGImageDestinationCreateWithData(
            output as CFMutableData,
            UTType.png.identifier as CFString,
            1,
            nil
        ) else {
            return nil
        }
        CGImageDestinationAddImage(dest, image, [:] as CFDictionary)
        guard CGImageDestinationFinalize(dest) else { return nil }
        return output as Data
    }
}

// MARK: - Pre-action geometry & occlusion validator

enum VisualCropValidator {
    /// One pre-action check covering binding freshness, geometry, scale, process reuse,
    /// driver restart, turn change, snapshot presence/supersession, crop bounds, and occlusion.
    /// Windows belonging to `driverPIDs` (the driver's full-screen layer-0 helper overlay,
    /// identified by process as in `DrawEngine`) are ignored; every other on-screen window
    /// above the target counts as a cover, including DeskAgent's own panel (`selfPid`).
    /// Returns `nil` when valid, or a stable refusal code otherwise.
    static func validateForAction(
        binding: VisualCropBinding,
        transform: VisualCropTransform,
        windowPixelX: Int,
        windowPixelY: Int,
        windows: [FrontWindowInfo],
        displayScale: (CGRect) -> Double,
        sessionEpoch: Int?,
        processStartNs: Int,
        bundleID: String?,
        turnID: Int,
        latestSnapshot: (snapshotID: String, revision: UInt64, sessionEpoch: Int)?,
        driverPIDs: Set<pid_t> = [],
        ignoredWindowIDs: Set<Int> = [],
        selfPid: pid_t = getpid()
    ) -> String? {
        guard let globalPoint = transform.globalPoint(
            forWindowPixelX: windowPixelX,
            windowPixelY: windowPixelY
        ) else {
            return "point_outside_crop"
        }
        guard let epoch = sessionEpoch, epoch == binding.sessionEpoch else {
            return "epoch_mismatch"
        }
        if turnID != binding.turnID {
            return "turn_changed"
        }
        if binding.processStartNs <= 0 || processStartNs <= 0 || processStartNs != binding.processStartNs {
            return "process_reused"
        }
        guard let localBundle = bundleID, !localBundle.isEmpty,
              localBundle.lowercased() == binding.bundleID.lowercased() else {
            return "bundle_mismatch"
        }
        guard let latestSnapshot else {
            return "snapshot_missing"
        }
        if latestSnapshot.sessionEpoch != binding.sessionEpoch {
            return "epoch_mismatch"
        }
        if latestSnapshot.snapshotID != binding.snapshotID {
            return "snapshot_superseded"
        }
        if latestSnapshot.revision != binding.observationRevision {
            return "revision_mismatch"
        }
        guard let targetIndex = windows.firstIndex(where: {
            $0.pid == binding.pid && $0.windowID == binding.windowID && $0.layer == 0 && $0.isOnScreen
        }) else {
            return "window_missing"
        }
        let targetWindow = windows[targetIndex]
        let currentBounds = SceneGeometry(targetWindow.bounds)
        guard currentBounds.isValid else {
            return "invalid_window_bounds"
        }
        if currentBounds.width != binding.windowBounds.width
            || currentBounds.height != binding.windowBounds.height {
            return "window_resized"
        }
        if currentBounds.x != binding.windowBounds.x
            || currentBounds.y != binding.windowBounds.y {
            return "window_moved"
        }
        let currentScale = displayScale(targetWindow.bounds)
        if !currentScale.isFinite || currentScale <= 0
            || abs(currentScale - binding.scale) > 1e-9 {
            return "scale_changed"
        }
        for earlier in windows[..<targetIndex] {
            guard earlier.isOnScreen, earlier.windowID != binding.windowID, earlier.layer >= 0 else {
                continue
            }
            if driverPIDs.contains(earlier.pid) {
                continue
            }
            if earlier.pid == selfPid && ignoredWindowIDs.contains(earlier.windowID) {
                continue
            }
            guard earlier.bounds.width > 0, earlier.bounds.height > 0 else { continue }
            if earlier.bounds.contains(globalPoint) {
                return earlier.pid == selfPid ? "occluded_own_panel" : "occluded"
            }
        }
        return nil
    }

    /// Convenience check accepting an encoded crop pixel `(x, y)`.
    static func validateCropPixelForAction(
        binding: VisualCropBinding,
        transform: VisualCropTransform,
        cropX: Int,
        cropY: Int,
        windows: [FrontWindowInfo],
        displayScale: (CGRect) -> Double,
        sessionEpoch: Int?,
        processStartNs: Int,
        bundleID: String?,
        turnID: Int,
        latestSnapshot: (snapshotID: String, revision: UInt64, sessionEpoch: Int)?,
        driverPIDs: Set<pid_t> = [],
        ignoredWindowIDs: Set<Int> = [],
        selfPid: pid_t = getpid()
    ) -> String? {
        guard let mapped = transform.mapPixel(x: cropX, y: cropY) else {
            return "point_outside_crop"
        }
        return validateForAction(
            binding: binding,
            transform: transform,
            windowPixelX: mapped.windowPixelX,
            windowPixelY: mapped.windowPixelY,
            windows: windows,
            displayScale: displayScale,
            sessionEpoch: sessionEpoch,
            processStartNs: processStartNs,
            bundleID: bundleID,
            turnID: turnID,
            latestSnapshot: latestSnapshot,
            driverPIDs: driverPIDs,
            ignoredWindowIDs: ignoredWindowIDs,
            selfPid: selfPid
        )
    }
}

// MARK: - Envelope builder (no control evidence; pixel clicks stay protected)

enum VisualCropEnvelopeBuilder {
    static let branch = "visual_crop"

    /// Converts an encoded crop pixel into a typed `click` envelope carrying window-local
    /// screenshot pixels `(x, y)` and `target.kind = .frame` with `frame_id`.
    /// Carries NO `element_token` and NO `name`/`label`, so `FastPathClassifier` always
    /// classifies it as `(.protected, "pixel_target")`.
    static func clickEnvelope(
        from crop: VisualCropPrepared,
        cropX: Int,
        cropY: Int,
        requestID: String,
        generation: Int64,
        revision: Int64,
        idempotencyKey: String,
        deadlineMs: Int64 = 5_000
    ) -> CommandEnvelope? {
        guard let point = crop.transform.mapPixel(x: cropX, y: cropY) else {
            return nil
        }
        let targetJSON: JSONValue = .object([
            "kind": .string(CommandTargetKind.frame.rawValue),
            "pid": .int(Int64(crop.binding.pid)),
            "window_id": .int(Int64(crop.binding.windowID)),
            "element_token": .null,
            "frame_id": .string(crop.frameID),
            "bundle_id": .string(crop.binding.bundleID),
            "tab_id": .null,
        ])
        let payload: JSONValue = .object([
            "v": .int(CommandEnvelope.protocolVersion),
            "request": .string(requestID),
            "branch": .string(branch),
            "generation": .int(max(0, generation)),
            "target": targetJSON,
            "revision": .int(max(0, revision)),
            "verb": .string(CommandVerb.click.rawValue),
            "args": .object([
                "x": .int(Int64(point.windowPixelX)),
                "y": .int(Int64(point.windowPixelY)),
            ]),
            "expected_change": .object([
                "kind": .string(ExpectedChangeKind.stateChange.rawValue),
                "summary": .null,
            ]),
            "deadline_ms": .int(max(1, min(CommandEnvelope.maxDeadlineMs, deadlineMs))),
            "idempotency_key": .string(idempotencyKey),
        ])
        return try? CommandEnvelope.validate(json: payload)
    }

    static func windowPixelCoords(from envelope: CommandEnvelope) -> (x: Int, y: Int)? {
        guard let rawX = envelope.args["x"], let rawY = envelope.args["y"] else { return nil }
        guard let x = exactInt(rawX), let y = exactInt(rawY) else { return nil }
        return (x, y)
    }

    private static func exactInt(_ value: JSONValue) -> Int? {
        switch value {
        case .int(let i): return Int(exactly: i)
        case .double(let d):
            guard d.isFinite, d == floor(d) else { return nil }
            return Int(exactly: d)
        default: return nil
        }
    }
}

// MARK: - Single combined read coordinator

enum VisualCropCoordinator {
    /// Performs exactly one combined `get_window_state(include_screenshot: true, tree_format: "elements")`
    /// read on the ready-only driver connection:
    /// - Invalidates older tokens/crops for this window BEFORE sending the call.
    /// - Runs parsing, masking, cropping, downscaling, PNG encoding, and digesting off the main thread.
    /// - Returns to the main thread and rechecks Stop, pause, turn, epoch, process start, bounds, and
    ///   scale before recording the observation or reserving a ledger ticket.
    static func run(
        trigger: VisualCropTrigger,
        pid: pid_t,
        windowID: Int,
        bundleID: String,
        scope: VisualCropScopeKey,
        initialWindowBounds: SceneGeometry,
        initialScale: Double,
        turnID: Int,
        driver: GroundingToolDispatching,
        groundingStore: GroundingEvidenceStore,
        cropStore: VisualCropStore,
        ledger: VisualCropUploadLedger,
        currentWindows: @escaping () -> [FrontWindowInfo],
        displayScale: @escaping (CGRect) -> Double,
        processStartNs: @escaping (pid_t) -> Int,
        isStopped: @escaping () -> Bool,
        isPaused: @escaping () -> Bool,
        currentTurnID: @escaping () -> Int,
        timeout: TimeInterval,
        regionOfInterestPoints: CGRect? = nil,
        isDocumentApp: Bool = false,
        documentHasText: Bool? = nil,
        isProtectedOSApp: Bool = false,
        isOwnPanel: Bool = false,
        processingQueue: DispatchQueue = DispatchQueue.global(qos: .userInitiated),
        onFinished: @escaping (VisualCropResult) -> Void
    ) {
        guard case .visualNeeded(let triggerCode) = trigger.result, !triggerCode.isEmpty else {
            onFinished(.refused(code: "not_visual_needed", maskCount: 0))
            return
        }
        guard trigger.pid == pid, trigger.windowID == windowID else {
            onFinished(.refused(code: "trigger_target_mismatch", maskCount: 0))
            return
        }
        if isPaused() {
            onFinished(.refused(code: "paused", maskCount: 0))
            return
        }
        if isStopped() {
            onFinished(.refused(code: "stopped", maskCount: 0))
            return
        }
        if currentTurnID() != turnID {
            onFinished(.refused(code: "turn_changed", maskCount: 0))
            return
        }
        guard scope.isValid else {
            onFinished(.refused(code: "invalid_scope", maskCount: 0))
            return
        }
        guard initialWindowBounds.isValid, initialWindowBounds.width > 0, initialWindowBounds.height > 0 else {
            onFinished(.refused(code: "invalid_window_bounds", maskCount: 0))
            return
        }
        guard initialScale.isFinite, initialScale > 0 else {
            onFinished(.refused(code: "invalid_scale", maskCount: 0))
            return
        }
        guard driver.isReadyForInstantCall else {
            driver.warmConnection()
            onFinished(.refused(code: "driver_cold", maskCount: 0))
            return
        }
        let preStartNs = processStartNs(pid)
        guard preStartNs > 0 else {
            onFinished(.refused(code: "process_unavailable", maskCount: 0))
            return
        }
        let preEpoch = driver.connectionEpoch
        let obsRevision = groundingStore.nextRevision()
        let args = VisualCropParser.captureArguments(pid: pid, windowID: windowID, timeout: timeout)

        func checkFreshness() -> String? {
            if isPaused() { return "paused" }
            if isStopped() { return "stopped" }
            if currentTurnID() != turnID { return "turn_changed" }
            if driver.connectionEpoch != preEpoch { return "epoch_mismatch" }
            if processStartNs(pid) != preStartNs { return "process_reused" }
            guard let postWindow = currentWindows().first(where: {
                $0.pid == pid && $0.windowID == windowID
            }) else {
                return "window_changed"
            }
            if SceneGeometry(postWindow.bounds) != initialWindowBounds {
                return "bounds_changed"
            }
            let postScale = displayScale(postWindow.bounds)
            if !postScale.isFinite || postScale <= 0 || abs(postScale - initialScale) > 1e-9 {
                return "scale_changed"
            }
            return nil
        }

        // The driver stales older tokens as soon as it executes this read.
        // Invalidate before dispatch so no early return leaves older handles looking valid.
        groundingStore.invalidateWindow(pid: pid, windowID: windowID)
        cropStore.invalidateWindow(pid: pid, windowID: windowID)

        let sent = driver.callToolReplyIfReady("get_window_state", arguments: args, timeout: timeout) { reply in
            if let earlyCode = checkFreshness() {
                onFinished(.refused(code: earlyCode, maskCount: 0))
                return
            }
            processingQueue.async {
                let parsed = VisualCropParser.parse(
                    reply: reply,
                    pid: pid,
                    windowID: windowID,
                    bundleID: bundleID,
                    processStartNs: preStartNs,
                    sessionEpoch: preEpoch,
                    revision: obsRevision,
                    isDocumentApp: isDocumentApp,
                    documentHasText: documentHasText,
                    isProtectedOSApp: isProtectedOSApp,
                    isOwnPanel: isOwnPanel
                )
                let processed: Result<VisualCropEncodedImage, VisualCropFailure>
                let preDigest: String?
                if !parsed.observation.snapshotID.isEmpty {
                    processed = VisualCropImageProcessor.process(
                        parsed: parsed,
                        triggerCode: triggerCode,
                        windowBounds: initialWindowBounds,
                        expectedScale: initialScale,
                        regionOfInterestPoints: regionOfInterestPoints
                    )
                    if case .success(let encoded) = processed {
                        preDigest = VisualCropUploadLedger.computeDigest(
                            imageData: encoded.pngData,
                            transform: encoded.transform,
                            maskCount: encoded.maskCount
                        )
                    } else {
                        preDigest = nil
                    }
                } else {
                    processed = .failure(VisualCropFailure(parsed.observation.unavailableCode ?? "missing_snapshot_id"))
                    preDigest = nil
                }

                DispatchQueue.main.async {
                    if let lateCode = checkFreshness() {
                        onFinished(.refused(code: lateCode, maskCount: 0))
                        return
                    }
                    guard !parsed.observation.snapshotID.isEmpty else {
                        let code = parsed.observation.unavailableCode ?? "missing_snapshot_id"
                        onFinished(.refused(code: code, maskCount: 0))
                        return
                    }
                    // A newer read of this window finished while this image was processed.
                    if let latest = groundingStore.latestSnapshot(pid: pid, windowID: windowID),
                       latest.revision > obsRevision {
                        onFinished(.refused(code: "snapshot_superseded", maskCount: 0))
                        return
                    }
                    groundingStore.recordObservation(
                        snapshotID: parsed.observation.snapshotID,
                        revision: parsed.observation.revision,
                        sessionEpoch: parsed.observation.sessionEpoch,
                        pid: pid,
                        windowID: windowID
                    )
                    switch processed {
                    case .failure(let err):
                        onFinished(.refused(code: err.code, maskCount: err.maskCount))
                    case .success(let encoded):
                        guard let digest = preDigest else {
                            onFinished(.refused(code: "image_encode_failed", maskCount: encoded.maskCount))
                            return
                        }
                        let binding = VisualCropBinding(
                            pid: pid,
                            processStartNs: preStartNs,
                            windowID: windowID,
                            bundleID: bundleID,
                            windowBounds: initialWindowBounds,
                            scale: initialScale,
                            sessionEpoch: preEpoch,
                            snapshotID: parsed.observation.snapshotID,
                            observationRevision: parsed.observation.revision,
                            turnID: turnID
                        )
                        switch ledger.reserve(scope: scope, digest: digest) {
                        case .invalidScope:
                            onFinished(.refused(code: "invalid_scope", maskCount: encoded.maskCount))
                        case .inFlight:
                            onFinished(.refused(code: "upload_in_flight", maskCount: encoded.maskCount))
                        case .unchanged(let frameID, let frameRevision):
                            cropStore.record(frameID: frameID, binding: binding, transform: encoded.transform)
                            onFinished(.unchanged(
                                frameID: frameID,
                                frameRevision: frameRevision,
                                maskCount: encoded.maskCount
                            ))
                        case .prepared(let ticket):
                            cropStore.record(frameID: ticket.frameID, binding: binding, transform: encoded.transform)
                            let prepared = VisualCropPrepared(
                                frameID: ticket.frameID,
                                frameRevision: ticket.frameRevision,
                                digest: digest,
                                imageData: encoded.pngData,
                                mimeType: "image/png",
                                transform: encoded.transform,
                                binding: binding,
                                maskCount: encoded.maskCount
                            )
                            onFinished(.prepared(prepared, ticket: ticket))
                        }
                    }
                }
            }
        }
        if !sent {
            driver.warmConnection()
            onFinished(.refused(code: "driver_cold", maskCount: 0))
        }
    }
}

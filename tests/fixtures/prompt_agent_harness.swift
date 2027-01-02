// Test host for mac/DeskAgent/PromptAgent.swift, driven by tests/desktop/test_prompt_bar.py.
// Reads one JSON command per stdin line and answers each with one JSON line. No window, no app.
import AppKit
import Foundation

private let environment = ProcessInfo.processInfo.environment

enum CuaPin { static let appPath = CommandLine.arguments[1] }
enum ApplicationSupportDirectory {
    static func ensure() throws -> URL { URL(fileURLWithPath: environment["DA_SUPPORT"]!) }
}
struct StubVerification {
    let signatureValid = environment["DA_BAD_DRIVER"] == nil
    let releaseIdentity = true
}
enum PermissionsController { static func verifyCuaInstallation() -> StubVerification { StubVerification() } }

/// Scripted gate for tests. The spec comes from a JSON command.
final class ConfiguredGate: ActionGate {
    private let spec: [String: Any]
    private let recorder: (String, [String: Any], ActionState) -> Void
    private var checks = 0

    init(spec: [String: Any], recorder: @escaping (String, [String: Any], ActionState) -> Void) {
        self.spec = spec
        self.recorder = recorder
    }

    private func afterWait(_ completion: @escaping (GateDecision) -> Void) {
        let then = spec["then"] as? String ?? "allow"
        switch then {
        case "allowWithChanges":
            completion(.allowWithChanges(spec["changes"] as? [String: Any] ?? [:]))
        case "deny":
            completion(.deny(spec["reason"] as? String ?? "Not allowed."))
        default:
            completion(.allow)
        }
    }

    func check(tool: String, arguments: [String: Any], state: ActionState,
               completion: @escaping (GateDecision) -> Void) throws {
        recorder(tool, arguments, state)
        checks += 1
        let kind = spec["kind"] as? String ?? "allow"
        switch kind {
        case "allow":
            completion(.allow)
        case "allowWithChanges":
            completion(.allowWithChanges(spec["changes"] as? [String: Any] ?? [:]))
        case "deny":
            completion(.deny(spec["reason"] as? String ?? "Not allowed."))
        case "throw":
            throw NSError(domain: "harness", code: 1, userInfo: nil)
        case "never":
            break
        case "late":
            let delay = spec["delay"] as? Double ?? 0.2
            DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
                guard let self else { return }
                self.afterWait(completion)
            }
        case "wait":
            let seconds = spec["seconds"] as? Double ?? 0.05
            let times = spec["times"] as? Int ?? 1
            if checks <= times {
                completion(.wait(seconds))
            } else {
                afterWait(completion)
            }
        default:
            completion(.allow)
        }
    }
}

final class FakeWindowRaiser: WindowRaising {
    private(set) var brings: [[String: Any]] = []
    private(set) var listCalls: [[String: Any]] = []
    var windowList: () -> [FrontWindowInfo] = { [] }
    var bringHandler: ((Int, Int) -> Bool)?

    func bringToFront(pid: Int, windowID: Int, completion: @escaping (Bool) -> Void) {
        brings.append(["pid": pid, "window_id": windowID])
        completion(bringHandler?(pid, windowID) ?? false)
    }

    func listWindows(pid: Int?, completion: @escaping ([FrontWindowInfo]) -> Void) {
        var call: [String: Any] = [:]
        if let pid { call["pid"] = pid }
        listCalls.append(call)
        let list = windowList()
        completion(pid.map { target in list.filter { Int($0.pid) == target } } ?? list)
    }
}

final class FakePanelKeyboard: PanelKeyboardState {
    var hasKeyboard: Bool
    var lastKey: TimeInterval?
    let releaseOnHandBack: Bool
    private(set) var handBacks = 0

    init(hasKeyboard: Bool, lastKey: TimeInterval?, releaseOnHandBack: Bool) {
        self.hasKeyboard = hasKeyboard
        self.lastKey = lastKey
        self.releaseOnHandBack = releaseOnHandBack
    }

    func secondsSinceLastKey() -> TimeInterval? { lastKey }

    func handBackKeyboard() {
        handBacks += 1
        if releaseOnHandBack { hasKeyboard = false }
    }
}

final class FakePanelMouseShield: PanelMouseShield {
    var panelFrameInScreenPoints: CGRect
    var isPanelVisible: Bool
    private(set) var ignoresMouseEvents = false
    private(set) var pointerActionActive = false
    private(set) var ignoresHistory: [Bool] = []
    private(set) var pointerHistory: [Bool] = []

    init(frame: CGRect, isPanelVisible: Bool = true) {
        self.panelFrameInScreenPoints = frame
        self.isPanelVisible = isPanelVisible
    }

    func setIgnoresMouseEvents(_ ignores: Bool) {
        ignoresMouseEvents = ignores
        ignoresHistory.append(ignores)
    }

    func setPointerActionActive(_ active: Bool) {
        pointerActionActive = active
        pointerHistory.append(active)
    }

    func snapshot() -> [String: Any] {
        [
            "frame": [
                "x": panelFrameInScreenPoints.origin.x, "y": panelFrameInScreenPoints.origin.y,
                "width": panelFrameInScreenPoints.size.width,
                "height": panelFrameInScreenPoints.size.height,
            ],
            "visible": isPanelVisible,
            "ignoresMouseEvents": ignoresMouseEvents,
            "pointerActionActive": pointerActionActive,
            "ignoresHistory": ignoresHistory,
            "pointerHistory": pointerHistory,
        ]
    }
}

private func fixtureInt(_ value: Any?) -> Int? {
    if let number = value as? NSNumber { return number.intValue }
    if let value = value as? Int { return value }
    if let text = value as? String { return Int(text) }
    return nil
}

private func fixtureDouble(_ value: Any?) -> Double? {
    if let number = value as? NSNumber { return number.doubleValue }
    if let value = value as? Double { return value }
    if let value = value as? Int { return Double(value) }
    return nil
}

private func fixtureWindow(_ raw: [String: Any]) -> FrontWindowInfo? {
    guard let wid = fixtureInt(raw["window_id"]), let pid = fixtureInt(raw["pid"]) else {
        return nil
    }
    return FrontWindowInfo(
        windowID: wid, pid: pid_t(pid), layer: fixtureInt(raw["layer"]) ?? 0,
        bounds: CGRect(x: fixtureDouble(raw["x"]) ?? 0, y: fixtureDouble(raw["y"]) ?? 0,
                       width: fixtureDouble(raw["width"]) ?? 0,
                       height: fixtureDouble(raw["height"]) ?? 0),
        isOnScreen: (raw["is_on_screen"] as? Bool) ?? true,
        ownerName: raw["owner"] as? String, title: raw["title"] as? String,
        zIndex: fixtureInt(raw["z_index"]))
}

private func fixtureRect(_ raw: [String: Any]) -> CGRect? {
    guard let width = fixtureDouble(raw["width"]), let height = fixtureDouble(raw["height"]) else {
        return nil
    }
    return CGRect(x: fixtureDouble(raw["x"]) ?? 0, y: fixtureDouble(raw["y"]) ?? 0,
                  width: width, height: height)
}

private func fixtureSize(_ raw: [String: Any]) -> CGSize? {
    guard let width = fixtureDouble(raw["width"] ?? raw["w"]),
          let height = fixtureDouble(raw["height"] ?? raw["h"]) else { return nil }
    return CGSize(width: width, height: height)
}

private func fixturePoint(_ raw: [String: Any]) -> CGPoint? {
    guard let x = fixtureDouble(raw["x"]), let y = fixtureDouble(raw["y"]) else { return nil }
    return CGPoint(x: x, y: y)
}

private func fixturePlacementInput(_ raw: [String: Any]) -> PanelPlacementInput? {
    guard let rawDisplays = raw["displays"] as? [[String: Any]] else { return nil }
    var displays: [PanelDisplay] = []
    for item in rawDisplays {
        guard let frame = (item["frame"] as? [String: Any]).flatMap(fixtureRect),
              let visible = (item["visibleFrame"] as? [String: Any]).flatMap(fixtureRect) else {
            return nil
        }
        displays.append(PanelDisplay(frame: frame, visibleFrame: visible,
                                     scale: fixtureDouble(item["scale"]) ?? 1))
    }
    guard let panelSize = (raw["panelSize"] as? [String: Any]).flatMap(fixtureSize) else { return nil }
    let collapsedSize = (raw["collapsedSize"] as? [String: Any]).flatMap(fixtureSize)
        ?? CGSize(width: 50, height: 46)
    return PanelPlacementInput(
        displays: displays,
        targetWindow: (raw["targetWindow"] as? [String: Any]).flatMap(fixtureRect),
        panelSize: panelSize,
        collapsedSize: collapsedSize,
        currentFrame: (raw["currentFrame"] as? [String: Any]).flatMap(fixtureRect),
        isCollapsed: (raw["isCollapsed"] as? Bool) ?? false,
        isHovered: (raw["isHovered"] as? Bool) ?? false,
        isHoverExpanded: (raw["isHoverExpanded"] as? Bool) ?? false,
        pointer: (raw["pointer"] as? [String: Any]).flatMap(fixturePoint),
        ownerTyping: (raw["ownerTyping"] as? Bool) ?? false,
        lastMoveAt: fixtureDouble(raw["lastMoveAt"]),
        now: fixtureDouble(raw["now"]) ?? 0,
        dragOverride: (raw["dragOverride"] as? Bool) ?? false,
        holdExpanded: (raw["holdExpanded"] as? Bool) ?? false)
}

private func fixturePlanJSON(_ plan: PanelPlacementPlan) -> [String: Any] {
    let frame: Any = plan.frame.map { rect in
        [
            "x": rect.origin.x, "y": rect.origin.y,
            "width": rect.size.width, "height": rect.size.height,
        ] as [String: Any]
    } ?? NSNull()
    return [
        "frame": frame,
        "collapsed": plan.collapsed,
        "side": plan.side.map { $0.rawValue as Any } ?? NSNull(),
        "displayIndex": plan.displayIndex.map { $0 as Any } ?? NSNull(),
    ]
}

private func fixtureApp(_ raw: [String: Any]) -> FrontRunningApp? {
    guard let pid = fixtureInt(raw["pid"]) else { return nil }
    return FrontRunningApp(pid: pid_t(pid), name: raw["name"] as? String ?? "",
                           bundleID: raw["bundle"] as? String)
}

private func fixtureWindowJSON(_ window: FrontWindowInfo) -> [String: Any] {
    return [
        "window_id": window.windowID, "pid": Int(window.pid), "layer": window.layer,
        "x": window.bounds.origin.x, "y": window.bounds.origin.y,
        "width": window.bounds.width, "height": window.bounds.height,
        "is_on_screen": window.isOnScreen,
        "owner": window.ownerName.map { $0 as Any } ?? NSNull(),
        "title": window.title.map { $0 as Any } ?? NSNull(),
    ]
}

/// Fake window world for a real FrontWindowGate: no real windows, no driver.
final class FakeFrontWorld {
    let gate: FrontWindowGate
    let raiser = FakeWindowRaiser()
    var frontPid: pid_t
    var windows: [FrontWindowInfo]
    var screens: [CGRect]
    var runningApps: [FrontRunningApp]
    var panel: FakePanelKeyboard?
    let raiseBehavior: String

    init(frontPid: pid_t, windows: [FrontWindowInfo], screens: [CGRect],
         runningApps: [FrontRunningApp], panel: FakePanelKeyboard?, bringLimit: TimeInterval?,
         raiseBehavior: String = "none") {
        self.frontPid = frontPid
        self.windows = windows
        self.screens = screens
        self.runningApps = runningApps
        self.panel = panel
        self.raiseBehavior = raiseBehavior
        let gate = FrontWindowGate()
        self.gate = gate
        raiser.windowList = { [weak self] in self?.windows ?? [] }
        raiser.bringHandler = { [weak self] pid, windowID in
            guard let self, self.raiseBehavior != "none" else { return false }
            guard let index = self.windows.firstIndex(where: {
                $0.pid == pid_t(pid) && $0.windowID == windowID
            }) else { return false }
            let window = self.windows.remove(at: index)
            // "front" puts the target first; "sheet" models a sheet staying above it.
            let position = self.raiseBehavior == "sheet" ? min(1, self.windows.count) : 0
            self.windows.insert(window, at: position)
            return true
        }
        if let bringLimit { gate.bringLimit = bringLimit }
        gate.frontmostPid = { [weak self] in self?.frontPid }
        gate.windows = { [weak self] in self?.windows ?? [] }
        gate.allWindows = { [weak self] in self?.windows ?? [] }
        gate.screens = { [weak self] in self?.screens ?? [] }
        gate.runningApps = { [weak self] in self?.runningApps ?? [] }
        gate.raiser = raiser
        gate.panel = { [weak self] in self?.panel }
        gate.isPaused = { false }
        gate.onPause = {}
        gate.appNameForPid = { [weak self] pid in
            self?.runningApps.first(where: { $0.pid == pid })?.name
        }
    }

    func snapshot() -> [String: Any] {
        return [
            "frontPid": Int(frontPid),
            "windows": windows.map(fixtureWindowJSON),
            "brings": raiser.brings,
            "listCalls": raiser.listCalls,
            "handBacks": panel?.handBacks ?? 0,
            "panelHasKeyboard": panel?.hasKeyboard ?? false,
        ]
    }
}

private func drawOutcomeJSON(_ outcome: DrawOutcome) -> [String: Any] {
    [
        "status": outcome.status.rawValue,
        "strokesCompleted": outcome.strokesCompleted,
        "eventsSent": outcome.eventsSent,
        "duration": outcome.duration,
        "message": outcome.message.map { $0 as Any } ?? NSNull(),
    ]
}

private func jsonValueToFoundation(_ value: JSONValue) -> Any {
    switch value {
    case .null: return NSNull()
    case .bool(let b): return b
    case .int(let i): return i
    case .double(let d): return d
    case .string(let s): return s
    case .array(let items): return items.map(jsonValueToFoundation)
    case .object(let dict): return dict.mapValues(jsonValueToFoundation)
    }
}

private func fixtureDrawErrorJSON(_ error: DrawError) -> [String: Any] {
    ["ok": false, "code": error.code, "message": error.message]
}

private func fixtureDrawPoint(_ point: CGPoint) -> [Double] {
    [Double(point.x), Double(point.y)]
}

private func fixtureDrawRect(_ rect: CGRect) -> [Double] {
    [Double(rect.minX), Double(rect.minY), Double(rect.width), Double(rect.height)]
}

/// Deterministic owner monitor for draw tests: never installs a real event tap.
final class DrawFixtureMonitor: DrawOwnerMonitoring {
    private let reason: String?
    private let afterUpdates: Int
    private let pressSeen: Bool
    private let lock = NSLock()
    private var active = false
    private var updates = 0

    init(reason: String?, afterUpdates: Int, pressSeen: Bool = false) {
        self.reason = reason
        self.afterUpdates = afterUpdates
        self.pressSeen = pressSeen
    }

    func start() {}
    func stop() {}

    func ownerPressSeen() -> Bool { pressSeen }

    func beginStroke(at expected: CGPoint) {
        lock.lock()
        active = true
        updates = 0
        lock.unlock()
    }

    func updateExpected(_ point: CGPoint) {
        lock.lock()
        if active { updates += 1 }
        lock.unlock()
    }

    func endStroke() {
        lock.lock()
        active = false
        lock.unlock()
    }

    func interruption(actualPointer: CGPoint?) -> String? {
        lock.lock()
        defer { lock.unlock() }
        guard active, let reason else { return nil }
        return updates >= afterUpdates ? reason : nil
    }
}

/// Shared state for asynchronous draw tests and the PromptAgent cancel hook.
final class DrawHarnessState {
    private let lock = NSLock()
    private var activeCall: DrawCall?
    private var cancelCount = 0
    private var result: [String: Any]?
    private var running = false
    private var cancelRequestedAt: TimeInterval?

    var cancelCalls: Int {
        lock.lock()
        defer { lock.unlock() }
        return cancelCount
    }

    var isRunning: Bool {
        lock.lock()
        defer { lock.unlock() }
        return running
    }

    func cancelDrawing() {
        lock.lock()
        cancelCount += 1
        let call = activeCall
        if call != nil && cancelRequestedAt == nil {
            cancelRequestedAt = ProcessInfo.processInfo.systemUptime
        }
        lock.unlock()
        call?.cancel()
    }

    func begin(call: DrawCall) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        if running { return false }
        running = true
        activeCall = call
        result = nil
        cancelRequestedAt = nil
        return true
    }

    func noteCancelRequested() {
        lock.lock()
        if running && cancelRequestedAt == nil {
            cancelRequestedAt = ProcessInfo.processInfo.systemUptime
        }
        lock.unlock()
    }

    func finish(_ outcome: DrawOutcome) -> [String: Any] {
        lock.lock()
        let finishedAt = ProcessInfo.processInfo.systemUptime
        let latency = cancelRequestedAt.map { max(0, finishedAt - $0) }
        running = false
        activeCall = nil
        var out = drawOutcomeJSON(outcome)
        out["cancelLatency"] = latency.map { $0 as Any } ?? NSNull()
        result = out
        lock.unlock()
        return out
    }

    func currentResult() -> [String: Any]? {
        lock.lock()
        defer { lock.unlock() }
        return result
    }
}

private func fixtureNoteSource(_ raw: String?) -> NoteSource {
    guard let raw else { return .verifiedRetry }
    switch raw {
    case "verifiedRetry": return .verifiedRetry
    case "screenText": return .screenText
    case "ownerText": return .ownerText
    case "webPage": return .webPage
    default: return .other
    }
}

private func fixtureStuckOutcome(_ raw: String?) -> StuckOutcome {
    switch raw {
    case "succeeded": return .succeeded
    case "failed": return .failed
    case "deniedByOwnGate": return .deniedByOwnGate
    case "slow": return .slow
    default: return .failed
    }
}

private func fixtureStuckReasonName(_ reason: StuckReason) -> String {
    switch reason {
    case .sameActionFailedTwice: return "sameActionFailedTwice"
    case .noVisibleChange: return "noVisibleChange"
    case .returnedToEarlierState: return "returnedToEarlierState"
    }
}

private func fixtureStuckState(_ detector: StuckDetector,
                               _ verdict: StuckVerdict? = nil) -> [String: Any] {
    var out: [String: Any] = [
        "steppedUp": detector.steppedUp,
        "retriedSucceeded": detector.retriedSucceeded,
        "triedSummary": detector.triedSummary(),
    ]
    if let verdict {
        switch verdict {
        case .fine:
            out["verdict"] = "fine"
        case .stepUp(let reason):
            out["verdict"] = "stepUp"
            out["reason"] = fixtureStuckReasonName(reason)
            out["plain"] = reason.plain
        case .stop(let reason):
            out["verdict"] = "stop"
            out["reason"] = fixtureStuckReasonName(reason)
            out["plain"] = reason.plain
        }
    }
    return out
}

private func fixtureStuckAction(_ command: [String: Any]) -> StuckAction {
    StuckAction.make(
        tool: command["tool"] as? String ?? "click",
        input: command["input"] as? [String: Any] ?? [:],
        isActing: (command["isActing"] as? Bool) ?? true)
}


// MARK: - CU-09 Verification & Recovery fixture helpers

private final class InMemoryReceiptKeyStore: ReceiptKeyStore {
    private let lock = NSLock()
    private var values: [String: Data]
    var failGet: Bool
    var failSet: Bool

    init(values: [String: Data] = [:], failGet: Bool = false, failSet: Bool = false) {
        self.values = values
        self.failGet = failGet
        self.failSet = failSet
    }

    func get(name: String) throws -> Data? {
        lock.lock()
        defer { lock.unlock() }
        if failGet { throw ReceiptKeyStoreError.unavailable("keychain read failed") }
        return values[name]
    }

    func set(name: String, value: Data) throws {
        lock.lock()
        defer { lock.unlock() }
        if failSet { throw ReceiptKeyStoreError.unavailable("keychain write failed") }
        guard !value.isEmpty else { throw ReceiptKeyStoreError.unavailable("empty key") }
        values[name] = value
    }
}

private final class FixtureStateReader: IndependentStateReader {
    let kind: VerificationReaderKind
    let readerID: String
    let supportedFields: Set<String>
    private let entries: [[String: Any]]
    private let lock = NSLock()
    private var nextIndex = 0

    init(kind: VerificationReaderKind, readerID: String, fields: [String], entries: [[String: Any]]) {
        self.kind = kind
        self.readerID = readerID
        self.supportedFields = Set(fields)
        self.entries = entries
    }

    func read(check: VerificationCheck, notBeforeNs: UInt64, deadlineNs: UInt64) -> VerificationVerdict? {
        guard !entries.isEmpty else { return nil }
        lock.lock()
        let entry = entries[min(nextIndex, entries.count - 1)]
        nextIndex += 1
        lock.unlock()
        if let sleepMs = fixtureInt(entry["sleepMs"]), sleepMs > 0 {
            usleep(useconds_t(sleepMs * 1000))
        }
        if (entry["returnsNil"] as? Bool) == true { return nil }
        let stateRaw = entry["state"] as? String ?? "unknown"
        let state: VerificationVerdictState
        switch stateRaw {
        case "pass": state = .pass
        case "fail": state = .fail
        default: state = .unknown
        }
        let checkID = entry["wrongCheckID"] as? String ?? check.checkID
        let evidenceRef: String? = entry["evidenceRef"] as? String
        let observedNs: UInt64
        if (entry["stale"] as? Bool) == true {
            observedNs = notBeforeNs > 0 ? notBeforeNs - 1 : 0
        } else if let offset = fixtureInt(entry["offsetNs"]) {
            observedNs = UInt64(max(0, Int64(notBeforeNs) + Int64(offset)))
        } else {
            observedNs = notBeforeNs
        }
        let provenAbsent = (entry["provenAbsent"] as? Bool) ?? false
        return VerificationVerdict(
            state: state, checkID: checkID, evidenceRef: evidenceRef,
            observedNs: observedNs, provenAbsent: provenAbsent
        )
    }
}

private func fixtureDataFromHex(_ hex: String) -> Data? {
    let chars = Array(hex)
    guard chars.count >= 16, chars.count % 2 == 0 else { return nil }
    var bytes: [UInt8] = []
    bytes.reserveCapacity(chars.count / 2)
    var i = 0
    while i < chars.count {
        guard let byte = UInt8(String(chars[i...i + 1]), radix: 16) else { return nil }
        bytes.append(byte)
        i += 2
    }
    return Data(bytes)
}

private func fixtureDriverOutcome(mode: String, code: String) -> FastPathDriverOutcome {
    switch mode {
    case "ack", "acknowledged": return .acknowledged
    case "rejected": return .rejected(code: code.isEmpty ? "driver_rejected" : code)
    default: return .noReply(code: code.isEmpty ? "timeout" : code)
    }
}

private func fixtureVerifyChecks(_ rawList: Any?) -> [VerificationCheck] {
    guard let list = rawList as? [[String: Any]] else { return [] }
    var out: [VerificationCheck] = []
    for item in list {
        guard let kindRaw = item["readerKind"] as? String,
              let kind = VerificationReaderKind(rawValue: kindRaw),
              let readerID = item["readerID"] as? String,
              let subject = item["subject"] as? String,
              let field = item["field"] as? String,
              let opRaw = item["op"] as? String,
              let op = VerificationCheckOp(rawValue: opRaw) else { continue }
        out.append(VerificationCheck(readerKind: kind, readerID: readerID, subject: subject, field: field, op: op))
    }
    return out
}

private func fixtureVerifyReaders(_ rawList: Any?) -> [String: IndependentStateReader] {
    guard let list = rawList as? [[String: Any]] else { return [:] }
    var out: [String: IndependentStateReader] = [:]
    for item in list {
        guard let kindRaw = item["readerKind"] as? String,
              let kind = VerificationReaderKind(rawValue: kindRaw),
              let readerID = item["readerID"] as? String else { continue }
        let fields = item["fields"] as? [String] ?? []
        let entries = item["entries"] as? [[String: Any]] ?? []
        out[readerID] = FixtureStateReader(kind: kind, readerID: readerID, fields: fields, entries: entries)
    }
    return out
}

private func fixtureReceiptDict(_ r: ReceiptRecord) -> [String: Any] {
    [
        "id": r.id,
        "run_id": r.runID,
        "seq": r.seq,
        "batch_id": r.batchID.map { $0 as Any } ?? NSNull(),
        "step_index": r.stepIndex.map { $0 as Any } ?? NSNull(),
        "op": r.op,
        "lane": r.lane.rawValue,
        "effect_class": r.effectClass,
        "target_ref": r.targetRef,
        "request_digest": r.requestDigest.map { $0 as Any } ?? NSNull(),
        "external_key_digest": r.externalKeyDigest.map { $0 as Any } ?? NSNull(),
        "state": r.state.rawValue,
        "check_ref": r.checkRef.map { $0 as Any } ?? NSNull(),
        "reason": r.reason.map { $0.rawValue as Any } ?? NSNull(),
        "code": r.code.map { $0 as Any } ?? NSNull(),
        "effect": r.effect.map { $0.rawValue as Any } ?? NSNull(),
        "outcome": r.outcome.map { $0.rawValue as Any } ?? NSNull(),
        "read_back": r.readBack,
        "operator_review": r.operatorReview,
        "started_ns": r.startedNs,
        "ended_ns": r.endedNs.map { $0 as Any } ?? NSNull(),
    ]
}

private func fixtureReceiptRaw(_ store: FastPathReceiptStore) -> String {
    guard let data = try? Data(contentsOf: store.fileURL) else { return "" }
    return String(decoding: data, as: UTF8.self)
}

private func fixtureReceiptKeyStore(_ command: [String: Any]) -> InMemoryReceiptKeyStore {
    if (command["keyAvailable"] as? Bool) == false {
        return InMemoryReceiptKeyStore(failGet: true, failSet: true)
    }
    if let hex = command["keyHex"] as? String, let data = fixtureDataFromHex(hex) {
        return InMemoryReceiptKeyStore(values: [ReceiptPrivacy.journalDigestKeyName: data])
    }
    return InMemoryReceiptKeyStore()
}

private func fixturePollDelays(_ command: [String: Any]) -> [UInt64] {
    if let arr = command["pollDelaysMs"] as? [Any] {
        let parsed = arr.compactMap { fixtureInt($0) }.filter { $0 >= 0 }.map { UInt64($0) }
        if !parsed.isEmpty { return parsed }
    }
    return FastPathVerifier.pollDelaysMs
}

private func fixtureMakeClock(_ command: [String: Any]) -> () -> UInt64 {
    if let fixed = fixtureInt(command["clockNs"]) {
        let ns = UInt64(max(0, fixed))
        return { ns }
    }
    return { UInt64(max(0, ProcessInfo.processInfo.systemUptime * 1_000_000_000.0)) }
}

private func fixtureDriverToolReply(mode: String, code: String = "") -> DriverToolReply {
    switch mode {
    case "ack":
        return .result(["structuredContent": ["ok": true]])
    case "reject":
        return .result(["isError": true, "structuredContent": ["applied": false, "status": "not_applied"]])
    case "rpcReject":
        return .rpcError(["code": -32602, "message": code])
    default:
        return .noReply
    }
}

/// Fake async driver seam for CU-10 instant commands.
private final class FakeInstantDriver: InstantToolDispatching {
    var isReadyForInstantCall: Bool
    var autoReplyMode: String?
    var autoReplyCode: String = ""
    var frameScale: Double? = 1.0
    var stateReplyMode: String = "result"
    var onBeforeToolWrite: (() -> Void)?
    private(set) var warmCalls = 0
    private(set) var calls: [[String: Any]] = []
    private(set) var stateCalls: [[String: Any]] = []
    private var pendingReplies: [(DriverToolReply) -> Void] = []

    init(warm: Bool) {
        self.isReadyForInstantCall = warm
    }

    var pendingCount: Int { pendingReplies.count }

    func warmConnection() {
        warmCalls += 1
    }

    func callToolReplyIfReady(
        _ name: String,
        arguments: [String: Any],
        timeout: TimeInterval,
        completion: @escaping (DriverToolReply) -> Void
    ) -> Bool {
        let _ = timeout
        guard isReadyForInstantCall else {
            warmConnection()
            return false
        }
        if name == "get_window_state" {
            stateCalls.append(["tool": name, "arguments": arguments])
            let scale = frameScale
            let mode = stateReplyMode
            let pid = arguments["pid"] ?? 0
            let wid = arguments["window_id"] ?? 0
            DispatchQueue.main.async {
                if mode == "noReply" {
                    completion(.noReply)
                    return
                }
                if mode == "rpcError" {
                    completion(.rpcError(["code": -32000, "message": "failed"]))
                    return
                }
                var payload: [String: Any] = ["pid": pid, "window_id": wid, "image": "discard-me"]
                if let scale { payload["frame_scale"] = scale }
                completion(.result(payload))
            }
            return true
        }
        onBeforeToolWrite?()
        calls.append(["tool": name, "arguments": arguments])
        if let mode = autoReplyMode {
            let code = autoReplyCode
            DispatchQueue.main.async {
                completion(fixtureDriverToolReply(mode: mode, code: code))
            }
        } else {
            pendingReplies.append(completion)
        }
        return true
    }

    func completeNext(mode: String, code: String = "") -> Bool {
        guard !pendingReplies.isEmpty else { return false }
        let reply = pendingReplies.removeFirst()
        reply(fixtureDriverToolReply(mode: mode, code: code))
        return true
    }
}

/// Fake ready-only driver seam for CU-11 control grounding tests.
private final class FakeGroundingDriver: GroundingToolDispatching {
    var isReadyForInstantCall: Bool
    var connectionEpoch: Int
    var queuedReplies: [DriverToolReply] = []
    var bumpEpochAfterReplyIndex: Int?
    var bumpEpochOnCallIndex: Int?
    private(set) var warmCalls = 0
    private(set) var stateCalls: [[String: Any]] = []
    private(set) var dispatchedCalls: [[String: Any]] = []

    init(warm: Bool = true, epoch: Int = 1) {
        self.isReadyForInstantCall = warm
        self.connectionEpoch = epoch
    }

    func warmConnection() {
        warmCalls += 1
    }

    func restart() {
        connectionEpoch += 1
    }

    func recordDispatch(tool: String, arguments: [String: Any]) {
        dispatchedCalls.append(["tool": tool, "arguments": arguments])
    }

    func callToolReplyIfReady(
        _ name: String,
        arguments: [String: Any],
        timeout: TimeInterval,
        completion: @escaping (DriverToolReply) -> Void
    ) -> Bool {
        let _ = timeout
        guard isReadyForInstantCall else {
            warmConnection()
            return false
        }
        let callIndex = stateCalls.count
        if name == "get_window_state" {
            stateCalls.append(["tool": name, "arguments": arguments])
        } else {
            dispatchedCalls.append(["tool": name, "arguments": arguments])
        }
        if let bumpIdx = bumpEpochOnCallIndex, callIndex == bumpIdx {
            connectionEpoch += 1
        }
        let reply: DriverToolReply = queuedReplies.isEmpty ? .noReply : queuedReplies.removeFirst()
        let bumpAfter = (bumpEpochAfterReplyIndex == callIndex)
        DispatchQueue.main.async { [weak self] in
            if bumpAfter { self?.connectionEpoch += 1 }
            completion(reply)
        }
        return true
    }
}

private func fixtureFoundationToJSONValue(_ raw: Any) -> JSONValue {
    if raw is NSNull { return .null }
    if let number = raw as? NSNumber {
        if CFGetTypeID(number) == CFBooleanGetTypeID() {
            return .bool(number.boolValue)
        }
        let objCType = String(cString: number.objCType)
        if objCType == "d" || objCType == "f" {
            return .double(number.doubleValue)
        }
        return .int(number.int64Value)
    }
    if let s = raw as? String { return .string(s) }
    if let arr = raw as? [Any] { return .array(arr.map(fixtureFoundationToJSONValue)) }
    if let dict = raw as? [String: Any] { return .object(dict.mapValues(fixtureFoundationToJSONValue)) }
    return .null
}

// MARK: - CU-16 fake streaming HTTP transport

private final class FakeDirectHTTPStreamTask: DirectHTTPStreamTask {
    var onCancel: (() -> Void)?
    private(set) var cancelled = false

    func cancel() {
        cancelled = true
        onCancel?()
    }
}

private struct FakeDirectScriptedResponse {
    var statusCode: Int = 200
    var headers: [String: String] = [:]
    var connectionReused: Bool? = nil
    var bodyBytes: Data = Data()
    var errorBeforeOutput: Bool = false
    var errorAfterOutput: Bool = false
    var holdAfterFirstChunk: Bool = false
    var holdBeforeResponse: Bool = false
    var splitSize: Int = 0
}

private final class FakeDirectHTTPTransport: DirectHTTPTransport {
    private let lock = NSLock()
    var queue: [FakeDirectScriptedResponse] = []
    private(set) var prepareCount = 0
    private(set) var invalidateCount = 0
    private(set) var cancelCount = 0
    private(set) var requestCount = 0
    private(set) var recordedRequests: [[String: Any]] = []
    private(set) var rawRequestBodies: [Data] = []
    private var heldOnResponse: ((Int, [String: String], Bool?) -> Void)?
    private var heldOnData: ((Data) -> Void)?
    private var heldOnComplete: ((Error?, Bool?) -> Void)?
    private var heldRemaining: Data = Data()
    private var heldReused: Bool?
    private var heldStatus: Int = 200
    private var heldHeaders: [String: String] = [:]
    private var heldTask: FakeDirectHTTPStreamTask?
    private var heldErrorAfter: Bool = false
    private var heldNeedsResponse: Bool = false

    func enqueue(_ response: FakeDirectScriptedResponse) {
        lock.lock()
        queue.append(response)
        lock.unlock()
    }

    func prepareConnection(completion: @escaping (Result<Void, CloudPlannerFailure>) -> Void) {
        lock.lock()
        prepareCount += 1
        lock.unlock()
        completion(.success(()))
    }

    func invalidate() {
        lock.lock()
        invalidateCount += 1
        heldOnResponse = nil
        heldOnData = nil
        heldOnComplete = nil
        heldTask = nil
        lock.unlock()
    }

    func releaseHeld(sendLateData: Data? = nil, error: Error? = nil) {
        lock.lock()
        let onResp = heldOnResponse
        let onData = heldOnData
        let onComplete = heldOnComplete
        let remaining = heldRemaining
        let reused = heldReused
        let status = heldStatus
        let headers = heldHeaders
        let errAfter = heldErrorAfter
        let needsResp = heldNeedsResponse
        heldOnResponse = nil
        heldOnData = nil
        heldOnComplete = nil
        heldTask = nil
        heldRemaining = Data()
        heldNeedsResponse = false
        lock.unlock()

        if needsResp { onResp?(status, headers, reused) }
        if let sendLateData, !sendLateData.isEmpty {
            onData?(sendLateData)
        }
        if !remaining.isEmpty {
            onData?(remaining)
        }
        let finalError = error ?? (errAfter ? URLError(.networkConnectionLost) : nil)
        onComplete?(finalError, reused)
    }

    func startStream(
        request: URLRequest,
        onResponse: @escaping (Int, [String: String], Bool?) -> Void,
        onData: @escaping (Data) -> Void,
        onComplete: @escaping (Error?, Bool?) -> Void
    ) -> DirectHTTPStreamTask {
        let task = FakeDirectHTTPStreamTask()
        task.onCancel = { [weak self] in
            guard let self else { return }
            self.lock.lock()
            self.cancelCount += 1
            self.lock.unlock()
        }
        let body = request.httpBody ?? Data()
        let headerMap = request.allHTTPHeaderFields ?? [:]
        var lowerHeaderKeys: [String] = []
        var hasAPIKey = false
        for (k, v) in headerMap {
            lowerHeaderKeys.append(k.lowercased())
            if k.lowercased() == "x-api-key" && !v.isEmpty { hasAPIKey = true }
        }
        lock.lock()
        requestCount += 1
        rawRequestBodies.append(body)
        recordedRequests.append([
            "url": request.url?.absoluteString ?? "",
            "method": request.httpMethod ?? "",
            "header_keys": lowerHeaderKeys.sorted(),
            "has_x_api_key": hasAPIKey,
            "anthropic_version": headerMap["anthropic-version"] ?? "",
            "body_bytes": body.count,
            "body_utf8": String(decoding: body, as: UTF8.self),
        ])
        let script = queue.isEmpty ? FakeDirectScriptedResponse() : queue.removeFirst()
        lock.unlock()

        if script.holdBeforeResponse {
            lock.lock()
            heldTask = task
            heldOnResponse = onResponse
            heldOnData = onData
            heldOnComplete = onComplete
            heldRemaining = script.bodyBytes
            heldReused = script.connectionReused
            heldStatus = script.statusCode
            heldHeaders = script.headers
            heldErrorAfter = script.errorAfterOutput
            heldNeedsResponse = true
            lock.unlock()
            return task
        }

        if script.errorBeforeOutput {
            onComplete(URLError(.networkConnectionLost), script.connectionReused)
            return task
        }

        onResponse(script.statusCode, script.headers, script.connectionReused)

        if script.holdAfterFirstChunk {
            let cut = min(script.bodyBytes.count, max(1, script.bodyBytes.count / 2))
            let first = Data(script.bodyBytes.prefix(cut))
            let rest = Data(script.bodyBytes.dropFirst(cut))
            if !first.isEmpty { onData(first) }
            lock.lock()
            heldTask = task
            heldOnData = onData
            heldOnComplete = onComplete
            heldRemaining = rest
            heldReused = script.connectionReused
            heldErrorAfter = script.errorAfterOutput
            heldNeedsResponse = false
            lock.unlock()
            return task
        }

        if !script.bodyBytes.isEmpty {
            let step = script.splitSize > 0 ? script.splitSize : script.bodyBytes.count
            var offset = 0
            while offset < script.bodyBytes.count {
                if task.cancelled { break }
                let end = min(offset + step, script.bodyBytes.count)
                onData(Data(script.bodyBytes[offset..<end]))
                offset = end
            }
        }

        if task.cancelled {
            return task
        }

        if script.errorAfterOutput {
            onComplete(URLError(.networkConnectionLost), script.connectionReused)
        } else {
            onComplete(nil, script.connectionReused)
        }
        return task
    }
}

private func fixtureParseScriptedResponse(_ dict: [String: Any]) -> FakeDirectScriptedResponse {
    var body = Data()
    if let b64 = dict["body_base64"] as? String, let decoded = Data(base64Encoded: b64) {
        body = decoded
    } else if let text = dict["body_utf8"] as? String {
        body = Data(text.utf8)
    }
    var headers: [String: String] = [:]
    if let rawHeaders = dict["headers"] as? [String: String] {
        for (k, v) in rawHeaders { headers[k.lowercased()] = v }
    }
    return FakeDirectScriptedResponse(
        statusCode: fixtureInt(dict["status"]) ?? 200,
        headers: headers,
        connectionReused: dict["connection_reused"] as? Bool,
        bodyBytes: body,
        errorBeforeOutput: (dict["error_before_output"] as? Bool) ?? false,
        errorAfterOutput: (dict["error_after_output"] as? Bool) ?? false,
        holdAfterFirstChunk: (dict["hold_after_first_chunk"] as? Bool) ?? false,
        holdBeforeResponse: (dict["hold_before_response"] as? Bool) ?? false,
        splitSize: fixtureInt(dict["split_size"]) ?? 0
    )
}

private func fixtureParseAXNodes(_ raw: Any?) -> [DirectAXNode] {
    guard let list = raw as? [[String: Any]] else { return [] }
    return list.compactMap { item in
        guard let role = item["role"] as? String,
              let name = item["name"] as? String else { return nil }
        let ancestors = (item["ancestor_names"] as? [String]) ?? []
        let isSecure = (item["is_secure"] as? Bool) ?? false
        let value = item["value"] as? String
        return DirectAXNode(
            role: role,
            name: name,
            ancestorNames: ancestors,
            value: value,
            isSecure: isSecure
        )
    }
}

private func fixturePlannerOutcomeDict(_ outcome: CloudPlannerOutcome) -> [String: Any] {
    var resp: [String: Any] = [:]
    switch outcome.response {
    case .proposeStepGroup(let toolUseID, let proposal, let rawContent):
        resp["kind"] = "propose_step_group"
        resp["tool_use_id"] = toolUseID
        resp["step_count"] = proposal.steps.count
        resp["verbs"] = proposal.steps.map { $0.verb.rawValue }
        resp["raw_block_types"] = rawContent.compactMap { block -> String? in
            if case .object(let obj) = block, case .string(let t)? = obj["type"] { return t }
            return nil
        }
    case .finalResponse(let text, let unsupported, let needsClarification, let rawContent):
        resp["kind"] = "final_response"
        resp["text"] = text
        resp["unsupported"] = unsupported
        resp["needs_clarification"] = needsClarification
        resp["raw_block_types"] = rawContent.compactMap { block -> String? in
            if case .object(let obj) = block, case .string(let t)? = obj["type"] { return t }
            return nil
        }
    }
    return [
        "route": outcome.route.rawValue,
        "response": resp,
        "usage": outcome.usage.summaryDictionary(),
        "timings": outcome.timings.summaryDictionary(),
        "provider_request_id": outcome.providerRequestID ?? NSNull(),
        "stop_reason": outcome.stopReason ?? NSNull(),
        "attempts": outcome.attempts,
    ]
}

private func fixturePlannerFailureDict(_ failure: CloudPlannerFailure) -> [String: Any] {
    [
        "kind": failure.kind.rawValue,
        "status_code": failure.statusCode.map { $0 as Any } ?? NSNull(),
        "retry_after_seconds": failure.retryAfterSeconds.map { $0 as Any } ?? NSNull(),
        "error_type": failure.errorType ?? NSNull(),
        "error_code": failure.errorCode ?? NSNull(),
        "request_id": failure.requestID ?? NSNull(),
        "message": failure.message,
        "retryable": failure.retryable,
        "refusal_limit": failure.refusalLimit?.rawValue ?? NSNull(),
        "description": failure.description,
    ]
}

// MARK: - CU-13 stateful step-group fake app, driver & independent reader

private struct FakeStepGroupElement {
    let index: Int
    let role: String
    let label: String
    let actions: [String]
    let parentIndex: Int?
    let depth: Int
    let enabled: Bool
    let frameX: Double
    let frameY: Double
    let frameW: Double
    let frameH: Double
    let tabID: String?
}

private final class FakeStepGroupApp {
    private let lock = NSLock()
    var elements: [FakeStepGroupElement]
    private var fields: [String: String]

    init(elements: [FakeStepGroupElement], initialFields: [String: String] = [:]) {
        self.elements = elements
        self.fields = initialFields
    }

    func fieldValue(for key: String) -> String {
        lock.lock()
        defer { lock.unlock() }
        return fields[key] ?? ""
    }

    func setField(_ key: String, value: String) {
        lock.lock()
        fields[key] = value
        lock.unlock()
    }

    func allFields() -> [String: String] {
        lock.lock()
        defer { lock.unlock() }
        return fields
    }
}

private final class FakeStepGroupDriver: GroundingToolDispatching {
    let app: FakeStepGroupApp
    var isReadyForInstantCall: Bool
    var connectionEpoch: Int
    var holdWriteIndices: Set<Int> = []
    var applyBeforeHoldIndices: Set<Int> = []
    var dropEffectIndices: Set<Int> = []
    var injectModalAfterWriteIndex: Int?
    var closeWindowAfterWriteIndex: Int?
    var moveWindowAfterWriteIndex: Int?
    var stopOnWriteIndex: Int?
    var stopOnStateIndex: Int?
    var writeReplyMode: String = "ack"
    var onWindowOrigin: () -> CGPoint = { CGPoint(x: 120, y: 80) }
    var onInjectModal: (() -> Void)?
    var onCloseWindow: (() -> Void)?
    var onMoveWindow: (() -> Void)?
    var onStop: ((Int) -> Void)?

    private(set) var warmCalls = 0
    private(set) var stateCalls: [[String: Any]] = []
    private(set) var dispatchedCalls: [[String: Any]] = []
    private var snapshotSeq = 0
    private var latestTokenToLabel: [String: String] = [:]
    private var pendingWrites: [(writeIndex: Int, completion: (DriverToolReply) -> Void)] = []

    init(app: FakeStepGroupApp, warm: Bool = true, epoch: Int = 1) {
        self.app = app
        self.isReadyForInstantCall = warm
        self.connectionEpoch = epoch
    }

    var pendingWriteCount: Int { pendingWrites.count }

    func warmConnection() {
        warmCalls += 1
    }

    func restart() {
        connectionEpoch += 1
    }

    func resetTracking() {
        stateCalls.removeAll()
        dispatchedCalls.removeAll()
        pendingWrites.removeAll()
        latestTokenToLabel.removeAll()
    }

    func releasePendingWrite(index: Int, mode: String, code: String = "") -> Bool {
        guard index >= 0, index < pendingWrites.count else { return false }
        let item = pendingWrites.remove(at: index)
        DispatchQueue.main.async {
            item.completion(fixtureDriverToolReply(mode: mode, code: code))
        }
        return true
    }

    private func applyWrite(tool: String, label: String, arguments: [String: Any]) {
        switch tool {
        case "set_value":
            if let value = arguments["value"] {
                app.setField(label, value: "\(value)")
            }
        case "type_text":
            let text = (arguments["text"] as? String) ?? ""
            app.setField(label, value: app.fieldValue(for: label) + text)
        case "click":
            app.setField(label, value: "clicked")
        default:
            break
        }
    }

    func callToolReplyIfReady(
        _ name: String,
        arguments: [String: Any],
        timeout: TimeInterval,
        completion: @escaping (DriverToolReply) -> Void
    ) -> Bool {
        let _ = timeout
        guard isReadyForInstantCall else {
            warmConnection()
            return false
        }
        if name == "get_window_state" {
            let stateIndex = stateCalls.count
            stateCalls.append(["tool": name, "arguments": arguments])
            if stopOnStateIndex == stateIndex {
                let stopFn = onStop
                DispatchQueue.main.async { stopFn?(stateIndex) }
            }
            snapshotSeq += 1
            let snapID = "sg-snap-\(snapshotSeq)"
            let pid = fixtureInt(arguments["pid"]) ?? 100
            let wid = fixtureInt(arguments["window_id"]) ?? 101
            let origin = onWindowOrigin()
            var tokenMap: [String: String] = [:]
            var rawElements: [[String: Any]] = []
            for el in app.elements {
                let token = "\(snapID):\(el.index)"
                tokenMap[token] = el.label
                var obj: [String: Any] = [
                    "element_index": el.index,
                    "element_token": token,
                    "role": el.role,
                    "label": el.label,
                    "actions": el.actions,
                    "frame": [
                        "x": Double(origin.x) + el.frameX,
                        "y": Double(origin.y) + el.frameY,
                        "width": el.frameW,
                        "height": el.frameH,
                    ],
                    "depth": el.depth,
                    "enabled": el.enabled,
                ]
                if let parent = el.parentIndex { obj["parent_index"] = parent }
                if let tabID = el.tabID { obj["tab_id"] = tabID }
                let val = app.fieldValue(for: el.label)
                if !val.isEmpty { obj["value"] = val }
                rawElements.append(obj)
            }
            // Match Driver 0.55.0: a new get_window_state invalidates older element tokens.
            latestTokenToLabel = tokenMap
            let payload: [String: Any] = [
                "structuredContent": [
                    "pid": pid,
                    "window_id": wid,
                    "snapshot_id": snapID,
                    "truncated": false,
                    "elements_complete": true,
                    "elements": rawElements,
                ]
            ]
            DispatchQueue.main.async {
                completion(.result(payload))
            }
            return true
        }

        let writeIndex = dispatchedCalls.count
        dispatchedCalls.append(["tool": name, "arguments": arguments])
        guard let token = arguments["element_token"] as? String,
              let label = latestTokenToLabel[token] else {
            DispatchQueue.main.async {
                completion(.result([
                    "isError": true,
                    "structuredContent": ["applied": false, "status": "stale_token"],
                ]))
            }
            return true
        }

        if holdWriteIndices.contains(writeIndex) {
            if applyBeforeHoldIndices.contains(writeIndex) {
                applyWrite(tool: name, label: label, arguments: arguments)
            }
            pendingWrites.append((writeIndex: writeIndex, completion: completion))
            if stopOnWriteIndex == writeIndex {
                let stopFn = onStop
                DispatchQueue.main.async { stopFn?(writeIndex) }
            }
            return true
        }

        let dropEffect = dropEffectIndices.contains(writeIndex)
        if !dropEffect && writeReplyMode != "reject" {
            applyWrite(tool: name, label: label, arguments: arguments)
        }
        if injectModalAfterWriteIndex == writeIndex { onInjectModal?() }
        if closeWindowAfterWriteIndex == writeIndex { onCloseWindow?() }
        if moveWindowAfterWriteIndex == writeIndex { onMoveWindow?() }
        if stopOnWriteIndex == writeIndex {
            let stopFn = onStop
            DispatchQueue.main.async { stopFn?(writeIndex) }
        }
        let replyMode = writeReplyMode
        DispatchQueue.main.async {
            completion(fixtureDriverToolReply(mode: replyMode))
        }
        return true
    }
}

private final class FakeChangeSignalSub: ChangeSignalSubscription {
    private let lock = NSLock()
    private var cancelled = false
    private let onCancel: () -> Void

    init(onCancel: @escaping () -> Void) {
        self.onCancel = onCancel
    }

    func cancel() {
        lock.lock()
        if cancelled {
            lock.unlock()
            return
        }
        cancelled = true
        lock.unlock()
        onCancel()
    }
}

private final class FakeChangeSignalSource: ChangeSignalSource {
    private let lock = NSLock()
    private var activeCount = 0
    private var totalSubscribed = 0
    private var totalCancelled = 0
    private var subscribers: [Int: (ChangeSignalEvent) -> Void] = [:]
    private var nextSubID = 0
    private var timeline: [String] = []
    private var subscribedScopes: [[String: Any]] = []
    private let returnNil: Bool
    private let hangSemaphore: DispatchSemaphore?
    private let emitAfterSubscribe: [ChangeSignalEvent]

    init(
        returnNil: Bool = false,
        hangSemaphore: DispatchSemaphore? = nil,
        emitAfterSubscribe: [ChangeSignalEvent] = []
    ) {
        self.returnNil = returnNil
        self.hangSemaphore = hangSemaphore
        self.emitAfterSubscribe = emitAfterSubscribe
    }

    func recordEvent(_ label: String) {
        lock.lock()
        timeline.append(label)
        lock.unlock()
    }

    func snapshot() -> [String: Any] {
        lock.lock()
        defer { lock.unlock() }
        return [
            "active_subscriptions": activeCount,
            "total_subscriptions": totalSubscribed,
            "total_cancellations": totalCancelled,
            "timeline": timeline,
            "scopes": subscribedScopes,
        ]
    }

    func emit(pid: pid_t, windowID: Int, kind: String) {
        lock.lock()
        let targets = Array(subscribers.values)
        timeline.append("signal:\(pid):\(windowID):\(kind)")
        lock.unlock()
        let event = ChangeSignalEvent(pid: pid, windowID: windowID, kind: kind)
        for handler in targets {
            handler(event)
        }
    }

    func emitBurst(pid: pid_t, windowID: Int, kind: String, count: Int) {
        lock.lock()
        let targets = Array(subscribers.values)
        timeline.append("burst:\(count)")
        lock.unlock()
        let event = ChangeSignalEvent(pid: pid, windowID: windowID, kind: kind)
        for _ in 0..<count {
            for handler in targets {
                handler(event)
            }
        }
    }

    func subscribe(
        scope: ChangeSignalScope,
        onSignal: @escaping (ChangeSignalEvent) -> Void
    ) -> ChangeSignalSubscription? {
        recordEvent("subscribe_start")
        if let hangSemaphore {
            hangSemaphore.wait()
        }
        if returnNil {
            recordEvent("subscribe_nil")
            return nil
        }
        lock.lock()
        nextSubID += 1
        let subID = nextSubID
        activeCount += 1
        totalSubscribed += 1
        subscribers[subID] = onSignal
        subscribedScopes.append([
            "pid": Int(scope.pid),
            "window_id": scope.windowID,
            "notifications": Array(scope.notifications).sorted(),
        ])
        timeline.append("subscribe_return")
        let immediateEvents = emitAfterSubscribe
        lock.unlock()

        for ev in immediateEvents {
            recordEvent("signal_pre_read:\(ev.pid):\(ev.windowID):\(ev.kind)")
            onSignal(ev)
        }

        return FakeChangeSignalSub { [weak self] in
            guard let self else { return }
            self.lock.lock()
            self.subscribers.removeValue(forKey: subID)
            self.activeCount = max(0, self.activeCount - 1)
            self.totalCancelled += 1
            self.timeline.append("subscribe_cancel")
            self.lock.unlock()
        }
    }
}

private final class FakeSignalStateReader: IndependentStateReader {
    let kind: VerificationReaderKind = .ax
    let readerID = "signal_ax"
    let supportedFields: Set<String> = ["field_value"]
    private let lock = NSLock()
    private var currentValue: String
    private let expectedValue: String
    private let flipBeforeRead: Int?
    private let clockNs: () -> UInt64
    private let onRead: ((Int) -> Void)?
    private var readCount = 0
    private var readTimesNs: [UInt64] = []

    init(
        initialValue: String,
        expectedValue: String,
        flipBeforeRead: Int? = nil,
        clockNs: @escaping () -> UInt64,
        onRead: ((Int) -> Void)? = nil
    ) {
        self.currentValue = initialValue
        self.expectedValue = expectedValue
        self.flipBeforeRead = flipBeforeRead
        self.clockNs = clockNs
        self.onRead = onRead
    }

    func setValue(_ value: String) {
        lock.lock()
        currentValue = value
        lock.unlock()
    }

    func snapshot() -> (count: Int, timesNs: [UInt64], value: String) {
        lock.lock()
        defer { lock.unlock() }
        return (readCount, readTimesNs, currentValue)
    }

    func read(check: VerificationCheck, notBeforeNs: UInt64, deadlineNs: UInt64) -> VerificationVerdict? {
        let _ = deadlineNs
        lock.lock()
        readCount += 1
        let seq = readCount
        if let flipBeforeRead, seq >= flipBeforeRead {
            currentValue = expectedValue
        }
        let val = currentValue
        let now = max(notBeforeNs, clockNs())
        readTimesNs.append(now)
        lock.unlock()
        onRead?(seq)
        let matched = (val == expectedValue)
        return VerificationVerdict(
            state: matched ? .pass : .fail,
            checkID: check.checkID,
            evidenceRef: matched ? "sig-ev-\(seq)" : "sig-no-\(seq)",
            observedNs: now,
            provenAbsent: !matched
        )
    }
}

private final class FakeStepGroupStateReader: IndependentStateReader {
    let kind: VerificationReaderKind = .ax
    let readerID: String
    let supportedFields: Set<String>
    private let app: FakeStepGroupApp
    private let expectedValues: [String: String]
    private let unknownSubjects: Set<String>
    private let stopOnReadSubject: String?
    private let onStop: (() -> Void)?
    private let lock = NSLock()
    private var readSeq = 0
    private var didTriggerStop = false
    private var reads: [[String: Any]] = []

    init(
        readerID: String,
        fields: [String],
        app: FakeStepGroupApp,
        expectedValues: [String: String],
        unknownSubjects: Set<String>,
        stopOnReadSubject: String? = nil,
        onStop: (() -> Void)? = nil
    ) {
        self.readerID = readerID
        self.supportedFields = Set(fields)
        self.app = app
        self.expectedValues = expectedValues
        self.unknownSubjects = unknownSubjects
        self.stopOnReadSubject = stopOnReadSubject
        self.onStop = onStop
    }

    func snapshotReads() -> [[String: Any]] {
        lock.lock()
        defer { lock.unlock() }
        return reads
    }

    func read(check: VerificationCheck, notBeforeNs: UInt64, deadlineNs: UInt64) -> VerificationVerdict? {
        let _ = deadlineNs
        var shouldStop = false
        lock.lock()
        readSeq += 1
        let seq = readSeq
        if !didTriggerStop, let stopSub = stopOnReadSubject, stopSub == check.subject {
            didTriggerStop = true
            shouldStop = true
        }
        lock.unlock()

        if shouldStop, let onStop {
            if Thread.isMainThread {
                onStop()
            } else {
                DispatchQueue.main.sync(execute: onStop)
            }
        }

        // Check subjects are identifiers ("Field-One"); the app keys fields by label.
        let observed = app.fieldValue(for: check.subject.replacingOccurrences(of: "-", with: " "))
        let ref = "sg-ev-\(seq)"
        if unknownSubjects.contains(check.subject) {
            lock.lock()
            reads.append([
                "subject": check.subject,
                "field": check.field,
                "observed": observed,
                "state": "unknown",
            ])
            lock.unlock()
            return VerificationVerdict(
                state: .unknown, checkID: check.checkID, evidenceRef: nil, observedNs: notBeforeNs
            )
        }
        let expected = expectedValues[check.subject] ?? ""
        let matched: Bool
        switch check.op {
        case .eq: matched = (observed == expected)
        case .contains: matched = observed.contains(expected)
        case .exists: matched = !observed.isEmpty
        case .absent: matched = observed.isEmpty
        }
        lock.lock()
        reads.append([
            "subject": check.subject,
            "field": check.field,
            "observed": observed,
            "state": matched ? "pass" : "fail",
        ])
        lock.unlock()
        return VerificationVerdict(
            state: matched ? .pass : .fail,
            checkID: check.checkID,
            evidenceRef: ref,
            observedNs: notBeforeNs,
            provenAbsent: !matched
        )
    }
}

private func fixtureStepGroupResultDict(_ r: StepGroupResult) -> [String: Any] {
    var out = r.replanSummary()
    out["grounding_calls"] = r.metrics.groundingCalls
    out["write_calls"] = r.metrics.writeCalls
    out["duration_ms"] = r.metrics.durationMs
    out["batch_result_stopped_at_step"] = r.batchResult?.stoppedAtStep.map { $0 as Any } ?? NSNull()
    out["outcomes"] = r.batchResult?.outcomes.map { $0.summaryDictionary() } ?? []
    return out
}

private func fixtureGroundingSummary(
    _ result: GroundingResult,
    handleStore: inout [String: GroundedControlHandle],
    evidenceStore: inout [String: FastPathTargetEvidence]
) -> [String: Any] {
    switch result {
    case .resolved(let handle, let evidence):
        let key = "h\(handleStore.count + 1)"
        handleStore[key] = handle
        evidenceStore[key] = evidence
        return [
            "outcome": "resolved",
            "code": "resolved",
            "handle_key": key,
            "snapshot_id": handle.snapshotID,
            "element_token": handle.elementToken,
            "element_index": handle.elementIndex,
            "session_epoch": handle.sessionEpoch,
            "pid": Int(handle.pid),
            "process_start_ns": handle.processStartNs,
            "window_id": handle.windowID,
            "bundle_id": handle.bundleID,
            "observation_revision": Int(handle.observationRevision),
            "role": handle.role,
            "tab_id": handle.tabID ?? NSNull(),
            "evidence_known": evidence.knownSnapshot,
            "evidence_role": evidence.role ?? NSNull(),
            "evidence_label": evidence.label ?? NSNull(),
        ]
    case .ambiguous(let count, let code):
        return ["outcome": "ambiguous", "candidate_count": count, "code": code]
    case .visualNeeded(let code):
        return ["outcome": "visual_needed", "code": code]
    case .unavailable(let code):
        return ["outcome": "unavailable", "code": code]
    case .stale(let code):
        return ["outcome": "stale", "code": code]
    }
}

private func fixtureDriverReply(from raw: [String: Any]) -> DriverToolReply {
    let kind = (raw["kind"] as? String) ?? "result"
    if kind == "noReply" { return .noReply }
    if kind == "rpcError" { return .rpcError((raw["payload"] as? [String: Any]) ?? [:]) }
    return .result((raw["payload"] as? [String: Any]) ?? [:])
}

private func fixtureGroundingRequest(from raw: [String: Any]) -> GroundingRequest {
    GroundingRequest(
        role: (raw["role"] as? String) ?? "AXButton",
        name: (raw["name"] as? String) ?? "",
        ancestorName: raw["ancestorName"] as? String,
        action: (raw["action"] as? String) ?? "click",
        targetTabID: raw["targetTabID"] as? String
    )
}

private func fixtureVisualCropTransformDict(_ t: VisualCropTransform) -> [String: Any] {
    [
        "source_width": t.sourceWidth,
        "source_height": t.sourceHeight,
        "crop_x": t.cropX,
        "crop_y": t.cropY,
        "crop_width": t.cropWidth,
        "crop_height": t.cropHeight,
        "encoded_width": t.encodedWidth,
        "encoded_height": t.encodedHeight,
        "window_x": t.windowBounds.x,
        "window_y": t.windowBounds.y,
        "window_width": t.windowBounds.width,
        "window_height": t.windowBounds.height,
        "expected_scale": t.expectedScale,
        "pixels_per_point_x": t.pixelsPerPointX,
        "pixels_per_point_y": t.pixelsPerPointY,
    ]
}

private func fixtureVisualCropSummary(
    _ result: VisualCropResult,
    preparedMap: inout [String: VisualCropPrepared],
    ticketMap: inout [String: VisualCropUploadTicket]
) -> [String: Any] {
    switch result {
    case .prepared(let crop, let ticket):
        let ckey = "vc\(preparedMap.count + 1)"
        let tkey = "vt\(ticketMap.count + 1)"
        preparedMap[ckey] = crop
        ticketMap[tkey] = ticket
        return [
            "outcome": "prepared",
            "code": "prepared",
            "crop_key": ckey,
            "ticket_key": tkey,
            "frame_id": crop.frameID,
            "frame_revision": Int(crop.frameRevision),
            "mask_count": crop.maskCount,
            "byte_count": crop.byteCount,
            "pixel_width": crop.pixelWidth,
            "pixel_height": crop.pixelHeight,
            "mime_type": crop.mimeType,
            "has_image": !crop.imageData.isEmpty,
            "image_base64": crop.imageData.base64EncodedString(),
            "transform": fixtureVisualCropTransformDict(crop.transform),
            "binding_pid": Int(crop.binding.pid),
            "binding_window_id": crop.binding.windowID,
            "binding_scale": crop.binding.scale,
            "binding_epoch": crop.binding.sessionEpoch,
            "binding_snapshot_id": crop.binding.snapshotID,
            "binding_turn_id": crop.binding.turnID,
        ]
    case .unchanged(let frameID, let frameRevision, let maskCount):
        return [
            "outcome": "unchanged",
            "code": "unchanged",
            "frame_id": frameID,
            "frame_revision": Int(frameRevision),
            "mask_count": maskCount,
            "byte_count": 0,
            "has_image": false,
        ]
    case .refused(let code, let maskCount):
        return [
            "outcome": "refused",
            "code": code,
            "mask_count": maskCount,
            "byte_count": 0,
            "has_image": false,
        ]
    }
}

/// Thread-safe fake state reader delegating comparison logic to InstantAccessibilityReader.
private final class FakeInstantStateReader: InstantCommandStateReading {
    private let lock = NSLock()
    private var scrollValues: [Double?]
    private var tabStates: [(index: Int, count: Int)?]
    private var baselineSleepMs: Int
    private var verifySleepMs: Int
    private let customSignalNotifications: Set<String>?
    private var _baselineStarted = false
    private var _readCalls = 0
    private var backing: InstantAccessibilityReader!

    init(
        scrollValues: [Double?],
        tabStates: [(index: Int, count: Int)?],
        baselineSleepMs: Int = 0,
        verifySleepMs: Int = 0,
        customSignalNotifications: Set<String>? = nil
    ) {
        self.scrollValues = scrollValues
        self.tabStates = tabStates
        self.baselineSleepMs = baselineSleepMs
        self.verifySleepMs = verifySleepMs
        self.customSignalNotifications = customSignalNotifications
        self.backing = InstantAccessibilityReader(
            readScrollPosition: { [weak self] _ in self?.nextScroll() },
            readTabState: { [weak self] _ in self?.nextTab() }
        )
    }

    var baselineStarted: Bool { lock.lock(); defer { lock.unlock() }; return _baselineStarted }
    var readCalls: Int { lock.lock(); defer { lock.unlock() }; return _readCalls }

    func update(scrollValues: [Double?]?, tabStates: [(index: Int, count: Int)?]?) {
        lock.lock()
        defer { lock.unlock() }
        if let scrollValues { self.scrollValues = scrollValues }
        if let tabStates { self.tabStates = tabStates }
    }

    private func nextScroll() -> Double? {
        lock.lock()
        _readCalls += 1
        let sleepMs = verifySleepMs
        let value: Double?
        if scrollValues.isEmpty {
            value = nil
        } else if scrollValues.count == 1 {
            value = scrollValues[0]
        } else {
            value = scrollValues.removeFirst()
        }
        lock.unlock()
        if sleepMs > 0 { Thread.sleep(forTimeInterval: Double(sleepMs) / 1000.0) }
        return value
    }

    private func nextTab() -> (index: Int, count: Int)? {
        lock.lock()
        _readCalls += 1
        let sleepMs = verifySleepMs
        let value: (index: Int, count: Int)?
        if tabStates.isEmpty {
            value = nil
        } else if tabStates.count == 1 {
            value = tabStates[0]
        } else {
            value = tabStates.removeFirst()
        }
        lock.unlock()
        if sleepMs > 0 { Thread.sleep(forTimeInterval: Double(sleepMs) / 1000.0) }
        return value
    }

    func readBaseline(for intent: InstantIntent, target: InstantWindowTarget) -> InstantBaselineResult {
        lock.lock()
        _baselineStarted = true
        let sleepMs = baselineSleepMs
        lock.unlock()
        if sleepMs > 0 { Thread.sleep(forTimeInterval: Double(sleepMs) / 1000.0) }
        return backing.readBaseline(for: intent, target: target)
    }

    func makeVerificationCheck(
        for intent: InstantIntent,
        target: InstantWindowTarget,
        baseline: InstantBaseline
    ) -> (check: VerificationCheck, reader: IndependentStateReader) {
        backing.makeVerificationCheck(for: intent, target: target, baseline: baseline)
    }

    func makeSignalScope(
        for intent: InstantIntent,
        target: InstantWindowTarget,
        baseline: InstantBaseline
    ) -> ChangeSignalScope? {
        let _ = intent
        let _ = baseline
        guard let customSignalNotifications else { return nil }
        return ChangeSignalScope(
            pid: target.pid,
            windowID: target.windowID,
            windowBounds: target.bounds,
            targetElement: nil,
            notifications: customSignalNotifications
        )
    }
}

private func fixtureOptionalDoubles(_ raw: Any?) -> [Double?] {
    guard let list = raw as? [Any] else { return [] }
    return list.map { item in
        if item is NSNull { return nil }
        return (item as? NSNumber)?.doubleValue
    }
}

private func fixtureOptionalTabs(_ raw: Any?) -> [(index: Int, count: Int)?] {
    guard let list = raw as? [Any] else { return [] }
    return list.map { item in
        guard let dict = item as? [String: Any],
              let index = fixtureInt(dict["index"]),
              let count = fixtureInt(dict["count"]) else { return nil }
        return (index: index, count: count)
    }
}

/// Deterministic fake AX tree for a SceneProbe: records every attribute read.
private final class SceneProbeFixture {
    let nodes: [Int: [String: Any]]
    let tick: Double
    let deadline: Double
    var clock: Double
    var calls: [[String: Any]] = []

    init(nodes: [Int: [String: Any]], start: Double, tick: Double, deadline: Double) {
        self.nodes = nodes
        self.tick = tick
        self.deadline = deadline
        self.clock = start
    }

    private func record(_ id: Int, _ kind: String) {
        calls.append(["id": id, "kind": kind, "at": clock])
        clock += tick
    }

    func text(_ id: Int, _ key: String) -> String {
        record(id, key)
        return nodes[id]?[key] as? String ?? ""
    }

    func children(_ id: Int) -> [Int] {
        record(id, "children")
        return (nodes[id]?["children"] as? [Any] ?? []).compactMap(fixtureInt)
    }

    func probe(root: Int) -> SceneProbe {
        SceneProbe(
            root: root,
            identity: { [self] id in
                guard clock < deadline else { return nil }
                let role = text(id, "role")
                guard clock < deadline else { return nil }
                return (role, text(id, "subrole"))
            },
            title: { [self] in text($0, "title") },
            description: { [self] in text($0, "description") },
            children: { [self] in children($0) },
            now: { [self] in clock })
    }
}

/// Dev-only asynchronous scene read fixture: retains completions until released.
private final class SceneReadFixture {
    var callbacks: [(String) -> Void] = []
    var reads = 0

    func hold() {
        callbacks = []
        reads = 0
        SceneReader.testRead = { [weak self] completion in
            guard let self else { return }
            self.callbacks.append(completion)
            self.reads += 1
        }
    }

    func reset() {
        SceneReader.testRead = nil
        SceneReader.testCapture = { "" }
        callbacks = []
        reads = 0
    }

    func release(_ text: String) -> Bool {
        guard !callbacks.isEmpty else { return false }
        let completion = callbacks.removeFirst()
        completion(text)
        return true
    }
}


private func mirrorArrayCount(_ object: Any, label: String) -> Int {
    guard let value = Mirror(reflecting: object).children.first(where: { $0.label == label })?.value else {
        return -1
    }
    return Mirror(reflecting: value).children.count
}

private func contextSwitchState(_ agent: PromptAgent) -> [String: Any] {
    [
        "phase": "\(agent.phase)",
        "activeProvider": agent.activeProvider,
        "activeUserID": agent.activeUserID,
        "activeTaskID": agent.activeTaskID,
        "awaitingFreshScope": agent.awaitingFreshScope,
        "allowedCloudScope": agent.allowedCloudScope,
        "outboxCount": mirrorArrayCount(agent, label: "outbox"),
        "sceneOutboxCount": mirrorArrayCount(agent, label: "sceneOutbox"),
        "pendingAcksCount": mirrorArrayCount(agent, label: "pendingAcks"),
        "runSentCount": mirrorArrayCount(agent, label: "runSent"),
    ]
}

/// Deterministic fake environment for testing SceneReader scoping, coalescing,
/// invalidation, timeout, and Stop without touching the live desktop.
private final class SceneScopeFixture {
    struct WorkItem {
        let id: Int
        let windowID: Int
        let pid: pid_t
        let processStartNs: Int
        let run: () -> Void
    }

    struct TimeoutItem {
        let id: Int
        var cancelled: Bool
        let fire: () -> Void
    }

    var clock: TimeInterval = 1.0
    var frontPid: pid_t = 100
    var frontName = "Notes"
    var processStarts: [pid_t: Int] = [100: 5_000_000]
    var windows: [FrontWindowInfo] = [
        FrontWindowInfo(windowID: 101, pid: 100, layer: 0,
                        bounds: CGRect(x: 0, y: 0, width: 800, height: 600),
                        isOnScreen: true, ownerName: "Notes", title: "A", zIndex: 0)
    ]
    var scale: Double = 2.0
    var excluded = false
    var bundleID = ""
    var bundlePath = ""
    var controls: [[String: String]] = []
    var nextCaptureText = ""
    var captureCount = 0
    var useAssembledScene = false
    var nextWorkID = 0
    var nextTimeoutID = 0
    var work: [WorkItem] = []
    var timeouts: [TimeoutItem] = []
    var events: [[String: Any]] = []
    private var cacheEvents: [[String: Any]] = []
    private var reader: SceneReader!

    init() {
        let env = SceneEnvironment(
            now: { [weak self] in self?.clock ?? 0 },
            frontmostApp: { [weak self] in
                guard let self, self.frontPid > 0 else { return nil }
                return (self.frontPid, self.frontName)
            },
            processStartNs: { [weak self] pid in self?.processStarts[pid] ?? 0 },
            windows: { [weak self] in self?.windows ?? [] },
            displayScale: { [weak self] _ in self?.scale ?? 1.0 },
            isExcluded: { [weak self] _ in self?.excluded ?? false },
            capture: { [weak self] snapshot, _ in
                guard let self else { return "" }
                self.captureCount += 1
                if !self.nextCaptureText.isEmpty { return self.nextCaptureText }
                if self.useAssembledScene {
                    return SceneReader.assembleScene(
                        app: snapshot.name,
                        pid: snapshot.pid,
                        front: snapshot.window,
                        otherWindows: snapshot.windows,
                        scale: CGFloat(snapshot.displayScale),
                        controls: self.controls,
                        processStartNs: snapshot.processStartNs,
                        context: snapshot.context,
                        previousControls: snapshot.previousControls,
                        siblingProcessStarts: snapshot.siblingProcessStarts,
                        bundleID: self.bundleID,
                        bundlePath: self.bundlePath
                    )
                }
                return "SCENE:\(snapshot.pid):\(snapshot.processStartNs):\(snapshot.window.windowID):\(Int(snapshot.displayScale))"
            },
            runAsync: { [weak self] block in
                guard let self else { return }
                let front = self.windows.first(where: { $0.pid == self.frontPid && $0.layer == 0 })
                let id = self.nextWorkID
                self.nextWorkID += 1
                self.work.append(WorkItem(
                    id: id,
                    windowID: front?.windowID ?? 0,
                    pid: self.frontPid,
                    processStartNs: self.processStarts[self.frontPid] ?? 0,
                    run: block
                ))
            },
            deliverMain: { block in block() },
            scheduleTimeout: { [weak self] _, block in
                guard let self else { return {} }
                let id = self.nextTimeoutID
                self.nextTimeoutID += 1
                self.timeouts.append(TimeoutItem(id: id, cancelled: false, fire: block))
                return { [weak self] in
                    guard let self, let idx = self.timeouts.firstIndex(where: { $0.id == id }) else { return }
                    self.timeouts[idx].cancelled = true
                }
            }
        )
        reader = SceneReader(environment: env)
        reader.onCacheEvent = { [weak self] outcome, reason, durationMs, avoided in
            self?.cacheEvents.append([
                "outcome": outcome, "reason": reason, "durationMs": durationMs, "avoided": avoided
            ])
        }
    }

    func read(waiter: String, scope: String) {
        let savedRead = SceneReader.testRead
        let savedCapture = SceneReader.testCapture
        SceneReader.testRead = nil
        SceneReader.testCapture = nil
        defer {
            SceneReader.testRead = savedRead
            SceneReader.testCapture = savedCapture
        }
        reader.read(scope: scope) { [weak self] text in
            guard let self else { return }
            self.events.append(["waiter": waiter, "text": text, "seq": self.events.count])
        }
    }

    func complete(index: Int, text: String) -> Bool {
        guard work.indices.contains(index) else { return false }
        let item = work[index]
        nextCaptureText = text
        item.run()
        nextCaptureText = ""
        return true
    }

    func fireTimeout(index: Int) -> Bool {
        guard timeouts.indices.contains(index) else { return false }
        let item = timeouts[index]
        item.fire()
        return true
    }

    func invalidate(_ raw: String) -> Bool {
        guard let reason = SceneInvalidationReason(rawValue: raw) else { return false }
        reader.invalidate(reason: reason)
        return true
    }

    func setContext(taskID: String, provider: String, userID: String) {
        reader.setContext(taskID: taskID, provider: provider, userID: userID)
    }

    func grantScope(provider: String, scope: String) -> Bool {
        reader.grantScope(provider: provider, scope: scope)
    }

    func state() -> [String: Any] {
        [
            "events": events,
            "captureCount": captureCount,
            "workCount": work.count,
            "timeouts": timeouts.map { ["id": $0.id, "cancelled": $0.cancelled] },
            "revision": Int(reader.revision),
            "cacheCount": reader.cacheCount,
            "cacheEvents": cacheEvents,
            "inFlightKeyCount": reader.inFlightKeyCount,
            "inFlightWaiterCount": reader.inFlightWaiterCount,
            "needsFreshScope": reader.needsFreshScope,
        ]
    }
}

private func fixtureWaitRecorderKind(_ path: String, kind: String, timeout: TimeInterval) -> Bool {
    let needle = "\"kind\":\"\(kind)\""
    let deadline = Date().addingTimeInterval(timeout)
    while Date() < deadline {
        if let data = try? Data(contentsOf: URL(fileURLWithPath: path)),
           let text = String(data: data, encoding: .utf8), text.contains(needle) {
            return true
        }
        usleep(2_000)
    }
    return false
}

@main
enum Harness {
    static func main() {
        signal(SIGPIPE, SIG_IGN)  // as DeskAgentHost does
        #if DESKAGENT_DEV_HARNESS
        // Never read the real desktop from the fake-CLI harness.
        SceneReader.testCapture = { "" }
        #endif
        _ = DrawGuard.runIfRequested()
        // Each test harness starts from the default model; the test process
        // otherwise shares its own preference domain across harness runs.
        UserDefaults.standard.removeObject(forKey: "promptModel")
        // Never fall through to a real Claude Code install.
        let home = environment["CFFIXED_USER_HOME"]!
        // Foundation drops the /private prefix, so compare resolved paths.
        func resolved(_ path: String) -> String { (path as NSString).resolvingSymlinksInPath }
        guard resolved(NSHomeDirectory()) == resolved(home),
              PromptAgent.claudePath() == "\(NSHomeDirectory())/.local/bin/claude" else {
            FileHandle.standardError.write(Data("fake claude is not the one that would run\n".utf8))
            exit(3)
        }

        // Existing behaviour tests use their own ConfiguredGate specs or pass everything
        // through; window-gate tests install a FrontWindowGate with fakes.
        let agent = PromptAgent(gates: [PassThroughGate()])
        // Keep harness tests off live AXObserver calls unless a test installs a fake source.
        agent.changeSignalSource = nil
        let drawState = DrawHarnessState()
        agent.cancelDrawing = { drawState.cancelDrawing() }
        let drawPermits = DrawPermitStore()
        agent.drawPermits = drawPermits
        var phases: [String] = []
        var onSteps: [String] = []
        agent.onPhaseChanged = { phases.append("\($0)") }
        agent.onStep = { onSteps.append($0) }
        var fakeNow = 1000.0
        var stuckNow = 0.0
        var stuckDetector = StuckDetector(clock: { stuckNow })
        var testLog: RunLog?
        var frontWorld: FakeFrontWorld?
        var panelShield: FakePanelMouseShield?
        var clickGate: PanelClickGate?
        var liveDocGate: DocumentGuard?
        var verifyJobs: [String: [String: Any]] = [:]
        var instantDriver: FakeInstantDriver?
        var groundingDriver: FakeGroundingDriver?
        var groundingHandles: [String: GroundedControlHandle] = [:]
        var groundingEvidences: [String: FastPathTargetEvidence] = [:]
        var groundingGrants: [String: FastPathGrant] = [:]
        var groundingLastResult: [String: Any]?
        var groundingDone = false
        var groundingProcessStarts: [pid_t: Int] = [:]
        var groundingAppIdentities: [pid_t: PromptAgent.GroundingAppIdentity] = [:]
        var visualCropDefaultScale: Double = 1.0
        var visualCropScreenScales: [(frame: CGRect, scale: Double)] = []
        var visualCropDriverPIDs: Set<pid_t> = []
        let visualCropProcessingQueue = DispatchQueue(label: "deskagent.test.visualcrop")
        var visualCropProcessingHolds: [DispatchSemaphore] = []
        var visualCropPreparedMap: [String: VisualCropPrepared] = [:]
        var visualCropTransformMap: [String: VisualCropTransform] = [:]
        var visualCropTicketMap: [String: VisualCropUploadTicket] = [:]
        var visualCropLastResult: [String: Any]?
        var visualCropDone = false
        var stepGroupApp: FakeStepGroupApp?
        var stepGroupDriver: FakeStepGroupDriver?
        var stepGroupReader: FakeStepGroupStateReader?
        var stepGroupSignalSource: FakeChangeSignalSource?
        var stepGroupStoreRef: FastPathReceiptStore?
        var stepGroupLastResult: [String: Any]?
        var stepGroupDone = false
        var stepGroupCompletionCount = 0
        var cu14Source: FakeChangeSignalSource?
        var cu16DirectTransport: FakeDirectHTTPTransport?
        var cu16DirectPlanner: AnthropicDirectPlanner?
        var cu16CredReadCount = 0
        var cu16RetryDelays: [Double] = []
        var cu16DeadlineDelays: [Double] = []
        var cu16DeadlineAction: (() -> Void)?
        var cu16LastResult: [String: Any]?
        var cu16CompletionCount = 0
        var cu16Done = false
        var cu16PlannerInstanceCount = 0
        var cu16AXReadCount = 0
        var cu16AXNodes: [DirectAXNode] = []
        var cu16AXPostWriteNodes: [DirectAXNode]? = nil
        var cu16AXTruncated = false
        var cu16AXPostWriteTruncated = false
        var cu16AXWindowMatched = true
        var cu14Reader: FakeSignalStateReader?
        var cu14Relay: ChangeSignalRelay?
        var cu14HangSem: DispatchSemaphore?
        var cu14Done = false
        var cu14CompletionCount = 0
        var cu14Outcome: [String: Any]?
        var cu14VerifyMetrics: [String: Any]?
        var cu14StartedNs: UInt64 = 0
        var cu14DispatchNs: UInt64 = 0
        var cu14CompletedNs: UInt64 = 0
        var cu14Stopped = false
        var cu14Paused = false
        var instantReader: FakeInstantStateReader?
        var instantSignalSource: FakeChangeSignalSource?
        var instantPanelKB: FakePanelKeyboard?
        let instantLock = NSLock()
        var instantStoreRef: FastPathReceiptStore?
        var instantFactoryCalls = 0
        var instantFactoryOffMain = true
        var instantRecoveryDone = false
        var instantRecoveryNotices: [[String: Any]] = []
        var verifyDispatched: [String: Int] = [:]
        var liveDocProbeCount = 0
        var gateCalls: [[String: Any]] = []
        let sceneReads = SceneReadFixture()
        var sceneScope = SceneScopeFixture()
        var pendingOpens: [(String, (Bool) -> Void)] = []
        var openCalls: [String] = []
        var skillProposals: [[String: String]] = []
        var skillProposalOutcome = "review_pending"
        agent.onSkillProposal = { fields in
            skillProposals.append(fields)
            return skillProposalOutcome
        }
        var cu20Coordinator: TaskCoordinator?
        var cu20Workers: [String: PromptAgent] = [:]
        var cu20LogDirs: [String: URL] = [:]
        /// Logs are written in the background: flush them before reading the files.
        var cu20RunLogs: [String: RunLog] = [:]
        var cu20Permits = DrawPermitStore()
        var cu20CancelOwners: [String] = []
        var cu20ReleasedOwners: [String] = []
        var cu20DevEvents: [String: [[String: Any]]] = [:]
        var cu20Phases: [String: [String]] = [:]
        var cu20Steps: [String: [String]] = [:]
        var cu20ReceiptFactoryCalls = 0
        let cu20ReceiptLock = NSLock()
        var cu20ReceiptNotices: [String: Int] = [:]
        var cu20DirectTransports: [String: FakeDirectHTTPTransport] = [:]
        var cu20DirectBodies: [String: [String]] = [:]
        var cu20FrontGates: [String: FrontWindowGate] = [:]
        var cu20DocGates: [String: DocumentGuard] = [:]
        var cu20SpeakingGates: [String: SpeakingGate] = [:]
        var cu20ClickGates: [String: PanelClickGate] = [:]
        var cu21Shield: FakePanelMouseShield?
        var cu21ProcessStarts: [pid_t: Int] = [100: 1000, 200: 2000]
        var cu21ProcessStartCalls = 0
        var cu21Windows: [FrontWindowInfo] = []
        var cu21FrontPid: pid_t = 100
        var cu21PendingBrings: [() -> Void] = []
        var cu21DrawCancelledEpochs: [UInt64] = []
        final class CU22FakeScopedCancel: DriverScopedCancel {
            var mode: String = "confirm"
            var delay: TimeInterval = 0.0
            private let lock = NSLock()
            private var recordedCalls: [[String: Any]] = []

            var calls: [[String: Any]] {
                lock.lock()
                defer { lock.unlock() }
                return recordedCalls
            }

            func cancelSession(
                sessionID: String,
                timeout: TimeInterval,
                completion: @escaping (DriverScopedCancelResult) -> Void
            ) {
                lock.lock()
                recordedCalls.append(["session_id": sessionID, "timeout": timeout, "mode": mode])
                lock.unlock()
                let currentMode = mode
                let currentDelay = delay
                switch currentMode {
                case "confirm":
                    if currentDelay > 0 {
                        DispatchQueue.global().asyncAfter(deadline: .now() + currentDelay) {
                            completion(.confirmed)
                        }
                    } else {
                        completion(.confirmed)
                    }
                case "refuse":
                    completion(.refused)
                case "slow":
                    let wait = max(currentDelay, timeout + 0.3)
                    DispatchQueue.global().asyncAfter(deadline: .now() + wait) {
                        completion(.confirmed)
                    }
                default:
                    completion(.refused)
                }
            }
        }
        var cu22ScopedCancel: CU22FakeScopedCancel?
        var cu22EmergencyStopCount = 0
        let cu22DrawLock = NSLock()
        var cu22LastDrawEventAt: TimeInterval?
        var cu22DrawOutcomeStatus = ""

        final class CU23FakeBackgroundSupport: BackgroundActionSupport {
            var proven: Set<ProvenBackgroundAction>
            init(_ items: [ProvenBackgroundAction]) {
                self.proven = Set(items)
            }
            func hasProvenActions(forBundleID bundleID: String) -> Bool {
                let needle = bundleID.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                return proven.contains { $0.bundleID == needle }
            }
            func isProven(bundleID: String, role: String, action: String) -> Bool {
                proven.contains(ProvenBackgroundAction(bundleID: bundleID, role: role, action: action))
            }
        }
        var cu23Support: CU23FakeBackgroundSupport?
        var cu23FrontPid: pid_t = 300
        var cu23ClipboardCount = 7
        var cu23RaiseCalls = 0
        var cu23Clock: TimeInterval = 1000.0
        var cu23OverlayAvailable = true
        var cu23ModalByPid: [pid_t: Bool?] = [100: false, 200: false, 300: false]
        var cu23ProcessStarts: [pid_t: Int] = [100: 1000, 200: 2000, 300: 3000]
        var cu23Bundles: [pid_t: String] = [
            100: "com.example.AppA",
            200: "com.example.AppB",
            300: "com.example.AppC",
        ]
        var cu23Names: [pid_t: String] = [100: "AppA", 200: "AppB", 300: "AppC"]
        var cu23OnScreenWindows: [FrontWindowInfo] = []
        var cu23AllWindows: [FrontWindowInfo] = []

        final class CU26FakeEventSource: OwnerTakeoverEventSource {
            var onEvent: ((OwnerTakeoverEvent) -> Void)?
            var onFault: ((OwnerTakeoverSourceFault) -> Void)?
            var isRunning = false
            var listenAccess = true
            var secureInput = false
            var retryCalls = 0
            var startCalls = 0
            var stopCalls = 0

            func start() -> Bool {
                startCalls += 1
                guard listenAccess else {
                    onFault?(.permissionLost)
                    return false
                }
                isRunning = true
                return true
            }

            func stop() {
                stopCalls += 1
                isRunning = false
            }

            @discardableResult
            func retryEnableOnce() -> Bool {
                retryCalls += 1
                guard listenAccess else { return false }
                isRunning = true
                return true
            }

            func hasListenAccess() -> Bool { listenAccess }
            func isSecureEventInputEnabled() -> Bool { secureInput }
        }

        /// A two-worker coordinator for tests. It must never listen to the real mouse and
        /// keyboard: the owner's own clicks on the test Mac would pause the test tasks.
        func twoWorkerCoordinator() -> TaskCoordinator {
            let coord = TaskCoordinator(maxWorkers: 2, driverSessionsProven: true)
            coord.makeOwnerTakeoverSource = { CU26FakeEventSource() }
            return coord
        }

        /// The app's own mouse and key watcher, with a count of what it saw and where from.
        /// It keeps no keys, characters or positions. For the owner's own input it also keeps
        /// whether it went to task A's window, task B's window or elsewhere.
        final class CountingTakeoverSource: OwnerTakeoverEventSource {
            private let live = LiveOwnerTakeoverEventSource()
            private let lock = NSLock()
            private var seen: [String: Int] = [:]
            private var stopped = false
            private var trail: [[String: Any]] = []
            var owners: [pid_t: String] = [:]
            var ownerTrail: [[String: Any]] { lock.withLock { trail } }
            var onEvent: ((OwnerTakeoverEvent) -> Void)?
            var onFault: ((OwnerTakeoverSourceFault) -> Void)?
            var isRunning: Bool { live.isRunning }
            var counts: [String: Int] { lock.withLock { seen } }

            init() {
                live.onEvent = { [weak self] event in
                    let origin = event.sourcePID == 0 ? "hardware"
                        : OwnerTakeoverSystem.isPinnedDriverPID(event.sourcePID) ? "driver" : "other"
                    self?.count("\(event.kind.rawValue)_\(origin)")
                    let at = ProcessInfo.processInfo.systemUptime
                    self?.onEvent?(event)
                    if event.sourcePID == 0 { self?.note(event, at: at) }
                }
                live.onFault = { [weak self] fault in
                    // Switching the tap off also arrives as a fault, which the app ignores.
                    if let self, !self.lock.withLock({ self.stopped }) { self.count("fault_\(fault.rawValue)") }
                    self?.onFault?(fault)
                }
            }

            private func count(_ key: String) { lock.withLock { seen[key, default: 0] += 1 } }
            private func note(_ event: OwnerTakeoverEvent, at: TimeInterval) {
                var pid = NSWorkspace.shared.frontmostApplication?.processIdentifier
                var underDriver = false
                if event.kind != .key {
                    let hit = OwnerTakeoverRouter.stack(
                        at: event.location, in: OwnerTakeoverSystem.copyOnScreenWindows() ?? [])
                        .filter { $0.layer == 0 }.map(\.pid)
                    pid = hit.first { !OwnerTakeoverSystem.isPinnedDriverPID($0) }
                    underDriver = hit.first != pid
                }
                let used = pid.flatMap { owners[$0] } ?? "elsewhere"
                lock.withLock {
                    if trail.count < 500 { trail.append(["kind": event.kind.rawValue, "window": used, "at": at,
                                                         "under_driver": underDriver]) }
                }
            }
            func start() -> Bool { live.start() }
            func stop() {
                lock.withLock { stopped = true }
                live.stop()
            }
            func retryEnableOnce() -> Bool { live.retryEnableOnce() }
            func hasListenAccess() -> Bool { live.hasListenAccess() }
            func isSecureEventInputEnabled() -> Bool { live.isSecureEventInputEnabled() }
        }
        var twoTaskSources: [CountingTakeoverSource] = []
        var twoTaskOwners: [pid_t: String] = [:]
        var twoTaskTrail: [[String: Any]] = []
        var twoTaskFrontTimer: Timer?

        var cu26Source: CU26FakeEventSource?
        var cu26SourceCreated = 0
        var cu26WindowListReads = 0
        var cu26Windows: [OwnerTakeoverWindow]? = []
        var cu26FrontPid: pid_t? = 100
        var cu26OwnKeyFocus = false
        var cu26VerifiedDriverPIDs: Set<pid_t> = [777]
        var cu26DeferDispatch = false
        var cu26DeferredWork: [() -> Void] = []

        func cu26WorkerState(_ key: String) -> [String: Any] {
            guard let w = cu20Workers[key] else { return [:] }
            var info = cu20WorkerState(key)
            info["pause_reason"] = w.pauseReason ?? NSNull()
            info["owner_pause_code"] = w.ownerPauseContext?.reasonCode.rawValue ?? NSNull()
            info["foreground_prompt_present"] = w.foregroundPrompt != nil
            info["active_fg_grant_present"] = w.backgroundWindowGate?.activeForegroundGrant != nil
            info["pending_fg_request_present"] = w.backgroundWindowGate?.pendingForegroundRequest != nil
            info["active_lease_count"] = cu20Coordinator?.leases.activeHandles(forWorker: w.workerID).count ?? 0
            return info
        }

        func cu26StateSnapshot() -> [String: Any] {
            [
                "ok": true,
                "source_created": cu26SourceCreated,
                "window_list_reads": cu26WindowListReads,
                "monitor_active": cu20Coordinator?.ownerTakeoverMonitor?.isActive ?? false,
                "deferred_count": cu26DeferredWork.count,
                "retry_calls": cu26Source?.retryCalls ?? 0,
                "A": cu26WorkerState("A"),
                "B": cu26WorkerState("B"),
            ]
        }

        final class CU27FakeSplitPlanner: TaskSplitPlanner, TaskSplitCancellable {
            var calls = 0
            var cancelled = false
            var requests: [String] = []
            var hold = false
            var queuedPlanData: Data?
            var queuedError: TaskSplitPlanError?
            var pendingCompletion: ((Result<Data, TaskSplitPlanError>) -> Void)?

            func plan(
                for request: String,
                completion: @escaping (Result<Data, TaskSplitPlanError>) -> Void
            ) {
                calls += 1
                requests.append(request)
                if hold {
                    pendingCompletion = completion
                    return
                }
                if let err = queuedError {
                    completion(.failure(err))
                } else if let data = queuedPlanData {
                    completion(.success(data))
                } else {
                    completion(.failure(.failed("no_plan")))
                }
            }

            func cancel() {
                cancelled = true
            }

            func deliverHeld(planData: Data?, error: TaskSplitPlanError? = nil) {
                let cb = pendingCompletion
                pendingCompletion = nil
                if let error {
                    cb?(.failure(error))
                } else if let planData {
                    cb?(.success(planData))
                }
            }
        }

        var cu27Planner: CU27FakeSplitPlanner?
        var cu27LastJoin: TaskSplitJoinResult?
        var cu27LastDecision: TaskSplitDecision?
        var cu27Ledger: CloudSpendLedger?

        final class CU30FakeBrowserChild: TaskSplitChild {
            let childID = "cu30-fake-browser"
            var isPaused = false
            var startCount = 0
            var started = false
            var stopped = false
            var stopReason: String?
            var resumed = false
            var goal: TaskSplitGoal?
            var requestText: String?
            var onStarted: (() -> Void)?
            private var completion: ((TaskSplitChildOutcome) -> Void)?
            private var finished = false

            func start(
                goal: TaskSplitGoal,
                requestText: String,
                budget: TaskSplitChildBudget?,
                onFinished: @escaping (TaskSplitChildOutcome) -> Void
            ) {
                _ = budget
                startCount += 1
                started = true
                self.goal = goal
                self.requestText = requestText
                self.completion = onFinished
                onStarted?()
            }

            func finish(outcome: TaskSplitChildOutcome) {
                guard !finished else { return }
                finished = true
                isPaused = false
                let cb = completion
                completion = nil
                cb?(outcome)
            }

            func stop(reason: String) {
                stopped = true
                stopReason = reason
                finish(outcome: TaskSplitChildOutcome(state: .stopped(reason: reason)))
            }

            func pause() {
                guard started && !finished else { return }
                isPaused = true
            }

            func resume() {
                guard started && !finished && isPaused else { return }
                isPaused = false
                resumed = true
            }
        }

        var cu30BrowserChild: CU30FakeBrowserChild?
        var cu30BrowserFactoryInstalled = false
        var cu30BrowserStartedFlagPath: String?
        var cu32ReleasedCursors: [String] = []

        func cu30StateSnapshot() -> [String: Any] {
            let coord = cu20Coordinator
            let runner = coord?.activeSplitRunner
            let join = runner?.joinResult ?? coord?.lastSplitJoin
            let dec = runner?.decision ?? coord?.lastSplitDecision
            let tl = coord?.lastMixedSplitTimeline
            let timelineDict: Any
            if let tl {
                timelineDict = [
                    "browser_goal_id": tl.browserGoalID,
                    "native_goal_id": tl.nativeGoalID,
                    "queued": tl.queued,
                    "browser_started_ns": tl.browserStartedNs as Any? ?? NSNull(),
                    "browser_ended_ns": tl.browserEndedNs as Any? ?? NSNull(),
                    "native_started_ns": tl.nativeStartedNs as Any? ?? NSNull(),
                    "native_ended_ns": tl.nativeEndedNs as Any? ?? NSNull(),
                    "overlap_ns": tl.overlapNs,
                    "overlap_ms": tl.overlapMs,
                ]
            } else {
                timelineDict = NSNull()
            }
            let rowInputs = coord?.taskRowInputs() ?? []
            let rowModels = TaskControlsBuilder.buildRows(rowInputs).map { row -> [String: Any] in
                [
                    "slot": row.slot.rawValue,
                    "target_name": row.targetName,
                    "state": row.state.rawValue,
                    "activity": row.activity,
                    "wait_reason": row.waitReason as Any? ?? NSNull(),
                    "show_pause": row.showPause,
                    "show_resume": row.showResume,
                    "show_stop": row.showStop,
                ]
            }
            let bgDemoted = cu20Workers["B"]?.backgroundWindowGate?.demotedBundles.sorted() ?? []
            return [
                "ok": true,
                "browser_factory_set": coord?.browserSplitChildFactory != nil,
                "background_support_set": coord?.backgroundActionSupport != nil,
                "browser_start_count": cu30BrowserChild?.startCount ?? 0,
                "browser_started": cu30BrowserChild?.started ?? false,
                "browser_stopped": cu30BrowserChild?.stopped ?? false,
                "browser_stop_reason": cu30BrowserChild?.stopReason as Any? ?? NSNull(),
                "browser_paused": cu30BrowserChild?.isPaused ?? false,
                "browser_resumed": cu30BrowserChild?.resumed ?? false,
                "decision_code": dec?.code ?? NSNull(),
                "decision_reason": dec?.reason.rawValue ?? NSNull(),
                "join_outcome": join?.outcomeCode ?? NSNull(),
                "join_all_verified": join?.allVerified ?? false,
                "join_text": join?.text ?? NSNull(),
                "runner_active": runner?.isActive ?? false,
                "runner_stopped": runner?.stopped ?? false,
                "plan_calls": cu27Planner?.calls ?? 0,
                "timeline": timelineDict,
                "rows": rowModels,
                "frontmost_pid": Int(cu23FrontPid),
                "clipboard_count": cu23ClipboardCount,
                "raise_calls": cu23RaiseCalls,
                "bg_demoted_bundles": bgDemoted,
                "A": cu20WorkerState("A"),
                "B": cu20WorkerState("B"),
            ]
        }

        func cu27LogEvents() -> [[String: Any]] {
            cu20RunLogs["A"]?.flush()
            guard let dir = cu20LogDirs["A"],
                  let files = try? FileManager.default.contentsOfDirectory(
                      at: dir, includingPropertiesForKeys: nil
                  ) else {
                return []
            }
            var events: [[String: Any]] = []
            for file in files.sorted(by: { $0.lastPathComponent < $1.lastPathComponent })
                where file.pathExtension == "jsonl" {
                guard let text = try? String(contentsOf: file, encoding: .utf8) else { continue }
                for line in text.split(separator: "\n") {
                    if let data = line.data(using: .utf8),
                       let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
                       (obj["event"] as? String) == "task_split" {
                        events.append(obj)
                    }
                }
            }
            return events
        }

        func cu28LogEvents() -> [[String: Any]] {
            var events: [[String: Any]] = []
            for key in ["A", "B"] {
                cu20RunLogs[key]?.flush()
                guard let dir = cu20LogDirs[key],
                      let files = try? FileManager.default.contentsOfDirectory(
                        at: dir, includingPropertiesForKeys: nil
                      ) else { continue }
                for file in files where file.pathExtension == "jsonl" {
                    guard let text = try? String(contentsOf: file, encoding: .utf8) else { continue }
                    for line in text.split(separator: "\n") {
                        guard let data = line.data(using: .utf8),
                              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                              (obj["event"] as? String) == "task_control" else { continue }
                        events.append(obj)
                    }
                }
            }
            return events
        }

        func cu28DecisionString(_ decision: TaskRouteDecision) -> String {
            switch decision {
            case .task(let slot, _, _): return "task_\(slot.rawValue.lowercased())"
            case .stopTask(let slot): return "stop_\(slot.rawValue.lowercased())"
            case .stopAll: return "stop_all"
            case .ask: return "ask"
            case .focused: return "focused"
            }
        }

        func cu28StateSnapshot() -> [String: Any] {
            guard let coord = cu20Coordinator else { return ["ok": false] }
            let inputs = coord.taskRowInputs()
            let rows = TaskControlsBuilder.buildRows(inputs).map { row -> [String: Any] in
                [
                    "slot": row.slot.rawValue,
                    "target": row.targetName,
                    "activity": row.activity,
                    "wait_reason": row.waitReason ?? NSNull(),
                    "state": row.state.rawValue,
                    "show_pause": row.showPause,
                    "show_resume": row.showResume,
                    "show_stop": row.showStop,
                ]
            }
            let activeCard = coord.approvalQueue?.activeCard
            let question = coord.routeQuestionState?.current
            let workerA = cu20Workers["A"]
            let workerB = cu20Workers["B"]
            func workerSnap(_ w: PromptAgent?) -> [String: Any] {
                guard let w else { return [:] }
                return [
                    "phase": "\(w.phase)",
                    "paused": w.paused,
                    "speech_generation": w.speechGeneration,
                    "is_speaking": w.speakingGate.isSpeaking,
                    "has_fg_prompt": w.foregroundPrompt != nil,
                    "has_active_grant": w.backgroundWindowGate?.activeForegroundGrant != nil,
                    "last_step": w.steps.last?.text ?? NSNull(),
                    "target_name": w.currentTargetName ?? NSNull(),
                ]
            }
            return [
                "ok": true,
                "is_single_worker": coord.isSingleWorker,
                "has_queue": coord.approvalQueue != nil,
                "has_question_state": coord.routeQuestionState != nil,
                "active_card_id": activeCard?.id ?? NSNull(),
                "active_card_slot": activeCard?.slot?.rawValue ?? NSNull(),
                "active_card_worker_id": activeCard?.binding.workerID ?? NSNull(),
                "active_card_recipient": activeCard?.recipient ?? NSNull(),
                "queued_count": coord.approvalQueue?.queuedCount ?? 0,
                "question_id": question?.id ?? NSNull(),
                "question_text": question?.text ?? NSNull(),
                "question_reason": question?.reason ?? NSNull(),
                "question_candidates": question?.candidates.map(\.rawValue) ?? [],
                "route_notice": coord.routeNotice ?? NSNull(),
                "should_show_rows": TaskControlsBuilder.shouldShowRows(inputs: inputs),
                "should_show_stop_all": TaskControlsBuilder.shouldShowStopAll(inputs: inputs, isPlanningSplit: coord.isPlanningSplit),
                "rows": rows,
                "control_log_events": cu28LogEvents(),
                "A": workerSnap(workerA),
                "B": workerSnap(workerB),
                "clock": cu23Clock,
            ]
        }

        func cu27StateSnapshot() -> [String: Any] {
            let runner = cu20Coordinator?.activeSplitRunner
            let join = runner?.joinResult ?? cu20Coordinator?.lastSplitJoin ?? cu27LastJoin
            let dec = runner?.decision ?? cu20Coordinator?.lastSplitDecision ?? cu27LastDecision
            func budgetDict(_ b: TaskSplitChildBudget?) -> Any {
                guard let b else { return NSNull() }
                return [
                    "parent_run_id": b.parentRunID,
                    "child_run_id": b.childRunID,
                    "cap_micro_usd": b.capMicroUSD,
                    "max_requests": b.maxRequests,
                    "max_retries": b.maxRetries,
                    "max_tokens": b.maxTokens,
                ]
            }
            return [
                "ok": true,
                "plan_calls": cu27Planner?.calls ?? 0,
                "plan_cancelled": cu27Planner?.cancelled ?? false,
                "plan_requests": cu27Planner?.requests ?? [],
                "runner_active": runner?.isActive ?? false,
                "runner_stopped": runner?.stopped ?? false,
                "decision_code": dec?.code ?? NSNull(),
                "decision_reason": dec?.reason.rawValue ?? NSNull(),
                "join_outcome": join?.outcomeCode ?? NSNull(),
                "join_all_verified": join?.allVerified ?? false,
                "join_text": join?.text ?? NSNull(),
                "child_budget_a": budgetDict(runner?.childBudgetA),
                "child_budget_b": budgetDict(runner?.childBudgetB),
                "split_log_events": cu27LogEvents(),
                "A": cu20WorkerState("A"),
                "B": cu20WorkerState("B"),
            ]
        }

        func cu23ParseWindows(_ raw: [[String: Any]]) -> [FrontWindowInfo] {
            raw.compactMap { entry in
                guard let wid = fixtureInt(entry["window_id"]),
                      let pid = fixtureInt(entry["pid"]) else { return nil }
                let x = (entry["x"] as? NSNumber)?.doubleValue ?? 0
                let y = (entry["y"] as? NSNumber)?.doubleValue ?? 0
                let w = (entry["width"] as? NSNumber)?.doubleValue ?? 600
                let h = (entry["height"] as? NSNumber)?.doubleValue ?? 400
                let layer = fixtureInt(entry["layer"]) ?? 0
                let onScreen = (entry["is_on_screen"] as? Bool) ?? true
                return FrontWindowInfo(
                    windowID: wid, pid: pid_t(pid), layer: layer,
                    bounds: CGRect(x: x, y: y, width: w, height: h),
                    isOnScreen: onScreen,
                    ownerName: entry["owner"] as? String,
                    title: entry["title"] as? String,
                    zIndex: fixtureInt(entry["z_index"])
                )
            }
        }

        func cu23StateSnapshot() -> [String: Any] {
            let bg = cu20Workers["A"]?.backgroundWindowGate
            let fp = cu20Workers["A"]?.foregroundPrompt
            let grant = bg?.activeForegroundGrant
            var out: [String: Any] = [
                "ok": true,
                "front_pid": Int(cu23FrontPid),
                "clipboard_count": cu23ClipboardCount,
                "raise_calls": cu23RaiseCalls,
                "clock": cu23Clock,
                "demoted_bundles": Array(bg?.demotedBundles ?? []).sorted(),
                "observed_side_effects": bg?.lastObservedSideEffects ?? [],
                "has_active_grant": grant != nil,
                "active_grant_tool": grant?.tool as Any? ?? NSNull(),
                "has_foreground_prompt": fp != nil,
                "foreground_prompt_line": fp?.promptLine as Any? ?? NSNull(),
                "foreground_prompt_code": fp?.reasonCode as Any? ?? NSNull(),
                "turn_idle_paused": cu20Workers["A"]?.backgroundTurnIdleWhilePaused ?? false,
                "run_id": bg?.runID ?? 0,
                "session_epoch": bg?.sessionEpoch ?? 0,
                "has_spare": cu20Coordinator?.hasSpare ?? false,
                "spare_model": cu20Coordinator?.spareModel as Any? ?? NSNull(),
                "bg_system_prompt": PromptAgent.backgroundSystemPrompt,
                "fg_system_prompt": PromptAgent.systemPrompt,
                "A": cu20WorkerState("A"),
                "B": cu20WorkerState("B"),
                "leases": cu21LeaseSnapshot(),
            ]
            if let a = cu20Workers["A"] {
                out["A_action_mode"] = a.actionMode.rawValue
            }
            if let b = cu20Workers["B"] {
                out["B_action_mode"] = b.actionMode.rawValue
            }
            return out
        }
        func cu21LeaseSnapshot() -> [String: Any] {
            guard let coord = cu20Coordinator else { return ["ok": false] }
            let active: [[String: Any]] = coord.leases.activeHandles().map { h in
                [
                    "epoch": h.epoch,
                    "worker_id": h.workerID,
                    "holder_id": h.holderID,
                    "kind": h.requirement.kind.rawValue,
                    "needs_host": h.requirement.needsHost,
                    "pids": h.requirement.targets.map { Int($0.app.pid) },
                ]
            }
            return [
                "ok": true,
                "active": active,
                "active_count": coord.leases.activeCount,
                "waiter_count": coord.leases.waiterCount,
                "panel_active_count": coord.panelReservations.activeCount,
                "panel_ignoring_mouse": coord.panelReservations.isIgnoringMouse,
                "panel": cu21Shield?.snapshot() ?? [:],
                "process_start_calls": cu21ProcessStartCalls,
                "draw_cancelled_epochs": cu21DrawCancelledEpochs,
                "A": cu20WorkerState("A"),
                "B": cu20WorkerState("B"),
            ]
        }
        func cu20WorkerState(_ key: String) -> [String: Any] {
            guard let w = cu20Workers[key] else { return ["ok": false, "error": "missing_worker"] }
            let permitCount = cu20Permits.count(owner: w.drawOwner)
            let stateDir = cu20LogDirs[key]?
                .deletingLastPathComponent()
                .appendingPathComponent("run", isDirectory: true)
            let stateFiles = (stateDir.flatMap { try? FileManager.default.contentsOfDirectory(atPath: $0.path) }) ?? []
            let logFiles = (cu20LogDirs[key].flatMap { try? FileManager.default.contentsOfDirectory(atPath: $0.path) }) ?? []
            return [
                "ok": true,
                "key": key,
                "worker_id": w.workerID,
                "draw_owner": w.drawOwner,
                "has_keyboard_panel": w.panelKeyboard != nil,
                "owner_is_speaking": w.coordinator.ownerIsSpeaking,
                "uses_default_session": w.usesDefaultDriverSession,
                "driver_session_id": w.driverSessionID as Any? ?? NSNull(),
                "phase": "\(w.phase)",
                "wait_notice": w.waitNotice as Any? ?? NSNull(),
                "phases": cu20Phases[key] ?? [],
                "steps": w.steps.map(\.text),
                "on_steps": cu20Steps[key] ?? [],
                "message": w.message,
                "prompt": w.prompt,
                "paused": w.paused,
                "turn_id": w.turnID,
                "speech_generation": w.speechGeneration,
                "is_speaking": w.speakingGate.isSpeaking,
                "has_acting_in_flight": w.hasActingToolInFlight,
                "focused": w.coordinator.isFocusedWorker(w),
                "driver_ready": w.coordinator.driverReady,
                "driver_reset_active": w.coordinator.driverResetActive,
                "driver_reset_generation": w.coordinator.driverResetGeneration,
                "spare_ready": w.coordinator.spareReady,
                "spare_exists": w.coordinator.hasSpare,
                "spare_model": w.coordinator.spareModel as Any? ?? NSNull(),
                "worker_count": w.coordinator.registeredWorkerCount,
                "max_workers": w.coordinator.maxWorkers,
                "permit_count": permitCount,
                "cancel_owners": cu20CancelOwners,
                "released_owners": cu20ReleasedOwners,
                "dev_events": cu20DevEvents[key] ?? [],
                "state_files": stateFiles.sorted(),
                "log_files": logFiles.sorted(),
                "direct_bodies": cu20DirectBodies[key] ?? [],
            ]
        }
        var devEvents: [[String: Any]] = []
        var streamSession: ClaudeSession?
        var streamBuffer = LineBuffer()
        var streamClock: TimeInterval = 0
        var streamHooks: [[String: Any]] = []
        var streamEvents: [[String: Any]] = []
        var streamRejections: [String] = []
        #if DESKAGENT_DEV_HARNESS
        agent.onDevToolEvent = { row in devEvents.append(row) }
        #endif

        func installGates(_ specs: [[String: Any]]) {
            gateCalls = []
            guard !specs.isEmpty else {
                agent.gates = [PassThroughGate()]
                return
            }
            agent.gates = specs.map { spec in
                ConfiguredGate(spec: spec) { tool, arguments, state in
                    gateCalls.append([
                        "tool": tool, "arguments": arguments, "stopped": state.stopped,
                        "toolUseID": state.toolUseID.map { $0 as Any } ?? NSNull(),
                        "startedAt": state.startedAt,
                    ])
                }
            }
        }

        func fixtureStuckDetector(_ agent: PromptAgent) -> StuckDetector? {
            Mirror(reflecting: agent).children.first(where: { $0.label == "stuckDetector" })?.value as? StuckDetector
        }

        func mirrorBool(_ name: String) -> Bool {
            Mirror(reflecting: agent).children.contains { child in
                child.label == name && (child.value as? Bool) == true
            }
        }

        func mirrorNonNil(_ name: String) -> Bool {
            Mirror(reflecting: agent).children.contains { child in
                guard child.label == name else { return false }
                return Mirror(reflecting: child.value).children.count > 0
            }
        }

        func state() -> [String: Any] {
            [
                "phase": "\(agent.phase)", "steps": agent.steps.map(\.text), "message": agent.message,
                "prompt": agent.prompt, "hasAccess": agent.hasAccess as Any? ?? NSNull(),
                "phases": phases, "onSteps": onSteps, "model": agent.model,
                "sessionReady": mirrorBool("sessionReady"), "driverReady": agent.coordinator.driverReady,
                "spareReady": agent.coordinator.spareReady, "spareExists": agent.coordinator.hasSpare,
                "desiredModel": agent.desiredModel, "isSpeaking": agent.speakingGate.isSpeaking,
                "speechGeneration": agent.speechGeneration,
                "awaitingAnswer": agent.liveRequestDriver.awaitingAnswer,
                "followUpPending": agent.followUpPending,
                "stuckSteppedUp": fixtureStuckDetector(agent)?.steppedUp as Any? ?? NSNull(),
            ]
        }

        func buildDrawJob(_ command: [String: Any], call: DrawCall) throws -> (DrawPlan, DrawRuntime) {
            let arguments = command["arguments"] as? [String: Any] ?? [:]
            guard let frameDict = command["windowFrame"] as? [String: Any],
                  let windowFrame = fixtureRect(frameDict) else {
                throw DrawError("bad_window_frame", "windowFrame must be {x,y,width,height}.")
            }
            let webFrame = (command["webContentFrame"] as? [String: Any]).flatMap(fixtureRect)
            let plan = try DrawTool.buildPlan(arguments: arguments, windowFrame: windowFrame,
                                              webContentFrame: webFrame)
            let rawRecorder = command["recorderPath"] as? String
            let recorderPath = (rawRecorder?.isEmpty ?? true) ? nil : rawRecorder
            let failure = command["windowFailure"] as? [String: Any]
            let failMode = failure?["mode"] as? String
            let failAfter = fixtureInt(failure?["afterCalls"]) ?? 3
            let changedFrame = (failure?["frame"] as? [String: Any]).flatMap(fixtureRect)
            var lookups = 0
            let owner = command["ownerInterrupt"] as? [String: Any]
            let ownerReason = owner?["reason"] as? String
            let ownerAfter = fixtureInt(owner?["afterUpdates"]) ?? 0
            let ownerPressSeen = (command["ownerPressSeen"] as? Bool) ?? false
            let leftButtonDown = (command["systemLeftButtonDown"] as? Bool) ?? false
            let guardEnvironment: [String: String] =
                (command["guardDieAfterDown"] as? Bool) == true
                    ? ["DESKAGENT_TEST_GUARD_EXIT_AFTER_PRESS": "1"] : [:]
            let targetPid = pid_t(fixtureInt(arguments["pid"]) ?? 0)
            let runtime = DrawRuntime(
                executablePath: Bundle.main.executablePath ?? CommandLine.arguments[0],
                recorderPath: recorderPath,
                isTrusted: { false },
                windowLookup: { _, _ in
                    lookups += 1
                    if let failMode, lookups >= failAfter {
                        switch failMode {
                        case "lost":
                            return nil
                        case "offscreen":
                            return DrawWindowSnapshot(bounds: windowFrame, onScreen: false)
                        case "changed":
                            return DrawWindowSnapshot(
                                bounds: changedFrame ?? windowFrame.offsetBy(dx: 12, dy: 7),
                                onScreen: true)
                        default:
                            break
                        }
                    }
                    return DrawWindowSnapshot(bounds: windowFrame, onScreen: true)
                },
                frontmostPid: { targetPid },
                pointerLocation: { nil },
                windowAtPoint: { _ in fixtureInt(arguments["window_id"]) ?? 0 },
                webContentFrame: { _, _, _ in webFrame },
                makeMonitor: { DrawFixtureMonitor(reason: ownerReason, afterUpdates: ownerAfter,
                                                  pressSeen: ownerPressSeen) },
                now: { ProcessInfo.processInfo.systemUptime },
                systemLeftButtonDown: { leftButtonDown },
                guardEnvironment: guardEnvironment)
            return (plan, runtime)
        }

        func harnessEvidence(_ raw: [String: Any]?) -> FastPathTargetEvidence? {
            guard let raw else { return nil }
            return FastPathTargetEvidence(
                bundleID: raw["bundle_id"] as? String,
                role: raw["role"] as? String,
                label: raw["label"] as? String,
                isDocumentApp: raw["is_document_app"] as? Bool ?? false,
                documentHasText: raw["document_has_text"] as? Bool,
                isProtectedOSApp: raw["is_protected_os_app"] as? Bool ?? false,
                isOwnPanel: raw["is_own_panel"] as? Bool ?? false,
                isSecureField: raw["is_secure_field"] as? Bool ?? false,
                isFormSubmit: raw["is_form_submit"] as? Bool ?? false,
                knownSnapshot: raw["known_snapshot"] as? Bool ?? false
            )
        }

        func harnessWindows(_ raw: [[String: Any]]?) -> [FrontWindowInfo] {
            guard let raw else { return [] }
            return raw.compactMap { entry in
                guard let wid = fixtureInt(entry["window_id"]),
                      let pid = fixtureInt(entry["pid"]) else { return nil }
                let x = fixtureDouble(entry["x"]) ?? 0
                let y = fixtureDouble(entry["y"]) ?? 0
                let w = fixtureDouble(entry["width"]) ?? 800
                let h = fixtureDouble(entry["height"]) ?? 600
                return FrontWindowInfo(
                    windowID: wid,
                    pid: pid_t(pid),
                    layer: fixtureInt(entry["layer"]) ?? 0,
                    bounds: CGRect(x: x, y: y, width: w, height: h),
                    isOnScreen: entry["is_on_screen"] as? Bool ?? true,
                    ownerName: entry["owner_name"] as? String,
                    title: entry["title"] as? String,
                    zIndex: nil
                )
            }
        }

        func runFastPathScenario(_ command: [String: Any]) -> [String: Any] {
            guard let raw = command["raw"] as? String,
                  let issueEnv = try? CommandEnvelope.parse(Data(raw.utf8)) else {
                return ["ok": false, "error": "invalid_raw"]
            }
            let dispatchRaw = (command["dispatchRaw"] as? String) ?? raw
            guard let dispatchEnv = try? CommandEnvelope.parse(Data(dispatchRaw.utf8)) else {
                return ["ok": false, "error": "invalid_dispatch_raw"]
            }
            let status = FastPathEnvelopeStatus(rawValue: command["status"] as? String ?? "typed") ?? .typed
            let ev = harnessEvidence(command["evidence"] as? [String: Any])
            var stepEv: [Int: FastPathTargetEvidence] = [:]
            if let rawSteps = command["stepEvidence"] as? [String: Any] {
                for (k, v) in rawSteps {
                    if let idx = Int(k), let d = v as? [String: Any], let parsed = harnessEvidence(d) {
                        stepEv[idx] = parsed
                    }
                }
            }
            let baseWindows = harnessWindows(command["windows"] as? [[String: Any]])
            let postWindows = (command["windowsAfter"] as? [[String: Any]]).map { harnessWindows($0) } ?? baseWindows
            let frontBefore = fixtureInt(command["frontmostPid"]).map { pid_t($0) } ?? issueEnv.target.pid.map { pid_t($0) }
            let frontAfter = fixtureInt(command["frontmostPidAfter"]).map { pid_t($0) } ?? frontBefore
            let issueNow = fixtureDouble(command["issueNow"]) ?? 10.0
            let dispatchNow = fixtureDouble(command["dispatchNow"]) ?? 10.05
            let ttl = fixtureDouble(command["ttl"]) ?? FastPathGrantStore.defaultTTL
            let issueGen = Int64(fixtureInt(command["generation"]) ?? Int(issueEnv.generation))
            let issueRev = Int64(fixtureInt(command["revision"]) ?? Int(issueEnv.revision))
            let dispatchGen = Int64(fixtureInt(command["generationAfter"]) ?? Int(issueGen))
            let dispatchRev = Int64(fixtureInt(command["revisionAfter"]) ?? Int(issueRev))
            let stoppedBefore = command["stoppedBeforeIssue"] as? Bool ?? false
            let stoppedAfter = command["stoppedAfterIssue"] as? Bool ?? false
            let pausedAfter = command["paused"] as? Bool ?? false
            let issueGrantFlag = command["issueGrant"] as? Bool ?? true
            let issueBatchSteps = command["issueStepGrants"] as? [Int] ?? []
            let reuseAttempt = command["reuse"] as? Bool ?? false
            let raceConsume = command["raceConsume"] as? Bool ?? false
            let stopBeforeGrant = command["stopThenAllow"] as? Bool ?? false
            let startedAt = fixtureDouble(command["startedAt"]) ?? issueNow
            let deadlineAt = fixtureDouble(command["deadlineAt"])

            let store = FastPathGrantStore()
            let drawStore = DrawPermitStore()
            store.onRevoke = { drawStore.removeAll() }

            let preEpoch = store.stopEpoch
            if stopBeforeGrant { store.revokeAll() }

            let skipSnapshot = command["skipWindowSnapshot"] as? Bool ?? false
            let baseline = skipSnapshot ? nil : FastPathWindowSnapshot.capture(
                for: issueEnv.target,
                windows: baseWindows,
                frontmostPid: frontBefore
            )
            var grant: FastPathGrant?
            if issueGrantFlag {
                grant = store.issue(
                    for: issueEnv,
                    status: status,
                    generation: issueGen,
                    revision: issueRev,
                    expectedStopEpoch: preEpoch,
                    stopped: stoppedBefore,
                    windowSnapshot: baseline,
                    now: issueNow,
                    ttl: ttl
                )
            }
            var stepGrants: [Int: FastPathGrant] = [:]
            let expanded = issueEnv.expandedBatchSteps() ?? []
            for idx in issueBatchSteps where idx >= 0 && idx < expanded.count {
                let step = expanded[idx]
                let stepSnap = skipSnapshot ? nil : FastPathWindowSnapshot.capture(
                    for: step.target,
                    windows: baseWindows,
                    frontmostPid: frontBefore
                )
                if let g = store.issue(
                    for: step,
                    status: .typed,
                    generation: issueGen,
                    revision: issueRev,
                    expectedStopEpoch: preEpoch,
                    stopped: stoppedBefore,
                    windowSnapshot: stepSnap,
                    now: issueNow,
                    ttl: ttl
                ) {
                    stepGrants[idx] = g
                }
            }
            if command["passBatchGrantAsStep"] as? Bool == true, let grant {
                for idx in 0..<expanded.count { stepGrants[idx] = grant }
            }
            if stoppedAfter { store.revokeAll() }

            let gate = FrontWindowGate()
            gate.windows = { postWindows }
            gate.frontmostPid = { frontAfter }
            gate.screens = { [CGRect(x: 0, y: 0, width: 1440, height: 900)] }

            var stepEvidenceByDigest: [String: FastPathTargetEvidence] = [:]
            if let dispatchSteps = dispatchEnv.expandedBatchSteps() {
                for (idx, step) in dispatchSteps.enumerated() {
                    if let d = step.canonicalDigest(), let sev = stepEv[idx] {
                        stepEvidenceByDigest[d] = sev
                    }
                }
            }

            var dispatchCount = 0
            let dispatcher = FastPathDispatcher(
                stopState: { stoppedAfter },
                isPaused: { pausedAfter },
                currentGeneration: { dispatchGen },
                currentRevision: { _ in dispatchRev },
                nowUptime: { dispatchNow },
                evidenceResolver: { env in
                    if env.verb != .batch, let d = env.canonicalDigest(), let sev = stepEvidenceByDigest[d] {
                        return sev
                    }
                    return ev
                },
                frontWindowCheck: { target in
                    guard let pid = target.pid, let wid = target.windowID else { return false }
                    return gate.isInFront(FrontWindowGate.ResolvedTarget(pid: pid_t(pid), windowID: Int(wid)))
                },
                windowSnapshot: { target in
                    FastPathWindowSnapshot.capture(for: target, windows: postWindows, frontmostPid: frontAfter)
                },
                grantStore: store,
                drawPermits: drawStore,
                dispatchDriverOutcome: { _ in
                    dispatchCount += 1
                    return .acknowledged
                }
            )

            if raceConsume, let g = grant {
                let group = DispatchGroup()
                let lock = NSLock()
                var successes = 0
                for _ in 0..<8 {
                    group.enter()
                    DispatchQueue.global(qos: .userInitiated).async {
                        let out = store.consume(
                            grant: g,
                            for: dispatchEnv,
                            generation: dispatchGen,
                            revision: dispatchRev,
                            stopped: stoppedAfter,
                            now: dispatchNow
                        )
                        if case .success = out {
                            lock.lock()
                            successes += 1
                            lock.unlock()
                        }
                        group.leave()
                    }
                }
                group.wait()
                return [
                    "ok": true,
                    "race_successes": successes,
                    "remaining_grants": store.count,
                ]
            }

            if let iterations = fixtureInt(command["benchmarkIterations"]), iterations > 0 {
                var samplesUs: [Double] = []
                samplesUs.reserveCapacity(iterations)
                for _ in 0..<iterations {
                    let t0 = ProcessInfo.processInfo.systemUptime
                    _ = dispatcher.dispatch(
                        envelope: dispatchEnv,
                        status: status,
                        startedAt: t0,
                        deadlineAt: t0 + 10.0
                    )
                    let t1 = ProcessInfo.processInfo.systemUptime
                    samplesUs.append((t1 - t0) * 1_000_000.0)
                }
                samplesUs.sort()
                let p95Index = min(samplesUs.count - 1, Int(Double(samplesUs.count - 1) * 0.95))
                return [
                    "ok": true,
                    "iterations": iterations,
                    "dispatch_count": dispatchCount,
                    "p50_us": samplesUs[samplesUs.count / 2],
                    "p95_us": samplesUs[p95Index],
                    "max_us": samplesUs[samplesUs.count - 1],
                ]
            }

            let first = dispatcher.dispatch(
                envelope: dispatchEnv,
                status: status,
                grant: grant,
                stepGrants: stepGrants,
                startedAt: startedAt,
                deadlineAt: deadlineAt
            )
            var out: [String: Any] = [
                "ok": true,
                "grant_issued": grant != nil,
                "first": first.summaryDictionary(),
                "dispatch_count": dispatchCount,
                "remaining_grants": store.count,
                "draw_permits": drawStore.count,
            ]
            if reuseAttempt {
                let second = dispatcher.dispatch(
                    envelope: dispatchEnv,
                    status: status,
                    grant: grant,
                    stepGrants: stepGrants,
                    startedAt: startedAt,
                    deadlineAt: deadlineAt
                )
                out["second"] = second.summaryDictionary()
                out["dispatch_count"] = dispatchCount
            }
            return out
        }

        func perform(_ command: [String: Any]) -> [String: Any] {
            func logDirectory(_ command: [String: Any]) -> URL {
                (command["dir"] as? String).map { URL(fileURLWithPath: $0) }
                    ?? testLog?.directory ?? RunLog.defaultDirectory
            }
            switch command["cmd"] as! String {
            case "prepare": agent.prepare()
            case "refreshAccess": agent.refreshAccess()
            case "run": agent.run(command["text"] as! String, context: command["context"] as? String ?? "")
            case "add": agent.add(command["text"] as! String, context: command["context"] as? String ?? "")
            case "skillProposalOutcome":
                skillProposalOutcome = command["outcome"] as? String ?? "review_pending"
                return ["ok": true, "outcome": skillProposalOutcome]
            case "skillProposals":
                return ["proposals": skillProposals]
            case "parseRemainingGoal":
                let raw = command["raw_json"] as? String ?? ""
                do {
                    let goal = try RemainingGoalParser.parseJSON(Data(raw.utf8))
                    return [
                        "ok": true,
                        "skill_name": goal.skillName,
                        "next_step_index": goal.nextStepIndex,
                        "verified_count": goal.verifiedSteps.count,
                        "remaining_count": goal.remainingSteps.count,
                        "plain_sentence": goal.plainSentence,
                    ]
                } catch let err as RemainingGoalError {
                    return [
                        "ok": false,
                        "error_code": err.code.rawValue,
                        "message": err.message,
                    ]
                } catch {
                    return [
                        "ok": false,
                        "error_code": "invalid_json",
                        "message": "\(error)",
                    ]
                }
            case "addLive": agent.addLiveMessage(command["text"] as! String)
            case "typedOpenHold":
                LiveRequestDriver.enableTypedOpen = true
                openCalls = []
                pendingOpens = []
                agent.liveRequestDriver = LiveRequestDriver(
                    agent: agent,
                    installedApps: ["Calculator"],
                    openAppAsync: { name, done in
                        openCalls.append(name)
                        pendingOpens.append((name, done))
                    })
                return ["ok": true]
            case "typedOpenComplete":
                guard !pendingOpens.isEmpty else {
                    return ["ok": false, "pending": 0]
                }
                let (name, done) = pendingOpens.removeFirst()
                done(command["ok"] as? Bool ?? true)
                return ["ok": true, "completed": name, "pending": pendingOpens.count]
            case "typedOpenState":
                return ["calls": openCalls, "pending": pendingOpens.map { $0.0 }]
            case "speakSet":
                if let generation = fixtureInt(command["generation"]) {
                    agent.speechGeneration = generation
                }
                if let speaking = command["speaking"] as? Bool {
                    agent.speakingGate.isSpeaking = speaking
                }
                return ["generation": agent.speechGeneration,
                        "speaking": agent.speakingGate.isSpeaking]
            case "speakState":
                return ["generation": agent.speechGeneration,
                        "speaking": agent.speakingGate.isSpeaking]
            case "stop": agent.stop()
            case "interruptSpeechBatch": agent.interruptSpeechBatch()
            case "new": agent.newConversation()
            case "shutdown": agent.shutdown()
            case "model": agent.model = command["value"] as! String
            case "seams":
                if let value = command["receiptTimeout"] as? Double { agent.receiptTimeout = value }
                if let value = command["answerTimeout"] as? Double { agent.answerTimeout = value }
                if let value = command["gateLimit"] as? Double { agent.gateLimit = value }
            case "gates":
                installGates(command["specs"] as? [[String: Any]] ?? [])
            case "frontGate":
                let windows = (command["windows"] as? [[String: Any]] ?? [])
                    .compactMap(fixtureWindow)
                let screens = (command["screens"] as? [[String: Any]] ?? [])
                    .compactMap(fixtureRect)
                let apps = (command["runningApps"] as? [[String: Any]] ?? [])
                    .compactMap(fixtureApp)
                let panel = (command["panel"] as? [String: Any]).map { spec in
                    FakePanelKeyboard(
                        hasKeyboard: (spec["hasKeyboard"] as? Bool) ?? false,
                        lastKey: fixtureDouble(spec["lastKey"]),
                        releaseOnHandBack: (spec["releaseOnHandBack"] as? Bool) ?? false)
                }
                let world = FakeFrontWorld(
                    frontPid: pid_t(fixtureInt(command["frontPid"]) ?? 0),
                    windows: windows, screens: screens, runningApps: apps, panel: panel,
                    bringLimit: fixtureDouble(command["bringLimit"]),
                    raiseBehavior: command["raise"] as? String ?? "none")
                frontWorld = world
                world.gate.onInterruptBatch = { [weak agent] in agent?.batchWasInterrupted() }
                world.gate.log = Mirror(reflecting: agent).children
                    .first(where: { $0.label == "log" })?.value as? RunLog
                let shieldField = command["panelShield"] as? [String: Any]
                let shieldFrame = shieldField.flatMap(fixtureRect)
                panelShield = shieldFrame.map {
                    FakePanelMouseShield(
                        frame: $0,
                        isPanelVisible: (shieldField?["visible"] as? Bool) ?? true)
                }
                let click = PanelClickGate()
                click.panel = { panelShield }
                click.windows = { [weak world] in world?.windows ?? [] }
                click.allWindows = { [weak world] in world?.windows ?? [] }
                if let limit = fixtureDouble(command["clickIgnoreTimeLimit"]) {
                    click.ignoreTimeLimit = limit
                }
                let afterSpecs = command["afterGate"] as? [[String: Any]] ?? []
                let afterGates: [ActionGate] = afterSpecs.map { spec in
                    ConfiguredGate(spec: spec) { _, _, _ in }
                }
                agent.gates = [world.gate, click] + afterGates
                clickGate = click
                return ["ok": true]
            case "frontSwap":
                guard let world = frontWorld else { return ["ok": false] }
                if let raw = command["windows"] as? [[String: Any]] {
                    world.windows = raw.compactMap(fixtureWindow)
                }
                if let pid = fixtureInt(command["frontPid"]) {
                    world.frontPid = pid_t(pid)
                }
                return ["ok": true]
            case "frontSnapshot":
                guard let world = frontWorld else { return ["ok": false] }
                let input = command["input"] as? [String: Any] ?? [:]
                let response = command["response"] as? [String: Any]
                world.gate.postToolUse(
                    tool: "get_window_state", toolUseID: nil,
                    input: input,
                    response: response,
                    completion: {})
                clickGate?.postToolUse(
                    tool: "get_window_state", toolUseID: nil,
                    input: input,
                    response: response,
                    completion: {})
                return ["ok": true]
            case "frontState":
                return frontWorld?.snapshot() ?? [:]
            case "panelState":
                var out = panelShield?.snapshot() ?? [:]
                out["installed"] = clickGate != nil
                out["clickActiveCount"] = clickGate?.activeCount ?? 0
                out["clickIgnoringMouse"] = clickGate?.isIgnoringMouse ?? false
                return out
            case "placement":
                guard let rawInput = command["input"] as? [String: Any],
                      let input = fixturePlacementInput(rawInput) else {
                    return ["ok": false, "error": "bad placement input"]
                }
                return ["ok": true, "plan": fixturePlanJSON(PanelPlacement.plan(input))]
            case "gateCalls":
                return ["calls": gateCalls]
            case "state": break
            case "route":
                let text = command["text"] as! String
                let preference = command["preference"] as? String
                let route = ModelRouter.route(text, preference: preference)
                return [
                    "alias": route.alias,
                    "involvesDrawing": route.involvesDrawing,
                    "partCount": ModelRouter.partCount(text),
                    "needsSonnet": ModelRouter.needsSonnet(text),
                    "preference": ModelRouter.normalizedPreference(preference),
                    "clean": ModelRouter.withoutVoiceMarkers(text),
                ]
            case "useSpeakingGate":
                if !agent.gates.contains(where: { $0 is SpeakingGate }) {
                    agent.gates = [agent.speakingGate] + agent.gates
                }
                return state()
            case "speaking":
                if (command["generation"] as? Bool) == true { agent.speechGeneration += 1 }
                agent.speakingGate.isSpeaking = (command["on"] as? Bool) ?? true
                return state()
            case "ownerSpeaks":
                agent.ownerStartedSpeaking()
                return state()
            case "addLive":
                agent.addLiveMessage(command["text"] as! String)
                return state()
            case "instantOpen":
                let actionID = agent.recordInstantOpen(command["name"] as? String ?? "Google Chrome")
                return ["id": actionID]
            case "instantOpenResult":
                agent.recordInstantOpenResult(
                    command["id"] as! String,
                    ok: (command["ok"] as? Bool) ?? true
                )
                return state()
            case "fingerprint":
                let fingerprint = StuckDetector.observationFingerprint(
                    tool: command["tool"] as! String, content: command["content"])
                return ["fingerprint": fingerprint.map { $0 as Any } ?? NSNull()]
            case "promptTexts":
                return [
                    "instructions": PromptAgent.instructions,
                    "careInstructions": PromptAgent.careInstructions,
                    "drawingInstructions": PromptAgent.drawingInstructions,
                    "liveRequestInstructions": liveRequestInstructions,
                    "systemPrompt": PromptAgent.systemPrompt,
                ]
            case "stuck":
                let op = command["op"] as? String ?? ""
                switch op {
                case "new":
                    stuckNow = 0
                    let slow = fixtureDouble(command["slowPageSeconds"]) ?? 8.0
                    stuckDetector = StuckDetector(clock: { stuckNow }, slowPageSeconds: slow)
                    return fixtureStuckState(stuckDetector)
                case "clock":
                    if let at = fixtureDouble(command["at"]) {
                        stuckNow = at
                    } else {
                        stuckNow += fixtureDouble(command["advance"]) ?? 0
                    }
                    return ["now": stuckNow]
                case "begin":
                    stuckDetector.begin(id: command["id"] as? String ?? "a",
                                        action: fixtureStuckAction(command))
                    return fixtureStuckState(stuckDetector)
                case "finish":
                    let verdict = stuckDetector.finish(
                        id: command["id"] as? String ?? "a",
                        outcome: fixtureStuckOutcome(command["outcome"] as? String),
                        state: command["state"] as? String)
                    return fixtureStuckState(stuckDetector, verdict)
                case "record":
                    let verdict = stuckDetector.record(
                        action: fixtureStuckAction(command),
                        outcome: fixtureStuckOutcome(command["outcome"] as? String),
                        state: command["state"] as? String,
                        duration: fixtureDouble(command["duration"]) ?? 0)
                    return fixtureStuckState(stuckDetector, verdict)
                case "reset":
                    stuckDetector.reset()
                    return fixtureStuckState(stuckDetector)
                case "ownGate":
                    return ["ownGate": StuckDetector.isOwnGateDenial(command["reason"] as? String ?? "")]
                case "state":
                    return fixtureStuckState(stuckDetector)
                default:
                    return ["ok": false, "error": "unknown stuck op"]
                }
            case "appnotes":
                let op = command["op"] as? String ?? ""
                let support = (command["support"] as? String).map { URL(fileURLWithPath: $0) }
                let source = fixtureNoteSource(command["source"] as? String)
                let ownerText = command["ownerText"] as? String ?? ""
                let screenText = command["screenText"] as? String ?? ""
                let bundleID = command["bundleID"] as? String
                    ?? command["bundle"] as? String ?? ""
                switch op {
                case "validate":
                    return ["ok": AppNotes.validate(
                        command["candidate"] as? String ?? "", source: source,
                        ownerText: ownerText, screenText: screenText)]
                case "accepted":
                    return ["accepted": AppNotes.acceptedFacts(
                        command["candidates"] as? [String] ?? [], source: source,
                        ownerText: ownerText, screenText: screenText)]
                case "learn":
                    return ["accepted": AppNotes.learn(
                        bundleID: bundleID,
                        candidates: command["candidates"] as? [String] ?? [],
                        source: source, ownerText: ownerText, screenText: screenText,
                        support: support)]
                case "learnFromReply":
                    return ["accepted": AppNotes.learnFromReply(
                        bundleID: bundleID, reply: command["reply"] as? String ?? "",
                        source: source, ownerText: ownerText, screenText: screenText,
                        support: support)]
                case "parseCandidates":
                    return ["candidates": AppNotes.parseCandidates(
                        command["reply"] as? String ?? "")]
                case "validBundleID":
                    return ["ok": AppNotes.validBundleID(bundleID)]
                case "noteURL":
                    do {
                        let url = try AppNotes.noteURL(bundleID: bundleID, support: support)
                        let path: Any = url?.path ?? NSNull()
                        return ["ok": url != nil, "path": path]
                    } catch {
                        return ["ok": false, "path": NSNull(), "error": "\(error)"]
                    }
                case "save":
                    do {
                        try AppNotes.save(bundleID: bundleID,
                                          note: command["note"] as? String ?? "",
                                          support: support)
                        return ["ok": true]
                    } catch {
                        return ["ok": false, "error": "\(error)"]
                    }
                case "load":
                    return ["text": AppNotes.load(bundleID: bundleID, support: support)]
                case "merged":
                    let text = AppNotes.merged(
                        existing: command["existing"] as? String ?? "",
                        facts: command["facts"] as? [String] ?? [])
                    return ["text": text, "count": text.count]
                case "ensureStarterNotes":
                    AppNotes.ensureStarterNotes(support: support)
                    return ["ok": true]
                case "starterNotes":
                    let starters = AppNotes.starterNotes
                    let drawingID: Any = AppNotes.drawingAppBundleID.map { $0 as Any } ?? NSNull()
                    return [
                        "ids": starters.keys.sorted(),
                        "count": starters.count,
                        "drawingAppBundleID": drawingID,
                        "drawingAppStarterNote": AppNotes.drawingAppStarterNote,
                    ]
                case "promptSection":
                    let section = AppNotes.promptSection(
                        bundleID: bundleID,
                        appName: command["appName"] as? String,
                        support: support)
                    return ["section": section.map { $0 as Any } ?? NSNull()]
                default:
                    return ["ok": false, "error": "unknown appnotes op"]
                }
            case "describe":
                return ["labels": PromptAgent.describe(command["tool"] as! String,
                                                       command["input"] as! [String: Any])]
            case "lines":
                let buffer = LineBuffer()
                let out = (command["chunks"] as! [String]).map { chunk in
                    buffer.append(Data(chunk.utf8)).map { String(decoding: $0, as: UTF8.self) }
                }
                return ["lines": out]
            case "sanitize":
                return ["text": RunLog.sanitize(command["text"] as! String)]
            case "sceneHold":
                sceneReads.hold()
                return ["ok": true]
            case "sceneRelease":
                let released = sceneReads.release(command["text"] as? String ?? "")
                return ["ok": released, "released": released,
                        "pending": sceneReads.callbacks.count, "reads": sceneReads.reads]
            case "sceneReadState":
                return ["reads": sceneReads.reads, "pending": sceneReads.callbacks.count]
            case "sceneAuto":
                sceneReads.reset()
                return ["ok": true]
            case "sceneScope":
                let op = command["op"] as? String ?? "state"
                switch op {
                case "reset":
                    sceneScope = SceneScopeFixture()
                    return ["ok": true]
                case "set":
                    if let clock = command["clock"] as? Double { sceneScope.clock = clock }
                    if let pid = fixtureInt(command["pid"]) { sceneScope.frontPid = pid_t(pid) }
                    if let name = command["name"] as? String { sceneScope.frontName = name }
                    if let starts = command["processStarts"] as? [String: Any] {
                        var parsed: [pid_t: Int] = [:]
                        for (k, v) in starts {
                            if let pid = Int32(k), let ns = fixtureInt(v) { parsed[pid] = ns }
                        }
                        sceneScope.processStarts = parsed
                    }
                    if let rawWindows = command["windows"] as? [[String: Any]] {
                        sceneScope.windows = rawWindows.compactMap(fixtureWindow)
                    }
                    if let scale = command["scale"] as? Double { sceneScope.scale = scale }
                    if let excluded = command["excluded"] as? Bool { sceneScope.excluded = excluded }
                    if let bundleID = command["bundleID"] as? String { sceneScope.bundleID = bundleID }
                    if let bundlePath = command["bundlePath"] as? String { sceneScope.bundlePath = bundlePath }
                    if let rawControls = command["controls"] as? [[String: Any]] {
                        sceneScope.controls = rawControls.map { item in
                            var out: [String: String] = [:]
                            for (key, value) in item { out[key] = value as? String ?? "" }
                            return out
                        }
                    }
                    if let useAssembled = command["useAssembledScene"] as? Bool {
                        sceneScope.useAssembledScene = useAssembled
                    }
                    return sceneScope.state()
                case "setContext":
                    sceneScope.setContext(
                        taskID: command["taskID"] as? String ?? "",
                        provider: command["provider"] as? String ?? "",
                        userID: command["userID"] as? String ?? SceneContextScope.defaultUserID)
                    return sceneScope.state()
                case "grantScope":
                    let ok = sceneScope.grantScope(
                        provider: command["provider"] as? String ?? "",
                        scope: command["scope"] as? String ?? "")
                    var out = sceneScope.state()
                    out["ok"] = ok
                    return out
                case "read":
                    let waiter = command["waiter"] as? String ?? "w"
                    let scope = command["scope"] as? String ?? SceneReader.defaultScope
                    sceneScope.read(waiter: waiter, scope: scope)
                    return sceneScope.state()
                case "complete":
                    let ok = sceneScope.complete(
                        index: fixtureInt(command["index"]) ?? 0,
                        text: command["text"] as? String ?? "")
                    var out = sceneScope.state()
                    out["ok"] = ok
                    return out
                case "timeout":
                    let ok = sceneScope.fireTimeout(index: fixtureInt(command["index"]) ?? 0)
                    var out = sceneScope.state()
                    out["ok"] = ok
                    return out
                case "invalidate":
                    let ok = sceneScope.invalidate(command["reason"] as? String ?? "stop")
                    var out = sceneScope.state()
                    out["ok"] = ok
                    return out
                case "state":
                    return sceneScope.state()
                default:
                    return ["ok": false, "error": "unknown sceneScope op"]
                }
            case "sceneInfo":
                return [
                    "maxControls": SceneReader.maxControls,
                    "maxCharacters": SceneReader.maxCharacters,
                    "maxAge": SceneReader.maxAge,
                    "budget": SceneReader.budget,
                ]
            case "sceneIdentity":
                var calls: [String] = []
                let useBatch = (command["useBatch"] as? Bool) ?? true
                let pair = SceneReader.identity(batch: {
                    calls.append("batch")
                    return (command["timeout"] as? Bool == true ? .cannotComplete : .success,
                            command["fields"] as? [Any])
                }, single: { key in
                    calls.append(key)
                    if command["busy"] as? Bool == true { return (.cannotComplete, nil) }
                    guard let value = command[key] as? String else { return (.attributeUnsupported, nil) }
                    return (.success, value)
                }, useBatch: useBatch)
                return ["calls": calls, "role": pair?.0 ?? "", "subrole": pair?.1 ?? ""]
            case "sceneControls":
                let rawNodes = command["nodes"] as? [String: Any] ?? [:]
                var nodes: [Int: [String: Any]] = [:]
                for (key, value) in rawNodes {
                    if let id = Int(key), let dict = value as? [String: Any] { nodes[id] = dict }
                }
                let fixture = SceneProbeFixture(
                    nodes: nodes,
                    start: command["start"] as? Double ?? 0,
                    tick: command["tick"] as? Double ?? 0,
                    deadline: command["deadline"] as? Double ?? 0.15)
                let controls = SceneReader.controls(
                    probe: fixture.probe(root: fixtureInt(command["root"]) ?? 0),
                    deadline: fixture.deadline)
                return ["controls": controls, "calls": fixture.calls, "clock": fixture.clock]
            case "sceneAssemble":
                guard let front = (command["front"] as? [String: Any]).flatMap(fixtureWindow) else {
                    return ["ok": false, "error": "bad front window"]
                }
                let others = (command["others"] as? [[String: Any]] ?? []).compactMap(fixtureWindow)
                let rawControls = command["controls"] as? [[String: Any]] ?? []
                let controls: [[String: String]] = rawControls.map { item in
                    var out: [String: String] = [:]
                    for (key, value) in item { out[key] = value as? String ?? "" }
                    return out
                }
                var contextScope: SceneContextScope?
                if let rawCtx = command["context"] as? [String: Any],
                   let taskID = rawCtx["taskID"] as? String,
                   let provider = rawCtx["provider"] as? String,
                   let userID = rawCtx["userID"] as? String {
                    contextScope = SceneContextScope(taskID: taskID, provider: provider, userID: userID)
                }
                let prevControls: [[String: String]]? = (command["previousControls"] as? [[String: Any]])?.map { item in
                    var out: [String: String] = [:]
                    for (key, value) in item { out[key] = value as? String ?? "" }
                    return out
                }
                var siblingStarts: [pid_t: Int] = [:]
                if let rawStarts = command["siblingProcessStarts"] as? [String: Any] {
                    for (k, v) in rawStarts {
                        if let pid = Int32(k), let ns = fixtureInt(v) { siblingStarts[pid] = ns }
                    }
                }
                let text = SceneReader.assembleScene(
                    app: command["app"] as? String ?? "",
                    pid: pid_t(fixtureInt(command["pid"]) ?? 0),
                    front: front,
                    otherWindows: others,
                    scale: command["scale"] as? Double ?? 1,
                    controls: controls,
                    processStartNs: fixtureInt(command["processStartNs"]) ?? 0,
                    context: contextScope,
                    previousControls: prevControls,
                    siblingProcessStarts: siblingStarts,
                    bundleID: command["bundleID"] as? String ?? "",
                    bundlePath: command["bundlePath"] as? String ?? "")
                return ["ok": true, "text": text]
            case "devEvents":
                return ["events": devEvents]
            case "devEventsClear":
                devEvents = []
                return ["ok": true]
            case "captureScene":
                agent.captureScene()
                return contextSwitchState(agent)
            case "setProvider":
                agent.setProvider(command["provider"] as? String ?? "")
                return contextSwitchState(agent)
            case "setUser":
                agent.setUser(command["userID"] as? String ?? "")
                return contextSwitchState(agent)
            case "grantScope":
                let ok = agent.grantScope(
                    command["scope"] as? String ?? "",
                    forProvider: command["provider"] as? String)
                return [
                    "ok": ok,
                    "activeProvider": agent.activeProvider,
                    "awaitingFreshScope": agent.awaitingFreshScope,
                    "allowedCloudScope": agent.allowedCloudScope,
                ]
            case "cloudPrivacy":
                let op = command["op"] as? String ?? ""
                let text = command["text"] as? String ?? ""
                switch op {
                case "registerSecret":
                    CloudPrivacy.registerSecret(text)
                    return ["ok": true]
                case "clearSecrets":
                    CloudPrivacy.clearSecrets()
                    return ["ok": true]
                case "redactOrDrop":
                    return ["text": CloudPrivacy.redactOrDrop(text).map { $0 as Any } ?? NSNull()]
                case "safeControlLabel":
                    return ["text": CloudPrivacy.safeControlLabel(text).map { $0 as Any } ?? NSNull()]
                case "scrubNotesText":
                    return ["text": CloudPrivacy.scrubNotesText(text).map { $0 as Any } ?? NSNull()]
                case "validateNotesSection":
                    return ["text": CloudPrivacy.validateNotesSection(text).map { $0 as Any } ?? NSNull()]
                case "validateSceneEnvelope":
                    return ["text": CloudPrivacy.validateSceneEnvelope(text)]
                case "scrubOutboundSections":
                    return ["text": CloudPrivacy.scrubOutboundSections(text)]
                case "logSafeText":
                    return ["text": CloudPrivacy.logSafeText(text).map { $0 as Any } ?? NSNull()]
                case "isExcludedTarget":
                    return ["excluded": SceneReader.isExcludedTarget(
                        pid: pid_t(fixtureInt(command["pid"]) ?? 0),
                        name: command["name"] as? String ?? "",
                        bundleID: command["bundleID"] as? String ?? "",
                        bundlePath: command["bundlePath"] as? String ?? "")]
                case "boundedDiff":
                    let prev: [[String: String]] = (command["previous"] as? [[String: Any]] ?? []).map { item in
                        var out: [String: String] = [:]
                        for (k, v) in item { out[k] = v as? String ?? "" }
                        return out
                    }
                    let curr: [[String: String]] = (command["current"] as? [[String: Any]] ?? []).map { item in
                        var out: [String: String] = [:]
                        for (k, v) in item { out[k] = v as? String ?? "" }
                        return out
                    }
                    return SceneReader.boundedDiff(
                        previous: prev,
                        current: curr,
                        targetID: command["targetID"] as? String ?? "t_test")
                default:
                    return ["ok": false, "error": "unknown cloudPrivacy op"]
                }
            case "sceneCapture":
                let windows = (command["windows"] as? [[String: Any]] ?? []).compactMap(fixtureWindow)
                let rawPid = command["pid"]
                let pid: pid_t? = (rawPid == nil || rawPid is NSNull)
                    ? nil : fixtureInt(rawPid).map { pid_t($0) }
                let text = SceneReader.capture(
                    pid: pid,
                    name: command["name"] as? String ?? "",
                    windows: windows,
                    scale: command["scale"] as? Double ?? 1,
                    deadline: command["deadline"] as? Double ?? 0)
                return ["text": text]
            case "appName":
                let name = RunLog.appName(tool: command["tool"] as! String,
                                          input: command["input"] as? [String: Any] ?? [:])
                return ["name": name.map { $0 as Any } ?? NSNull()]
            case "runningApp":
                let app = NSWorkspace.shared.frontmostApplication
                    ?? NSWorkspace.shared.runningApplications.first(where: { $0.localizedName != nil })
                if let app {
                    return ["pid": Int(app.processIdentifier),
                            "name": app.localizedName.map { $0 as Any } ?? NSNull()]
                }
                return ["pid": 0, "name": NSNull()]
            case "runlogNew":
                fakeNow = command["now"] as? Double ?? 1000
                let dir = (command["dir"] as? String).map { URL(fileURLWithPath: $0) }
                testLog = RunLog(directory: dir, clock: { fakeNow })
                return ["ok": true]
            case "runlogClock":
                fakeNow = command["at"] as! Double
                return ["at": fakeNow]
            case "runlogStart":
                testLog?.startRun(input: command["input"] as? String ?? "typed",
                                  chars: command["chars"] as? Int ?? 0,
                                  model: command["model"] as? String ?? "haiku",
                                  text: command["text"] as? String)
                return ["ok": true]
            case "runlogMessage":
                testLog?.messageSent(chars: command["chars"] as? Int ?? 0,
                                     text: command["text"] as? String)
                return ["ok": true]
            case "runlogModelOutput":
                testLog?.modelOutput(messageID: command["messageID"] as? String,
                                     toolCalls: command["tools"] as? Int ?? 0)
                return ["ok": true]
            case "runlogModelChanged":
                testLog?.modelChanged(command["model"] as! String)
                return ["ok": true]
            case "runlogActionStart":
                let id = testLog?.actionStart(id: command["id"] as? String,
                                              tool: command["tool"] as? String ?? "click",
                                              app: command["app"] as? String)
                return ["id": id ?? ""]
            case "runlogActionEnd":
                testLog?.actionEnd(id: command["id"] as! String,
                                   ok: command["ok"] as? Bool ?? true,
                                   errorChars: command["errorChars"] as? Int ?? 0)
                return ["ok": true]
            case "runlogInterrupt":
                testLog?.interrupt(at: command["at"] as? Double)
                return ["ok": true]
            case "runlogEnd":
                testLog?.endRun(outcome: command["outcome"] as! String,
                                ok: command["ok"] as? Bool ?? true,
                                messageChars: command["messageChars"] as? Int ?? 0,
                                message: command["message"] as? String)
                return ["ok": true]
            case "runlogFlush":
                testLog?.flush()
                return ["ok": true]
            case "runlogLatest":
                return ["file": RunLog.latestRunFile(in: logDirectory(command))?.lastPathComponent ?? NSNull()]
            case "runlogTable":
                return ["table": RunLog.lastRunTable(in: logDirectory(command))]
            case "runlogSummary":
                let dir = logDirectory(command)
                guard let file = RunLog.latestRunFile(in: dir),
                      let summary = RunLog.summarize(file: file) else {
                    return ["found": false]
                }
                let steps: [[String: Any]] = summary.steps.map { step in
                    [
                        "index": step.index, "tool": step.tool,
                        "app": step.app.map { $0 as Any } ?? NSNull(),
                        "start": step.start, "duration": step.duration,
                    ]
                }
                return [
                    "found": true, "file": summary.file, "runID": summary.runID,
                    "outcome": summary.outcome.map { $0 as Any } ?? NSNull(),
                    "total": summary.total,
                    "firstAction": summary.firstAction.map { $0 as Any } ?? NSNull(),
                    "steps": steps, "modelTime": summary.modelTime,
                    "actionTime": summary.actionTime, "roundTrips": summary.roundTrips,
                ]
            case "drawPlan":
                let arguments = command["arguments"] as? [String: Any] ?? [:]
                guard let frameDict = command["windowFrame"] as? [String: Any],
                      let windowFrame = fixtureRect(frameDict) else {
                    return ["ok": false, "code": "bad_window_frame",
                            "message": "windowFrame must be {x,y,width,height}."]
                }
                do {
                    let plan = try DrawTool.buildPlan(arguments: arguments, windowFrame: windowFrame)
                    let include = (command["includeSubpaths"] as? Bool) ?? true
                    let mapping = plan.mapping
                    return [
                        "ok": true,
                        "subpaths": include ? plan.subpaths.map { $0.map(fixtureDrawPoint) } : [],
                        "strokeCount": plan.strokeCount,
                        "inputStrokeCount": plan.inputStrokeCount,
                        "sampleCount": plan.sampleCount,
                        "estimatedDuration": plan.estimatedDuration,
                        "speed": plan.speed.rawValue,
                        "movesPerSecond": plan.speed.movesPerSecond,
                        "bboxPixels": fixtureDrawRect(plan.bboxPixels),
                        "canvasScreenRect": fixtureDrawRect(plan.canvasScreenRect),
                        "mapping": [
                            "pixelScaleX": Double(mapping.pixelScaleX),
                            "pixelScaleY": Double(mapping.pixelScaleY),
                            "boxOriginX": Double(mapping.boxOriginX),
                            "boxOriginY": Double(mapping.boxOriginY),
                            "boxScaleX": Double(mapping.boxScaleX),
                            "boxScaleY": Double(mapping.boxScaleY),
                            "windowFrame": fixtureDrawRect(mapping.windowFrame),
                        ],
                    ]
                } catch let error as DrawError {
                    return fixtureDrawErrorJSON(error)
                } catch {
                    return ["ok": false, "code": "draw_failed", "message": "\(error)"]
                }
            case "drawRun":
                let call = DrawCall()
                do {
                    let (plan, runtime) = try buildDrawJob(command, call: call)
                    guard drawState.begin(call: call) else {
                        return ["ok": false, "code": "busy", "message": "a draw is already running"]
                    }
                    let outcome = DrawExecutor(runtime: runtime).execute(plan: plan, call: call)
                    var out = drawState.finish(outcome)
                    out["ok"] = outcome.status == .completed
                    return out
                } catch let error as DrawError {
                    return fixtureDrawErrorJSON(error)
                } catch {
                    return ["ok": false, "code": "draw_failed", "message": "\(error)"]
                }
            case "drawStart":
                let call = DrawCall()
                let plan: DrawPlan
                let runtime: DrawRuntime
                do {
                    (plan, runtime) = try buildDrawJob(command, call: call)
                } catch let error as DrawError {
                    return fixtureDrawErrorJSON(error)
                } catch {
                    return ["ok": false, "code": "draw_failed", "message": "\(error)"]
                }
                guard drawState.begin(call: call) else {
                    return ["ok": false, "code": "busy", "message": "a draw is already running"]
                }
                let recorder = runtime.recorderPath
                if let cancelAfter = fixtureDouble(command["cancelAfterDragMs"]) {
                    DispatchQueue.global(qos: .userInitiated).async {
                        if let recorder {
                            _ = fixtureWaitRecorderKind(recorder, kind: "drag", timeout: 3.0)
                        }
                        if cancelAfter > 0 {
                            usleep(useconds_t(min(cancelAfter, 5_000) * 1_000))
                        }
                        drawState.noteCancelRequested()
                        call.cancel()
                    }
                }
                DispatchQueue.global(qos: .userInitiated).async {
                    let outcome = DrawExecutor(runtime: runtime).execute(plan: plan, call: call)
                    _ = drawState.finish(outcome)
                }
                return ["ok": true, "started": true]
            case "drawResult":
                if let result = drawState.currentResult() {
                    var out = result
                    out["done"] = true
                    return out
                }
                return ["done": false, "running": drawState.isRunning]
            case "drawHookState":
                return ["calls": drawState.cancelCalls]
            case "drawToolText":
                let response = command["response"] as? [String: Any] ?? [:]
                let ok = (response["ok"] as? Bool) == true
                    && (response["status"] as? String) == "completed"
                let text = DrawMCPServer.toolText(response, ok: ok)
                return ["text": text, "length": text.count]
            case "drawPermitState":
                let snapshot = drawPermits.snapshot().map { permit -> [String: Any] in
                    var item: [String: Any] = [
                        "pid": Int(permit.pid),
                        "window_id": permit.windowID,
                    ]
                    if let canvas = permit.canvas {
                        item["canvas"] = fixtureDrawRect(canvas)
                    }
                    if let size = permit.imageSize {
                        item["image_size"] = [Double(size.width), Double(size.height)]
                    }
                    return item
                }
                return ["count": drawPermits.count, "snapshot": snapshot]
            case "drawServiceRequest":
                let arguments = command["arguments"] as? [String: Any] ?? [:]
                guard let frameDict = command["windowFrame"] as? [String: Any],
                      let windowFrame = fixtureRect(frameDict) else {
                    return ["ok": false, "code": "bad_window_frame",
                            "message": "windowFrame must be {x,y,width,height}."]
                }
                let rawRecorder = command["recorderPath"] as? String
                let recorderPath = (rawRecorder?.isEmpty ?? true) ? nil : rawRecorder
                let targetPid = pid_t(fixtureInt(arguments["pid"]) ?? 0)
                let targetWindow = fixtureInt(arguments["window_id"]) ?? 0
                let webFrame = (command["webContentFrame"] as? [String: Any]).flatMap(fixtureRect)
                let fakeBundleID = command["appBundleID"] as? String
                let runtime = DrawRuntime(
                    executablePath: Bundle.main.executablePath ?? CommandLine.arguments[0],
                    recorderPath: recorderPath,
                    isTrusted: { false },
                    windowLookup: { _, _ in
                        DrawWindowSnapshot(bounds: windowFrame, onScreen: true)
                    },
                    frontmostPid: { targetPid },
                    pointerLocation: { nil },
                    windowAtPoint: { _ in targetWindow },
                    webContentFrame: { _, _, _ in webFrame },
                    appBundleID: { _ in fakeBundleID },
                    makeMonitor: { DrawFixtureMonitor(reason: nil, afterUpdates: 0) },
                    now: { ProcessInfo.processInfo.systemUptime },
                    systemLeftButtonDown: { false },
                    guardEnvironment: [:])
                let rawDirectory = command["directory"] as? String
                let directory = (rawDirectory?.isEmpty ?? true)
                    ? NSTemporaryDirectory() + "desk-draw-harness-\(UUID().uuidString)"
                    : rawDirectory!
                do {
                    let service = try DrawService(
                        runtime: runtime, permits: drawPermits,
                        directory: URL(fileURLWithPath: directory, isDirectory: true))
                    return service.performRequest(arguments, call: DrawCall())
                } catch let error as DrawError {
                    return fixtureDrawErrorJSON(error)
                } catch {
                    return ["ok": false, "code": "draw_failed", "message": "\(error)"]
                }
            case "commandEnvelope":
                guard let raw = command["raw"] as? String else {
                    return ["ok": false, "error_code": "invalid_json", "message": "missing raw"]
                }
                do {
                    let env = try CommandEnvelope.parse(Data(raw.utf8))
                    return [
                        "ok": true,
                        "verb": env.verb.rawValue,
                        "target_kind": env.target.kind.rawValue,
                        "idempotency_key": env.idempotencyKey,
                        "summary": env.summaryDictionary(),
                    ]
                } catch let error as CommandEnvelopeError {
                    return [
                        "ok": false,
                        "error_code": error.code.rawValue,
                        "message": error.message,
                    ]
                } catch {
                    return ["ok": false, "error_code": "invalid_json", "message": "\(error)"]
                }
            case "strictJSONCheck":
                guard let raw = command["raw"] as? String else {
                    return ["ok": false, "error_code": "invalid_json"]
                }
                do {
                    try StrictJSON.validateNoDuplicateKeys(Data(raw.utf8))
                    return ["ok": true]
                } catch let error as CommandEnvelopeError {
                    return [
                        "ok": false,
                        "error_code": error.code.rawValue,
                        "message": error.message,
                    ]
                } catch {
                    return ["ok": false, "error_code": "invalid_json", "message": "\(error)"]
                }
            case "keyCache":
                let maxEntries = fixtureInt(command["maxEntries"]) ?? BoundedKeyCache.defaultCapacity
                let ttl = fixtureDouble(command["ttl"]) ?? BoundedKeyCache.defaultTTL
                let cache = BoundedKeyCache(maxEntries: maxEntries, ttl: ttl)
                let items = command["events"] as? [[String: Any]] ?? []
                var outcomes: [String] = []
                for item in items {
                    let result = cache.recordHook(
                        eventName: item["eventName"] as? String ?? "PreToolUse",
                        requestId: item["requestId"] as? String ?? "",
                        toolUseID: item["toolUseID"] as? String,
                        idempotencyKey: item["idempotencyKey"] as? String,
                        now: fixtureDouble(item["now"]) ?? 0
                    )
                    switch result {
                    case .accepted: outcomes.append("accepted")
                    case .duplicateRequest: outcomes.append("duplicate_request")
                    case .duplicateKey: outcomes.append("duplicate_key")
                    }
                }
                return [
                    "outcomes": outcomes,
                    "count": cache.count,
                    "maxEntries": cache.maxCommands,
                    "ttl": cache.ttl,
                ]
            case "hookTranslate":
                let translation = HookEnvelopeTranslator.translate(
                    tool: command["tool"] as? String ?? "",
                    requestId: command["requestId"] as? String ?? "req-1",
                    toolUseID: command["toolUseID"] as? String,
                    idempotencyKey: command["idempotencyKey"] as? String,
                    input: command["input"] as? [String: Any] ?? [:],
                    taskID: command["taskID"] as? String ?? "task-1",
                    generation: fixtureInt(command["generation"]) ?? 0,
                    revision: fixtureInt(command["revision"]) ?? 0,
                    deadlineMs: fixtureInt(command["deadlineMs"]) ?? 7_000
                )
                switch translation {
                case .typed(let envelope):
                    return [
                        "status": "typed",
                        "verb": envelope.verb.rawValue,
                        "target_kind": envelope.target.kind.rawValue,
                        "idempotency_key": envelope.idempotencyKey,
                        "summary": envelope.summaryDictionary(),
                        "args": envelope.args.mapValues(jsonValueToFoundation),
                    ]
                case .legacyUntyped(let tool, let reason):
                    return ["status": "legacy_untyped", "tool": tool, "reason": reason]
                case .unknownUntyped(let tool):
                    return ["status": "unknown_untyped", "tool": tool]
                case .rejected(let code, let reason):
                    return ["status": "rejected", "error_code": code.rawValue, "reason": reason]
                }
            case "claudeStreamReset":
                let maxEntries = fixtureInt(command["maxEntries"]) ?? ClaudeSession.maxIdempotencyKeys
                let ttl = fixtureDouble(command["ttl"]) ?? ClaudeSession.idempotencyTTL
                streamClock = fixtureDouble(command["now"]) ?? 0
                streamHooks = []
                streamEvents = []
                streamRejections = []
                streamBuffer = LineBuffer()
                let session = ClaudeSession(
                    maxIdempotencyKeys: maxEntries,
                    idempotencyTTL: ttl,
                    clock: { streamClock }
                )
                session.onHook = { hook in
                    streamHooks.append([
                        "requestId": hook.requestId,
                        "toolName": hook.toolName,
                        "toolUseID": hook.toolUseID as Any? ?? NSNull(),
                        "eventName": hook.eventName,
                        "idempotencyKey": hook.idempotencyKey as Any? ?? NSNull(),
                    ])
                }
                session.onEvent = { event in
                    streamEvents.append(event)
                }
                session.onFrameRejected = { code in
                    streamRejections.append(code)
                }
                streamSession = session
                return ["ok": true]
            case "claudeStreamIngest":
                guard let session = streamSession else {
                    return ["ok": false, "error": "no stream session"]
                }
                if let now = fixtureDouble(command["now"]) {
                    streamClock = now
                }
                let data: Data
                if let rawBytes = command["bytes"] as? [Any] {
                    let bytes = rawBytes.compactMap { fixtureInt($0).flatMap { UInt8(exactly: $0) } }
                    data = Data(bytes)
                } else if let raw = command["raw"] as? String {
                    data = Data(raw.utf8)
                } else {
                    return ["ok": false, "error": "missing raw or bytes"]
                }
                session.ingestStreamChunk(data, using: streamBuffer)
                return ["ok": true, "bytes": data.count]
            case "claudeStreamState":
                return [
                    "hooks": streamHooks,
                    "events": streamEvents,
                    "rejections": streamRejections,
                    "hasPending": streamBuffer.hasPending,
                    "now": streamClock,
                ]
            case "claudeStreamTerminate":
                streamSession?.terminate()
                return ["ok": true]
            case "fastPathDigest":
                guard let raw = command["raw"] as? String else {
                    return ["ok": false, "error_code": "invalid_json"]
                }
                do {
                    let env = try CommandEnvelope.parse(Data(raw.utf8))
                    let steps = env.expandedBatchSteps()
                    return [
                        "ok": true,
                        "envelope_sha256": env.canonicalDigest() ?? "",
                        "args_sha256": FastPathCanonical.argsDigest(env.args) ?? "",
                        "step_digests": steps?.compactMap { $0.canonicalDigest() } ?? [],
                        "batch_invalid": env.verb == .batch && steps == nil,
                    ]
                } catch let error as CommandEnvelopeError {
                    return ["ok": false, "error_code": error.code.rawValue, "message": error.message]
                } catch {
                    return ["ok": false, "error_code": "invalid_json", "message": "\(error)"]
                }
            case "fastPathApprovalVector":
                guard let display = command["display"] as? [String: Any],
                      let digest = FastPathCanonical.digestAny(display) else {
                    return ["ok": false, "error": "digest_failed"]
                }
                return ["ok": true, "display_sha256": digest]
            case "fastPathClassify":
                guard let raw = command["raw"] as? String,
                      let env = try? CommandEnvelope.parse(Data(raw.utf8)) else {
                    return ["ok": false, "error_code": "invalid_json"]
                }
                let status = FastPathEnvelopeStatus(rawValue: command["status"] as? String ?? "typed") ?? .typed
                let ev = harnessEvidence(command["evidence"] as? [String: Any])
                var stepEv: [Int: FastPathTargetEvidence] = [:]
                if let rawSteps = command["stepEvidence"] as? [String: Any] {
                    for (k, v) in rawSteps {
                        if let idx = Int(k), let dict = v as? [String: Any],
                           let parsed = harnessEvidence(dict) {
                            stepEv[idx] = parsed
                        }
                    }
                }
                let result = FastPathClassifier.classify(
                    envelope: env, status: status, targetEvidence: ev, stepEvidence: stepEv
                )
                return [
                    "ok": true,
                    "classification": result.summaryDictionary(),
                    "protected_step_digests": result.protectedSteps.map(\.digest),
                ]
            case "fastPathApprovalDisplay":
                guard let raw = command["raw"] as? String,
                      let env = try? CommandEnvelope.parse(Data(raw.utf8)) else {
                    return ["ok": false, "error_code": "invalid_json"]
                }
                let ev = harnessEvidence(command["evidence"] as? [String: Any])
                var protectedStep: FastPathProtectedStep?
                var stepEv: FastPathTargetEvidence?
                if let idx = fixtureInt(command["protectedStepIndex"]) {
                    var stepEvMap: [Int: FastPathTargetEvidence] = [:]
                    if let rawStepEv = command["stepEvidence"] as? [String: Any],
                       let parsed = harnessEvidence(rawStepEv) {
                        stepEvMap[idx] = parsed
                        stepEv = parsed
                    }
                    let cls = FastPathClassifier.classify(
                        envelope: env, status: .typed, targetEvidence: ev, stepEvidence: stepEvMap
                    )
                    protectedStep = cls.protectedSteps.first(where: { $0.index == idx })
                }
                let display = FastPathApprovalDisplay.build(
                    envelope: env,
                    evidence: ev,
                    protectedStep: protectedStep,
                    stepEvidence: stepEv,
                    account: command["account"] as? String ?? "local",
                    policyRevision: fixtureInt(command["policyRevision"]) ?? 1
                )
                return [
                    "ok": true,
                    "display": display,
                    "display_sha256": FastPathCanonical.digestAny(display) ?? "",
                    "log_summary": FastPathApprovalDisplay.logSummary(envelope: env),
                ]
            case "fastPathScenario":
                return runFastPathScenario(command)
            case "fastPathAgentRevoke":
                let action = command["action"] as? String ?? "stop"
                let envRaw = command["raw"] as? String ?? ""
                guard let env = try? CommandEnvelope.parse(Data(envRaw.utf8)) else {
                    return ["ok": false, "error": "invalid_envelope"]
                }
                let epoch = agent.fastPathGrants.stopEpoch
                let snap = FastPathWindowSnapshot.capture(
                    for: env.target,
                    windows: [FrontWindowInfo(
                        windowID: Int(env.target.windowID ?? 101),
                        pid: pid_t(env.target.pid ?? 100),
                        layer: 0,
                        bounds: CGRect(x: 0, y: 0, width: 800, height: 600),
                        isOnScreen: true, ownerName: nil, title: nil, zIndex: nil
                    )],
                    frontmostPid: env.target.pid.map { pid_t($0) }
                )
                let grant = agent.fastPathGrants.issue(
                    for: env,
                    status: .typed,
                    generation: env.generation,
                    revision: env.revision,
                    expectedStopEpoch: epoch,
                    stopped: false,
                    windowSnapshot: snap,
                    now: ProcessInfo.processInfo.systemUptime,
                    ttl: 5.0
                )
                let beforeCount = agent.fastPathGrants.count
                let drawStore = agent.drawPermits ?? DrawPermitStore()
                agent.drawPermits = drawStore
                if let dp = DrawPermit.from(arguments: ["pid": 100, "window_id": 101]) {
                    drawStore.issue(dp)
                }
                switch action {
                case "stop": agent.stop()
                case "pause": agent.pause()
                case "newConversation": agent.newConversation()
                case "batchWasInterrupted": agent.batchWasInterrupted()
                default: agent.fastPathGrants.revokeAll()
                }
                let afterCount = agent.fastPathGrants.count
                let drawAfter = drawStore.count
                var dispatched = 0
                let dispatcher = agent.makeFastPathDispatcher { _ in
                    dispatched += 1
                    return true
                }
                let res = dispatcher.dispatch(
                    envelope: env,
                    grant: grant
                )
                return [
                    "ok": true,
                    "grants_before": beforeCount,
                    "grants_after": afterCount,
                    "draw_permits_after": drawAfter,
                    "dispatched": dispatched,
                    "result": res.summaryDictionary(),
                ]
            case "fastPathInstallLiveGates":
                guard let world = frontWorld, let click = clickGate else {
                    return ["ok": false, "error": "missing_front_world"]
                }
                let docs = DocumentGuard()
                let docHasTextRaw = command["docHasText"] as? [String: Any] ?? [:]
                var docHasText: [Int: Bool] = [:]
                for (k, v) in docHasTextRaw {
                    if let wid = Int(k), let b = v as? Bool { docHasText[wid] = b }
                }
                docs.windows = { [weak world] in Set((world?.windows ?? []).map(\.windowID)) }
                docs.pidForWindow = { [weak world] wid in
                    world?.windows.first(where: { $0.windowID == wid }).map { Int($0.pid) }
                }
                docs.isDocument = { [weak world, weak agent] args in
                    if let bundle = args["bundle_id"] as? String {
                        return agent?.speakingGate.isDocumentTarget(["bundle_id": bundle]) ?? false
                    }
                    if let pid = (args["pid"] as? NSNumber)?.int32Value,
                       let bundle = world?.gate.bundleID(forPid: pid) {
                        return agent?.speakingGate.isDocumentTarget(["bundle_id": bundle]) ?? false
                    }
                    return agent?.speakingGate.isDocumentTarget(args) ?? false
                }
                docs.hasText = { _, wid in
                    liveDocProbeCount += 1
                    return docHasText[wid]
                }
                docs.beginRun()
                liveDocGate = docs
                liveDocProbeCount = 0
                agent.gates = [agent.speakingGate, docs, world.gate, click]
                return ["ok": true]
            case "fastPathObserve":
                let tool = command["tool"] as? String ?? "get_window_state"
                let input = command["input"] as? [String: Any] ?? [:]
                let response = command["response"] as? [String: Any]
                agent.speakingGate.observe(tool: tool, input: input, response: response)
                liveDocGate?.observe(tool: tool, input: input, response: response)
                frontWorld?.gate.postToolUse(
                    tool: tool, toolUseID: nil, input: input, response: response, completion: {}
                )
                clickGate?.postToolUse(
                    tool: tool, toolUseID: nil, input: input, response: response, completion: {}
                )
                return ["ok": true]
            case "fastPathLiveDispatch":
                guard let raw = command["raw"] as? String,
                      let env = try? CommandEnvelope.parse(Data(raw.utf8)) else {
                    return ["ok": false, "error": "invalid_envelope"]
                }
                agent.speechGeneration = Int(env.generation)
                let world = frontWorld
                let driverReturns = command["driverReturns"] as? Bool ?? true
                let issueGrantFlag = command["issueGrant"] as? Bool ?? false
                let now = ProcessInfo.processInfo.systemUptime
                let epoch = agent.fastPathGrants.stopEpoch
                func snapTarget(_ target: CommandTarget) -> CommandTarget {
                    if target.pid != nil && target.windowID != nil { return target }
                    if let tok = target.elementToken,
                       let mapped = world?.gate.snapshotTarget(for: tok) {
                        return CommandTarget(
                            kind: target.kind, pid: Int64(mapped.pid), windowID: Int64(mapped.windowID),
                            elementToken: target.elementToken, frameID: target.frameID,
                            bundleID: target.bundleID, tabID: target.tabID
                        )
                    }
                    return target
                }
                var grant: FastPathGrant?
                if issueGrantFlag {
                    let st = snapTarget(env.target)
                    let snap = world.flatMap { w in
                        FastPathWindowSnapshot.capture(for: st, windows: w.windows, frontmostPid: w.frontPid)
                    }
                    grant = agent.fastPathGrants.issue(
                        for: env, status: .typed, generation: Int64(agent.speechGeneration),
                        revision: env.revision, expectedStopEpoch: epoch,
                        stopped: false, windowSnapshot: snap, now: now, ttl: 5.0
                    )
                }
                var dispatched = 0
                var duringPanel: [String: Any] = [:]
                let dispatcher = agent.makeFastPathDispatcher(
                    revisionForTarget: { _ in env.revision },
                    dispatch: { _ in
                        dispatched += 1
                        duringPanel = panelShield?.snapshot() ?? [:]
                        duringPanel["clickActiveCount"] = clickGate?.activeCount ?? 0
                        duringPanel["clickIgnoringMouse"] = clickGate?.isIgnoringMouse ?? false
                        return driverReturns
                    }
                )
                let res = dispatcher.dispatch(envelope: env, grant: grant)
                var afterPanel = panelShield?.snapshot() ?? [:]
                afterPanel["clickActiveCount"] = clickGate?.activeCount ?? 0
                afterPanel["clickIgnoringMouse"] = clickGate?.isIgnoringMouse ?? false
                var docCheckResult = ""
                if command["verifyDocWarningIntact"] as? Bool == true, let docs = liveDocGate {
                    let args: [String: Any] = [
                        "pid": Int(env.target.pid ?? 0),
                        "window_id": Int(env.target.windowID ?? 0),
                        "text": "overwrite",
                    ]
                    docs.check(
                        tool: "type_text", arguments: args,
                        state: ActionState(stopped: false, toolUseID: "check-1", startedAt: now)
                    ) { decision in
                        switch decision {
                        case .deny(let reason): docCheckResult = "deny:\(reason)"
                        case .allow: docCheckResult = "allow"
                        default: docCheckResult = "other"
                        }
                    }
                }
                return [
                    "ok": true,
                    "grant_issued": grant != nil,
                    "dispatched": dispatched,
                    "result": res.summaryDictionary(),
                    "remaining_grants": agent.fastPathGrants.count,
                    "during_panel": duringPanel,
                    "after_panel": afterPanel,
                    "doc_probe_calls": liveDocProbeCount,
                    "doc_check_result": docCheckResult,
                ]
            case "fastPathVerifyResult":
                let jobID = command["job"] as? String ?? ""
                guard let result = verifyJobs[jobID] else {
                    return ["ok": true, "done": false, "dispatched_so_far": verifyDispatched[jobID] ?? 0]
                }
                verifyJobs.removeValue(forKey: jobID)
                verifyDispatched.removeValue(forKey: jobID)
                var out = result
                out["done"] = true
                return out
            case "fastPathVerifyExec":
                guard let dirPath = command["dir"] as? String,
                      let raw = command["raw"] as? String,
                      let env = try? CommandEnvelope.parse(Data(raw.utf8)) else {
                    return ["ok": false, "error": "invalid_input"]
                }
                agent.speechGeneration = Int(env.generation)
                let keyStore = fixtureReceiptKeyStore(command)
                let clockNs = fixtureMakeClock(command)
                let failSave = (command["failSave"] as? Bool) ?? false
                let failSaveOnCall = fixtureInt(command["failSaveOnCall"]) ?? 1
                let stopDuringSave = (command["stopDuringSave"] as? Bool) ?? false
                let pauseDuringSave = (command["pauseDuringSave"] as? Bool) ?? false
                let revokeDuringSave = (command["revokeDuringSave"] as? Bool) ?? false
                let hookOnCall = fixtureInt(command["hookOnCall"]) ?? 2
                let persistLock = NSLock()
                var persistCalls = 0
                let store: FastPathReceiptStore
                do {
                    store = try FastPathReceiptStore(
                        directoryURL: URL(fileURLWithPath: dirPath, isDirectory: true),
                        keyStore: keyStore,
                        monoNs: clockNs
                    )
                } catch {
                    return ["ok": false, "error": "store_init_failed", "detail": "\(error)"]
                }
                store.beforePersist = {
                    persistLock.lock()
                    persistCalls += 1
                    let count = persistCalls
                    persistLock.unlock()
                    if failSave && count == failSaveOnCall {
                        throw FastPathReceiptError.storageError("injected_save_failure")
                    }
                    if count == hookOnCall && (stopDuringSave || pauseDuringSave || revokeDuringSave) {
                        DispatchQueue.main.sync {
                            if stopDuringSave { agent.stop() }
                            if pauseDuringSave { agent.pause() }
                            if revokeDuringSave { agent.fastPathGrants.revokeAll() }
                        }
                    }
                }
                let world = frontWorld
                var grant: FastPathGrant?
                if (command["issueGrant"] as? Bool) == true {
                    let st: CommandTarget
                    if env.target.pid != nil && env.target.windowID != nil {
                        st = env.target
                    } else if let tok = env.target.elementToken,
                              let mapped = world?.gate.snapshotTarget(for: tok) {
                        st = CommandTarget(
                            kind: env.target.kind, pid: Int64(mapped.pid), windowID: Int64(mapped.windowID),
                            elementToken: env.target.elementToken, frameID: env.target.frameID,
                            bundleID: env.target.bundleID, tabID: env.target.tabID
                        )
                    } else {
                        st = env.target
                    }
                    let snap = world.flatMap { w in
                        FastPathWindowSnapshot.capture(for: st, windows: w.windows, frontmostPid: w.frontPid)
                    }
                    grant = agent.fastPathGrants.issue(
                        for: env, status: .typed, generation: Int64(agent.speechGeneration),
                        revision: env.revision, expectedStopEpoch: agent.fastPathGrants.stopEpoch,
                        stopped: false, windowSnapshot: snap,
                        now: ProcessInfo.processInfo.systemUptime, ttl: 5.0
                    )
                }
                var dispatched = 0
                let useBoolDispatcher = (command["useBoolDispatcher"] as? Bool) ?? false
                let driverOk = (command["driverOk"] as? Bool) ?? true
                let driverMode = command["driverMode"] as? String ?? "ack"
                let driverCode = command["driverCode"] as? String ?? ""
                let dispatcher: FastPathDispatcher
                if useBoolDispatcher {
                    dispatcher = agent.makeFastPathDispatcher(
                        revisionForTarget: { _ in env.revision },
                        dispatch: { _ in
                            dispatched += 1
                            return driverOk
                        }
                    )
                } else {
                    dispatcher = agent.makeFastPathOutcomeDispatcher(
                        revisionForTarget: { _ in env.revision },
                        dispatch: { _ in
                            dispatched += 1
                            return fixtureDriverOutcome(mode: driverMode, code: driverCode)
                        }
                    )
                }
                let checks = fixtureVerifyChecks(command["checks"])
                let readers = fixtureVerifyReaders(command["readers"])
                let actionID = command["actionID"] as? String ?? UUID().uuidString.lowercased()
                let waitNs = fixtureInt(command["waitNs"]).map { UInt64(max(0, $0)) } ?? FastPathVerifier.verifyWaitNs
                let pollDelaysMs = fixturePollDelays(command)
                let attemptOnce = (command["attemptOnce"] as? Bool) ?? true
                let jobID = UUID().uuidString.lowercased()
                FastPathExecutor.executeStep(
                    envelope: env,
                    dispatcher: dispatcher,
                    receiptStore: store,
                    checks: checks,
                    readers: readers,
                    grant: grant,
                    actionID: actionID,
                    runID: command["runID"] as? String,
                    isStopped: { agent.phase != .running },
                    isPaused: { agent.paused },
                    clockNs: clockNs,
                    waitNs: waitNs,
                    pollDelaysMs: pollDelaysMs,
                    attemptOnce: attemptOnce,
                    operatorReport: { notice in agent.reportUnresolvedOutcome(notice) }
                ) { outcome in
                    persistLock.lock()
                    let finalPersistCalls = persistCalls
                    persistLock.unlock()
                    verifyJobs[jobID] = [
                        "ok": true,
                        "outcome": outcome.summaryDictionary(),
                        "dispatched": dispatched,
                        "persist_calls": finalPersistCalls,
                        "key_available": store.keyAvailable,
                        "receipt_file": store.fileURL.path,
                        "receipt_raw": fixtureReceiptRaw(store),
                        "receipts": store.listReceipts().map(fixtureReceiptDict),
                        "operator_message": agent.message,
                        "operator_steps": agent.steps.map(\.text),
                        "remaining_grants": agent.fastPathGrants.count,
                    ]
                }
                return ["ok": true, "started": true, "job": jobID]
            case "fastPathVerifyBatch":
                guard let dirPath = command["dir"] as? String,
                      let raw = command["raw"] as? String,
                      let batchEnv = try? CommandEnvelope.parse(Data(raw.utf8)) else {
                    return ["ok": false, "error": "invalid_input"]
                }
                agent.speechGeneration = Int(batchEnv.generation)
                let keyStore = fixtureReceiptKeyStore(command)
                let clockNs = fixtureMakeClock(command)
                let store: FastPathReceiptStore
                do {
                    store = try FastPathReceiptStore(
                        directoryURL: URL(fileURLWithPath: dirPath, isDirectory: true),
                        keyStore: keyStore,
                        monoNs: clockNs
                    )
                } catch {
                    return ["ok": false, "error": "store_init_failed", "detail": "\(error)"]
                }
                let expandedSteps = batchEnv.expandedBatchSteps() ?? []
                if let seedSteps = command["seedSteps"] as? [[String: Any]] {
                    guard let batchID = store.batchID(for: batchEnv.idempotencyKey),
                          let runID = store.runID(for: batchEnv.request) else {
                        return ["ok": false, "error": "key_unavailable"]
                    }
                    for seed in seedSteps {
                        guard let idx = fixtureInt(seed["index"]), idx >= 0, idx < expandedSteps.count else { continue }
                        let stepEnv = expandedSteps[idx]
                        let seedID = seed["actionID"] as? String ?? "seed-\(idx)"
                        let seedState = seed["state"] as? String ?? "ISSUING"
                        let seedProtected = (seed["protected"] as? Bool) ?? false
                        guard let prep = try? store.begin(
                            envelope: stepEnv, actionID: seedID, runID: runID,
                            isProtected: seedProtected, batchID: batchID, stepIndex: idx
                        ) else {
                            return ["ok": false, "error": "seed_begin_failed", "step": idx]
                        }
                        if seedState == "PREPARED" { continue }
                        guard let issuing = try? store.advance(id: prep.id, expected: .prepared, to: .issuing) else {
                            return ["ok": false, "error": "seed_issuing_failed", "step": idx]
                        }
                        if seedState == "ACK" {
                            _ = try? store.advance(id: issuing.id, expected: .issuing, to: .ack,
                                                   evidence: ReceiptEvidence(reason: .acknowledged, code: "ack", outcome: .ack))
                        } else if seedState == "UNCERTAIN" {
                            _ = try? store.advance(id: issuing.id, expected: .issuing, to: .uncertain,
                                                   evidence: ReceiptEvidence(reason: .timeout, code: "timeout", effect: .possible, outcome: .uncertain))
                        } else if seedState == "BLOCKED" {
                            _ = try? store.advance(id: issuing.id, expected: .issuing, to: .blocked,
                                                   evidence: ReceiptEvidence(reason: .manualReconciliationRequired, code: "protected_action_uncertain", effect: .possible, outcome: .blocked))
                        } else if seedState == "VERIFIED" {
                            _ = try? store.advance(id: issuing.id, expected: .issuing, to: .verified,
                                                   evidence: ReceiptEvidence(evidenceRef: "ax:seed-\(idx)", readBack: true, reason: .verified, code: "ok", effect: .confirmed, outcome: .verified))
                        }
                    }
                }
                if (command["seedOnly"] as? Bool) == true {
                    return [
                        "ok": true,
                        "receipt_file": store.fileURL.path,
                        "receipt_raw": fixtureReceiptRaw(store),
                        "receipts": store.listReceipts().map(fixtureReceiptDict),
                    ]
                }
                var checksByStep: [Int: [VerificationCheck]] = [:]
                if let rawChecksMap = command["checksByStep"] as? [String: Any] {
                    for (k, v) in rawChecksMap {
                        if let idx = Int(k) { checksByStep[idx] = fixtureVerifyChecks(v) }
                    }
                }
                var stepGrants: [Int: FastPathGrant] = [:]
                if let grantIndices = command["grantSteps"] as? [Any], let world = frontWorld {
                    for rawIdx in grantIndices {
                        guard let idx = fixtureInt(rawIdx), idx >= 0, idx < expandedSteps.count else { continue }
                        let stepEnv = expandedSteps[idx]
                        let snap = FastPathWindowSnapshot.capture(for: stepEnv.target, windows: world.windows, frontmostPid: world.frontPid)
                        stepGrants[idx] = agent.fastPathGrants.issue(
                            for: stepEnv, status: .typed, generation: Int64(agent.speechGeneration),
                            revision: stepEnv.revision, expectedStopEpoch: agent.fastPathGrants.stopEpoch,
                            stopped: false, windowSnapshot: snap,
                            now: ProcessInfo.processInfo.systemUptime, ttl: 5.0
                        )
                    }
                }
                let driverMode = command["driverMode"] as? String ?? "ack"
                let driverCode = command["driverCode"] as? String ?? ""
                var dispatchedKeys: [String] = []
                let jobID = UUID().uuidString.lowercased()
                verifyDispatched[jobID] = 0
                let dispatcher = agent.makeFastPathOutcomeDispatcher(
                    revisionForTarget: { _ in batchEnv.revision },
                    dispatch: { env in
                        dispatchedKeys.append(env.idempotencyKey)
                        verifyDispatched[jobID] = dispatchedKeys.count
                        return fixtureDriverOutcome(mode: driverMode, code: driverCode)
                    }
                )
                let readers = fixtureVerifyReaders(command["readers"])
                let waitNs = fixtureInt(command["waitNs"]).map { UInt64(max(0, $0)) } ?? FastPathVerifier.verifyWaitNs
                let pollDelaysMs = fixturePollDelays(command)
                let attemptOnce = (command["attemptOnce"] as? Bool) ?? true
                FastPathExecutor.executeBatch(
                    batchEnvelope: batchEnv,
                    dispatcher: dispatcher,
                    receiptStore: store,
                    checksByStep: checksByStep,
                    readers: readers,
                    stepGrants: stepGrants,
                    isStopped: { agent.phase != .running },
                    isPaused: { agent.paused },
                    clockNs: clockNs,
                    waitNs: waitNs,
                    pollDelaysMs: pollDelaysMs,
                    attemptOnce: attemptOnce,
                    operatorReport: { notice in agent.reportUnresolvedOutcome(notice) }
                ) { batchResult in
                    let noticeObj: Any
                    if let n = batchResult.notice {
                        noticeObj = [
                            "code": n.code,
                            "plain_message": n.plainMessage,
                            "is_protected": n.isProtected,
                            "step_index": n.stepIndex.map { $0 as Any } ?? NSNull(),
                        ] as [String: Any]
                    } else {
                        noticeObj = NSNull()
                    }
                    verifyJobs[jobID] = [
                        "ok": true,
                        "batch_id": batchResult.batchID,
                        "verified_prefix": batchResult.verifiedPrefix,
                        "stopped_at_step": batchResult.stoppedAtStep.map { $0 as Any } ?? NSNull(),
                        "outcomes": batchResult.outcomes.map { $0.summaryDictionary() },
                        "notice": noticeObj,
                        "dispatched_keys": dispatchedKeys,
                        "dispatched": dispatchedKeys.count,
                        "receipt_file": store.fileURL.path,
                        "receipt_raw": fixtureReceiptRaw(store),
                        "receipts": store.listReceipts().map(fixtureReceiptDict),
                        "operator_message": agent.message,
                        "operator_steps": agent.steps.map(\.text),
                    ]
                }
                return ["ok": true, "started": true, "job": jobID]
            case "fastPathVerifyRecover":
                guard let dirPath = command["dir"] as? String else {
                    return ["ok": false, "error": "invalid_input"]
                }
                let keyStore = fixtureReceiptKeyStore(command)
                let clockNs = fixtureMakeClock(command)
                let store: FastPathReceiptStore
                do {
                    store = try FastPathReceiptStore(
                        directoryURL: URL(fileURLWithPath: dirPath, isDirectory: true),
                        keyStore: keyStore,
                        monoNs: clockNs
                    )
                } catch {
                    return ["ok": false, "error": "store_init_failed", "detail": "\(error)"]
                }
                var checksByReceipt: [String: [VerificationCheck]] = [:]
                if let rawMap = command["checksByReceipt"] as? [String: Any] {
                    for (rid, list) in rawMap { checksByReceipt[rid] = fixtureVerifyChecks(list) }
                }
                let readers = fixtureVerifyReaders(command["readers"])
                let operatorReview = (command["operatorReview"] as? Bool) ?? false
                do {
                    let rec = try FastPathRecovery.recover(
                        store: store,
                        runID: command["runID"] as? String,
                        checksByReceipt: checksByReceipt,
                        readers: readers,
                        clockNs: clockNs,
                        isStopped: { agent.phase != .running },
                        operatorReview: operatorReview,
                        operatorReport: { notice in agent.reportUnresolvedOutcome(notice) }
                    )
                    return [
                        "ok": true,
                        "abandoned": rec.abandoned,
                        "resolved": rec.resolved.map { $0.summaryDictionary() },
                        "issues": rec.issues.map { $0.summaryDictionary() },
                        "notices": rec.notices.map { ["code": $0.code, "plain_message": $0.plainMessage, "is_protected": $0.isProtected] as [String: Any] },
                        "skipped_due_to_stop": rec.skippedDueToStop,
                        "receipt_raw": fixtureReceiptRaw(store),
                        "receipts": store.listReceipts().map(fixtureReceiptDict),
                        "operator_message": agent.message,
                        "operator_steps": agent.steps.map(\.text),
                    ]
                } catch {
                    return ["ok": false, "error": "recover_failed", "detail": "\(error)"]
                }
            case "fastPathVerifyCorruptTail":
                guard let dirPath = command["dir"] as? String,
                      let rawEnv = command["raw"] as? String,
                      let env = try? CommandEnvelope.parse(Data(rawEnv.utf8)) else {
                    return ["ok": false, "error": "invalid_input"]
                }
                let keyStore = fixtureReceiptKeyStore(command)
                let clockNs = fixtureMakeClock(command)
                let dirURL = URL(fileURLWithPath: dirPath, isDirectory: true)
                do {
                    let s1 = try FastPathReceiptStore(directoryURL: dirURL, keyStore: keyStore, monoNs: clockNs)
                    let r1 = try s1.begin(envelope: env, actionID: "tail-1", isProtected: false)
                    _ = try s1.advance(id: r1.id, expected: .prepared, to: .failed,
                                       evidence: ReceiptEvidence(reason: .preDispatchFailure, code: "ok", effect: ReceiptEffect.none, outcome: .failed))
                    // Simulate crash mid-write by appending a partial JSON line without LF.
                    let partial = Data("{\"id\":\"torn-half".utf8)
                    let handle = try FileHandle(forWritingTo: s1.fileURL)
                    handle.seekToEndOfFile()
                    handle.write(partial)
                    try handle.close()
                    // Reload truncates the partial fragment; append a second complete record; reload again.
                    let s2 = try FastPathReceiptStore(directoryURL: dirURL, keyStore: keyStore, monoNs: clockNs)
                    let rawEnv2 = command["raw2"] as? String ?? rawEnv
                    let env2 = try CommandEnvelope.parse(Data(rawEnv2.utf8))
                    let r2 = try s2.begin(envelope: env2, actionID: "tail-2", isProtected: false)
                    _ = try s2.advance(id: r2.id, expected: .prepared, to: .failed,
                                       evidence: ReceiptEvidence(reason: .preDispatchFailure, code: "ok", effect: ReceiptEffect.none, outcome: .failed))
                    let s3 = try FastPathReceiptStore(directoryURL: dirURL, keyStore: keyStore, monoNs: clockNs)
                    return [
                        "ok": true,
                        "receipt_raw": fixtureReceiptRaw(s3),
                        "receipt_ids": s3.listReceipts().map(\.id),
                    ]
                } catch {
                    return ["ok": false, "error": "corrupt_tail_failed", "detail": "\(error)"]
                }
            case "instantInstall":
                let warm = (command["driverWarm"] as? Bool) ?? true
                let driver = FakeInstantDriver(warm: warm)
                driver.autoReplyMode = command["autoReplyMode"] as? String
                driver.autoReplyCode = command["autoReplyCode"] as? String ?? ""
                if let rawScale = command["frameScale"] {
                    driver.frameScale = rawScale is NSNull ? nil : (rawScale as? NSNumber)?.doubleValue
                }
                if let stateMode = command["stateReplyMode"] as? String {
                    driver.stateReplyMode = stateMode
                }
                let signalNotifications: Set<String>? = (command["signalNotifications"] as? [String]).map { Set($0) }
                let reader = FakeInstantStateReader(
                    scrollValues: fixtureOptionalDoubles(command["scrollValues"]),
                    tabStates: fixtureOptionalTabs(command["tabStates"]),
                    baselineSleepMs: fixtureInt(command["baselineSleepMs"]) ?? 0,
                    verifySleepMs: fixtureInt(command["verifySleepMs"]) ?? 0,
                    customSignalNotifications: signalNotifications
                )
                instantDriver = driver
                instantReader = reader
                if (command["installSignalSource"] as? Bool) == true {
                    let src = FakeChangeSignalSource()
                    instantSignalSource = src
                    agent.changeSignalSource = src
                } else {
                    instantSignalSource = nil
                    agent.changeSignalSource = nil
                }
                agent.instantToolDispatcher = driver
                agent.instantStateReader = reader
                if let apps = command["installedApps"] as? [String] {
                    agent.instantInstalledAppsOverride = apps
                } else {
                    agent.instantInstalledAppsOverride = []
                }
                if let waitNs = fixtureInt(command["waitNs"]) {
                    agent.instantVerifyWaitNs = UInt64(max(0, waitNs))
                }
                if command["pollDelaysMs"] != nil {
                    agent.instantVerifyPollDelaysMs = fixturePollDelays(command)
                }
                if let once = command["attemptOnce"] as? Bool {
                    agent.instantVerifyAttemptOnce = once
                }
                if let kb = command["panelKeyboard"] as? [String: Any] {
                    let fakeKB = FakePanelKeyboard(
                        hasKeyboard: (kb["hasKeyboard"] as? Bool) ?? false,
                        lastKey: (kb["lastKey"] as? NSNumber)?.doubleValue,
                        releaseOnHandBack: (kb["releaseOnHandBack"] as? Bool) ?? true
                    )
                    instantPanelKB = fakeKB
                    agent.panelKeyboard = fakeKB
                } else {
                    instantPanelKB = nil
                    agent.panelKeyboard = nil
                }
                if let dirPath = command["receiptDir"] as? String {
                    let keyStore = fixtureReceiptKeyStore(command)
                    let dirURL = URL(fileURLWithPath: dirPath, isDirectory: true)
                    instantLock.lock()
                    instantStoreRef = nil
                    instantFactoryCalls = 0
                    instantFactoryOffMain = true
                    instantLock.unlock()
                    let failFactory = (command["failReceiptFactory"] as? Bool) ?? false
                    agent.instantReceiptStoreFactory = {
                        let onMain = Thread.isMainThread
                        instantLock.lock()
                        instantFactoryCalls += 1
                        if onMain { instantFactoryOffMain = false }
                        instantLock.unlock()
                        if failFactory {
                            throw FastPathReceiptError.storageError("injected_failure")
                        }
                        let created = try FastPathReceiptStore(directoryURL: dirURL, keyStore: keyStore)
                        instantLock.lock()
                        instantStoreRef = created
                        instantLock.unlock()
                        return created
                    }
                }
                return ["ok": true]
            case "instantSetReader":
                let scrollArg = command["scrollValues"] != nil ? fixtureOptionalDoubles(command["scrollValues"]) : nil
                let tabArg = command["tabStates"] != nil ? fixtureOptionalTabs(command["tabStates"]) : nil
                instantReader?.update(scrollValues: scrollArg, tabStates: tabArg)
                return ["ok": true]
            case "instantDriverComplete":
                let mode = command["mode"] as? String ?? "ack"
                let code = command["code"] as? String ?? ""
                let ok = instantDriver?.completeNext(mode: mode, code: code) ?? false
                return ["ok": ok, "pending": instantDriver?.pendingCount ?? 0]
            case "instantState":
                instantLock.lock()
                let store = instantStoreRef
                let fCalls = instantFactoryCalls
                let fOffMain = instantFactoryOffMain
                instantLock.unlock()
                return [
                    "phase": "\(agent.phase)",
                    "message": agent.message,
                    "steps": agent.steps.map(\.text),
                    "driver_calls": instantDriver?.calls ?? [],
                    "driver_state_calls": instantDriver?.stateCalls ?? [],
                    "driver_pending": instantDriver?.pendingCount ?? 0,
                    "warm_calls": instantDriver?.warmCalls ?? 0,
                    "reader_baseline_started": instantReader?.baselineStarted ?? false,
                    "reader_read_calls": instantReader?.readCalls ?? 0,
                    "factory_calls": fCalls,
                    "factory_off_main": fOffMain,
                    "receipts": (store?.listReceipts() ?? []).map(fixtureReceiptDict),
                    "panel_hand_backs": instantPanelKB?.handBacks ?? 0,
                    "panel_has_keyboard": instantPanelKB?.hasKeyboard ?? false,
                    "panel_pointer_active": panelShield?.pointerActionActive ?? false,
                    "signal_source": instantSignalSource?.snapshot() ?? NSNull(),
                ]
            case "instantSeedReceipt":
                guard let dirPath = command["dir"] as? String,
                      let raw = command["raw"] as? String,
                      let env = try? CommandEnvelope.parse(Data(raw.utf8)) else {
                    return ["ok": false, "error": "invalid_input"]
                }
                let keyStore = fixtureReceiptKeyStore(command)
                let dirURL = URL(fileURLWithPath: dirPath, isDirectory: true)
                let targetState = command["state"] as? String ?? "ISSUING"
                do {
                    let store = try FastPathReceiptStore(directoryURL: dirURL, keyStore: keyStore)
                    let rec = try store.begin(envelope: env, actionID: command["actionID"] as? String ?? UUID().uuidString.lowercased(), isProtected: false)
                    if targetState == "ISSUING" || targetState == "ACK" || targetState == "BLOCKED" {
                        _ = try store.advance(id: rec.id, expected: .prepared, to: .issuing)
                    }
                    if targetState == "ACK" || targetState == "BLOCKED" {
                        _ = try store.advance(id: rec.id, expected: .issuing, to: .ack,
                                              evidence: ReceiptEvidence(reason: .acknowledged, code: "ack", outcome: .ack))
                    }
                    if targetState == "BLOCKED" {
                        _ = try store.advance(id: rec.id, expected: .ack, to: .blocked,
                                              evidence: ReceiptEvidence(reason: .manualReconciliationRequired, code: "unchanged", effect: .possible, outcome: .blocked))
                    }
                    return ["ok": true, "id": rec.id]
                } catch {
                    return ["ok": false, "error": "\(error)"]
                }
            case "instantRecover":
                instantRecoveryDone = false
                instantRecoveryNotices = []
                agent.recoverInstantReceipts { notices in
                    instantRecoveryNotices = notices.map { n in
                        [
                            "code": n.code,
                            "receipt_id": n.receiptID ?? NSNull(),
                            "plain_message": n.plainMessage,
                        ]
                    }
                    instantRecoveryDone = true
                }
                return ["ok": true]
            case "instantRecoveryState":
                instantLock.lock()
                let store = instantStoreRef
                instantLock.unlock()
                return [
                    "done": instantRecoveryDone,
                    "notices": instantRecoveryNotices,
                    "steps": agent.steps.map(\.text),
                    "message": agent.message,
                    "receipts": (store?.listReceipts() ?? []).map(fixtureReceiptDict),
                ]
            case "instantTypedOpenCheck":
                LiveRequestDriver.enableTypedOpen = true
                let apps = command["installedApps"] as? [String] ?? ["Notes"]
                let tempDriver = LiveRequestDriver(agent: agent, installedApps: apps)
                let text = command["text"] as? String ?? ""
                return ["matched": tempDriver.typedOpenApp(text) ?? NSNull()]
            case "instantClassifyShortcut":
                let bundle = command["bundleID"] as? String ?? "com.example.App"
                let keys = (command["keys"] as? [String]) ?? ["ctrl", "tab"]
                let envJSON: JSONValue = .object([
                    "v": .int(1), "request": .string("instant-classify"), "branch": .string("instant"),
                    "generation": .int(1), "revision": .int(1),
                    "target": .object([
                        "kind": .string("browser"), "pid": .int(100), "window_id": .int(101),
                        "element_token": .null, "frame_id": .null, "bundle_id": .string(bundle), "tab_id": .null,
                    ]),
                    "verb": .string("hotkey"),
                    "args": .object(["keys": .array(keys.map { .string($0) })]),
                    "expected_change": .null, "deadline_ms": .int(5000),
                    "idempotency_key": .string("instant:classify"),
                ])
                guard let env = try? CommandEnvelope.validate(json: envJSON) else {
                    return ["ok": false, "error": "invalid_envelope"]
                }
                let ev = FastPathTargetEvidence(bundleID: bundle)
                let cls = FastPathClassifier.classify(envelope: env, status: .typed, targetEvidence: ev)
                return ["ok": true, "result": cls.summaryDictionary()]
            case "instantClassifyScroll":
                let branch = command["branch"] as? String ?? "instant"
                var args: [String: JSONValue] = [
                    "direction": .string("down"),
                    "amount": .int(3),
                    "by": .string("line"),
                ]
                if let x = (command["x"] as? NSNumber)?.doubleValue,
                   let y = (command["y"] as? NSNumber)?.doubleValue {
                    args["x"] = .double(x)
                    args["y"] = .double(y)
                }
                let envJSON: JSONValue = .object([
                    "v": .int(1), "request": .string("instant-scroll-check"), "branch": .string(branch),
                    "generation": .int(1), "revision": .int(1),
                    "target": .object([
                        "kind": .string("window"), "pid": .int(100), "window_id": .int(101),
                        "element_token": .null, "frame_id": .null, "bundle_id": .string("com.apple.Safari"), "tab_id": .null,
                    ]),
                    "verb": .string("scroll"),
                    "args": .object(args),
                    "expected_change": .null, "deadline_ms": .int(5000),
                    "idempotency_key": .string("instant:scroll-check"),
                ])
                guard let env = try? CommandEnvelope.validate(json: envJSON) else {
                    return ["ok": false, "error": "invalid_envelope"]
                }
                let ev = FastPathTargetEvidence(bundleID: "com.apple.Safari")
                let cls = FastPathClassifier.classify(envelope: env, status: .typed, targetEvidence: ev)
                let target = InstantWindowTarget(
                    pid: 100, windowID: 101, bundleID: "com.apple.Safari",
                    bounds: CGRect(x: 0, y: 0, width: 800, height: 600)
                )
                let builderUntargetedNil = InstantCommandBuilder.build(
                    intent: .scroll(direction: "down", amount: 3, by: "line"),
                    target: target, actionID: "test", generation: 1, revision: 1, scrollPoint: nil
                ) == nil
                return [
                    "ok": true,
                    "result": cls.summaryDictionary(),
                    "builder_untargeted_nil": builderUntargetedNil,
                ]
            case "instantReaderDecision":
                let target = InstantWindowTarget(
                    pid: 100, windowID: 101, bundleID: "com.apple.Safari",
                    bounds: CGRect(x: 0, y: 0, width: 800, height: 600)
                )
                func evalScroll(direction: String, before: Double?, after: Double?) -> [String: Any] {
                    var values: [Double?] = [before, after]
                    let reader = InstantAccessibilityReader(
                        readScrollPosition: { _ in
                            guard !values.isEmpty else { return nil }
                            return values.removeFirst()
                        },
                        clockNs: { 100 }
                    )
                    let intent: InstantIntent = .scroll(direction: direction, amount: 3, by: "line")
                    switch reader.readBaseline(for: intent, target: target) {
                    case .alreadyAtEnd(let dir):
                        return ["baseline": "alreadyAtEnd", "direction": dir]
                    case .unavailable(let code):
                        return ["baseline": "unavailable", "code": code]
                    case .ready(let baseline):
                        let (check, stateReader) = reader.makeVerificationCheck(for: intent, target: target, baseline: baseline)
                        let verdict = stateReader.read(check: check, notBeforeNs: 0, deadlineNs: 1000)
                        return [
                            "baseline": "ready",
                            "state": verdict.map { "\($0.state)" } ?? "nil",
                            "proven_absent": verdict?.provenAbsent ?? false,
                            "evidence_ref": verdict?.evidenceRef ?? NSNull(),
                        ]
                    }
                }
                func evalTab(delta: Int, before: (Int, Int)?, after: (Int, Int)?) -> [String: Any] {
                    var values: [(index: Int, count: Int)?] = [before, after]
                    let reader = InstantAccessibilityReader(
                        readTabState: { _ in
                            guard !values.isEmpty else { return nil }
                            return values.removeFirst()
                        },
                        clockNs: { 100 }
                    )
                    let intent: InstantIntent = .switchTab(delta: delta)
                    switch reader.readBaseline(for: intent, target: target) {
                    case .alreadyAtEnd(let dir):
                        return ["baseline": "alreadyAtEnd", "direction": dir]
                    case .unavailable(let code):
                        return ["baseline": "unavailable", "code": code]
                    case .ready(let baseline):
                        let (check, stateReader) = reader.makeVerificationCheck(for: intent, target: target, baseline: baseline)
                        let verdict = stateReader.read(check: check, notBeforeNs: 0, deadlineNs: 1000)
                        return [
                            "baseline": "ready",
                            "state": verdict.map { "\($0.state)" } ?? "nil",
                            "proven_absent": verdict?.provenAbsent ?? false,
                            "evidence_ref": verdict?.evidenceRef ?? NSNull(),
                        ]
                    }
                }
                return [
                    "ok": true,
                    "scroll_small_move_down": evalScroll(direction: "down", before: 0.2, after: 0.2 + 1e-6),
                    "scroll_small_move_up": evalScroll(direction: "up", before: 0.2, after: 0.2 - 1e-6),
                    "scroll_at_top": evalScroll(direction: "up", before: 1e-6, after: 1e-6),
                    "scroll_at_bottom": evalScroll(direction: "down", before: 1.0 - 1e-6, after: 1.0),
                    "scroll_0999_not_bottom": evalScroll(direction: "down", before: 0.999, after: 0.9995),
                    "scroll_same_pos": evalScroll(direction: "down", before: 0.2, after: 0.2),
                    "tab_expected_next": evalTab(delta: 1, before: (0, 3), after: (1, 3)),
                    "tab_unexpected_index": evalTab(delta: 1, before: (0, 3), after: (2, 3)),
                    "tab_changed_count": evalTab(delta: 1, before: (0, 3), after: (1, 4)),
                    "tab_unchanged": evalTab(delta: 1, before: (0, 3), after: (0, 3)),
                    "scroll_point_scale2": {
                        guard let pt = InstantCommandBuilder.scrollTargetPoint(
                            areaFrame: CGRect(x: 100, y: 100, width: 600, height: 400),
                            windowBounds: CGRect(x: 100, y: 50, width: 800, height: 600),
                            frameScale: 2.0
                        ) else { return NSNull() }
                        return ["x": Double(pt.x), "y": Double(pt.y)]
                    }(),
                    "scroll_point_bad_scale": InstantCommandBuilder.scrollTargetPoint(
                        areaFrame: CGRect(x: 0, y: 0, width: 800, height: 600),
                        windowBounds: CGRect(x: 0, y: 0, width: 800, height: 600),
                        frameScale: 0.0
                    ) == nil,
                ]
            case "instantOwnerKeyEvent":
                agent.ownerStartedTyping()
                return ["ok": true]
            case "instantDriverSetWarm":
                instantDriver?.isReadyForInstantCall = (command["warm"] as? Bool) ?? false
                return ["ok": true]
            case "groundingInstall":
                let warm = (command["warm"] as? Bool) ?? true
                let epoch = fixtureInt(command["epoch"]) ?? 1
                let drv = FakeGroundingDriver(warm: warm, epoch: epoch)
                if let rawReplies = command["replies"] as? [[String: Any]] {
                    drv.queuedReplies = rawReplies.map(fixtureDriverReply)
                }
                drv.bumpEpochAfterReplyIndex = fixtureInt(command["bumpEpochAfterReplyIndex"])
                drv.bumpEpochOnCallIndex = fixtureInt(command["bumpEpochOnCallIndex"])
                groundingDriver = drv
                agent.groundingToolDispatcher = drv
                groundingProcessStarts = [:]
                if let starts = command["processStarts"] as? [String: Any] {
                    for (k, v) in starts {
                        if let p = Int32(k), let ns = fixtureInt(v) {
                            groundingProcessStarts[p] = ns
                        }
                    }
                }
                agent.groundingProcessStartNs = { pid in
                    groundingProcessStarts[pid] ?? 0
                }
                if let rawIdentities = command["appIdentities"] as? [String: [String: Any]] {
                    groundingAppIdentities = [:]
                    for (k, v) in rawIdentities {
                        if let p = Int32(k) {
                            groundingAppIdentities[p] = PromptAgent.GroundingAppIdentity(
                                name: (v["name"] as? String) ?? "",
                                bundleID: (v["bundleID"] as? String) ?? "",
                                bundlePath: (v["bundlePath"] as? String) ?? ""
                            )
                        }
                    }
                    agent.groundingAppIdentity = { pid in
                        groundingAppIdentities[pid]
                    }
                } else {
                    groundingAppIdentities = [:]
                    agent.groundingAppIdentity = { pid in
                        guard let app = frontWorld?.runningApps.first(where: { $0.pid == pid }),
                              let bundle = app.bundleID, !bundle.isEmpty else {
                            return nil
                        }
                        return PromptAgent.GroundingAppIdentity(
                            name: app.name,
                            bundleID: bundle,
                            bundlePath: "/Applications/\(app.name).app"
                        )
                    }
                }
                groundingLastResult = nil
                groundingDone = false
                return ["ok": true, "epoch": drv.connectionEpoch]
            case "groundingSetProcessStart":
                if let p = fixtureInt(command["pid"]), let ns = fixtureInt(command["startNs"]) {
                    groundingProcessStarts[pid_t(p)] = ns
                }
                return ["ok": true]
            case "groundingRestartDriver":
                groundingDriver?.restart()
                return ["ok": true, "epoch": groundingDriver?.connectionEpoch ?? 0]
            case "groundingQueueReplies":
                if let rawReplies = command["replies"] as? [[String: Any]] {
                    groundingDriver?.queuedReplies.append(contentsOf: rawReplies.map(fixtureDriverReply))
                }
                return ["ok": true]
            case "groundingRun":
                guard let reqRaw = command["request"] as? [String: Any] else {
                    return ["ok": false, "error": "missing request"]
                }
                let req = fixtureGroundingRequest(from: reqRaw)
                let pid = pid_t(fixtureInt(command["pid"]) ?? 100)
                let wid = fixtureInt(command["windowID"]) ?? 101
                let actionMayHaveBeenSent = (command["actionMayHaveBeenSent"] as? Bool) ?? false
                groundingLastResult = nil
                groundingDone = false
                agent.groundControl(
                    req,
                    pid: pid,
                    windowID: wid,
                    actionMayHaveBeenSent: actionMayHaveBeenSent
                ) { result in
                    groundingLastResult = fixtureGroundingSummary(
                        result,
                        handleStore: &groundingHandles,
                        evidenceStore: &groundingEvidences
                    )
                    groundingDone = true
                }
                return ["ok": true]
            case "groundingPoll":
                return [
                    "ok": true,
                    "done": groundingDone,
                    "result": groundingLastResult ?? NSNull(),
                    "state_calls": groundingDriver?.stateCalls ?? [],
                    "dispatched_calls": groundingDriver?.dispatchedCalls ?? [],
                    "warm_calls": groundingDriver?.warmCalls ?? 0,
                    "epoch": groundingDriver?.connectionEpoch ?? 0,
                ]
            case "groundingResolvePure":
                guard let reqRaw = command["request"] as? [String: Any],
                      let replyRaw = command["reply"] as? [String: Any] else {
                    return ["ok": false, "error": "missing request or reply"]
                }
                let req = fixtureGroundingRequest(from: reqRaw)
                let pid = pid_t(fixtureInt(command["pid"]) ?? 100)
                let wid = fixtureInt(command["windowID"]) ?? 101
                let bundleID = (command["bundleID"] as? String) ?? "com.apple.TextEdit"
                let startNs = fixtureInt(command["processStartNs"]) ?? 1000
                let epoch = fixtureInt(command["sessionEpoch"]) ?? 1
                let rev = UInt64(fixtureInt(command["revision"]) ?? 1)
                let query = command["query"] as? String
                let obs = GroundingTreeParser.parse(
                    reply: fixtureDriverReply(from: replyRaw),
                    pid: pid,
                    windowID: wid,
                    bundleID: bundleID,
                    processStartNs: startNs,
                    sessionEpoch: epoch,
                    revision: rev,
                    query: query
                )
                let res = ControlGroundingResolver.resolve(request: req, observation: obs)
                let cov = obs.coverage
                return [
                    "ok": true,
                    "result": fixtureGroundingSummary(
                        res,
                        handleStore: &groundingHandles,
                        evidenceStore: &groundingEvidences
                    ),
                    "coverage": [
                        "tier": cov.tier.rawValue,
                        "element_count": cov.elementCount,
                        "labeled_count": cov.labeledCount,
                        "non_container_count": cov.nonContainerCount,
                        "interactive_count": cov.interactiveCount,
                        "truncated": cov.isTruncated,
                        "score": cov.score,
                        "reason_code": cov.reasonCode,
                        "opaque_region_fraction": cov.opaqueRegionFraction,
                    ],
                    "tab_ids": obs.tabs.map(\.tabID),
                    "element_count": obs.elements.count,
                ]
            case "groundingValidateHandle":
                guard let key = command["handleKey"] as? String,
                      let handle = groundingHandles[key] else {
                    return ["ok": false, "error": "missing handle"]
                }
                let staleCode: String?
                if let obsReply = command["observationReply"] as? [String: Any] {
                    let obs = GroundingTreeParser.parse(
                        reply: fixtureDriverReply(from: obsReply),
                        pid: pid_t(fixtureInt(command["pid"]) ?? Int(handle.pid)),
                        windowID: fixtureInt(command["windowID"]) ?? handle.windowID,
                        bundleID: (command["bundleID"] as? String) ?? handle.bundleID,
                        processStartNs: fixtureInt(command["processStartNs"]) ?? handle.processStartNs,
                        sessionEpoch: fixtureInt(command["sessionEpoch"]) ?? handle.sessionEpoch,
                        revision: UInt64(fixtureInt(command["revision"]) ?? Int(handle.observationRevision))
                    )
                    staleCode = ControlGroundingValidator.validate(
                        handle: handle,
                        against: obs,
                        expectedLabel: command["expectedLabel"] as? String
                    )
                } else {
                    let ctx = GroundingHandleContext(
                        sessionEpoch: fixtureInt(command["sessionEpoch"]) ?? handle.sessionEpoch,
                        pid: pid_t(fixtureInt(command["pid"]) ?? Int(handle.pid)),
                        processStartNs: fixtureInt(command["processStartNs"]) ?? handle.processStartNs,
                        windowID: fixtureInt(command["windowID"]) ?? handle.windowID,
                        bundleID: (command["bundleID"] as? String) ?? handle.bundleID,
                        latestSnapshotID: command["latestSnapshotID"] as? String,
                        latestObservationRevision: fixtureInt(command["latestObservationRevision"]).map(UInt64.init),
                        presentTokens: (command["presentTokens"] as? [String]).map(Set.init),
                        elementRoleAtIndex: command["elementRoleAtIndex"] as? String,
                        elementLabelAtIndex: command["elementLabelAtIndex"] as? String,
                        expectedLabel: command["expectedLabel"] as? String,
                        activeTabID: command["activeTabID"] as? String
                    )
                    staleCode = ControlGroundingValidator.validate(handle: handle, against: ctx)
                }
                return [
                    "ok": true,
                    "valid": staleCode == nil,
                    "stale_code": staleCode ?? NSNull(),
                ]
            case "groundingRecordResolvedCheck":
                guard let key = command["handleKey"] as? String,
                      let handle = groundingHandles[key],
                      let evidence = groundingEvidences[key] else {
                    return ["ok": false, "error": "missing handle"]
                }
                let freshStore = GroundingEvidenceStore()
                let withoutObs = freshStore.recordResolved(handle: handle, evidence: evidence)
                freshStore.recordObservation(
                    snapshotID: handle.snapshotID,
                    revision: handle.observationRevision,
                    sessionEpoch: handle.sessionEpoch + 1,
                    pid: handle.pid,
                    windowID: handle.windowID
                )
                let wrongEpoch = freshStore.recordResolved(handle: handle, evidence: evidence)
                freshStore.recordObservation(
                    snapshotID: handle.snapshotID,
                    revision: handle.observationRevision,
                    sessionEpoch: handle.sessionEpoch,
                    pid: handle.pid,
                    windowID: handle.windowID
                )
                let withMatchingObs = freshStore.recordResolved(handle: handle, evidence: evidence)
                return [
                    "ok": true,
                    "without_obs": withoutObs,
                    "wrong_epoch": wrongEpoch,
                    "with_matching_obs": withMatchingObs,
                ]
            case "groundingIssueGrant":
                guard let key = command["handleKey"] as? String,
                      let handle = groundingHandles[key] else {
                    return ["ok": false, "error": "missing handle"]
                }
                let gen = Int64(agent.speechGeneration)
                let rev: Int64 = 0
                guard let envelope = ControlGroundingEnvelopeBuilder.clickEnvelope(
                    from: handle,
                    requestID: "ground-req-1",
                    generation: gen,
                    revision: rev,
                    idempotencyKey: "ground:1"
                ) else {
                    return ["ok": false, "error": "envelope_build_failed"]
                }
                let now = ProcessInfo.processInfo.systemUptime
                let epoch = agent.fastPathGrants.stopEpoch
                let snap = frontWorld.flatMap { w in
                    FastPathWindowSnapshot.capture(for: envelope.target, windows: w.windows, frontmostPid: w.frontPid)
                }
                guard let grant = agent.fastPathGrants.issue(
                    for: envelope, status: .typed, generation: gen,
                    revision: rev, expectedStopEpoch: epoch,
                    stopped: false, windowSnapshot: snap, now: now, ttl: 5.0
                ) else {
                    return ["ok": true, "grant_issued": false]
                }
                let gkey = "g\(groundingGrants.count + 1)"
                groundingGrants[gkey] = grant
                return ["ok": true, "grant_issued": true, "grant_key": gkey, "remaining_grants": agent.fastPathGrants.count]
            case "groundingDispatchHandle":
                guard let key = command["handleKey"] as? String,
                      let handle = groundingHandles[key] else {
                    return ["ok": false, "error": "missing handle"]
                }
                let gen = Int64(agent.speechGeneration)
                let rev: Int64 = 0
                guard let envelope = ControlGroundingEnvelopeBuilder.clickEnvelope(
                    from: handle,
                    requestID: "ground-req-1",
                    generation: gen,
                    revision: rev,
                    idempotencyKey: "ground:1"
                ), let driverArgs = ControlGroundingEnvelopeBuilder.driverArguments(from: envelope) else {
                    return ["ok": false, "error": "envelope_build_failed"]
                }
                let grant: FastPathGrant?
                if let gkey = command["grantKey"] as? String {
                    grant = groundingGrants.removeValue(forKey: gkey)
                } else {
                    grant = nil
                }
                var sentCalls: [[String: Any]] = []
                let dispatcher = agent.makeFastPathOutcomeDispatcher(
                    revisionForTarget: { _ in rev }
                ) { env in
                    if let args = ControlGroundingEnvelopeBuilder.driverArguments(from: env) {
                        sentCalls.append(["tool": env.verb.rawValue, "arguments": args])
                        groundingDriver?.recordDispatch(tool: env.verb.rawValue, arguments: args)
                    }
                    return .acknowledged
                }
                let outcome = dispatcher.dispatchWithOutcome(envelope: envelope, grant: grant)
                return [
                    "ok": true,
                    "dispatch": outcome.summaryDictionary(),
                    "driver_args": driverArgs,
                    "sent_calls": sentCalls,
                    "remaining_grants": agent.fastPathGrants.count,
                ]
            case "groundingSpeakingTokenInfo":
                let token = (command["token"] as? String) ?? ""
                let info = agent.speakingGate.tokenInfo(token)
                let snap = frontWorld?.gate.snapshotTarget(for: token)
                return [
                    "ok": true,
                    "known": info.known,
                    "label": info.label ?? NSNull(),
                    "role": info.role ?? NSNull(),
                    "is_secure": info.isSecure,
                    "snapshot_pid": snap.map { Int($0.pid) } ?? NSNull(),
                    "snapshot_window_id": snap?.windowID ?? NSNull(),
                ]
            case "groundingObserveCloud":
                let tool = (command["tool"] as? String) ?? "get_window_state"
                let input = (command["input"] as? [String: Any]) ?? [:]
                let response = command["response"]
                agent.speakingGate.observe(tool: tool, input: input, response: response)
                frontWorld?.gate.postToolUse(tool: tool, toolUseID: nil, input: input, response: response, completion: {})
                return ["ok": true]
            case "groundingPause":
                agent.pause()
                return ["ok": true]
            case "groundingResume":
                agent.resume()
                return ["ok": true]
            case "groundingStop":
                agent.stop()
                return ["ok": true]
            case "groundingDriverEpochTest":
                let client = DriverMCPClient(path: "/nonexistent/cua-driver")
                let e0 = client.connectionEpoch
                client.reset()
                let e1 = client.connectionEpoch
                client.reset()
                let e2 = client.connectionEpoch
                return ["ok": true, "e0": e0, "e1": e1, "e2": e2]
            case "visualCropInstall":
                visualCropDefaultScale = fixtureDouble(command["defaultScale"]) ?? 1.0
                visualCropScreenScales = []
                if let list = command["screenScales"] as? [[String: Any]] {
                    for entry in list {
                        if let rect = fixtureRect(entry), let s = fixtureDouble(entry["scale"]) {
                            visualCropScreenScales.append((frame: rect, scale: s))
                        }
                    }
                }
                visualCropDriverPIDs = Set((command["driverPIDs"] as? [Any] ?? []).compactMap(fixtureInt).map(pid_t.init))
                agent.visualCropDisplayScale = { bounds in
                    let center = CGPoint(x: bounds.midX, y: bounds.midY)
                    if let hit = visualCropScreenScales.first(where: { $0.frame.contains(center) }) {
                        return hit.scale
                    }
                    return visualCropDefaultScale
                }
                agent.visualCropDriverPIDs = { visualCropDriverPIDs }
                agent.visualCropProcessingQueue = visualCropProcessingQueue
                visualCropLastResult = nil
                visualCropDone = false
                return ["ok": true, "self_pid": Int(getpid())]
            case "visualCropSetDisplayScale":
                if let s = fixtureDouble(command["defaultScale"]) {
                    visualCropDefaultScale = s
                }
                if let list = command["screenScales"] as? [[String: Any]] {
                    visualCropScreenScales = []
                    for entry in list {
                        if let rect = fixtureRect(entry), let s = fixtureDouble(entry["scale"]) {
                            visualCropScreenScales.append((frame: rect, scale: s))
                        }
                    }
                }
                return ["ok": true]
            case "visualCropSetDriverPIDs":
                visualCropDriverPIDs = Set((command["driverPIDs"] as? [Any] ?? []).compactMap(fixtureInt).map(pid_t.init))
                return ["ok": true]
            case "visualCropHoldProcessing":
                let sem = DispatchSemaphore(value: 0)
                visualCropProcessingHolds.append(sem)
                visualCropProcessingQueue.async {
                    sem.wait()
                }
                return ["ok": true]
            case "visualCropReleaseProcessing":
                for sem in visualCropProcessingHolds {
                    sem.signal()
                }
                visualCropProcessingHolds.removeAll()
                return ["ok": true]
            case "visualCropRegisterSecret":
                if let secret = command["secret"] as? String {
                    CloudPrivacy.registerSecret(secret)
                }
                return ["ok": true]
            case "visualCropClearSecrets":
                CloudPrivacy.clearSecrets()
                return ["ok": true]
            case "visualCropRun":
                let pid = pid_t(fixtureInt(command["pid"]) ?? 100)
                let wid = fixtureInt(command["windowID"]) ?? 101
                let triggerPid = pid_t(fixtureInt(command["triggerPid"]) ?? Int(pid))
                let triggerWid = fixtureInt(command["triggerWindowID"]) ?? wid
                let triggerKind = (command["triggerKind"] as? String) ?? "visualNeeded"
                let triggerCode = (command["triggerCode"] as? String) ?? "opaque_region"
                let groundingResult: GroundingResult
                switch triggerKind {
                case "visualNeeded":
                    groundingResult = .visualNeeded(code: triggerCode)
                case "ambiguous":
                    groundingResult = .ambiguous(candidateCount: 2, code: "ambiguous_candidates")
                case "unavailable":
                    groundingResult = .unavailable(code: "not_found")
                case "stale":
                    groundingResult = .stale(code: "epoch_mismatch")
                case "resolved":
                    if let key = command["handleKey"] as? String,
                       let handle = groundingHandles[key],
                       let ev = groundingEvidences[key] {
                        groundingResult = .resolved(handle: handle, evidence: ev)
                    } else {
                        groundingResult = .unavailable(code: "missing_handle")
                    }
                default:
                    groundingResult = .unavailable(code: "unknown_trigger")
                }
                let trigger = VisualCropTrigger(result: groundingResult, pid: triggerPid, windowID: triggerWid)
                let roi = (command["roi"] as? [String: Any]).flatMap(fixtureRect)
                visualCropLastResult = nil
                visualCropDone = false
                agent.captureVisualCrop(
                    from: trigger,
                    pid: pid,
                    windowID: wid,
                    regionOfInterestPoints: roi
                ) { result in
                    visualCropLastResult = fixtureVisualCropSummary(
                        result,
                        preparedMap: &visualCropPreparedMap,
                        ticketMap: &visualCropTicketMap
                    )
                    visualCropDone = true
                }
                return ["ok": true]
            case "visualCropPoll":
                return [
                    "ok": true,
                    "done": visualCropDone,
                    "result": visualCropLastResult ?? NSNull(),
                    "state_calls": groundingDriver?.stateCalls ?? [],
                    "dispatched_calls": groundingDriver?.dispatchedCalls ?? [],
                    "warm_calls": groundingDriver?.warmCalls ?? 0,
                    "epoch": groundingDriver?.connectionEpoch ?? 0,
                    "ledger_count": agent.visualCropLedger.count,
                ]
            case "visualCropMapPixel":
                guard let ckey = command["cropKey"] as? String,
                      let transform = visualCropPreparedMap[ckey]?.transform ?? visualCropTransformMap[ckey],
                      let cx = fixtureInt(command["x"]),
                      let cy = fixtureInt(command["y"]) else {
                    return ["ok": false, "error": "missing crop or coords"]
                }
                guard let pt = transform.mapPixel(x: cx, y: cy) else {
                    return ["ok": true, "in_crop": false]
                }
                let back = transform.cropPixel(forGlobalPoint: CGPoint(x: pt.globalPointX, y: pt.globalPointY))
                return [
                    "ok": true,
                    "in_crop": true,
                    "window_pixel_x": pt.windowPixelX,
                    "window_pixel_y": pt.windowPixelY,
                    "window_point_x": pt.windowPointX,
                    "window_point_y": pt.windowPointY,
                    "global_point_x": pt.globalPointX,
                    "global_point_y": pt.globalPointY,
                    "roundtrip_x": back?.x ?? NSNull(),
                    "roundtrip_y": back?.y ?? NSNull(),
                ]
            case "visualCropValidateAction":
                guard let ckey = command["cropKey"] as? String,
                      let crop = visualCropPreparedMap[ckey],
                      let cx = fixtureInt(command["x"]),
                      let cy = fixtureInt(command["y"]) else {
                    return ["ok": false, "error": "missing crop or coords"]
                }
                let windows = frontWorld?.windows ?? []
                let staleCode = VisualCropValidator.validateCropPixelForAction(
                    binding: crop.binding,
                    transform: crop.transform,
                    cropX: cx,
                    cropY: cy,
                    windows: windows,
                    displayScale: agent.visualCropDisplayScale,
                    sessionEpoch: groundingDriver?.connectionEpoch,
                    processStartNs: agent.groundingProcessStartNs(crop.binding.pid),
                    bundleID: agent.groundingAppIdentity(crop.binding.pid)?.bundleID,
                    turnID: agent.turnID,
                    latestSnapshot: agent.groundingEvidenceStore.latestSnapshot(
                        pid: crop.binding.pid,
                        windowID: crop.binding.windowID
                    ),
                    driverPIDs: agent.visualCropDriverPIDs()
                )
                return [
                    "ok": true,
                    "valid": staleCode == nil,
                    "stale_code": staleCode ?? NSNull(),
                ]
            case "visualCropIssueGrant":
                guard let ckey = command["cropKey"] as? String,
                      let crop = visualCropPreparedMap[ckey],
                      let cx = fixtureInt(command["x"]),
                      let cy = fixtureInt(command["y"]) else {
                    return ["ok": false, "error": "missing crop or coords"]
                }
                let gen = Int64(agent.speechGeneration)
                let rev: Int64 = 0
                guard let envelope = VisualCropEnvelopeBuilder.clickEnvelope(
                    from: crop,
                    cropX: cx,
                    cropY: cy,
                    requestID: "vc-req-1",
                    generation: gen,
                    revision: rev,
                    idempotencyKey: "vc:1"
                ) else {
                    return ["ok": true, "grant_issued": false, "error": "point_outside_crop"]
                }
                let now = ProcessInfo.processInfo.systemUptime
                let epoch = agent.fastPathGrants.stopEpoch
                let snap = frontWorld.flatMap { w in
                    FastPathWindowSnapshot.capture(for: envelope.target, windows: w.windows, frontmostPid: w.frontPid)
                }
                guard let grant = agent.fastPathGrants.issue(
                    for: envelope, status: .typed, generation: gen,
                    revision: rev, expectedStopEpoch: epoch,
                    stopped: false, windowSnapshot: snap, now: now, ttl: 5.0
                ) else {
                    return ["ok": true, "grant_issued": false]
                }
                let gkey = "vg\(groundingGrants.count + 1)"
                groundingGrants[gkey] = grant
                return ["ok": true, "grant_issued": true, "grant_key": gkey, "remaining_grants": agent.fastPathGrants.count]
            case "visualCropDispatch":
                guard let ckey = command["cropKey"] as? String,
                      let crop = visualCropPreparedMap[ckey],
                      let cx = fixtureInt(command["x"]),
                      let cy = fixtureInt(command["y"]) else {
                    return ["ok": false, "error": "missing crop or coords"]
                }
                let gen = Int64(agent.speechGeneration)
                let rev: Int64 = 0
                guard let envelope = VisualCropEnvelopeBuilder.clickEnvelope(
                    from: crop,
                    cropX: cx,
                    cropY: cy,
                    requestID: "vc-req-1",
                    generation: gen,
                    revision: rev,
                    idempotencyKey: "vc:1"
                ) else {
                    return ["ok": true, "dispatch": ["ok": false, "code": "point_outside_crop"], "sent_calls": []]
                }
                let grant: FastPathGrant?
                if let gkey = command["grantKey"] as? String {
                    grant = groundingGrants.removeValue(forKey: gkey)
                } else {
                    grant = nil
                }
                var sentCalls: [[String: Any]] = []
                let dispatcher = agent.makeFastPathOutcomeDispatcher(
                    revisionForTarget: { _ in rev }
                ) { env in
                    if let bridged = FastPathPanelBridge.toolAndArguments(for: env) {
                        sentCalls.append(["tool": bridged.tool, "arguments": bridged.arguments])
                        groundingDriver?.recordDispatch(tool: bridged.tool, arguments: bridged.arguments)
                    }
                    return .acknowledged
                }
                let outcome = dispatcher.dispatchWithOutcome(envelope: envelope, grant: grant)
                return [
                    "ok": true,
                    "dispatch": outcome.summaryDictionary(),
                    "sent_calls": sentCalls,
                    "remaining_grants": agent.fastPathGrants.count,
                ]
            case "visualCropMarkTicket":
                guard let tkey = command["ticketKey"] as? String,
                      let ticket = visualCropTicketMap[tkey],
                      let status = command["status"] as? String else {
                    return ["ok": false, "error": "missing ticket or status"]
                }
                let updated: Bool
                switch status {
                case "sent": updated = agent.visualCropLedger.markSent(ticket)
                case "failed": updated = agent.visualCropLedger.markFailed(ticket)
                case "cancelled": updated = agent.visualCropLedger.markCancelled(ticket)
                default: updated = false
                }
                return ["ok": true, "updated": updated, "ledger_count": agent.visualCropLedger.count]
            case "visualCropSetProvider":
                let provider = (command["provider"] as? String) ?? ""
                agent.setProvider(provider)
                return ["ok": true, "awaiting_fresh_scope": agent.awaitingFreshScope]
            case "visualCropSetUser":
                let userID = (command["userID"] as? String) ?? ""
                agent.setUser(userID)
                return ["ok": true]
            case "visualCropGrantScope":
                let scope = (command["scope"] as? String) ?? SceneReader.defaultScope
                let ok = agent.grantScope(scope, forProvider: command["provider"] as? String)
                return ["ok": ok, "awaiting_fresh_scope": agent.awaitingFreshScope]
            case "visualCropProcessWithLimit":
                guard let replyRaw = command["reply"] as? [String: Any],
                      let boundsRaw = command["windowBounds"] as? [String: Any],
                      let boundsRect = fixtureRect(boundsRaw) else {
                    return ["ok": false, "error": "missing reply or bounds"]
                }
                let scale = fixtureDouble(command["scale"]) ?? 1.0
                let triggerCode = (command["triggerCode"] as? String) ?? "opaque_region"
                let maxBytes = fixtureInt(command["maxEncodedBytes"]) ?? VisualCropLimits.maxEncodedBytes
                let maxW = fixtureInt(command["maxCropWidth"]) ?? VisualCropLimits.maxCropWidth
                let maxH = fixtureInt(command["maxCropHeight"]) ?? VisualCropLimits.maxCropHeight
                let maxSteps = fixtureInt(command["maxDownscaleSteps"]) ?? VisualCropLimits.maxDownscaleSteps
                let roi = (command["roi"] as? [String: Any]).flatMap(fixtureRect)
                let parsed = VisualCropParser.parse(
                    reply: fixtureDriverReply(from: replyRaw),
                    pid: 100,
                    windowID: 101,
                    bundleID: "com.example.Editor",
                    processStartNs: 1000,
                    sessionEpoch: 1,
                    revision: 1
                )
                switch VisualCropImageProcessor.process(
                    parsed: parsed,
                    triggerCode: triggerCode,
                    windowBounds: SceneGeometry(boundsRect),
                    expectedScale: scale,
                    regionOfInterestPoints: roi,
                    maxCropWidth: maxW,
                    maxCropHeight: maxH,
                    maxEncodedBytes: maxBytes,
                    maxDownscaleSteps: maxSteps
                ) {
                case .failure(let err):
                    return ["ok": true, "outcome": "refused", "code": err.code, "mask_count": err.maskCount]
                case .success(let encoded):
                    let tkey = "vtform\(visualCropTransformMap.count + 1)"
                    visualCropTransformMap[tkey] = encoded.transform
                    return [
                        "ok": true,
                        "outcome": "encoded",
                        "crop_key": tkey,
                        "byte_count": encoded.pngData.count,
                        "mask_count": encoded.maskCount,
                        "image_base64": encoded.pngData.base64EncodedString(),
                        "transform": fixtureVisualCropTransformDict(encoded.transform),
                    ]
                }
            case "visualCropLedgerCheck":
                var fakeNow: TimeInterval = 0.0
                let ledger = VisualCropUploadLedger(
                    capacity: 2,
                    inFlightTimeout: 10.0,
                    now: { fakeNow }
                )
                let s1 = VisualCropScopeKey(taskID: "t1", provider: "p1", userID: "u1", pid: 100, windowID: 101)
                let s2 = VisualCropScopeKey(taskID: "t1", provider: "p2", userID: "u1", pid: 100, windowID: 101)
                let s3 = VisualCropScopeKey(taskID: "t1", provider: "p3", userID: "u1", pid: 100, windowID: 101)
                let r1 = ledger.reserve(scope: s1, digest: "d1")
                let concurrent = ledger.reserve(scope: s1, digest: "d1")
                var sentFirst = false
                var retryAfterFail = false
                var unchangedAfterSent = false
                var otherScopePrepared = false
                if case .prepared(let ticket1) = r1 {
                    let _ = ledger.markFailed(ticket1)
                    if case .prepared(let ticket2) = ledger.reserve(scope: s1, digest: "d1") {
                        retryAfterFail = true
                        sentFirst = ledger.markSent(ticket2)
                        if case .unchanged(_, let rev) = ledger.reserve(scope: s1, digest: "d1") {
                            unchangedAfterSent = (rev == 1)
                        }
                    }
                }
                if case .prepared = ledger.reserve(scope: s2, digest: "d1") {
                    otherScopePrepared = true
                }
                var lapsedReacquired = false
                var lateMarkSentRejected = false
                var freshMarkSentAccepted = false
                if case .prepared(let oldTicket) = ledger.reserve(scope: s3, digest: "d3") {
                    fakeNow = 11.0
                    if case .prepared(let newTicket) = ledger.reserve(scope: s3, digest: "d3") {
                        lapsedReacquired = true
                        lateMarkSentRejected = !ledger.markSent(oldTicket)
                        freshMarkSentAccepted = ledger.markSent(newTicket)
                    }
                }
                let concurrentBlocked = (concurrent == .inFlight)
                ledger.clear()
                return [
                    "ok": true,
                    "concurrent_blocked": concurrentBlocked,
                    "retry_after_fail": retryAfterFail,
                    "sent_first": sentFirst,
                    "unchanged_after_sent": unchangedAfterSent,
                    "other_scope_prepared": otherScopePrepared,
                    "lapsed_reacquired": lapsedReacquired,
                    "late_mark_sent_rejected": lateMarkSentRejected,
                    "fresh_mark_sent_accepted": freshMarkSentAccepted,
                    "count_after_clear": ledger.count,
                ]
            case "stepGroupInstall":
                let warm = (command["warm"] as? Bool) ?? true
                let epoch = fixtureInt(command["epoch"]) ?? 1
                var elements: [FakeStepGroupElement] = []
                if let rawEls = command["elements"] as? [[String: Any]] {
                    for (i, el) in rawEls.enumerated() {
                        let f = (el["frame"] as? [String: Any]) ?? [:]
                        elements.append(FakeStepGroupElement(
                            index: fixtureInt(el["index"]) ?? i,
                            role: (el["role"] as? String) ?? "AXTextField",
                            label: (el["label"] as? String) ?? "",
                            actions: (el["actions"] as? [String]) ?? [],
                            parentIndex: fixtureInt(el["parent_index"]),
                            depth: fixtureInt(el["depth"]) ?? 0,
                            enabled: (el["enabled"] as? Bool) ?? true,
                            frameX: fixtureDouble(f["x"]) ?? Double(20 + i * 24),
                            frameY: fixtureDouble(f["y"]) ?? Double(40 + i * 40),
                            frameW: fixtureDouble(f["width"] ?? f["w"]) ?? 160,
                            frameH: fixtureDouble(f["height"] ?? f["h"]) ?? 28,
                            tabID: el["tab_id"] as? String
                        ))
                    }
                }
                let initialFields = (command["fields"] as? [String: String]) ?? [:]
                let app = FakeStepGroupApp(elements: elements, initialFields: initialFields)
                let drv = FakeStepGroupDriver(app: app, warm: warm, epoch: epoch)
                if let list = command["holdWriteIndices"] as? [Any] {
                    drv.holdWriteIndices = Set(list.compactMap(fixtureInt))
                }
                if let list = command["applyBeforeHoldIndices"] as? [Any] {
                    drv.applyBeforeHoldIndices = Set(list.compactMap(fixtureInt))
                }
                if let list = command["dropEffectIndices"] as? [Any] {
                    drv.dropEffectIndices = Set(list.compactMap(fixtureInt))
                }
                drv.injectModalAfterWriteIndex = fixtureInt(command["injectModalAfterWriteIndex"])
                drv.closeWindowAfterWriteIndex = fixtureInt(command["closeWindowAfterWriteIndex"])
                drv.moveWindowAfterWriteIndex = fixtureInt(command["moveWindowAfterWriteIndex"])
                drv.stopOnWriteIndex = fixtureInt(command["stopOnWriteIndex"])
                drv.stopOnStateIndex = fixtureInt(command["stopOnStateIndex"])
                drv.writeReplyMode = (command["writeReplyMode"] as? String) ?? "ack"
                let targetPid = pid_t(fixtureInt(command["pid"]) ?? 100)
                let targetWid = fixtureInt(command["windowID"]) ?? 101
                drv.onWindowOrigin = {
                    if let win = frontWorld?.windows.first(where: { $0.pid == targetPid && $0.windowID == targetWid }) {
                        return win.bounds.origin
                    }
                    return CGPoint(x: 120, y: 80)
                }
                drv.onInjectModal = {
                    let modal = FrontWindowInfo(
                        windowID: 999,
                        pid: targetPid,
                        layer: 0,
                        bounds: CGRect(x: 180, y: 140, width: 320, height: 220),
                        isOnScreen: true,
                        ownerName: "Editor",
                        title: "Alert",
                        zIndex: 0
                    )
                    frontWorld?.windows.insert(modal, at: 0)
                }
                drv.onCloseWindow = {
                    frontWorld?.windows.removeAll { $0.pid == targetPid && $0.windowID == targetWid }
                }
                drv.onMoveWindow = {
                    guard let world = frontWorld,
                          let idx = world.windows.firstIndex(where: { $0.pid == targetPid && $0.windowID == targetWid }) else {
                        return
                    }
                    let w = world.windows[idx]
                    world.windows[idx] = FrontWindowInfo(
                        windowID: w.windowID,
                        pid: w.pid,
                        layer: w.layer,
                        bounds: w.bounds.offsetBy(dx: 40, dy: 20),
                        isOnScreen: w.isOnScreen,
                        ownerName: w.ownerName,
                        title: w.title,
                        zIndex: w.zIndex
                    )
                }
                drv.onStop = { _ in
                    agent.stop()
                }
                stepGroupApp = app
                stepGroupDriver = drv
                agent.groundingToolDispatcher = drv
                groundingProcessStarts = [:]
                if let starts = command["processStarts"] as? [String: Any] {
                    for (k, v) in starts {
                        if let p = Int32(k), let ns = fixtureInt(v) {
                            groundingProcessStarts[p] = ns
                        }
                    }
                }
                agent.groundingProcessStartNs = { pid in
                    groundingProcessStarts[pid] ?? 0
                }
                groundingAppIdentities = [:]
                agent.groundingAppIdentity = { pid in
                    guard let appInfo = frontWorld?.runningApps.first(where: { $0.pid == pid }),
                          let bundle = appInfo.bundleID, !bundle.isEmpty else {
                        return nil
                    }
                    return PromptAgent.GroundingAppIdentity(
                        name: appInfo.name,
                        bundleID: bundle,
                        bundlePath: "/Applications/\(appInfo.name).app"
                    )
                }
                stepGroupReader = nil
                stepGroupStoreRef = nil
                stepGroupLastResult = nil
                stepGroupDone = false
                stepGroupCompletionCount = 0
                return ["ok": true, "epoch": drv.connectionEpoch]
            case "stepGroupResetTracking":
                stepGroupDriver?.resetTracking()
                if let list = command["holdWriteIndices"] as? [Any] {
                    stepGroupDriver?.holdWriteIndices = Set(list.compactMap(fixtureInt))
                }
                if let list = command["applyBeforeHoldIndices"] as? [Any] {
                    stepGroupDriver?.applyBeforeHoldIndices = Set(list.compactMap(fixtureInt))
                }
                if let list = command["dropEffectIndices"] as? [Any] {
                    stepGroupDriver?.dropEffectIndices = Set(list.compactMap(fixtureInt))
                }
                if command["clearStopOnWrite"] as? Bool == true {
                    stepGroupDriver?.stopOnWriteIndex = nil
                } else if let idx = fixtureInt(command["stopOnWriteIndex"]) {
                    stepGroupDriver?.stopOnWriteIndex = idx
                }
                if command["clearInjectModal"] as? Bool == true {
                    stepGroupDriver?.injectModalAfterWriteIndex = nil
                }
                stepGroupLastResult = nil
                stepGroupDone = false
                stepGroupCompletionCount = 0
                return ["ok": true]
            case "stepGroupSetField":
                if let key = command["key"] as? String, let val = command["value"] as? String {
                    stepGroupApp?.setField(key, value: val)
                }
                return ["ok": true]
            case "stepGroupSetProcessStart":
                if let p = fixtureInt(command["pid"]), let ns = fixtureInt(command["startNs"]) {
                    groundingProcessStarts[pid_t(p)] = ns
                }
                return ["ok": true]
            case "stepGroupRestartDriver":
                stepGroupDriver?.restart()
                return ["ok": true, "epoch": stepGroupDriver?.connectionEpoch ?? 0]
            case "stepGroupInjectModal":
                let targetPid = pid_t(fixtureInt(command["pid"]) ?? 100)
                let modal = FrontWindowInfo(
                    windowID: fixtureInt(command["windowID"]) ?? 999,
                    pid: targetPid,
                    layer: 0,
                    bounds: CGRect(x: 180, y: 140, width: 320, height: 220),
                    isOnScreen: true,
                    ownerName: "Editor",
                    title: "Alert",
                    zIndex: 0
                )
                frontWorld?.windows.insert(modal, at: 0)
                return ["ok": true]
            case "stepGroupRun":
                guard let app = stepGroupApp,
                      let dirPath = command["dir"] as? String else {
                    return ["ok": false, "error": "missing app or dir"]
                }
                let keyStore = fixtureReceiptKeyStore(command)
                let clockNs = fixtureMakeClock(command)
                let store: FastPathReceiptStore
                do {
                    store = try FastPathReceiptStore(
                        directoryURL: URL(fileURLWithPath: dirPath, isDirectory: true),
                        keyStore: keyStore,
                        monoNs: clockNs
                    )
                } catch {
                    return ["ok": false, "error": "store_init_failed", "detail": "\(error)"]
                }
                var steps: [StepGroupStep] = []
                var expectedValues: [String: String] = [:]
                var readerFields: Set<String> = ["field_value", "button_clicked"]
                let rawSteps = (command["steps"] as? [[String: Any]]) ?? []
                for raw in rawSteps {
                    let verb = (raw["verb"] as? String) ?? ""
                    let target = StepGroupSemanticTarget(
                        role: (raw["role"] as? String) ?? "",
                        name: (raw["name"] as? String) ?? "",
                        ancestorName: raw["ancestorName"] as? String,
                        tabID: raw["tabID"] as? String
                    )
                    let rawArgs = (raw["args"] as? [String: Any]) ?? [:]
                    let args = rawArgs.mapValues(fixtureFoundationToJSONValue)
                    var expectedChange: StepGroupExpectedChange?
                    if let kindRaw = raw["expectedKind"] as? String,
                       let kind = ExpectedChangeKind(rawValue: kindRaw),
                       let rawCheck = raw["check"] as? [String: Any],
                       let rKindRaw = rawCheck["readerKind"] as? String,
                       let rKind = VerificationReaderKind(rawValue: rKindRaw),
                       let rID = rawCheck["readerID"] as? String,
                       let subject = rawCheck["subject"] as? String,
                       let field = rawCheck["field"] as? String,
                       let opRaw = rawCheck["op"] as? String,
                       let op = VerificationCheckOp(rawValue: opRaw) {
                        readerFields.insert(field)
                        if let exp = rawCheck["expectedValue"] as? String {
                            expectedValues[subject] = exp
                        }
                        expectedChange = StepGroupExpectedChange(
                            kind: kind,
                            check: VerificationCheck(
                                readerKind: rKind,
                                readerID: rID,
                                subject: subject,
                                field: field,
                                op: op
                            ),
                            summary: raw["expectedSummary"] as? String
                        )
                    }
                    steps.append(StepGroupStep(
                        verb: verb,
                        target: target,
                        args: args,
                        expectedChange: expectedChange,
                        pid: fixtureInt(raw["pid"]).map { pid_t($0) },
                        windowID: fixtureInt(raw["windowID"]),
                        bundleID: raw["bundleID"] as? String,
                        dependsOnEarlierObservation: (raw["dependsOnEarlierObservation"] as? Bool) ?? false
                    ))
                }
                let plan = StepGroupPlan(
                    requestID: (command["requestID"] as? String) ?? "sg-req-1",
                    idempotencyKey: (command["idempotencyKey"] as? String) ?? "sg-key-1",
                    pid: pid_t(fixtureInt(command["pid"]) ?? 100),
                    windowID: fixtureInt(command["windowID"]) ?? 101,
                    bundleID: command["bundleID"] as? String,
                    steps: steps,
                    planningTurns: fixtureInt(command["planningTurns"]) ?? 1,
                    deadlineMs: Int64(fixtureInt(command["deadlineMs"]) ?? 5_000)
                )
                let unknownSubjects = Set((command["unknownSubjects"] as? [String]) ?? [])
                let stopOnReadSubject = command["stopOnReadSubject"] as? String
                let reader = FakeStepGroupStateReader(
                    readerID: (command["readerID"] as? String) ?? "fake_ax",
                    fields: Array(readerFields),
                    app: app,
                    expectedValues: expectedValues,
                    unknownSubjects: unknownSubjects,
                    stopOnReadSubject: stopOnReadSubject,
                    onStop: { agent.stop() }
                )
                stepGroupReader = reader
                stepGroupStoreRef = store
                stepGroupLastResult = nil
                stepGroupDone = false
                stepGroupCompletionCount = 0
                let stepTimeout = fixtureDouble(command["stepTimeout"]) ?? 1.5
                let verifyWaitNs = fixtureInt(command["waitNs"]).map { UInt64(max(0, $0)) } ?? 200_000_000
                let verifyPollDelaysMs = fixturePollDelays(command)
                let verifyAttemptOnce = (command["attemptOnce"] as? Bool) ?? true
                let sgSignalSource: FakeChangeSignalSource?
                if (command["installSignalSource"] as? Bool) == true {
                    sgSignalSource = FakeChangeSignalSource()
                } else {
                    sgSignalSource = nil
                }
                stepGroupSignalSource = sgSignalSource
                agent.runStepGroup(
                    plan,
                    readers: [reader.readerID: reader],
                    receiptStore: store,
                    stepTimeout: stepTimeout,
                    verifyWaitNs: verifyWaitNs,
                    verifyPollDelaysMs: verifyPollDelaysMs,
                    verifyAttemptOnce: verifyAttemptOnce,
                    signalSource: sgSignalSource
                ) { result in
                    stepGroupCompletionCount += 1
                    stepGroupLastResult = fixtureStepGroupResultDict(result)
                    stepGroupDone = true
                }
                return ["ok": true]
            case "stepGroupSignalEmit":
                if let field = command["field"] as? String,
                   let value = command["value"] as? String {
                    stepGroupApp?.setField(field, value: value)
                }
                let pid = pid_t(fixtureInt(command["pid"]) ?? 100)
                let wid = fixtureInt(command["windowID"]) ?? 101
                let kind = (command["kind"] as? String) ?? kAXValueChangedNotification
                stepGroupSignalSource?.emit(pid: pid, windowID: wid, kind: kind)
                return ["ok": true]
            case "stepGroupReleaseWrite":
                let index = fixtureInt(command["index"]) ?? 0
                let mode = (command["mode"] as? String) ?? "ack"
                let code = (command["code"] as? String) ?? ""
                let released = stepGroupDriver?.releasePendingWrite(index: index, mode: mode, code: code) ?? false
                return ["ok": true, "released": released, "pending_writes": stepGroupDriver?.pendingWriteCount ?? 0]
            case "stepGroupCancel":
                if (command["mode"] as? String) == "pause" {
                    agent.pause()
                } else {
                    agent.stop()
                }
                return ["ok": true]
            case "stepGroupPoll":
                return [
                    "ok": true,
                    "done": stepGroupDone,
                    "completion_count": stepGroupCompletionCount,
                    "result": stepGroupLastResult ?? NSNull(),
                    "state_calls": stepGroupDriver?.stateCalls ?? [],
                    "dispatched_calls": stepGroupDriver?.dispatchedCalls ?? [],
                    "pending_writes": stepGroupDriver?.pendingWriteCount ?? 0,
                    "read_calls": stepGroupReader?.snapshotReads() ?? [],
                    "app_fields": stepGroupApp?.allFields() ?? [:],
                    "receipts": stepGroupStoreRef?.listReceipts().map(fixtureReceiptDict) ?? [],
                    "receipt_raw": stepGroupStoreRef.map(fixtureReceiptRaw) ?? "",
                    "warm_calls": stepGroupDriver?.warmCalls ?? 0,
                    "epoch": stepGroupDriver?.connectionEpoch ?? 0,
                    "signal_source": stepGroupSignalSource?.snapshot() ?? NSNull(),
                ]
            case "cu14Run":
                guard let dirPath = command["dir"] as? String else {
                    return ["ok": false, "error": "missing_args"]
                }
                let store: FastPathReceiptStore
                do {
                    try FileManager.default.createDirectory(
                        atPath: dirPath,
                        withIntermediateDirectories: true,
                        attributes: [.posixPermissions: 0o700]
                    )
                    try FileManager.default.setAttributes(
                        [.posixPermissions: 0o700],
                        ofItemAtPath: dirPath
                    )
                    store = try FastPathReceiptStore(
                        directoryURL: URL(fileURLWithPath: dirPath),
                        keyStore: fixtureReceiptKeyStore(command)
                    )
                } catch {
                    return ["ok": false, "error": "store_init_failed", "detail": "\(error)"]
                }
                let pid = pid_t(fixtureInt(command["pid"]) ?? 100)
                let windowID = fixtureInt(command["windowID"]) ?? 101
                let returnNil = (command["returnNil"] as? Bool) ?? false
                let hangSubscribe = (command["hangSubscribe"] as? Bool) ?? false
                let preSignal = (command["emitBeforeRead"] as? Bool) ?? false
                let driverMode = (command["driverMode"] as? String) ?? "ack"
                let driverCode = (command["driverCode"] as? String) ?? ""
                let initialValue = (command["initialValue"] as? String) ?? "before"
                let expectedValue = (command["expectedValue"] as? String) ?? "after"
                let flipBeforeRead = fixtureInt(command["flipBeforeRead"])
                let waitNs = fixtureInt(command["waitNs"]).map { UInt64(max(0, $0)) } ?? 2_000_000_000
                let pollDelaysMs = fixturePollDelays(command)
                let subscribeTimeoutNs = fixtureInt(command["subscribeTimeoutNs"])
                    .map { UInt64(max(0, $0)) } ?? ChangeSignalDefaults.subscribeTimeoutNs
                let emitAfterNs = fixtureInt(command["emitAfterNs"]).map { UInt64(max(0, $0)) }
                let setValueAfterEmit = command["setValueAfterEmit"] as? String
                let clockNs: () -> UInt64 = {
                    UInt64(max(0, ProcessInfo.processInfo.systemUptime * 1_000_000_000.0))
                }
                let sem: DispatchSemaphore? = hangSubscribe ? DispatchSemaphore(value: 0) : nil
                var immediateEvents: [ChangeSignalEvent] = []
                if preSignal {
                    immediateEvents.append(ChangeSignalEvent(
                        pid: pid,
                        windowID: windowID,
                        kind: kAXValueChangedNotification
                    ))
                }
                let src = FakeChangeSignalSource(
                    returnNil: returnNil,
                    hangSemaphore: sem,
                    emitAfterSubscribe: immediateEvents
                )
                var emitAfterFirstRead: (() -> Void)?
                let reader = FakeSignalStateReader(
                    initialValue: initialValue,
                    expectedValue: expectedValue,
                    flipBeforeRead: flipBeforeRead,
                    clockNs: clockNs,
                    onRead: { seq in
                        src.recordEvent("read_\(seq)")
                        if seq == 1 { emitAfterFirstRead?() }
                    }
                )
                if let emitAfterNs {
                    // Counted from the first read, so the change never comes before it.
                    emitAfterFirstRead = { [weak reader] in
                        DispatchQueue.global(qos: .userInitiated).asyncAfter(
                            deadline: .now() + .nanoseconds(Int(clamping: emitAfterNs))
                        ) {
                            if let setValueAfterEmit {
                                reader?.setValue(setValueAfterEmit)
                            }
                            src.emit(pid: pid, windowID: windowID, kind: kAXValueChangedNotification)
                        }
                    }
                }
                cu14Source = src
                cu14Reader = reader
                cu14Relay = nil
                cu14HangSem = sem
                cu14Done = false
                cu14CompletionCount = 0
                cu14Outcome = nil
                cu14VerifyMetrics = nil
                cu14StartedNs = clockNs()
                cu14DispatchNs = 0
                cu14CompletedNs = 0
                cu14Stopped = false
                cu14Paused = false

                let actionID = (command["actionID"] as? String) ?? UUID().uuidString.lowercased()
                let envJSON: JSONValue = .object([
                    "v": .int(CommandEnvelope.protocolVersion),
                    "request": .string("cu14-\(actionID)"),
                    "branch": .string("instant"),
                    "generation": .int(Int64(agent.speechGeneration)),
                    "target": .object([
                        "kind": .string(CommandTargetKind.window.rawValue),
                        "pid": .int(Int64(pid)),
                        "window_id": .int(Int64(windowID)),
                        "element_token": .null,
                        "frame_id": .null,
                        "bundle_id": .string("com.example.Editor"),
                        "tab_id": .null,
                    ]),
                    "revision": .int(Int64(agent.turnID)),
                    "verb": .string(CommandVerb.scroll.rawValue),
                    "args": .object([
                        "direction": .string("down"),
                        "amount": .int(3),
                        "by": .string("line"),
                        "x": .double(240.0),
                        "y": .double(280.0),
                    ]),
                    "expected_change": .object([
                        "kind": .string(ExpectedChangeKind.stateChange.rawValue),
                        "summary": .null,
                    ]),
                    "deadline_ms": .int(5_000),
                    "idempotency_key": .string("cu14:\(actionID)"),
                ])
                guard let env = try? CommandEnvelope.validate(json: envJSON) else {
                    return ["ok": false, "error": "envelope_invalid"]
                }
                let check = VerificationCheck(
                    readerKind: .ax,
                    readerID: reader.readerID,
                    subject: "Field-One",
                    field: "field_value",
                    op: .eq
                )
                let scope = ChangeSignalScope(
                    pid: pid,
                    windowID: windowID,
                    windowBounds: CGRect(x: 120, y: 140, width: 640, height: 480),
                    targetElement: nil,
                    notifications: ChangeSignalScope.notifications(for: [check], verb: env.verb)
                )
                let dispatcher = agent.makeFastPathOutcomeDispatcher(
                    revisionForTarget: { _ in env.revision },
                    dispatch: { _ in
                        cu14DispatchNs = clockNs()
                        src.recordEvent("dispatch")
                        return fixtureDriverOutcome(mode: driverMode, code: driverCode)
                    }
                )
                FastPathExecutor.executeStep(
                    envelope: env,
                    dispatcher: dispatcher,
                    receiptStore: store,
                    checks: [check],
                    readers: [reader.readerID: reader],
                    actionID: actionID,
                    isStopped: { cu14Stopped },
                    isPaused: { cu14Paused },
                    clockNs: clockNs,
                    waitNs: waitNs,
                    pollDelaysMs: pollDelaysMs,
                    attemptOnce: false,
                    signalSource: src,
                    signalScope: scope,
                    subscribeTimeoutNs: subscribeTimeoutNs,
                    onVerifyMetrics: { result in
                        cu14VerifyMetrics = [
                            "wake_source": result.wakeSource.rawValue,
                            "elapsed_ms": result.elapsedMs,
                            "attempts": result.attempts,
                            "ok": result.ok,
                            "reason": result.reason,
                        ]
                    },
                    onSignalRelay: { relay in
                        cu14Relay = relay
                    }
                ) { outcome in
                    cu14CompletedNs = clockNs()
                    cu14CompletionCount += 1
                    cu14Outcome = outcome.summaryDictionary()
                    cu14Done = true
                }
                return ["ok": true]
            case "cu14Emit":
                let pid = pid_t(fixtureInt(command["pid"]) ?? 100)
                let windowID = fixtureInt(command["windowID"]) ?? 101
                let kind = (command["kind"] as? String) ?? kAXValueChangedNotification
                if let val = command["setValue"] as? String {
                    cu14Reader?.setValue(val)
                }
                let burst = fixtureInt(command["burst"]) ?? 1
                if burst > 1 {
                    cu14Source?.emitBurst(pid: pid, windowID: windowID, kind: kind, count: burst)
                } else {
                    cu14Source?.emit(pid: pid, windowID: windowID, kind: kind)
                }
                return ["ok": true]
            case "cu14SetState":
                if let val = command["value"] as? String {
                    cu14Reader?.setValue(val)
                }
                return ["ok": true]
            case "cu14Cancel":
                if (command["mode"] as? String) == "pause" {
                    cu14Paused = true
                } else {
                    cu14Stopped = true
                }
                cu14Relay?.cancel()
                return ["ok": true]
            case "cu14ReleaseHung":
                cu14HangSem?.signal()
                return ["ok": true]
            case "cu14Poll":
                let readSnap = cu14Reader?.snapshot() ?? (count: 0, timesNs: [], value: "")
                let dispatchDelayMs = cu14DispatchNs >= cu14StartedNs && cu14DispatchNs > 0
                    ? Double(cu14DispatchNs - cu14StartedNs) / 1_000_000.0
                    : -1.0
                let totalElapsedMs = cu14CompletedNs >= cu14StartedNs && cu14CompletedNs > 0
                    ? Double(cu14CompletedNs - cu14StartedNs) / 1_000_000.0
                    : -1.0
                return [
                    "ok": true,
                    "done": cu14Done,
                    "completion_count": cu14CompletionCount,
                    "outcome": cu14Outcome ?? NSNull(),
                    "metrics": cu14VerifyMetrics ?? NSNull(),
                    "read_count": readSnap.count,
                    "read_times_ms": readSnap.timesNs.map {
                        $0 >= cu14StartedNs ? Double($0 - cu14StartedNs) / 1_000_000.0 : 0.0
                    },
                    "value": readSnap.value,
                    "dispatch_delay_ms": dispatchDelayMs,
                    "total_elapsed_ms": totalElapsedMs,
                    "source": cu14Source?.snapshot() ?? [:],
                ]
            case "cu16Pricing":
                let table = CloudPlannerPricing.haiku55
                var vectorResults: [[String: Any]] = []
                if let vectors = command["vectors"] as? [[String: Any]] {
                    for v in vectors {
                        let model = (v["model"] as? String) ?? CloudPlannerPricing.haiku55Model
                        let fresh = fixtureInt(v["fresh"]) ?? 0
                        let write = fixtureInt(v["cache_write_5m"]) ?? 0
                        let read = fixtureInt(v["cache_read"]) ?? 0
                        let output = fixtureInt(v["output"]) ?? 0
                        let cost = CloudPlannerPricing.computeCostMicroUSD(
                            model: model,
                            fresh: fresh,
                            cacheWrite5m: write,
                            cacheRead: read,
                            output: output
                        )
                        let upper = CloudPlannerPricing.worstCaseReservationMicroUSD(
                            model: model,
                            estimatedInputTokens: fresh + write + read,
                            maxOutputTokens: max(1, output)
                        )
                        vectorResults.append([
                            "cost_micro_usd": cost.map { $0 as Any } ?? NSNull(),
                            "upper_bound_micro_usd": upper.map { $0 as Any } ?? NSNull(),
                        ])
                    }
                }
                return [
                    "ok": true,
                    "model_id": table.modelID,
                    "as_of": table.asOf,
                    "rate_rev": table.rateRev,
                    "fresh_input": NSDecimalNumber(decimal: table.freshInputUSDPerMillion).stringValue,
                    "cache_write_5m": NSDecimalNumber(decimal: table.cacheWrite5mUSDPerMillion).stringValue,
                    "cache_read": NSDecimalNumber(decimal: table.cacheReadUSDPerMillion).stringValue,
                    "output": NSDecimalNumber(decimal: table.outputUSDPerMillion).stringValue,
                    "long_prompt_threshold": table.longPromptThresholdTokens,
                    "long_prompt_multiplier": table.longPromptMultiplier,
                    "unknown_cost": CloudPlannerPricing.computeCostMicroUSD(
                        model: "unknown-model-xyz", fresh: 10, cacheWrite5m: 0, cacheRead: 0, output: 10
                    ).map { $0 as Any } ?? NSNull(),
                    "vectors": vectorResults,
                ]
            case "cu16PrefixInfo":
                let bytes = DirectPromptPrefix.canonicalPrefixBytes()
                return [
                    "ok": true,
                    "prefix_bytes": bytes.count,
                    "prefix_sha256": DirectPromptPrefix.prefixSHA256Hex(),
                    "prefix_utf8": String(decoding: bytes, as: UTF8.self),
                    "estimated_tokens": DirectPromptPrefix.estimatedPrefixTokens(),
                    "min_cacheable_tokens": DirectPromptPrefix.minimumCacheableTokensHaiku55,
                    "meets_min_estimate": DirectPromptPrefix.meetsMinimumCacheableEstimate(),
                ]
            case "cu16SettingsCheck":
                let suiteName = "deskagent.cu16.test.\(UUID().uuidString)"
                let defaults = UserDefaults(suiteName: suiteName)!
                defer { defaults.removePersistentDomain(forName: suiteName) }
                let mode = (command["mode"] as? String) ?? "missing"
                switch mode {
                case "missing": defaults.removeObject(forKey: CloudPlannerSettings.directAPIEnabledKey)
                case "string_true": defaults.set("true", forKey: CloudPlannerSettings.directAPIEnabledKey)
                case "int_one": defaults.set(1, forKey: CloudPlannerSettings.directAPIEnabledKey)
                case "array": defaults.set(["true"], forKey: CloudPlannerSettings.directAPIEnabledKey)
                case "dict": defaults.set(["enabled": true], forKey: CloudPlannerSettings.directAPIEnabledKey)
                case "bool_false": defaults.set(false, forKey: CloudPlannerSettings.directAPIEnabledKey)
                case "bool_true": defaults.set(true, forKey: CloudPlannerSettings.directAPIEnabledKey)
                default: break
                }
                return ["ok": true, "enabled": CloudPlannerSettings.isDirectAPIEnabled(in: defaults)]
            case "cu16SSEByteSplit":
                guard let b64 = command["body_base64"] as? String,
                      let raw = Data(base64Encoded: b64) else {
                    return ["ok": false, "error": "missing body_base64"]
                }
                func runSplit(_ size: Int) -> Result<([AnthropicSSEEvent], CloudPlannerResponse, CloudPlannerUsage), CloudPlannerFailure> {
                    let parser = AnthropicSSEParser()
                    let acc = AnthropicStreamAccumulator(expectedModel: AnthropicDirectPlanner.model)
                    var events: [AnthropicSSEEvent] = []
                    let step = max(1, size)
                    var offset = 0
                    while offset < raw.count {
                        let end = min(offset + step, raw.count)
                        switch parser.feed(Data(raw[offset..<end])) {
                        case .failure(let f): return .failure(f)
                        case .success(let batch):
                            for ev in batch {
                                events.append(ev)
                                if let f = acc.apply(ev) { return .failure(f) }
                            }
                        }
                        offset = end
                    }
                    switch parser.finish() {
                    case .failure(let f): return .failure(f)
                    case .success(let rest):
                        for ev in rest {
                            events.append(ev)
                            if let f = acc.apply(ev) { return .failure(f) }
                        }
                    }
                    switch acc.finalize(fallbackUpperBoundMicroUSD: 1_000) {
                    case .failure(let f): return .failure(f)
                    case .success(let out): return .success((events, out.response, out.usage))
                    }
                }
                let whole = runSplit(max(1, raw.count))
                let byteByByte = runSplit(1)
                let splitSizes = [1, 2, 3, 5, 7, 13]
                var allMatch = true
                for s in splitSizes {
                    let res = runSplit(s)
                    switch (whole, res) {
                    case (.success(let a), .success(let b)):
                        if a.0 != b.0 || a.1 != b.1 || a.2 != b.2 { allMatch = false }
                    case (.failure(let a), .failure(let b)):
                        if a != b { allMatch = false }
                    default:
                        allMatch = false
                    }
                }
                switch (whole, byteByByte) {
                case (.success(let a), .success(let b)):
                    return [
                        "ok": true,
                        "all_match": allMatch,
                        "event_count": a.0.count,
                        "byte_event_count": b.0.count,
                        "usage": a.2.summaryDictionary(),
                    ]
                case (.failure(let a), .failure(let b)):
                    return [
                        "ok": false,
                        "all_match": allMatch,
                        "error": fixturePlannerFailureDict(a),
                        "byte_error": fixturePlannerFailureDict(b),
                    ]
                default:
                    return ["ok": false, "all_match": false]
                }
            case "cu16RunDirectScenario":
                let transport = FakeDirectHTTPTransport()
                if let list = command["responses"] as? [[String: Any]] {
                    for r in list { transport.enqueue(fixtureParseScriptedResponse(r)) }
                }
                let canaryKey = command["api_key"] as? String
                let enabled = (command["enabled"] as? Bool) ?? true
                let cap = fixtureInt(command["cap_micro_usd"]) ?? CloudPlannerBudget.defaultRunCapMicroUSD
                let model = (command["model"] as? String) ?? AnthropicDirectPlanner.model
                cu16CredReadCount = 0
                cu16RetryDelays = []
                cu16DeadlineDelays = []
                cu16DeadlineAction = nil
                cu16LastResult = nil
                cu16CompletionCount = 0
                cu16Done = false
                let fireDeadline = (command["fire_deadline"] as? Bool) ?? false
                var fakeClock = 100.0
                let safeDailyCap = max(CloudSpendLimits.defaultDailyCapMicroUSD, cap)
                let ledger = CloudSpendLedger(
                    limits: CloudSpendLimits(runCapMicroUSD: cap, dailyCapMicroUSD: safeDailyCap),
                    clock: { fakeClock }
                )
                let planner = AnthropicDirectPlanner(
                    transport: transport,
                    credentialProvider: {
                        cu16CredReadCount += 1
                        return canaryKey
                    },
                    isEnabled: { enabled },
                    ledger: ledger,
                    model: model,
                    clock: { fakeClock },
                    retryScheduler: { delay, work in
                        cu16RetryDelays.append(delay)
                        fakeClock += max(0, delay)
                        work()
                        return {}
                    },
                    deadlineScheduler: { delay, work in
                        cu16DeadlineDelays.append(delay)
                        if fireDeadline {
                            work()
                            return {}
                        }
                        cu16DeadlineAction = work
                        return { cu16DeadlineAction = nil }
                    }
                )
                cu16DirectTransport = transport
                cu16DirectPlanner = planner
                if (command["mode"] as? String) == "prepare" {
                    planner.prepare { result in
                        cu16CompletionCount += 1
                        cu16Done = true
                        switch result {
                        case .success:
                            cu16LastResult = ["ok": true]
                        case .failure(let f):
                            cu16LastResult = ["ok": false, "failure": fixturePlannerFailureDict(f)]
                        }
                    }
                } else {
                    let req = CloudPlannerRequest(
                        requestID: (command["request_id"] as? String) ?? "cu16-req-1",
                        userText: (command["user_text"] as? String) ?? "click Save",
                        sceneText: (command["scene_text"] as? String) ?? "",
                        notesText: (command["notes_text"] as? String) ?? "",
                        deadlineSeconds: fixtureDouble(command["deadline_seconds"]) ?? 12.0
                    )
                    planner.propose(req) { result in
                        cu16CompletionCount += 1
                        cu16Done = true
                        switch result {
                        case .success(let outcome):
                            cu16LastResult = ["ok": true, "outcome": fixturePlannerOutcomeDict(outcome)]
                        case .failure(let f):
                            cu16LastResult = ["ok": false, "failure": fixturePlannerFailureDict(f)]
                        }
                    }
                }
                return ["ok": true, "planner_description": planner.description]
            case "cu16TriggerDeadline":
                let action = cu16DeadlineAction
                cu16DeadlineAction = nil
                action?()
                return ["ok": true, "triggered": action != nil]
            case "cu16CancelDirect":
                let lateB64 = command["late_body_base64"] as? String
                cu16DirectPlanner?.cancel(reason: "stopped")
                if let lateB64, let lateData = Data(base64Encoded: lateB64) {
                    cu16DirectTransport?.releaseHeld(sendLateData: lateData)
                } else if (command["release_held"] as? Bool) == true {
                    cu16DirectTransport?.releaseHeld()
                }
                return ["ok": true]
            case "cu16PollDirect":
                let planner = cu16DirectPlanner
                let transport = cu16DirectTransport
                return [
                    "ok": true,
                    "done": cu16Done,
                    "completion_count": cu16CompletionCount,
                    "result": cu16LastResult ?? NSNull(),
                    "last_usage": planner?.lastUsage?.summaryDictionary() ?? NSNull(),
                    "last_timings": planner?.lastTimings?.summaryDictionary() ?? NSNull(),
                    "cost_totals": planner?.costTotals.summaryDictionary() ?? NSNull(),
                    "budget": [
                        "cap": planner?.budget.capMicroUSD ?? 0,
                        "committed": planner?.budget.committedMicroUSD ?? 0,
                        "actual": planner?.budget.actualMicroUSD ?? 0,
                        "estimated_unknown": planner?.budget.estimatedUnknownMicroUSD ?? 0,
                        "remaining": planner?.budget.remainingMicroUSD ?? 0,
                        "requests": planner?.budget.requestCount ?? 0,
                    ],
                    "request_count": transport?.requestCount ?? 0,
                    "prepare_count": transport?.prepareCount ?? 0,
                    "cancel_count": transport?.cancelCount ?? 0,
                    "recorded_requests": transport?.recordedRequests ?? [],
                    "credential_read_count": cu16CredReadCount,
                    "retry_delays": cu16RetryDelays,
                    "deadline_delays": cu16DeadlineDelays,
                    "history_count": planner?.currentHistory.count ?? 0,
                    "history_json": String(decoding: DeterministicJSON.encode(.array(planner?.currentHistory ?? [])) ?? Data("[]".utf8), as: UTF8.self),
                ]
            case "cu16AgentInstallDirect":
                guard let dirPath = command["dir"] as? String else {
                    return ["ok": false, "error": "missing dir"]
                }
                agent.invalidateDirectPlanner()
                let transport = FakeDirectHTTPTransport()
                if let list = command["responses"] as? [[String: Any]] {
                    for r in list { transport.enqueue(fixtureParseScriptedResponse(r)) }
                }
                let keyStore = fixtureReceiptKeyStore(command)
                let clockNs = fixtureMakeClock(command)
                guard let store = try? FastPathReceiptStore(
                    directoryURL: URL(fileURLWithPath: dirPath, isDirectory: true),
                    keyStore: keyStore,
                    monoNs: clockNs
                ) else {
                    return ["ok": false, "error": "store_init_failed"]
                }
                stepGroupStoreRef = store
                cu16AXReadCount = 0
                cu16AXNodes = fixtureParseAXNodes(command["ax_nodes"])
                cu16AXPostWriteNodes = command["ax_post_write_nodes"] != nil
                    ? fixtureParseAXNodes(command["ax_post_write_nodes"])
                    : nil
                cu16AXTruncated = (command["ax_truncated"] as? Bool) ?? false
                cu16AXPostWriteTruncated = (command["ax_post_write_truncated"] as? Bool) ?? cu16AXTruncated
                cu16AXWindowMatched = (command["ax_window_matched"] as? Bool) ?? true
                let canaryKey = command["api_key"] as? String
                let enabled = (command["enabled"] as? Bool) ?? true
                cu16CredReadCount = 0
                cu16PlannerInstanceCount = 0
                cu16DirectTransport = transport
                agent.directAPIEnabled = { enabled }
                let dailyCapMode = (command["daily_cap_mode"] as? String) ?? "valid"
                agent.directDailyCapProvider = {
                    switch dailyCapMode {
                    case "missing": return .missing
                    case "invalid": return .invalid("Daily spend cap must be greater than zero.")
                    default: return .valid(CloudSpendLimits.defaultDailyCapMicroUSD)
                    }
                }
                let runCap = fixtureInt(command["cap_micro_usd"]) ?? CloudSpendLimits.defaultRunCapMicroUSD
                let dailyCap = fixtureInt(command["daily_cap_micro_usd"]) ?? max(CloudSpendLimits.defaultDailyCapMicroUSD, runCap)
                let ledgerURL = (command["ledger_path"] as? String).map { URL(fileURLWithPath: $0) }
                let sharedLedger = CloudSpendLedger(
                    fileURL: ledgerURL,
                    limits: CloudSpendLimits(runCapMicroUSD: runCap, dailyCapMicroUSD: dailyCap)
                )
                agent.directAXTreeReader = { _, _ in
                    cu16AXReadCount += 1
                    let wrote = (stepGroupDriver?.dispatchedCalls.isEmpty == false)
                    if wrote, let post = cu16AXPostWriteNodes {
                        return DirectAXTreeSnapshot(
                            nodes: post,
                            truncated: cu16AXPostWriteTruncated,
                            windowMatched: cu16AXWindowMatched
                        )
                    }
                    return DirectAXTreeSnapshot(
                        nodes: cu16AXNodes,
                        truncated: cu16AXTruncated,
                        windowMatched: cu16AXWindowMatched
                    )
                }
                agent.directAPIReceiptStore = store
                agent.directAPIRunCapMicroUSD = runCap
                agent.directAPIMaxPlanningTurns = fixtureInt(command["max_planning_turns"]) ?? 8
                agent.directPlannerFactory = {
                    cu16PlannerInstanceCount += 1
                    let planner = AnthropicDirectPlanner(
                        transport: transport,
                        credentialProvider: {
                            cu16CredReadCount += 1
                            return canaryKey
                        },
                        isEnabled: { agent.directAPIEnabled() },
                        ledger: sharedLedger
                    )
                    cu16DirectPlanner = planner
                    return planner
                }
                return ["ok": true]
            case "cu16AgentPushResponse":
                guard let dict = command["response"] as? [String: Any] else {
                    return ["ok": false, "error": "missing response"]
                }
                cu16DirectTransport?.enqueue(fixtureParseScriptedResponse(dict))
                return ["ok": true]
            case "cu16AgentReleaseStream":
                if let b64 = command["late_body_base64"] as? String, let d = Data(base64Encoded: b64) {
                    cu16DirectTransport?.releaseHeld(sendLateData: d)
                } else {
                    cu16DirectTransport?.releaseHeld()
                }
                return ["ok": true]
            case "cu16AgentPause":
                agent.pause()
                return ["ok": true]
            case "cu16AgentResume":
                agent.resume()
                return ["ok": true]
            case "cu16SeedCarried":
                let text = (command["text"] as? String) ?? "carried message"
                agent.devSeedCarriedOwnerMessage(text)
                return ["ok": true]
            case "cu16AgentDirectState":
                let stateCount = stepGroupDriver?.stateCalls.count ?? 0
                let dispatched = stepGroupDriver?.dispatchedCalls ?? []
                let tools = dispatched.compactMap { $0["tool"] as? String }
                return [
                    "ok": true,
                    "phase": "\(agent.phase)",
                    "paused": agent.paused,
                    "message": agent.message,
                    "steps": agent.steps.map(\.text),
                    "direct_run_active": agent.directRunActive,
                    "last_error": agent.lastDirectRunError.map(fixturePlannerFailureDict) ?? NSNull(),
                    "cost_totals": agent.lastPlannerCostTotals.summaryDictionary(),
                    "planner_instance_count": cu16PlannerInstanceCount,
                    "request_count": cu16DirectTransport?.requestCount ?? 0,
                    "cancel_count": cu16DirectTransport?.cancelCount ?? 0,
                    "recorded_requests": cu16DirectTransport?.recordedRequests ?? [],
                    "credential_read_count": cu16CredReadCount,
                    "ax_read_count": cu16AXReadCount,
                    "budget": [
                        "cap": cu16DirectPlanner?.budget.capMicroUSD ?? 0,
                        "committed": cu16DirectPlanner?.budget.committedMicroUSD ?? 0,
                        "actual": cu16DirectPlanner?.budget.actualMicroUSD ?? 0,
                        "remaining": cu16DirectPlanner?.budget.remainingMicroUSD ?? 0,
                        "requests": cu16DirectPlanner?.budget.requestCount ?? 0,
                    ],
                    "calls_in_flight": cu16DirectPlanner?.ledger.callsInFlight ?? 0,
                    "ledger": cu16DirectPlanner.map { $0.ledger.snapshot(runID: $0.runID).summaryDictionary() } ?? NSNull(),
                    "last_reserved": cu16DirectPlanner?.lastReservedMicroUSD.map { $0 as Any } ?? NSNull(),
                    "last_settled": cu16DirectPlanner?.lastSettledMicroUSD.map { $0 as Any } ?? NSNull(),
                    "last_unknown": cu16DirectPlanner?.lastUnknownMicroUSD.map { $0 as Any } ?? NSNull(),
                    "last_refusal_limit": cu16DirectPlanner?.lastRefusalLimit?.rawValue ?? NSNull(),
                    "last_usage_conflict": cu16DirectPlanner?.lastUsageConflict ?? false,
                    "driver_state_count": stateCount,
                    "driver_write_count": dispatched.count,
                    "driver_tools": tools,
                ]
            case "cu16DirectAXReaderCheck":
                let nodes = fixtureParseAXNodes(command["nodes"])
                let truncated = (command["truncated"] as? Bool) ?? false
                let windowMatched = (command["window_matched"] as? Bool) ?? true
                let modeRaw = (command["mode"] as? String) ?? "value_is"
                let role = ControlGroundingNormalizer.normalizeRole((command["role"] as? String) ?? "AXTextField")
                let name = ControlGroundingNormalizer.normalizeName((command["name"] as? String) ?? "Password")
                let expected = (command["expected"] as? String) ?? ""
                let baselineCount = fixtureInt(command["baseline_count"]) ?? 0
                let mode: DirectAXStepReader.Mode
                switch modeRaw {
                case "present": mode = .present(role: role, name: name)
                case "absent": mode = .absent(role: role, name: name)
                case "type_text_increased":
                    mode = .typeTextIncreased(
                        role: role, name: name, ancestorName: nil, needle: expected, baselineCount: baselineCount
                    )
                default:
                    mode = .valueIs(role: role, name: name, ancestorName: nil, expected: expected)
                }
                let reader = DirectAXStepReader(
                    readerID: "direct_ax_1",
                    supportedField: "state",
                    targetPID: 100,
                    targetBounds: CGRect(x: 120, y: 80, width: 600, height: 400),
                    mode: mode,
                    treeReader: { _, _ in
                        DirectAXTreeSnapshot(nodes: nodes, truncated: truncated, windowMatched: windowMatched)
                    },
                    clockNs: { 100 }
                )
                let checkOp: VerificationCheckOp
                switch modeRaw {
                case "present": checkOp = .exists
                case "absent": checkOp = .absent
                case "type_text_increased": checkOp = .contains
                default: checkOp = .eq
                }
                let check = VerificationCheck(
                    readerKind: .ax,
                    readerID: "direct_ax_1",
                    subject: "step1",
                    field: "state",
                    op: checkOp
                )
                let verdict = reader.read(check: check, notBeforeNs: 0, deadlineNs: 1_000)
                return [
                    "ok": true,
                    "state": verdict?.state.rawValue ?? "nil",
                    "evidence_ref": verdict?.evidenceRef ?? NSNull(),
                    "proven_absent": verdict?.provenAbsent ?? false,
                ]
            case "cu16AgentResetDirect":
                agent.invalidateDirectPlanner()
                agent.directAPIEnabled = { CloudPlannerSettings.isDirectAPIEnabled() }
                agent.directDailyCapProvider = { CloudPlannerSettings.dailyCapMicroUSD() }
                agent.directPlannerFactory = nil
                agent.directAXTreeReader = DirectAXPlanBuilder.liveReadTree
                agent.directAPIReceiptStore = nil
                cu16DirectTransport = nil
                cu16DirectPlanner = nil
                cu16AXNodes = []
                cu16AXPostWriteNodes = nil
                cu16AXTruncated = false
                cu16AXPostWriteTruncated = false
                cu16AXWindowMatched = true
                cu16PlannerInstanceCount = 0
                return ["ok": true]
            case "cu16CLISessionMeasure":
                var tick = 10.0
                let adapter = CLIPlannerAdapter(clock: { tick })
                adapter.beginTurn(sentAt: tick)
                tick = 10.05
                adapter.observeEvent(["type": "system", "model": "claude-haiku-5-5"], at: tick)
                tick = 10.12
                adapter.observeEvent([
                    "type": "assistant",
                    "message": [
                        "model": "claude-haiku-5-5",
                        "content": [["type": "tool_use", "id": "t1", "name": "mcp__cua__click", "input": [:]]],
                    ],
                ], at: tick)
                tick = 10.14
                adapter.noteDispatch(at: tick)
                let cancelled = (command["cancelled"] as? Bool) ?? false
                if cancelled {
                    adapter.cancel(reason: "stopped")
                } else {
                    tick = 10.30
                    adapter.observeEvent([
                        "type": "result",
                        "subtype": "success",
                        "is_error": false,
                        "usage": [
                            "input_tokens": 120,
                            "cache_creation_input_tokens": 0,
                            "cache_read_input_tokens": 900,
                            "output_tokens": 45,
                        ],
                    ], at: tick)
                }
                return [
                    "ok": true,
                    "route": adapter.route.rawValue,
                    "cost_basis": adapter.costBasis.rawValue,
                    "outcome": adapter.lastOutcome,
                    "timings": adapter.lastTimings?.summaryDictionary() ?? NSNull(),
                    "usage": adapter.lastUsage?.summaryDictionary() ?? NSNull(),
                    "cost_totals": adapter.costTotals.summaryDictionary(),
                ]
            case "cu17LedgerRace":
                let rounds = fixtureInt(command["rounds"]) ?? 20
                let threadsPerRound = fixtureInt(command["threads"]) ?? 12
                let filePath = command["file_path"] as? String
                var moneyRoundSuccesses: [Int] = []
                var slotRoundSuccesses: [Int] = []
                var fileRoundSuccesses: [Int] = []

                for r in 0..<rounds {
                    // Race for the last money on one shared in-memory ledger.
                    let moneyLedger = CloudSpendLedger(
                        limits: CloudSpendLimits(runCapMicroUSD: 1_000, dailyCapMicroUSD: 1_000, maxConcurrentCalls: 16)
                    )
                    let group = DispatchGroup()
                    let startSem = DispatchSemaphore(value: 0)
                    let countLock = NSLock()
                    var moneyWins = 0
                    var threads: [Thread] = []
                    for i in 0..<threadsPerRound {
                        group.enter()
                        let t = Thread {
                            startSem.wait()
                            if case .success = moneyLedger.reserve(
                                requestID: "m-\(r)-\(i)",
                                runID: "run-m-\(r)",
                                upperBoundMicroUSD: 1_000
                            ) {
                                countLock.lock(); moneyWins += 1; countLock.unlock()
                            }
                            group.leave()
                        }
                        threads.append(t)
                        t.start()
                    }
                    for _ in 0..<threadsPerRound { startSem.signal() }
                    group.wait()
                    moneyRoundSuccesses.append(moneyWins)

                    // Race for simultaneous call slots (limit = 2).
                    let slotLedger = CloudSpendLedger(
                        limits: CloudSpendLimits(runCapMicroUSD: 50_000, dailyCapMicroUSD: 500_000, maxConcurrentCalls: 2)
                    )
                    let slotGroup = DispatchGroup()
                    let slotStart = DispatchSemaphore(value: 0)
                    var slotWins = 0
                    for i in 0..<threadsPerRound {
                        slotGroup.enter()
                        let t = Thread {
                            slotStart.wait()
                            if case .success = slotLedger.reserve(
                                requestID: "s-\(r)-\(i)",
                                runID: "run-s-\(r)",
                                upperBoundMicroUSD: 100
                            ) {
                                countLock.lock(); slotWins += 1; countLock.unlock()
                            }
                            slotGroup.leave()
                        }
                        t.start()
                    }
                    for _ in 0..<threadsPerRound { slotStart.signal() }
                    slotGroup.wait()
                    slotRoundSuccesses.append(slotWins)
                }

                // Race two separate CloudSpendLedger instances sharing one file (flock).
                if let filePath {
                    let baseURL = URL(fileURLWithPath: filePath)
                    for r in 0..<min(10, rounds) {
                        let url = baseURL.deletingLastPathComponent()
                            .appendingPathComponent("race-\(r).json")
                        let l1 = CloudSpendLedger(
                            fileURL: url,
                            limits: CloudSpendLimits(runCapMicroUSD: 1_000, dailyCapMicroUSD: 1_000, maxConcurrentCalls: 4)
                        )
                        let l2 = CloudSpendLedger(
                            fileURL: url,
                            limits: CloudSpendLimits(runCapMicroUSD: 1_000, dailyCapMicroUSD: 1_000, maxConcurrentCalls: 4)
                        )
                        let fg = DispatchGroup()
                        let fSem = DispatchSemaphore(value: 0)
                        let fLock = NSLock()
                        var wins = 0
                        fg.enter()
                        Thread {
                            fSem.wait()
                            if case .success = l1.reserve(requestID: "f1-\(r)", runID: "run-f1-\(r)", upperBoundMicroUSD: 1_000) {
                                fLock.lock(); wins += 1; fLock.unlock()
                            }
                            fg.leave()
                        }.start()
                        fg.enter()
                        Thread {
                            fSem.wait()
                            if case .success = l2.reserve(requestID: "f2-\(r)", runID: "run-f2-\(r)", upperBoundMicroUSD: 1_000) {
                                fLock.lock(); wins += 1; fLock.unlock()
                            }
                            fg.leave()
                        }.start()
                        fSem.signal(); fSem.signal()
                        fg.wait()
                        fileRoundSuccesses.append(wins)
                    }
                }
                return [
                    "ok": true,
                    "money_wins": moneyRoundSuccesses,
                    "slot_wins": slotRoundSuccesses,
                    "file_wins": fileRoundSuccesses,
                ]
            case "cu17LedgerSettlement":
                let ledger = CloudSpendLedger(
                    limits: CloudSpendLimits(runCapMicroUSD: 2_000, dailyCapMicroUSD: 5_000, maxConcurrentCalls: 2)
                )
                guard case .success = ledger.reserve(requestID: "req-1", runID: "run-1", upperBoundMicroUSD: 1_000, estimatedTokens: 500) else {
                    return ["ok": false, "error": "reserve_1_failed"]
                }
                let u100 = CloudPlannerUsage.known(freshInputTokens: 100, cacheWrite5mTokens: 0, cacheReadTokens: 0, outputTokens: 20, costBasis: .meteredAPI, model: AnthropicDirectPlanner.model, costMicroUSD: 300)
                let s1 = ledger.settle(requestID: "req-1", usage: u100)
                let sDup = ledger.settle(requestID: "req-1", usage: u100)
                let uLower = CloudPlannerUsage.known(freshInputTokens: 10, cacheWrite5mTokens: 0, cacheReadTokens: 0, outputTokens: 1, costBasis: .meteredAPI, model: AnthropicDirectPlanner.model, costMicroUSD: 100)
                let sLower = ledger.settle(requestID: "req-1", usage: uLower)
                let snapAfterLower = ledger.snapshot(runID: "run-1")
                let uHigher = CloudPlannerUsage.known(freshInputTokens: 100, cacheWrite5mTokens: 0, cacheReadTokens: 0, outputTokens: 50, costBasis: .meteredAPI, model: AnthropicDirectPlanner.model, costMicroUSD: 600)
                let sHigher = ledger.settle(requestID: "req-1", usage: uHigher)
                let snapAfterHigher = ledger.snapshot(runID: "run-1")

                // Cancelled/unknown stays at full bound until final usage replaces it once; non-final ignored.
                _ = ledger.reserve(requestID: "req-2", runID: "run-1", upperBoundMicroUSD: 800, estimatedTokens: 100)
                let slotFreedFirst = ledger.releaseCallSlot(requestID: "req-2")
                let slotFreedSecond = ledger.releaseCallSlot(requestID: "req-2")
                _ = ledger.markUnknown(requestID: "req-2")
                let releaseAfterUnknown = ledger.releaseUnused(requestID: "req-2")
                let snapUnknown = ledger.snapshot(runID: "run-1")
                let nonFinal = CloudPlannerUsage.known(freshInputTokens: 50, cacheWrite5mTokens: 0, cacheReadTokens: 0, outputTokens: 0, costBasis: .meteredAPI, model: AnthropicDirectPlanner.model, costMicroUSD: 5, isFinal: false)
                _ = ledger.settle(requestID: "req-2", usage: nonFinal)
                let snapAfterNonFinal = ledger.snapshot(runID: "run-1")
                let lateFinal = CloudPlannerUsage.known(freshInputTokens: 50, cacheWrite5mTokens: 0, cacheReadTokens: 0, outputTokens: 10, costBasis: .meteredAPI, model: AnthropicDirectPlanner.model, costMicroUSD: 250, isFinal: true)
                _ = ledger.settle(requestID: "req-2", usage: lateFinal)
                let snapAfterLateFinal = ledger.snapshot(runID: "run-1")

                // Cost above reservation pushes ledger over cap and refuses further reserve.
                _ = ledger.reserve(requestID: "req-3", runID: "run-1", upperBoundMicroUSD: 500, estimatedTokens: 100)
                let overUsage = CloudPlannerUsage.known(freshInputTokens: 100, cacheWrite5mTokens: 0, cacheReadTokens: 0, outputTokens: 100, costBasis: .meteredAPI, model: AnthropicDirectPlanner.model, costMicroUSD: 2_500, isFinal: true)
                _ = ledger.settle(requestID: "req-3", usage: overUsage)
                let snapOver = ledger.snapshot(runID: "run-1")
                let refusedOver: String
                switch ledger.reserve(requestID: "req-4", runID: "run-1", upperBoundMicroUSD: 1, estimatedTokens: 1) {
                case .success: refusedOver = "allowed"
                case .failure(let r): refusedOver = r.rawValue
                }

                // Unknown price (costMicroUSD == nil) stays unknown at full bound, never 0.
                let unpricedLedger = CloudSpendLedger(limits: CloudSpendLimits(runCapMicroUSD: 1_000, dailyCapMicroUSD: 1_000))
                _ = unpricedLedger.reserve(requestID: "req-u", runID: "run-u", upperBoundMicroUSD: 400)
                let unpricedUsage = CloudPlannerUsage.known(freshInputTokens: 10, cacheWrite5mTokens: 0, cacheReadTokens: 0, outputTokens: 10, costBasis: .meteredAPI, model: "unknown-model", costMicroUSD: nil, isFinal: true)
                _ = unpricedLedger.settle(requestID: "req-u", usage: unpricedUsage)
                let snapUnpriced = unpricedLedger.snapshot(runID: "run-u")

                func settleLabel(_ res: CloudSpendSettlementResult) -> String {
                    switch res {
                    case .settled: return "settled"
                    case .markedUnknown: return "marked_unknown"
                    case .alreadySettled: return "already_settled"
                    case .conflict: return "conflict"
                    case .released: return "released"
                    case .ignored: return "ignored"
                    }
                }
                return [
                    "ok": true,
                    "s1": settleLabel(s1),
                    "s_dup": settleLabel(sDup),
                    "s_lower": settleLabel(sLower),
                    "after_lower_actual": snapAfterLower.runActualMicroUSD,
                    "after_lower_conflicts": snapAfterLower.conflictCount,
                    "s_higher": settleLabel(sHigher),
                    "after_higher_actual": snapAfterHigher.runActualMicroUSD,
                    "after_higher_conflicts": snapAfterHigher.conflictCount,
                    "slot_freed_first": slotFreedFirst,
                    "slot_freed_second": slotFreedSecond,
                    "release_after_unknown": settleLabel(releaseAfterUnknown),
                    "unknown_before_late": snapUnknown.runUnknownMicroUSD,
                    "unknown_after_non_final": snapAfterNonFinal.runUnknownMicroUSD,
                    "unknown_after_late_final": snapAfterLateFinal.runUnknownMicroUSD,
                    "actual_after_late_final": snapAfterLateFinal.runActualMicroUSD,
                    "over_cap": snapOver.overCap,
                    "over_committed": snapOver.runCommittedMicroUSD,
                    "refused_after_over": refusedOver,
                    "unpriced_unknown": snapUnpriced.runUnknownMicroUSD,
                    "unpriced_actual": snapUnpriced.runActualMicroUSD,
                ]
            case "cu17BranchSharedRun":
                let ledger = CloudSpendLedger(
                    limits: CloudSpendLimits(runCapMicroUSD: 1_000, dailyCapMicroUSD: 5_000, maxConcurrentCalls: 2)
                )
                let b1 = AnthropicDirectPlanner(transport: FakeDirectHTTPTransport(), ledger: ledger, runID: "shared-run")
                let b2 = AnthropicDirectPlanner(transport: FakeDirectHTTPTransport(), ledger: ledger, runID: "shared-run")
                guard case .success = ledger.reserve(requestID: "b1-req-1", runID: "shared-run", upperBoundMicroUSD: 700) else {
                    return ["ok": false, "error": "reserve_failed"]
                }
                // Branch 2 calls resetRun with a much larger cap: must NOT reset or raise the run cap.
                b2.resetRun(capMicroUSD: 50_000)
                let b2Cap = b2.budget.capMicroUSD
                let b2Remaining = b2.budget.remainingMicroUSD
                let refused: String
                switch ledger.reserve(requestID: "b2-req-1", runID: "shared-run", upperBoundMicroUSD: 400) {
                case .success: refused = "allowed"
                case .failure(let r): refused = r.rawValue
                }
                return [
                    "ok": true,
                    "b1_cap": b1.budget.capMicroUSD,
                    "b2_cap": b2Cap,
                    "b2_remaining": b2Remaining,
                    "b2_refused": refused,
                ]
            case "cu17RestartAndClock":
                guard let baseDir = command["dir"] as? String else {
                    return ["ok": false, "error": "missing dir"]
                }
                let dirURL = URL(fileURLWithPath: baseDir, isDirectory: true)
                let tz = TimeZone(identifier: "UTC")!
                let day2 = Date(timeIntervalSince1970: 1_767_225_600) // 2026-01-01
                let day1 = Date(timeIntervalSince1970: 1_767_139_200) // 2025-12-31
                let day3 = Date(timeIntervalSince1970: 1_767_312_000) // 2026-01-02
                var wallNow = day2
                let url = dirURL.appendingPathComponent("ledger.json")
                let l1 = CloudSpendLedger(
                    fileURL: url,
                    limits: CloudSpendLimits(runCapMicroUSD: 5_000, dailyCapMicroUSD: 10_000),
                    wallClock: { wallNow },
                    timeZone: tz
                )
                guard case .success = l1.reserve(requestID: "open-1", runID: "run-1", upperBoundMicroUSD: 1_200) else {
                    return ["ok": false, "error": "open_reserve_failed"]
                }
                _ = l1.reserve(requestID: "paid-1", runID: "run-1", upperBoundMicroUSD: 800)
                let paidUsage = CloudPlannerUsage.known(freshInputTokens: 10, cacheWrite5mTokens: 0, cacheReadTokens: 0, outputTokens: 10, costBasis: .meteredAPI, model: AnthropicDirectPlanner.model, costMicroUSD: 500)
                _ = l1.settle(requestID: "paid-1", usage: paidUsage)

                // Restart: open reservation counts as unknown at full bound.
                let l2 = CloudSpendLedger(
                    fileURL: url,
                    limits: CloudSpendLimits(runCapMicroUSD: 5_000, dailyCapMicroUSD: 10_000),
                    wallClock: { wallNow },
                    timeZone: tz
                )
                let rec = l2.recover()
                let recSnap: CloudSpendSnapshot?
                if case .success(let s) = rec { recSnap = s } else { recSnap = nil }

                // Clock set backwards must NOT reset day's total.
                wallNow = day1
                let backSnap: CloudSpendSnapshot?
                if case .success(let s) = l2.recover() { backSnap = s } else { backSnap = nil }

                // Clock moved forward to next day resets settled day total and leaves the unknown charge on its own day.
                wallNow = day3
                let nextSnap: CloudSpendSnapshot?
                if case .success(let s) = l2.recover() { nextSnap = s } else { nextSnap = nil }

                // A changed cap keeps the day's spending instead of locking the owner out.
                let recapped = CloudSpendLedger(
                    fileURL: url,
                    limits: CloudSpendLimits(runCapMicroUSD: 5_000, dailyCapMicroUSD: 20_000),
                    wallClock: { day2 },
                    timeZone: tz
                )
                let recapSnap: CloudSpendSnapshot?
                if case .success(let s) = recapped.recover() { recapSnap = s } else { recapSnap = nil }

                // Another copy of the app holding the file lock must not hang this one.
                let holder = Darwin.open(url.path + ".lock", O_RDWR)
                _ = flock(holder, LOCK_EX)
                let lockStart = ProcessInfo.processInfo.systemUptime
                let lockedRefusal: String
                switch l2.reserve(requestID: "locked-1", runID: "run-2", upperBoundMicroUSD: 1) {
                case .success: lockedRefusal = "allowed"
                case .failure(let r): lockedRefusal = r.rawValue
                }
                let lockWait = ProcessInfo.processInfo.systemUptime - lockStart
                _ = flock(holder, LOCK_UN)
                _ = Darwin.close(holder)

                // Verify file permissions are 0600 and file contains no prompt/canary.
                let rawText = (try? String(contentsOf: url, encoding: .utf8)) ?? ""
                var fileStat = stat()
                let fileMode = Darwin.lstat(url.path, &fileStat) == 0 ? Int(fileStat.st_mode & 0o777) : -1

                // Damaged file refuses metered work.
                let damagedURL = dirURL.appendingPathComponent("damaged.json")
                try? Data("{not valid json".utf8).write(to: damagedURL)
                try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: damagedURL.path)
                let damagedLedger = CloudSpendLedger(fileURL: damagedURL, limits: CloudSpendLimits(runCapMicroUSD: 1_000, dailyCapMicroUSD: 5_000))
                let damagedRefusal: String
                switch damagedLedger.reserve(requestID: "d-1", runID: "r-1", upperBoundMicroUSD: 100) {
                case .success: damagedRefusal = "allowed"
                case .failure(let r): damagedRefusal = r.rawValue
                }

                // Wrong permissions (0644) refuses metered work.
                let permURL = dirURL.appendingPathComponent("perm.json")
                let permLedger = CloudSpendLedger(fileURL: permURL, limits: CloudSpendLimits(runCapMicroUSD: 1_000, dailyCapMicroUSD: 5_000))
                _ = permLedger.reserve(requestID: "p-1", runID: "r-1", upperBoundMicroUSD: 100)
                try? FileManager.default.setAttributes([.posixPermissions: 0o644], ofItemAtPath: permURL.path)
                let permLedger2 = CloudSpendLedger(fileURL: permURL, limits: CloudSpendLimits(runCapMicroUSD: 1_000, dailyCapMicroUSD: 5_000))
                let permRefusal: String
                switch permLedger2.reserve(requestID: "p-2", runID: "r-1", upperBoundMicroUSD: 100) {
                case .success: permRefusal = "allowed"
                case .failure(let r): permRefusal = r.rawValue
                }

                return [
                    "ok": true,
                    "file_mode": fileMode,
                    "raw_text": rawText,
                    "restarted_unknown": recSnap?.dayUnknownMicroUSD ?? -1,
                    "restarted_actual": recSnap?.dayActualMicroUSD ?? -1,
                    "restarted_committed": recSnap?.dayCommittedMicroUSD ?? -1,
                    "back_clock_regressed": backSnap?.clockRegressed ?? false,
                    "back_committed": backSnap?.dayCommittedMicroUSD ?? -1,
                    "back_day_key": backSnap?.dayKey ?? "",
                    "next_actual": nextSnap?.dayActualMicroUSD ?? -1,
                    "next_unknown": nextSnap?.dayUnknownMicroUSD ?? -1,
                    "next_day_key": nextSnap?.dayKey ?? "",
                    "recap_remaining": recapSnap?.dayRemainingMicroUSD ?? -1,
                    "locked_refusal": lockedRefusal,
                    "lock_wait": lockWait,
                    "damaged_refusal": damagedRefusal,
                    "perm_refusal": permRefusal,
                ]
            case "cu17RetryAfterBranches":
                guard let okB64 = command["ok_body_base64"] as? String,
                      let okBody = Data(base64Encoded: okB64) else {
                    return ["ok": false, "error": "missing ok_body_base64"]
                }
                var now = 10.0
                let ledger = CloudSpendLedger(
                    limits: CloudSpendLimits(runCapMicroUSD: 50_000, dailyCapMicroUSD: 500_000, maxConcurrentCalls: 2),
                    clock: { now }
                )
                let tA = FakeDirectHTTPTransport()
                tA.enqueue(FakeDirectScriptedResponse(statusCode: 429, headers: ["retry-after": "1.5"], connectionReused: nil, bodyBytes: Data("{}".utf8), errorBeforeOutput: false, errorAfterOutput: false, holdAfterFirstChunk: false, holdBeforeResponse: false, splitSize: 0))
                tA.enqueue(FakeDirectScriptedResponse(statusCode: 200, headers: [:], connectionReused: true, bodyBytes: okBody, errorBeforeOutput: false, errorAfterOutput: false, holdAfterFirstChunk: false, holdBeforeResponse: false, splitSize: 0))

                var aDelays: [Double] = []
                var aSlotsDuringWait: [Int] = []
                var aPendingRetry: (() -> Void)?
                let pA = AnthropicDirectPlanner(
                    transport: tA,
                    credentialProvider: { "test-key-123456" },
                    isEnabled: { true },
                    ledger: ledger,
                    runID: "run-a",
                    clock: { now },
                    callbackQueue: DispatchQueue(label: "cu17.cb.a"),
                    retryScheduler: { delay, work in
                        aDelays.append(delay)
                        aSlotsDuringWait.append(ledger.callsInFlight)
                        aPendingRetry = work
                        return { aPendingRetry = nil }
                    },
                    deadlineScheduler: { _, _ in {} }
                )
                let semA = DispatchSemaphore(value: 0)
                var aOutcomeOK = false
                pA.propose(CloudPlannerRequest(requestID: "ra-1", userText: "first", deadlineSeconds: 10.0)) { res in
                    if case .success = res { aOutcomeOK = true }
                    semA.signal()
                }

                // Branch B tries to send at t=10.5 (before retryAfterUntil=11.5): must wait!
                now = 10.5
                let tB = FakeDirectHTTPTransport()
                tB.enqueue(FakeDirectScriptedResponse(statusCode: 200, headers: [:], connectionReused: true, bodyBytes: okBody, errorBeforeOutput: false, errorAfterOutput: false, holdAfterFirstChunk: false, holdBeforeResponse: false, splitSize: 0))
                var bDelays: [Double] = []
                var bPendingRetry: (() -> Void)?
                let pB = AnthropicDirectPlanner(
                    transport: tB,
                    credentialProvider: { "test-key-123456" },
                    isEnabled: { true },
                    ledger: ledger,
                    runID: "run-b",
                    clock: { now },
                    callbackQueue: DispatchQueue(label: "cu17.cb.b"),
                    retryScheduler: { delay, work in
                        bDelays.append(delay)
                        bPendingRetry = work
                        return { bPendingRetry = nil }
                    },
                    deadlineScheduler: { _, _ in {} }
                )
                let semB = DispatchSemaphore(value: 0)
                var bOutcomeOK = false
                pB.propose(CloudPlannerRequest(requestID: "rb-1", userText: "second", deadlineSeconds: 10.0)) { res in
                    if case .success = res { bOutcomeOK = true }
                    semB.signal()
                }
                let bRequestsBeforeWait = tB.requestCount

                // Advance clock to 11.5 and fire both scheduled callbacks.
                now = 11.5
                let fireA = aPendingRetry; aPendingRetry = nil; fireA?()
                let fireB = bPendingRetry; bPendingRetry = nil; fireB?()
                _ = semA.wait(timeout: .now() + 2)
                _ = semB.wait(timeout: .now() + 2)

                // Wait exceeds deadline: fails at once without calling retryScheduler.
                let tLong = FakeDirectHTTPTransport()
                tLong.enqueue(FakeDirectScriptedResponse(statusCode: 429, headers: ["retry-after": "25.0"], connectionReused: nil, bodyBytes: Data("{}".utf8), errorBeforeOutput: false, errorAfterOutput: false, holdAfterFirstChunk: false, holdBeforeResponse: false, splitSize: 0))
                var longSleepCalls = 0
                let pLong = AnthropicDirectPlanner(
                    transport: tLong,
                    credentialProvider: { "test-key-123456" },
                    isEnabled: { true },
                    ledger: CloudSpendLedger(clock: { now }),
                    clock: { now },
                    callbackQueue: DispatchQueue(label: "cu17.cb.long"),
                    retryScheduler: { _, _ in longSleepCalls += 1; return {} },
                    deadlineScheduler: { _, _ in {} }
                )
                let semLong = DispatchSemaphore(value: 0)
                var longRefusal: String?
                pLong.propose(CloudPlannerRequest(requestID: "rl-1", userText: "long", deadlineSeconds: 5.0)) { res in
                    if case .failure(let f) = res { longRefusal = f.refusalLimit?.rawValue }
                    semLong.signal()
                }
                _ = semLong.wait(timeout: .now() + 2)

                // Stop during retry wait frees everything and cancels timer.
                var stopNow = 20.0
                let stopLedger = CloudSpendLedger(clock: { stopNow })
                let tStop = FakeDirectHTTPTransport()
                tStop.enqueue(FakeDirectScriptedResponse(statusCode: 529, headers: [:], connectionReused: nil, bodyBytes: Data("{}".utf8), errorBeforeOutput: false, errorAfterOutput: false, holdAfterFirstChunk: false, holdBeforeResponse: false, splitSize: 0))
                var stopDelays: [Double] = []
                var stopTimerCancelled = false
                let pStop = AnthropicDirectPlanner(
                    transport: tStop,
                    credentialProvider: { "test-key-123456" },
                    isEnabled: { true },
                    ledger: stopLedger,
                    clock: { stopNow },
                    callbackQueue: DispatchQueue(label: "cu17.cb.stop"),
                    retryScheduler: { delay, _ in
                        stopDelays.append(delay)
                        return { stopTimerCancelled = true }
                    },
                    deadlineScheduler: { _, _ in {} }
                )
                let semStop = DispatchSemaphore(value: 0)
                var stopKind: String?
                pStop.propose(CloudPlannerRequest(requestID: "rs-1", userText: "stop", deadlineSeconds: 10.0)) { res in
                    if case .failure(let f) = res { stopKind = f.kind.rawValue }
                    semStop.signal()
                }
                pStop.cancel(reason: "stopped")
                _ = semStop.wait(timeout: .now() + 2)

                // Deadline already elapsed before sending.
                let tDead = FakeDirectHTTPTransport()
                let pDead = AnthropicDirectPlanner(
                    transport: tDead,
                    credentialProvider: { "test-key-123456" },
                    isEnabled: { true },
                    ledger: CloudSpendLedger(clock: { stopNow }),
                    clock: { stopNow },
                    callbackQueue: DispatchQueue(label: "cu17.cb.dead")
                )
                let semDead = DispatchSemaphore(value: 0)
                var deadRefusal: String?
                pDead.propose(CloudPlannerRequest(requestID: "rd-1", userText: "dead", deadlineSeconds: 0)) { res in
                    if case .failure(let f) = res { deadRefusal = f.refusalLimit?.rawValue }
                    semDead.signal()
                }
                _ = semDead.wait(timeout: .now() + 2)

                return [
                    "ok": true,
                    "a_delays": aDelays,
                    "a_slots_during_wait": aSlotsDuringWait,
                    "a_requests": tA.requestCount,
                    "a_ok": aOutcomeOK,
                    "a_run_requests": ledger.snapshot(runID: "run-a").runRequestCount,
                    "b_delays": bDelays,
                    "b_requests_before_wait": bRequestsBeforeWait,
                    "b_requests_after_wait": tB.requestCount,
                    "b_ok": bOutcomeOK,
                    "slots_at_end": ledger.callsInFlight,
                    "long_sleep_calls": longSleepCalls,
                    "long_refusal": longRefusal ?? NSNull(),
                    "long_requests": tLong.requestCount,
                    "stop_delays": stopDelays,
                    "stop_timer_cancelled": stopTimerCancelled,
                    "stop_kind": stopKind ?? NSNull(),
                    "stop_slots": stopLedger.callsInFlight,
                    "default_retry_delay": CloudSpendLimits.defaultRetryDelaySeconds,
                    "dead_requests": tDead.requestCount,
                    "dead_refusal": deadRefusal ?? NSNull(),
                ]
            case "cu17SettingsAndAlert":
                let suite = "local.deskagent.cu17.\(UUID().uuidString)"
                let defaults = UserDefaults(suiteName: suite)!
                defer { defaults.removePersistentDomain(forName: suite) }
                func label(_ v: CloudPlannerSettings.DailyCapValidation) -> String {
                    switch v {
                    case .valid(let n): return "valid:\(n)"
                    case .missing: return "missing"
                    case .invalid: return "invalid"
                    }
                }
                let missing = label(CloudPlannerSettings.dailyCapMicroUSD(in: defaults))
                defaults.set("500000", forKey: CloudPlannerSettings.directDailyCapMicroUSDKey)
                let strVal = label(CloudPlannerSettings.dailyCapMicroUSD(in: defaults))
                defaults.set(true, forKey: CloudPlannerSettings.directDailyCapMicroUSDKey)
                let boolVal = label(CloudPlannerSettings.dailyCapMicroUSD(in: defaults))
                defaults.set(500000.5, forKey: CloudPlannerSettings.directDailyCapMicroUSDKey)
                let floatVal = label(CloudPlannerSettings.dailyCapMicroUSD(in: defaults))
                defaults.set(0, forKey: CloudPlannerSettings.directDailyCapMicroUSDKey)
                let zeroVal = label(CloudPlannerSettings.dailyCapMicroUSD(in: defaults))
                defaults.set(-100, forKey: CloudPlannerSettings.directDailyCapMicroUSDKey)
                let negVal = label(CloudPlannerSettings.dailyCapMicroUSD(in: defaults))
                defaults.set(CloudSpendLimits.maxDailyCapMicroUSD + 1, forKey: CloudPlannerSettings.directDailyCapMicroUSDKey)
                let hugeVal = label(CloudPlannerSettings.dailyCapMicroUSD(in: defaults))
                CloudPlannerSettings.setDailyCapMicroUSD(CloudSpendLimits.defaultDailyCapMicroUSD, in: defaults)
                let okVal = label(CloudPlannerSettings.dailyCapMicroUSD(in: defaults))

                // Verify message_start alone is NOT final usage.
                let acc = AnthropicStreamAccumulator(expectedModel: AnthropicDirectPlanner.model)
                _ = acc.apply(AnthropicSSEEvent(event: "message_start", data: "{\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"model\":\"claude-haiku-5-5\",\"usage\":{\"input_tokens\":50,\"output_tokens\":0}}}"))
                let startOnlyKnown = acc.currentUsageIfKnown() != nil

                return [
                    "ok": true,
                    "missing": missing,
                    "string": strVal,
                    "bool": boolVal,
                    "float": floatVal,
                    "zero": zeroVal,
                    "negative": negVal,
                    "huge": hugeVal,
                    "valid": okVal,
                    "alert_text": CloudSpendLimits.optInAlertInformativeText(),
                    "run_cap_formatted": CloudSpendLimits.formatUSD(CloudSpendLimits.defaultRunCapMicroUSD),
                    "daily_cap_formatted": CloudSpendLimits.formatUSD(CloudSpendLimits.defaultDailyCapMicroUSD),
                    "start_only_known": startOnlyKnown,
                    "unknown_price_cost": CloudPlannerPricing.computeCostMicroUSD(model: "unknown-model", fresh: 10, cacheWrite5m: 0, cacheRead: 0, output: 10).map { $0 as Any } ?? NSNull(),
                ]
            case "cu17DirectOffNoLedgerFile":
                guard let path = command["ledger_path"] as? String else {
                    return ["ok": false, "error": "missing ledger_path"]
                }
                let url = URL(fileURLWithPath: path)
                let ledger = CloudSpendLedger(fileURL: url)
                let existsAfterInit = FileManager.default.fileExists(atPath: url.path)
                let _ = ledger.snapshot()
                let existsAfterSnapshot = FileManager.default.fileExists(atPath: url.path)
                return [
                    "ok": true,
                    "exists_after_init": existsAfterInit,
                    "exists_after_snapshot": existsAfterSnapshot,
                ]
            case "cu18EscalationCheck":
                let pref = (command["preference"] as? String) ?? ModelRouter.auto
                let state = TaskEscalationState()
                state.noteTaskStarted(at: 10.0)
                if (command["already_escalated"] as? Bool) == true {
                    _ = state.recordEscalation(
                        reason: .sameActionFailedTwice,
                        preference: ModelRouter.auto,
                        fromModel: ModelRouter.fast,
                        toModel: ModelRouter.smart,
                        fromRoute: .cli,
                        toRoute: .cli,
                        at: 11.0,
                        turnsBefore: 1,
                        verifiedCount: 0,
                        remainingCount: 0
                    )
                }
                if let verifiedList = command["verified"] as? [[String: Any]] {
                    for (idx, item) in verifiedList.enumerated() {
                        state.recordVerifiedStep(VerifiedStepRecord(
                            verb: (item["verb"] as? String) ?? "click",
                            role: (item["role"] as? String) ?? "AXButton",
                            name: (item["name"] as? String) ?? "",
                            ancestorName: item["ancestor"] as? String,
                            value: item["value"] as? String,
                            result: (item["result"] as? String) ?? "verified",
                            stepIndex: idx
                        ))
                    }
                }
                let events = (command["events"] as? [[String: Any]]) ?? []
                var decisions: [[String: Any]] = []
                for ev in events {
                    let code = (ev["code"] as? String) ?? ""
                    let effectKnown = (ev["effect_known"] as? Bool) ?? true
                    let reviewRequired = (ev["review_required"] as? Bool) ?? false
                    let hasUnresolved = (ev["unresolved_receipt"] as? Bool) ?? false
                    let conflict: ObservedSourceConflict?
                    if let c = ev["conflict"] as? [String: Any] {
                        conflict = ObservedSourceConflict(
                            readerKindA: (c["reader_a"] as? String) ?? "",
                            readerKindB: (c["reader_b"] as? String) ?? "",
                            subject: (c["subject"] as? String) ?? "",
                            field: (c["field"] as? String) ?? "",
                            valueDigestA: (c["digest_a"] as? String) ?? "",
                            valueDigestB: (c["digest_b"] as? String) ?? ""
                        )
                    } else {
                        conflict = nil
                    }
                    let metrics: ObservedLayoutMetrics?
                    if let m = ev["layout"] as? [String: Any] {
                        metrics = ObservedLayoutMetrics(
                            elementCount: fixtureInt(m["elements"]) ?? 0,
                            maxDepth: fixtureInt(m["depth"]) ?? 0,
                            containerCount: fixtureInt(m["containers"]) ?? 0,
                            isTruncated: (m["truncated"] as? Bool) ?? false,
                            opaqueRegionFraction: (m["opaque"] as? Double) ?? 0.0
                        )
                    } else {
                        metrics = nil
                    }
                    let stuck: StuckReason?
                    switch ev["stuck"] as? String {
                    case "sameActionFailedTwice": stuck = .sameActionFailedTwice(action: "click")
                    case "noVisibleChange": stuck = .noVisibleChange(actions: 3)
                    case "returnedToEarlierState": stuck = .returnedToEarlierState(times: 2)
                    default: stuck = nil
                    }
                    let decision = state.evaluateStepFailure(
                        code: code,
                        effectKnown: effectKnown,
                        reviewRequired: reviewRequired,
                        hasUnresolvedReceipt: hasUnresolved,
                        preference: pref,
                        conflict: conflict,
                        layoutMetrics: metrics,
                        stuckReason: stuck
                    )
                    switch decision {
                    case .none:
                        decisions.append(["action": "none"])
                    case .retryOnce:
                        decisions.append(["action": "retry_once"])
                    case .stopUnknownWrite:
                        decisions.append(["action": "stop_unknown_write"])
                    case .stopAfterEscalation(let r):
                        decisions.append(["action": "stop_after_escalation", "reason": r])
                    case .escalate(let r):
                        let ok = state.recordEscalation(
                            reason: r,
                            preference: pref,
                            fromModel: ModelRouter.fast,
                            toModel: ModelRouter.smart,
                            fromRoute: .directAnthropic,
                            toRoute: .cli,
                            at: 12.0,
                            turnsBefore: 2,
                            verifiedCount: state.verifiedSteps.count,
                            remainingCount: 1
                        )
                        decisions.append(["action": "escalate", "reason": r.rawValue, "recorded": ok])
                    }
                }
                var cliRefusals: [Bool] = []
                if let probe = command["cli_probe"] as? [String: Any] {
                    for _ in 0..<2 {
                        cliRefusals.append(state.refuseRepeatOnce(
                            tool: (probe["tool"] as? String) ?? "",
                            input: (probe["input"] as? [String: Any]) ?? [:]
                        ))
                    }
                }
                return [
                    "ok": true,
                    "escalated": state.escalated,
                    "reason": state.reason?.rawValue ?? NSNull(),
                    "decisions": decisions,
                    "cli_refusals": cliRefusals,
                    "all_reasons": EscalationReason.allCases.map(\.rawValue),
                    "all_non_reasons": EscalationNonReason.allCases.map(\.rawValue),
                ]
            case "cu18HandoffCheck":
                let reasonRaw = (command["reason"] as? String) ?? EscalationReason.failedVerifiedRepair.rawValue
                let reason = EscalationReason(rawValue: reasonRaw) ?? .failedVerifiedRepair
                let ownerRequest = (command["owner_request"] as? String) ?? ""
                let secrets = (command["register_secrets"] as? [String]) ?? []
                for s in secrets { CloudPrivacy.registerSecret(s) }
                defer { if !secrets.isEmpty { CloudPrivacy.clearSecrets() } }
                let verified = ((command["verified"] as? [[String: Any]]) ?? []).enumerated().map { idx, item in
                    VerifiedStepRecord(
                        verb: (item["verb"] as? String) ?? "click",
                        role: (item["role"] as? String) ?? "AXButton",
                        name: (item["name"] as? String) ?? "",
                        result: (item["result"] as? String) ?? "verified",
                        stepIndex: idx
                    )
                }
                let failed: FailedStepRecord?
                if let f = command["failed"] as? [String: Any] {
                    failed = FailedStepRecord(
                        verb: (f["verb"] as? String) ?? "click",
                        role: (f["role"] as? String) ?? "AXButton",
                        name: (f["name"] as? String) ?? "",
                        code: (f["code"] as? String) ?? "failed",
                        stepIndex: fixtureInt(f["index"])
                    )
                } else {
                    failed = nil
                }
                let remaining = ((command["remaining"] as? [[String: Any]]) ?? []).map { item in
                    RemainingStepRecord(
                        verb: (item["verb"] as? String) ?? "click",
                        role: (item["role"] as? String) ?? "AXButton",
                        name: (item["name"] as? String) ?? ""
                    )
                }
                let tried = (command["tried"] as? [String]) ?? []
                let handoff = EscalationHandoff.build(
                    reason: reason,
                    ownerRequest: ownerRequest,
                    verifiedSteps: verified,
                    failedStep: failed,
                    remainingSteps: remaining,
                    tried: tried
                )
                return [
                    "ok": true,
                    "handoff": handoff,
                    "length": handoff.count,
                    "max_chars": EscalationHandoff.maxChars,
                ]
            case "cu18AgentEscalationState":
                return [
                    "ok": true,
                    "escalated": agent.taskEscalation.escalated,
                    "reason": agent.taskEscalation.reason?.rawValue ?? NSNull(),
                    "from_model": agent.taskEscalation.fromModel ?? NSNull(),
                    "to_model": agent.taskEscalation.toModel ?? NSNull(),
                    "from_route": agent.taskEscalation.fromRoute?.rawValue ?? NSNull(),
                    "to_route": agent.taskEscalation.toRoute?.rawValue ?? NSNull(),
                    "verified_count": agent.taskEscalation.verifiedSteps.count,
                    "turns_before": agent.taskEscalation.turnsBefore,
                    "turns_after": agent.taskEscalation.turnsAfter,
                    "model_pref": agent.model,
                    "desired_model": agent.desiredModel,
                    "stuck_stepped_up": fixtureStuckDetector(agent)?.steppedUp ?? false,
                ]
            case "cu20DefaultLimitCheck":
                let coord = TaskCoordinator()
                do {
                    let w1 = try coord.createWorker(gates: [PassThroughGate()])
                    var secondError = ""
                    var secondCreated = false
                    do {
                        _ = try coord.createWorker(gates: [PassThroughGate()])
                        secondCreated = true
                    } catch {
                        secondError = error.localizedDescription
                    }
                    let unproven = TaskCoordinator(maxWorkers: 2, driverSessionsProven: false)
                    var unprovenSecondCreated = false
                    var unprovenError = ""
                    do {
                        let only = try unproven.createWorker(gates: [PassThroughGate()])
                        try withExtendedLifetime(only) {
                            _ = try unproven.createWorker(gates: [PassThroughGate()])
                            unprovenSecondCreated = true
                        }
                    } catch {
                        unprovenError = error.localizedDescription
                    }
                    let result: [String: Any] = [
                        "ok": true,
                        "default_max": coord.maxWorkers,
                        "default_proven": coord.driverSessionsProven,
                        "first_id": w1.workerID,
                        "first_uses_default": w1.usesDefaultDriverSession,
                        "first_session_id": w1.driverSessionID as Any? ?? NSNull(),
                        "second_created": secondCreated,
                        "second_error": secondError,
                        "unproven_max": unproven.maxWorkers,
                        "unproven_second_created": unprovenSecondCreated,
                        "unproven_error": unprovenError,
                        "count": coord.registeredWorkerCount,
                    ]
                    coord.shutdown()
                    unproven.shutdown()
                    return result
                } catch {
                    coord.shutdown()
                    return ["ok": false, "error": error.localizedDescription]
                }
            case "cu20Setup":
                cu20Coordinator?.shutdown()
                cu20Workers.removeAll()
                cu20LogDirs.removeAll()
                cu20Permits = DrawPermitStore()
                cu20CancelOwners.removeAll()
                cu20ReleasedOwners.removeAll()
                cu20DevEvents.removeAll()
                cu20Phases.removeAll()
                cu20Steps.removeAll()
                cu20ReceiptFactoryCalls = 0
                cu20ReceiptNotices.removeAll()
                cu20DirectTransports.removeAll()
                cu20DirectBodies.removeAll()
                cu20FrontGates.removeAll()
                cu20DocGates.removeAll()
                cu20SpeakingGates.removeAll()
                cu20ClickGates.removeAll()
                let basePath = (command["dir"] as? String) ?? NSTemporaryDirectory()
                let baseURL = URL(fileURLWithPath: basePath, isDirectory: true)
                // `single` is the app's own setup: one worker.
                let single = (command["single"] as? Bool) ?? false
                let coord = single
                    ? TaskCoordinator()
                    : twoWorkerCoordinator()
                let receiptDir = baseURL.appendingPathComponent("receipts", isDirectory: true)
                for key in single ? ["A"] : ["A", "B"] {
                    let logsDir = baseURL.appendingPathComponent("runs-\(key)", isDirectory: true)
                    cu20LogDirs[key] = logsDir
                    let useRealGates = (command["realGates"] as? Bool) ?? false
                    let log = RunLog(
                        directory: logsDir,
                        stateFileSuffix: key == "A" ? nil : "worker-\(key)",
                        workerID: key == "A" ? nil : "worker-\(key)"
                    )
                    cu20RunLogs[key] = log
                    // With real gates the worker wires its own, as in the app.
                    let w = try! coord.createWorker(runLog: log, gates: useRealGates ? nil : [PassThroughGate()])
                    if useRealGates {
                        cu20SpeakingGates[key] = w.speakingGate
                        cu20DocGates[key] = w.gates.compactMap { $0 as? DocumentGuard }.first
                        cu20FrontGates[key] = w.gates.compactMap { $0 as? FrontWindowGate }.first
                        cu20ClickGates[key] = w.gates.compactMap { $0 as? PanelClickGate }.first
                    }
                    w.drawEnvironment = { owner in ["DESKAGENT_DRAW_TOKEN": "draw-\(owner)"] }
                    w.releaseDrawCredentials = { owner in cu20ReleasedOwners.append(owner) }
                    w.drawPermits = cu20Permits
                    w.cancelDrawingForOwner = { owner in cu20CancelOwners.append(owner) }
                    w.changeSignalSource = nil
                    w.instantReceiptStoreFactory = {
                        cu20ReceiptLock.lock()
                        cu20ReceiptFactoryCalls += 1
                        cu20ReceiptLock.unlock()
                        return try FastPathReceiptStore(
                            directoryURL: receiptDir,
                            keyStore: InMemoryReceiptKeyStore()
                        )
                    }
                    cu20Phases[key] = []
                    cu20Steps[key] = []
                    cu20DevEvents[key] = []
                    w.onPhaseChanged = { p in cu20Phases[key]?.append("\(p)") }
                    w.onStep = { s in cu20Steps[key]?.append(s) }
                    #if DESKAGENT_DEV_HARNESS
                    w.onDevToolEvent = { row in cu20DevEvents[key]?.append(row) }
                    #endif
                    if useRealGates, let dg = cu20DocGates[key], let fw = cu20FrontGates[key] {
                        dg.isDocument = { args in
                            (args["bundle_id"] as? String) == "com.apple.TextEdit"
                        }
                        dg.hasText = { _, _ in true }
                        fw.frontmostPid = { 100 }
                        fw.windows = {
                            [
                                FrontWindowInfo(windowID: 101, pid: 100, layer: 0,
                                                bounds: CGRect(x: 0, y: 0, width: 600, height: 400),
                                                isOnScreen: true, ownerName: "AppA", title: "A", zIndex: 0),
                                FrontWindowInfo(windowID: 201, pid: 200, layer: 0,
                                                bounds: CGRect(x: 620, y: 0, width: 600, height: 400),
                                                isOnScreen: true, ownerName: "AppB", title: "B", zIndex: 1),
                            ]
                        }
                        fw.allWindows = fw.windows
                        fw.runningApps = {
                            [
                                FrontRunningApp(pid: 100, name: "AppA", bundleID: "com.example.AppA"),
                                FrontRunningApp(pid: 200, name: "AppB", bundleID: "com.example.AppB"),
                            ]
                        }
                    }
                    cu20Workers[key] = w
                }
                cu20Coordinator = coord
                return ["ok": true, "A": cu20WorkerState("A"), "B": cu20WorkerState("B")]
            case "twoTaskSetup":
                // Two workers wired as in the app. Only `live` uses the real screen; the
                // rehearsal takes the window in front from a file the fake driver writes.
                let live = (command["live"] as? Bool) ?? false
                let baseURL = URL(fileURLWithPath: command["dir"] as! String, isDirectory: true)
                let coord = live
                    ? TaskCoordinator(maxWorkers: 2, driverSessionsProven: true)
                    : twoWorkerCoordinator()
                if live {
                    coord.makeOwnerTakeoverSource = {
                        let source = CountingTakeoverSource()
                        source.owners = twoTaskOwners
                        twoTaskSources.append(source)
                        return source
                    }
                } else {
                    coord.makeOwnerTakeoverSource = {
                        let source = CU26FakeEventSource()
                        cu26Source = source
                        return source
                    }
                }
                let frontFile = NSHomeDirectory() + "/front"
                let frontPid: () -> pid_t? = {
                    (try? String(contentsOfFile: frontFile, encoding: .utf8)).flatMap { pid_t($0) }
                }
                let windows = (command["windows"] as? [[Int]]) ?? []
                twoTaskOwners = Dictionary(zip(windows.map { pid_t($0[0]) }, ["A", "B"])) { first, _ in first }
                let list: () -> [FrontWindowInfo] = {
                    let front = frontPid()
                    return windows.sorted { a, _ in pid_t(a[0]) == front }.enumerated().map { index, w in
                        FrontWindowInfo(windowID: w[1], pid: pid_t(w[0]), layer: 0,
                                        bounds: CGRect(x: w[1] * 10, y: 0, width: 600, height: 400),
                                        isOnScreen: true, ownerName: nil, title: nil, zIndex: index)
                    }
                }
                if !live {
                    coord.ownerTakeoverFrontmostPID = frontPid
                    coord.readOwnerTakeoverWindows = {
                        // The driver's cursor layer covers everything.
                        [OwnerTakeoverWindow(windowID: 1, pid: 777, bounds: CGRect(x: 0, y: 0, width: 2000, height: 2000))]
                            + list().map { OwnerTakeoverWindow(windowID: $0.windowID, pid: $0.pid, bounds: $0.bounds) }
                    }
                    coord.isVerifiedDriverPID = { $0 == 777 }
                }
                for key in ["A", "B"] {
                    let logs = baseURL.appendingPathComponent("runs-\(key)", isDirectory: true)
                    let suffix = key == "A" ? nil : "worker-\(key)"
                    let w = try! coord.createWorker(
                        runLog: RunLog(directory: logs, stateFileSuffix: suffix, workerID: suffix))
                    w.changeSignalSource = nil
                    w.instantReceiptStoreFactory = {
                        try FastPathReceiptStore(directoryURL: baseURL.appendingPathComponent("receipts"),
                                                 keyStore: InMemoryReceiptKeyStore())
                    }
                    if !live, let gate = w.gates.compactMap({ $0 as? FrontWindowGate }).first,
                       let clicks = w.gates.compactMap({ $0 as? PanelClickGate }).first {
                        gate.frontmostPid = frontPid
                        gate.windows = list
                        gate.allWindows = list
                        // The gate also hears this Mac's real app switches. Ignore them here,
                        // or someone using the Mac meanwhile would pause a task.
                        let isOther = gate.isOtherTaskTarget
                        gate.isOtherTaskTarget = { pid in
                            isOther(pid) || !windows.contains { pid_t($0[0]) == pid }
                        }
                        clicks.windows = list
                        clicks.allWindows = list
                        cu20FrontGates[key] = gate
                    }
                    cu20LogDirs[key] = logs
                    cu20Phases[key] = []
                    w.onPhaseChanged = { p in cu20Phases[key]?.append("\(p)") }
                    cu20Workers[key] = w
                }
                if !live {
                    var last = frontPid()
                    twoTaskFrontTimer = Timer.scheduledTimer(withTimeInterval: 0.005, repeats: true) { _ in
                        let now = frontPid()
                        guard now != last, let now else { return }
                        last = now
                        for gate in cu20FrontGates.values { gate.noteActivation(pid: now, bundleID: nil) }
                    }
                }
                cu20Coordinator = coord
                return ["ok": true, "listen_access": CGPreflightListenEventAccess()]
            case "twoTaskState":
                var seen: [String: Int] = [:]
                for source in twoTaskSources { seen.merge(source.counts) { $0 + $1 } }
                return ["ok": true, "A": cu26WorkerState("A"), "B": cu26WorkerState("B"), "input_seen": seen,
                        "owner_input": twoTaskTrail + twoTaskSources.flatMap(\.ownerTrail),
                        "now": ProcessInfo.processInfo.systemUptime,
                        "watching": twoTaskSources.last?.isRunning ?? false]
            case "cu20Prepare":
                let keys = (command["keys"] as? [String]) ?? ["A", "B"]
                for key in keys { cu20Workers[key]?.prepare() }
                return ["ok": true, "A": cu20WorkerState("A"), "B": cu20WorkerState("B")]
            case "cu20Run":
                let key = command["key"] as? String ?? "A"
                let text = command["text"] as? String ?? ""
                let context = command["context"] as? String ?? ""
                cu20Workers[key]?.run(text, context: context)
                return cu20WorkerState(key)
            case "cu20AddLive":
                let key = command["key"] as? String ?? "A"
                cu20Workers[key]?.addLiveMessage(command["text"] as? String ?? "")
                return cu20WorkerState(key)
            case "cu20Stop":
                let key = command["key"] as? String ?? "A"
                cu20Workers[key]?.stop(reason: command["reason"] as? String ?? "Stopped.")
                return cu20WorkerState(key)
            case "cu20StopAll":
                cu20Coordinator?.stopAll(reason: command["reason"] as? String ?? "Stopped.")
                return ["ok": true, "A": cu20WorkerState("A"), "B": cu20WorkerState("B")]
            case "cu20NewConversation":
                let key = command["key"] as? String ?? "A"
                cu20Workers[key]?.newConversation()
                return cu20WorkerState(key)
            case "cu20State":
                return ["ok": true, "A": cu20WorkerState("A"), "B": cu20WorkerState("B")]
            case "cu20SetFocused":
                let key = command["key"] as? String ?? "A"
                let ok = cu20Workers[key].map { cu20Coordinator?.setFocusedWorker($0) ?? false } ?? false
                return ["ok": ok, "A": cu20WorkerState("A"), "B": cu20WorkerState("B")]
            case "cu20SetSpeaking":
                let key = command["key"] as? String ?? "A"
                let speaking = (command["speaking"] as? Bool) ?? false
                if let w = cu20Workers[key] {
                    if speaking { w.speechGeneration += 1 }
                    w.speakingGate.isSpeaking = speaking
                }
                return ["ok": true, "A": cu20WorkerState("A"), "B": cu20WorkerState("B")]
            case "cu20SpeakingCheck":
                let key = command["key"] as? String ?? "B"
                let tool = command["tool"] as? String ?? "click"
                let args = command["arguments"] as? [String: Any] ?? [:]
                guard let w = cu20Workers[key] else { return ["ok": false] }
                let gate = cu20SpeakingGates[key] ?? w.speakingGate
                var decision = "none"
                var reason = ""
                gate.check(
                    tool: tool, arguments: args,
                    state: ActionState(stopped: false, toolUseID: "sp-1", startedAt: ProcessInfo.processInfo.systemUptime)
                ) { d in
                    switch d {
                    case .allow: decision = "allow"
                    case .allowWithChanges: decision = "allowWithChanges"
                    case .wait: decision = "wait"
                    case .deny(let r): decision = "deny"; reason = r
                    case .denyWithCode(let r, _): decision = "deny"; reason = r
                    }
                }
                return ["ok": true, "decision": decision, "reason": reason, "speech_generation": w.speechGeneration]
            case "cu20ObserveToken":
                let key = command["key"] as? String ?? "A"
                let token = command["token"] as? String ?? "s11111111:1"
                let pid = fixtureInt(command["pid"]) ?? 100
                let wid = fixtureInt(command["window_id"]) ?? 101
                let label = command["label"] as? String ?? "Expand"
                let response: [String: Any] = [
                    "pid": pid, "window_id": wid,
                    "snapshot_id": String(token.split(separator: ":").first ?? "s11111111"),
                    "elements": [[
                        "element_token": token,
                        "role": "AXButton",
                        "name": label,
                    ]],
                ]
                cu20SpeakingGates[key]?.observe(tool: "get_window_state", input: ["pid": pid, "window_id": wid], response: response)
                cu20DocGates[key]?.observe(tool: "get_window_state", input: ["pid": pid, "window_id": wid], response: response)
                let sem = DispatchSemaphore(value: 0)
                cu20FrontGates[key]?.postToolUse(tool: "get_window_state", toolUseID: "obs-1",
                                                 input: ["pid": pid, "window_id": wid],
                                                 response: response) { _ in sem.signal() }
                let _ = sem.wait(timeout: .now() + 0.5)
                return ["ok": true]
            case "cu20TokenInfo":
                let key = command["key"] as? String ?? "B"
                let token = command["token"] as? String ?? "s11111111:1"
                let fwKnown = cu20FrontGates[key]?.snapshotTarget(for: token) != nil
                let sgKnown = (cu20SpeakingGates[key]?.tokenInfo(token).known) ?? false
                var fwDecision = "none"
                if let fw = cu20FrontGates[key] {
                    try? fw.check(
                        tool: "click",
                        arguments: ["element_token": token],
                        state: ActionState(stopped: false, toolUseID: "tok-1", startedAt: ProcessInfo.processInfo.systemUptime)
                    ) { d in
                        switch d {
                        case .allow: fwDecision = "allow"
                        case .allowWithChanges: fwDecision = "allowWithChanges"
                        case .wait: fwDecision = "wait"
                        case .deny: fwDecision = "deny"
                        case .denyWithCode(_, let code): fwDecision = "deny:\(code)"
                        }
                    }
                }
                return ["ok": true, "front_known": fwKnown, "speaking_known": sgKnown, "front_decision": fwDecision]
            case "cu20PermitOp":
                let op = command["op"] as? String ?? "issue"
                let key = command["key"] as? String ?? "A"
                let pid = pid_t(fixtureInt(command["pid"]) ?? 100)
                let wid = fixtureInt(command["window_id"]) ?? 101
                guard let w = cu20Workers[key] else { return ["ok": false] }
                let canvas = CGRect(x: 0, y: 0, width: 100, height: 100)
                let imageSize = CGSize(width: 200, height: 200)
                switch op {
                case "issue":
                    cu20Permits.issue(DrawPermit(pid: pid, windowID: wid, canvas: canvas, imageSize: imageSize), owner: w.drawOwner)
                    return ["ok": true, "A": cu20WorkerState("A"), "B": cu20WorkerState("B")]
                case "consume":
                    let req = DrawRequest(
                        pid: pid, windowID: wid, imageSize: imageSize, canvas: canvas,
                        strokes: [DrawStrokeSpec(shape: .points([CGPoint(x: 10, y: 10), CGPoint(x: 50, y: 50)], smooth: false))],
                        speed: .normal, preserveAspect: true
                    )
                    let ok = cu20Permits.consume(for: req, windowFrame: CGRect(origin: .zero, size: imageSize),
                                                 owner: w.drawOwner, allowAnyOwner: false)
                    return ["ok": ok, "A": cu20WorkerState("A"), "B": cu20WorkerState("B")]
                case "revoke":
                    w.fastPathGrants.revokeAll()
                    return ["ok": true, "A": cu20WorkerState("A"), "B": cu20WorkerState("B")]
                default:
                    return ["ok": false, "error": "unknown_permit_op"]
                }
            case "cu20Pause":
                let key = command["key"] as? String ?? "A"
                cu20Workers[key]?.pause()
                return cu20WorkerState(key)
            case "cu20Resume":
                let key = command["key"] as? String ?? "A"
                cu20Workers[key]?.resume()
                return cu20WorkerState(key)
            case "cu20Prewarm":
                let key = command["key"] as? String ?? "A"
                cu20Workers[key]?.prewarm()
                return cu20WorkerState(key)
            case "cu20TakeEngineTogether":
                // Both need an engine in the same main-thread step; there is one spare.
                cu20Workers["A"]?.newConversation()
                cu20Workers["B"]?.prepare()
                cu20Workers["B"]?.prewarm()
                return ["ok": true, "A": cu20WorkerState("A"), "B": cu20WorkerState("B")]
            case "cu20DropWorker":
                let key = command["key"] as? String ?? "A"
                cu20SpeakingGates[key] = nil
                cu20DocGates[key] = nil
                cu20FrontGates[key] = nil
                cu20ClickGates[key] = nil
                cu20Workers[key]?.stop()
                cu20Workers[key] = nil
                return ["ok": true, "count": cu20Coordinator?.registeredWorkerCount ?? -1,
                        "focused_is_other": cu20Workers.values.contains { $0.coordinator.isFocusedWorker($0) }]
            case "cu20RequestDriverReset":
                let key = command["key"] as? String
                let requester = key.flatMap { cu20Workers[$0] }
                cu20Coordinator?.requestDriverReset(from: requester)
                return ["ok": true, "A": cu20WorkerState("A"), "B": cu20WorkerState("B")]
            case "cu20RecoverReceipts":
                let semA = DispatchSemaphore(value: 0)
                let semB = DispatchSemaphore(value: 0)
                cu20Workers["A"]?.recoverInstantReceipts { notices in
                    cu20ReceiptNotices["A"] = notices.count
                    semA.signal()
                }
                cu20Workers["B"]?.recoverInstantReceipts { notices in
                    cu20ReceiptNotices["B"] = notices.count
                    semB.signal()
                }
                let deadline = Date().addingTimeInterval(2.0)
                while (cu20ReceiptNotices["A"] == nil || cu20ReceiptNotices["B"] == nil) && Date() < deadline {
                    RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.01))
                }
                cu20ReceiptLock.lock()
                let calls = cu20ReceiptFactoryCalls
                cu20ReceiptLock.unlock()
                return [
                    "ok": true,
                    "factory_calls": calls,
                    "notices_A": cu20ReceiptNotices["A"] ?? -1,
                    "notices_B": cu20ReceiptNotices["B"] ?? -1,
                ]
            case "cu20InstallDirect":
                let key = command["key"] as? String ?? "A"
                guard let w = cu20Workers[key] else { return ["ok": false] }
                let transport = FakeDirectHTTPTransport()
                cu20DirectTransports[key] = transport
                cu20DirectBodies[key] = []
                let baseDir = cu20LogDirs[key] ?? URL(fileURLWithPath: NSTemporaryDirectory(), isDirectory: true)
                let ledger = CloudSpendLedger(
                    fileURL: baseDir.appendingPathComponent("ledger.json"),
                    limits: CloudSpendLimits(runCapMicroUSD: 50_000, dailyCapMicroUSD: 500_000)
                )
                let frames: [(String, String)] = [
                    ("message_start", #"{"type":"message_start","message":{"id":"msg_1","usage":{"input_tokens":5}}}"#),
                    ("content_block_start", #"{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"t1","name":"final_response","input":{}}}"#),
                    ("content_block_delta", #"{"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\"status\":\"done\",\"message\":\"Done.\"}"}}"#),
                    ("content_block_stop", #"{"type":"content_block_stop","index":0}"#),
                    ("message_delta", #"{"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":5}}"#),
                    ("message_stop", #"{"type":"message_stop"}"#),
                ]
                var streamText = ""
                for (event, data) in frames { streamText += "event: \(event)\ndata: \(data)\n\n" }
                let stream = Data(streamText.utf8)
                transport.enqueue(FakeDirectScriptedResponse(
                    statusCode: 200,
                    headers: [:],
                    connectionReused: false,
                    bodyBytes: stream
                ))
                w.directAPIEnabled = { true }
                w.directDailyCapProvider = { .valid(500_000) }
                w.directPlannerFactory = { [weak transport] in
                    AnthropicDirectPlanner(
                        transport: transport ?? FakeDirectHTTPTransport(),
                        credentialProvider: { "test-key-\(key)" },
                        isEnabled: { true },
                        ledger: ledger
                    )
                }
                return ["ok": true]
            case "cu20CollectDirectBodies":
                for (key, t) in cu20DirectTransports {
                    cu20DirectBodies[key] = t.rawRequestBodies.map { String(decoding: $0, as: UTF8.self) }
                }
                return ["ok": true, "bodies": cu20DirectBodies]
            case "cu20Shutdown":
                cu20Coordinator?.shutdown()
                cu20Coordinator = nil
                return ["ok": true]
            case "cu21ConfigureWorld":
                guard let coord = cu20Coordinator else { return ["ok": false] }
                let shield = FakePanelMouseShield(
                    frame: CGRect(x: 20, y: 20, width: 200, height: 120),
                    isPanelVisible: true
                )
                cu21Shield = shield
                coord.panelShield = shield
                cu21ProcessStarts = [100: 1000, 200: 2000]
                cu21ProcessStartCalls = 0
                cu21DrawCancelledEpochs = []
                cu21PendingBrings = []
                cu21FrontPid = 100
                cu21Windows = [
                    FrontWindowInfo(windowID: 101, pid: 100, layer: 0,
                                    bounds: CGRect(x: 0, y: 0, width: 600, height: 400),
                                    isOnScreen: true, ownerName: "AppA", title: "A", zIndex: 0),
                    FrontWindowInfo(windowID: 201, pid: 200, layer: 0,
                                    bounds: CGRect(x: 0, y: 0, width: 600, height: 400),
                                    isOnScreen: true, ownerName: "AppB", title: "B", zIndex: 1),
                ]
                final class CU21DelayedRaiser: WindowRaising {
                    var onBring: ((Int, Int, @escaping (Bool) -> Void) -> Void)?
                    var listFn: () -> [FrontWindowInfo] = { [] }
                    func bringToFront(pid: Int, windowID: Int, completion: @escaping (Bool) -> Void) {
                        if let onBring { onBring(pid, windowID, completion) }
                        else { completion(true) }
                    }
                    func listWindows(pid: Int?, completion: @escaping ([FrontWindowInfo]) -> Void) {
                        let list = listFn()
                        completion(pid.map { p in list.filter { Int($0.pid) == p } } ?? list)
                    }
                }
                let delayBring = (command["delayBring"] as? Bool) ?? false
                for key in ["A", "B"] {
                    guard let w = cu20Workers[key] else { continue }
                    w.groundingProcessStartNs = { pid in
                        cu21ProcessStartCalls += 1
                        return cu21ProcessStarts[pid] ?? 0
                    }
                    w.cancelDrawingForEpoch = { epoch in
                        cu21DrawCancelledEpochs.append(epoch)
                    }
                    if let fw = cu20FrontGates[key] {
                        fw.frontmostPid = { cu21FrontPid }
                        fw.windows = { cu21Windows }
                        fw.allWindows = { cu21Windows }
                        let raiser = CU21DelayedRaiser()
                        raiser.listFn = { cu21Windows }
                        raiser.onBring = { pid, _, done in
                            if delayBring {
                                cu21PendingBrings.append {
                                    cu21FrontPid = pid_t(pid)
                                    done(true)
                                }
                            } else {
                                cu21FrontPid = pid_t(pid)
                                done(true)
                            }
                        }
                        fw.raiser = raiser
                    }
                    if let cg = cu20ClickGates[key] {
                        cg.windows = { cu21Windows }
                        cg.allWindows = { cu21Windows }
                    }
                }
                return cu21LeaseSnapshot()
            case "cu21SetWorld":
                if let p = fixtureInt(command["frontPid"]) { cu21FrontPid = pid_t(p) }
                if let starts = command["processStarts"] as? [String: Any] {
                    for (k, v) in starts {
                        if let pid = Int(k), let start = fixtureInt(v) {
                            cu21ProcessStarts[pid_t(pid)] = start
                        }
                    }
                }
                if let rawWins = command["windows"] as? [[String: Any]] {
                    cu21Windows = rawWins.compactMap { entry in
                        guard let wid = fixtureInt(entry["window_id"]),
                              let pid = fixtureInt(entry["pid"]) else { return nil }
                        return FrontWindowInfo(
                            windowID: wid, pid: pid_t(pid), layer: 0,
                            bounds: CGRect(x: 0, y: 0, width: 600, height: 400),
                            isOnScreen: true,
                            ownerName: entry["owner"] as? String,
                            title: entry["title"] as? String,
                            zIndex: fixtureInt(entry["z_index"])
                        )
                    }
                }
                return cu21LeaseSnapshot()
            case "cu21CompletePendingBrings":
                let items = cu21PendingBrings
                cu21PendingBrings.removeAll()
                for item in items { item() }
                return cu21LeaseSnapshot()
            case "cu21State":
                return cu21LeaseSnapshot()
            case "cu21NoteLook":
                if let w = cu20Workers[command["key"] as? String ?? "A"] {
                    cu20Coordinator?.leases.noteFreshLookAll(workerID: w.workerID)
                }
                return cu21LeaseSnapshot()
            case "cu21SetGateLimit":
                let limit = (command["limit"] as? NSNumber)?.doubleValue ?? 7.0
                for key in ["A", "B"] {
                    cu20Workers[key]?.gateLimit = limit
                }
                return ["ok": true, "limit": limit]
            case "cu21ReservePanel":
                let key = command["key"] as? String ?? "A"
                let id = command["tool_use_id"] as? String ?? "click-1"
                let pid = fixtureInt(command["pid"]) ?? 100
                let wid = fixtureInt(command["window_id"]) ?? 101
                guard let cg = cu20ClickGates[key] else { return ["ok": false, "error": "missing_click_gate"] }
                var decision = "none"
                try? cg.check(
                    tool: "click",
                    arguments: ["pid": pid, "window_id": wid, "x": 50, "y": 50],
                    state: ActionState(stopped: false, toolUseID: id, startedAt: ProcessInfo.processInfo.systemUptime)
                ) { d in
                    switch d {
                    case .allow: decision = "allow"
                    default: decision = "other"
                    }
                }
                var out = cu21LeaseSnapshot()
                out["decision"] = decision
                out["gate_active"] = cg.activeCount
                out["gate_ignoring"] = cg.isIgnoringMouse
                return out
            case "cu21EndPanel":
                let key = command["key"] as? String ?? "A"
                let id = command["tool_use_id"] as? String ?? "click-1"
                cu20ClickGates[key]?.actionEnded(toolUseID: id)
                return cu21LeaseSnapshot()
            case "cu21ValidateActiveDrawPermit":
                let key = command["key"] as? String ?? "A"
                let pid = pid_t(fixtureInt(command["pid"]) ?? 100)
                let wid = fixtureInt(command["window_id"]) ?? 101
                guard let coord = cu20Coordinator, let w = cu20Workers[key] else { return ["ok": false] }
                let handle = coord.leases.activeHandles(forWorker: w.workerID).first
                guard let handle else { return ["ok": false, "error": "no_active_lease"] }
                let valid = coord.validateDrawPermitLease(
                    epoch: handle.epoch, owner: w.workerID, pid: pid, windowID: wid,
                    processStartNs: handle.requirement.targets.first?.app.processStartNs
                )
                return ["ok": true, "valid": valid, "epoch": handle.epoch]
            case "cu21RevokeActive":
                let outcomeRaw = command["outcome"] as? String ?? "stopped"
                let key = command["key"] as? String
                let outcome = LeaseEndOutcome(rawValue: outcomeRaw) ?? .stopped
                guard let coord = cu20Coordinator else { return ["ok": false] }
                if let key, let w = cu20Workers[key] {
                    coord.leases.revokeWorker(w.workerID, outcome: outcome, now: coord.clock())
                } else {
                    coord.leases.revokeAll(outcome: outcome, now: coord.clock())
                }
                return cu21LeaseSnapshot()
            case "cu22SetDriverTimeouts":
                guard let coord = cu20Coordinator else { return ["ok": false] }
                if let v = (command["stop"] as? NSNumber)?.doubleValue { coord.driverStopTimeout = v }
                if let v = (command["status"] as? NSNumber)?.doubleValue { coord.driverStatusTimeout = v }
                if let v = (command["ready"] as? NSNumber)?.doubleValue { coord.driverReadyTimeout = v }
                if let v = (command["quitStop"] as? NSNumber)?.doubleValue { coord.driverQuitStopTimeout = v }
                if let v = (command["scopedCancel"] as? NSNumber)?.doubleValue { coord.scopedCancelTimeout = v }
                return ["ok": true]
            case "cu22SetScopedCancel":
                guard let coord = cu20Coordinator else { return ["ok": false] }
                let mode = command["mode"] as? String ?? "none"
                if mode == "none" {
                    cu22ScopedCancel = nil
                    coord.scopedCancel = nil
                } else {
                    let cap = CU22FakeScopedCancel()
                    cap.mode = mode
                    cap.delay = (command["delay"] as? NSNumber)?.doubleValue ?? 0.0
                    cu22ScopedCancel = cap
                    coord.scopedCancel = cap
                }
                return ["ok": true, "mode": mode]
            case "cu22ScopedCancelCalls":
                return ["ok": true, "calls": cu22ScopedCancel?.calls ?? []]
            case "cu22InstallEmergencyHook":
                guard let coord = cu20Coordinator else { return ["ok": false] }
                cu22EmergencyStopCount = 0
                coord.onEmergencyStop = {
                    cu22EmergencyStopCount += 1
                }
                return ["ok": true, "emergency_stop_count": cu22EmergencyStopCount]
            case "cu22EmergencyCount":
                return ["ok": true, "emergency_stop_count": cu22EmergencyStopCount]
            case "cu22StopAllTwice":
                let first = command["first"] as? String ?? "First stop."
                let second = command["second"] as? String ?? "Second stop."
                cu20Coordinator?.stopAll(reason: first)
                cu20Coordinator?.stopAll(reason: second)
                return [
                    "ok": true,
                    "emergency_stop_count": cu22EmergencyStopCount,
                    "A": cu20WorkerState("A"),
                    "B": cu20WorkerState("B"),
                ]
            case "cu22MeasureStopAll":
                guard let coord = cu20Coordinator else { return ["ok": false] }
                let reason = command["reason"] as? String ?? "Emergency stop."
                let start = ProcessInfo.processInfo.systemUptime
                coord.stopAll(reason: reason)
                let elapsedMs = (ProcessInfo.processInfo.systemUptime - start) * 1000.0
                return [
                    "ok": true,
                    "elapsed_ms": elapsedMs,
                    "emergency_stop_count": cu22EmergencyStopCount,
                    "A": cu20WorkerState("A"),
                    "B": cu20WorkerState("B"),
                ]
            case "cu22DrawAndStopAll":
                let call = DrawCall()
                let plan: DrawPlan
                let baseRuntime: DrawRuntime
                do {
                    (plan, baseRuntime) = try buildDrawJob(command, call: call)
                } catch let error as DrawError {
                    return fixtureDrawErrorJSON(error)
                } catch {
                    return ["ok": false, "code": "draw_failed", "message": "\(error)"]
                }
                var runtime = baseRuntime
                cu22DrawLock.lock()
                cu22LastDrawEventAt = nil
                cu22DrawOutcomeStatus = ""
                cu22DrawLock.unlock()
                let prevPosted = runtime.onEventPosted
                runtime.onEventPosted = { at in
                    prevPosted?(at)
                    cu22DrawLock.lock()
                    cu22LastDrawEventAt = at
                    cu22DrawLock.unlock()
                }
                if let w = cu20Workers["A"] {
                    w.cancelDrawing = { call.cancel() }
                    w.cancelDrawingForOwner = { _ in call.cancel() }
                    w.cancelDrawingForEpoch = { _ in call.cancel() }
                    w.lastDrawEventAt = { _ in
                        cu22DrawLock.lock()
                        defer { cu22DrawLock.unlock() }
                        return cu22LastDrawEventAt
                    }
                }
                let recorder = runtime.recorderPath
                let done = DispatchSemaphore(value: 0)
                let runRuntime = runtime
                DispatchQueue.global(qos: .userInitiated).async {
                    let outcome = DrawExecutor(runtime: runRuntime).execute(plan: plan, call: call)
                    cu22DrawLock.lock()
                    cu22DrawOutcomeStatus = outcome.status.rawValue
                    cu22DrawLock.unlock()
                    done.signal()
                }
                if let recorder {
                    _ = fixtureWaitRecorderKind(recorder, kind: "down", timeout: 3.0)
                    let eventDeadline = Date().addingTimeInterval(0.5)
                    while Date() < eventDeadline {
                        cu22DrawLock.lock()
                        let hasEvent = cu22LastDrawEventAt != nil
                        cu22DrawLock.unlock()
                        if hasEvent { break }
                        usleep(2_000)
                    }
                }
                cu20Coordinator?.stopAll(reason: "Stop draw.")
                let waited = done.wait(timeout: .now() + 3.0)
                cu22DrawLock.lock()
                let status = cu22DrawOutcomeStatus
                let lastAt = cu22LastDrawEventAt
                cu22DrawLock.unlock()
                return [
                    "ok": waited == .success,
                    "status": status,
                    "last_event_at": lastAt as Any? ?? NSNull(),
                    "A": cu20WorkerState("A"),
                ]
            case "cu23Setup":
                cu20Coordinator?.shutdown()
                cu20Workers.removeAll()
                cu20LogDirs.removeAll()
                cu20Phases.removeAll()
                cu20Steps.removeAll()
                cu20DevEvents.removeAll()
                cu20FrontGates.removeAll()
                cu20DocGates.removeAll()
                cu20SpeakingGates.removeAll()
                cu20ClickGates.removeAll()
                cu23FrontPid = 300
                cu23ClipboardCount = 7
                cu23RaiseCalls = 0
                cu23Clock = 1000.0
                cu23OverlayAvailable = true
                cu23ModalByPid = [100: false, 200: false, 300: false]
                cu23ProcessStarts = [100: 1000, 200: 2000, 300: 3000]
                cu23Bundles = [
                    100: "com.example.AppA",
                    200: "com.example.AppB",
                    300: "com.example.AppC",
                ]
                cu23Names = [100: "AppA", 200: "AppB", 300: "AppC"]
                cu23OnScreenWindows = [
                    FrontWindowInfo(windowID: 301, pid: 300, layer: 0,
                                    bounds: CGRect(x: 900, y: 0, width: 400, height: 300),
                                    isOnScreen: true, ownerName: "AppC", title: "Owner C", zIndex: 0),
                    FrontWindowInfo(windowID: 101, pid: 100, layer: 0,
                                    bounds: CGRect(x: 0, y: 0, width: 600, height: 400),
                                    isOnScreen: true, ownerName: "AppA", title: "Doc A", zIndex: 1),
                    FrontWindowInfo(windowID: 201, pid: 200, layer: 0,
                                    bounds: CGRect(x: 620, y: 0, width: 260, height: 400),
                                    isOnScreen: true, ownerName: "AppB", title: "Doc B", zIndex: 2),
                ]
                cu23AllWindows = cu23OnScreenWindows
                let basePath = (command["dir"] as? String) ?? NSTemporaryDirectory()
                let baseURL = URL(fileURLWithPath: basePath, isDirectory: true)
                let single = (command["single"] as? Bool) ?? false
                let withSupport = (command["withSupport"] as? Bool) ?? true
                let withForegroundB = (command["withForegroundB"] as? Bool) ?? true
                let coord = single
                    ? TaskCoordinator()
                    : twoWorkerCoordinator()
                coord.clock = { cu23Clock }
                if withSupport {
                    let proven: [ProvenBackgroundAction]
                    if let raw = command["proven"] as? [[String: Any]] {
                        proven = raw.compactMap { entry in
                            guard let b = entry["bundle_id"] as? String,
                                  let r = entry["role"] as? String,
                                  let a = entry["action"] as? String else { return nil }
                            return ProvenBackgroundAction(bundleID: b, role: r, action: a)
                        }
                    } else {
                        proven = [ProvenBackgroundAction(bundleID: "com.example.AppA", role: "AXButton", action: "AXPress")]
                    }
                    let sup = CU23FakeBackgroundSupport(proven)
                    cu23Support = sup
                    coord.backgroundActionSupport = sup
                } else {
                    cu23Support = nil
                }
                final class CU23CountingRaiser: WindowRaising {
                    var onBring: ((Int, Int, @escaping (Bool) -> Void) -> Void)?
                    var listFn: () -> [FrontWindowInfo] = { [] }
                    func bringToFront(pid: Int, windowID: Int, completion: @escaping (Bool) -> Void) {
                        if let onBring { onBring(pid, windowID, completion) }
                        else { completion(true) }
                    }
                    func listWindows(pid: Int?, completion: @escaping ([FrontWindowInfo]) -> Void) {
                        let list = listFn()
                        completion(pid.map { p in list.filter { Int($0.pid) == p } } ?? list)
                    }
                }
                cu20Coordinator = coord
                let aLogDir = baseURL.appendingPathComponent("runs-A", isDirectory: true)
                cu20LogDirs["A"] = aLogDir
                let aLog = RunLog(directory: aLogDir, stateFileSuffix: nil, workerID: nil)
                cu20RunLogs["A"] = aLog
                let aWorker: PromptAgent
                do {
                    aWorker = try coord.createWorker(runLog: aLog, gates: nil, actionMode: .background)
                } catch {
                    return [
                        "ok": false,
                        "error": error.localizedDescription,
                        "worker_count": coord.registeredWorkerCount,
                    ]
                }
                cu20Workers["A"] = aWorker
                cu20Phases["A"] = []
                cu20Steps["A"] = []
                cu20DevEvents["A"] = []
                aWorker.onPhaseChanged = { p in cu20Phases["A"]?.append("\(p)") }
                aWorker.onStep = { s in cu20Steps["A"]?.append(s) }
                #if DESKAGENT_DEV_HARNESS
                aWorker.onDevToolEvent = { row in cu20DevEvents["A"]?.append(row) }
                #endif
                aWorker.groundingProcessStartNs = { pid in cu23ProcessStarts[pid] ?? 0 }
                aWorker.groundingAppIdentity = { pid in
                    guard let b = cu23Bundles[pid] else { return nil }
                    return PromptAgent.GroundingAppIdentity(name: cu23Names[pid] ?? "", bundleID: b, bundlePath: "")
                }
                if let bg = aWorker.backgroundWindowGate {
                    bg.frontmostPid = { cu23FrontPid }
                    bg.windows = { cu23OnScreenWindows }
                    bg.allWindows = { cu23AllWindows }
                    bg.processStartNs = { pid in cu23ProcessStarts[pid] ?? 0 }
                    bg.bundleIDForPid = { pid in cu23Bundles[pid] }
                    bg.appNameForPid = { pid in cu23Names[pid] }
                    bg.clipboardChangeCount = { cu23ClipboardCount }
                    bg.modalState = { pid in cu23ModalByPid[pid] ?? false }
                    bg.overlayCheckAvailable = { cu23OverlayAvailable }
                    bg.clock = { cu23Clock }
                    let raiser = CU23CountingRaiser()
                    raiser.listFn = { cu23AllWindows }
                    raiser.onBring = { pid, _, done in
                        cu23RaiseCalls += 1
                        cu23FrontPid = pid_t(pid)
                        done(true)
                    }
                    bg.frontGate.frontmostPid = { cu23FrontPid }
                    bg.frontGate.windows = { cu23OnScreenWindows }
                    bg.frontGate.allWindows = { cu23AllWindows }
                    bg.frontGate.runningApps = {
                        cu23Bundles.map { pid, bid in
                            FrontRunningApp(pid: pid, name: cu23Names[pid] ?? "", bundleID: bid)
                        }
                    }
                    bg.frontGate.raiser = raiser
                    bg.frontGate.appNameForPid = { pid in cu23Names[pid] }
                    bg.clickGate.windows = { cu23OnScreenWindows }
                    bg.clickGate.allWindows = { cu23AllWindows }
                    cu20FrontGates["A"] = bg.frontGate
                    cu20ClickGates["A"] = bg.clickGate
                }
                cu20SpeakingGates["A"] = aWorker.speakingGate
                cu20DocGates["A"] = aWorker.gates.compactMap { $0 as? DocumentGuard }.first
                if let dg = cu20DocGates["A"] {
                    dg.isDocument = { args in (args["bundle_id"] as? String) == "com.apple.TextEdit" }
                    dg.hasText = { _, _ in true }
                }
                if !single && withForegroundB {
                    let bLogDir = baseURL.appendingPathComponent("runs-B", isDirectory: true)
                    cu20LogDirs["B"] = bLogDir
                    let bLog = RunLog(directory: bLogDir, stateFileSuffix: "worker-B", workerID: "worker-B")
                    cu20RunLogs["B"] = bLog
                    let bWorker = try! coord.createWorker(runLog: bLog, gates: nil, actionMode: .foreground)
                    cu20Workers["B"] = bWorker
                    cu20Phases["B"] = []
                    cu20Steps["B"] = []
                    cu20DevEvents["B"] = []
                    bWorker.onPhaseChanged = { p in cu20Phases["B"]?.append("\(p)") }
                    bWorker.onStep = { s in cu20Steps["B"]?.append(s) }
                    #if DESKAGENT_DEV_HARNESS
                    bWorker.onDevToolEvent = { row in cu20DevEvents["B"]?.append(row) }
                    #endif
                    bWorker.groundingProcessStartNs = { pid in cu23ProcessStarts[pid] ?? 0 }
                    if let fw = bWorker.gates.compactMap({ $0 as? FrontWindowGate }).first {
                        fw.frontmostPid = { cu23FrontPid }
                        fw.windows = { cu23OnScreenWindows }
                        fw.allWindows = { cu23AllWindows }
                        fw.runningApps = {
                            cu23Bundles.map { pid, bid in
                                FrontRunningApp(pid: pid, name: cu23Names[pid] ?? "", bundleID: bid)
                            }
                        }
                        let bRaiser = CU23CountingRaiser()
                        bRaiser.listFn = { cu23AllWindows }
                        bRaiser.onBring = { pid, _, done in
                            cu23FrontPid = pid_t(pid)
                            done(true)
                        }
                        fw.raiser = bRaiser
                        cu20FrontGates["B"] = fw
                    }
                    if let cg = bWorker.gates.compactMap({ $0 as? PanelClickGate }).first {
                        cg.windows = { cu23OnScreenWindows }
                        cg.allWindows = { cu23AllWindows }
                        cu20ClickGates["B"] = cg
                    }
                    cu20SpeakingGates["B"] = bWorker.speakingGate
                    cu20DocGates["B"] = bWorker.gates.compactMap { $0 as? DocumentGuard }.first
                }
                return cu23StateSnapshot()
            case "cu23SetWorld":
                if let p = fixtureInt(command["frontPid"]) { cu23FrontPid = pid_t(p) }
                if let c = fixtureInt(command["clipboardCount"]) { cu23ClipboardCount = c }
                if let t = (command["clock"] as? NSNumber)?.doubleValue { cu23Clock = t }
                if let avail = command["overlayAvailable"] as? Bool { cu23OverlayAvailable = avail }
                if let modals = command["modals"] as? [String: Any] {
                    for (k, v) in modals {
                        guard let pid = Int(k) else { continue }
                        if v is NSNull {
                            cu23ModalByPid.updateValue(nil, forKey: pid_t(pid))
                        } else if let b = v as? Bool {
                            cu23ModalByPid[pid_t(pid)] = b
                        }
                    }
                }
                if let starts = command["processStarts"] as? [String: Any] {
                    for (k, v) in starts {
                        if let pid = Int(k), let start = fixtureInt(v) {
                            cu23ProcessStarts[pid_t(pid)] = start
                        }
                    }
                }
                if let bundles = command["bundles"] as? [String: Any] {
                    for (k, v) in bundles {
                        if let pid = Int(k), let bid = v as? String {
                            cu23Bundles[pid_t(pid)] = bid
                        }
                    }
                }
                if let rawOn = command["onScreenWindows"] as? [[String: Any]] {
                    cu23OnScreenWindows = cu23ParseWindows(rawOn)
                }
                if let rawAll = command["allWindows"] as? [[String: Any]] {
                    cu23AllWindows = cu23ParseWindows(rawAll)
                }
                if let rawProven = command["proven"] as? [[String: Any]], let sup = cu23Support {
                    sup.proven = Set(rawProven.compactMap { entry in
                        guard let b = entry["bundle_id"] as? String,
                              let r = entry["role"] as? String,
                              let a = entry["action"] as? String else { return nil }
                        return ProvenBackgroundAction(bundleID: b, role: r, action: a)
                    })
                }
                return cu23StateSnapshot()
            case "cu23Resume":
                cu20Workers["A"]?.resume()
                return cu23StateSnapshot()
            case "cu23ReadPhase":
                return [
                    "ok": true,
                    "phase": "\(cu20Workers["A"]?.phase ?? .idle)",
                    "paused": cu20Workers["A"]?.paused ?? false,
                ]
            case "cu23State":
                return cu23StateSnapshot()
            case "cu23ApproveOnce":
                guard let coord = cu20Coordinator, let w = cu20Workers["A"] else {
                    return ["ok": false, "approved": false]
                }
                let ok: Bool
                if coord.isSingleWorker {
                    ok = w.approveForegroundOnce()
                } else if let card = coord.approvalQueue?.activeCard {
                    if let shownAt = card.shownAt, cu23Clock - shownAt < 0.6 {
                        cu23Clock = shownAt + 0.6
                    }
                    ok = w.approveForegroundOnce(
                        cardID: card.id,
                        source: .buttonClick(pointerDownAt: cu23Clock)
                    )
                } else {
                    ok = false
                }
                var snap = cu23StateSnapshot()
                snap["approved"] = ok
                return snap
            case "cu23StayPaused":
                cu20Workers["A"]?.stayPaused()
                return cu23StateSnapshot()
            case "cu23AdvanceClock":
                let delta = (command["seconds"] as? NSNumber)?.doubleValue ?? 0
                cu23Clock += delta
                return cu23StateSnapshot()
            case "cu23NoteOwnerSwitch":
                if let pid = fixtureInt(command["pid"]), let fw = cu20FrontGates["A"] {
                    fw.noteActivation(pid: pid_t(pid), bundleID: cu23Bundles[pid_t(pid)])
                }
                return cu23StateSnapshot()
            case "cu23RunStepGroup":
                guard let w = cu20Workers["A"] else { return ["ok": false] }
                let plan = StepGroupPlan(
                    requestID: "cu23-sg",
                    idempotencyKey: "cu23-sg-1",
                    pid: 100,
                    windowID: 101,
                    bundleID: "com.example.AppA",
                    steps: [],
                    planningTurns: 1,
                    deadlineMs: 5_000
                )
                var code = "none"
                w.runStepGroup(plan, readers: [:]) { res in code = res.code }
                return [
                    "ok": true,
                    "code": code,
                    "direct_api_allowed": w.shouldUseDirectAPI(
                        for: ModelRoute(alias: ModelRouter.fast, involvesDrawing: false)
                    ),
                ]
            case "cu26Configure":
                guard let coord = cu20Coordinator else { return ["ok": false] }
                cu26Source = nil
                cu26SourceCreated = 0
                cu26WindowListReads = 0
                cu26DeferDispatch = (command["deferDispatch"] as? Bool) ?? false
                cu26DeferredWork.removeAll()
                cu26OwnKeyFocus = false
                if let pid = fixtureInt(command["frontPid"]) {
                    cu26FrontPid = pid_t(pid)
                } else {
                    cu26FrontPid = cu21FrontPid
                }
                if let rawWins = command["windows"] as? [[String: Any]] {
                    cu26Windows = rawWins.compactMap { entry in
                        guard let wid = fixtureInt(entry["window_id"]),
                              let pid = fixtureInt(entry["pid"]) else { return nil }
                        let layer = fixtureInt(entry["layer"]) ?? 0
                        let x = (entry["x"] as? NSNumber)?.doubleValue ?? 0
                        let y = (entry["y"] as? NSNumber)?.doubleValue ?? 0
                        let w = (entry["width"] as? NSNumber)?.doubleValue ?? 600
                        let h = (entry["height"] as? NSNumber)?.doubleValue ?? 400
                        let onScreen = (entry["on_screen"] as? Bool) ?? true
                        let name = entry["name"] as? String
                        return OwnerTakeoverWindow(
                            windowID: wid, pid: pid_t(pid), layer: layer,
                            bounds: CGRect(x: x, y: y, width: w, height: h),
                            isOnScreen: onScreen, displayName: name
                        )
                    }
                } else {
                    cu26Windows = [
                        OwnerTakeoverWindow(
                            windowID: 101, pid: 100, layer: 0,
                            bounds: CGRect(x: 0, y: 0, width: 600, height: 400),
                            isOnScreen: true, displayName: "AppA"
                        ),
                        OwnerTakeoverWindow(
                            windowID: 201, pid: 200, layer: 0,
                            bounds: CGRect(x: 620, y: 0, width: 600, height: 400),
                            isOnScreen: true, displayName: "AppB"
                        ),
                    ]
                }
                coord.makeOwnerTakeoverSource = {
                    let src = CU26FakeEventSource()
                    cu26Source = src
                    cu26SourceCreated += 1
                    return src
                }
                coord.readOwnerTakeoverWindows = {
                    cu26WindowListReads += 1
                    return cu26Windows
                }
                coord.ownerTakeoverFrontmostPID = { cu26FrontPid }
                coord.ownKeyFocusProvider = { cu26OwnKeyFocus }
                coord.isVerifiedDriverPID = { cu26VerifiedDriverPIDs.contains($0) }
                coord.ownerTakeoverSelfPID = 999
                coord.ownerTakeoverDispatchToMain = { work in
                    if cu26DeferDispatch {
                        cu26DeferredWork.append(work)
                    } else if Thread.isMainThread {
                        work()
                    } else {
                        DispatchQueue.main.async(execute: work)
                    }
                }
                return cu26StateSnapshot()
            case "cu26SetDeferDispatch":
                cu26DeferDispatch = (command["defer"] as? Bool) ?? false
                return cu26StateSnapshot()
            case "cu26FlushDeferred":
                let items = cu26DeferredWork
                cu26DeferredWork.removeAll()
                for item in items { item() }
                return cu26StateSnapshot()
            case "cu26SetWindows":
                if command["windowsNil"] as? Bool == true {
                    cu26Windows = nil
                } else if let rawWins = command["windows"] as? [[String: Any]] {
                    cu26Windows = rawWins.compactMap { entry in
                        guard let wid = fixtureInt(entry["window_id"]),
                              let pid = fixtureInt(entry["pid"]) else { return nil }
                        let layer = fixtureInt(entry["layer"]) ?? 0
                        let x = (entry["x"] as? NSNumber)?.doubleValue ?? 0
                        let y = (entry["y"] as? NSNumber)?.doubleValue ?? 0
                        let w = (entry["width"] as? NSNumber)?.doubleValue ?? 600
                        let h = (entry["height"] as? NSNumber)?.doubleValue ?? 400
                        let onScreen = (entry["on_screen"] as? Bool) ?? true
                        let name = entry["name"] as? String
                        return OwnerTakeoverWindow(
                            windowID: wid, pid: pid_t(pid), layer: layer,
                            bounds: CGRect(x: x, y: y, width: w, height: h),
                            isOnScreen: onScreen, displayName: name
                        )
                    }
                }
                if command["frontPidNil"] as? Bool == true {
                    cu26FrontPid = nil
                } else if let pid = fixtureInt(command["frontPid"]) {
                    cu26FrontPid = pid_t(pid)
                }
                return cu26StateSnapshot()
            case "twoTaskOwnerInput":
                // The rehearsal's owner: noted as the live watcher would, then sent.
                twoTaskTrail.append(["kind": command["kind"] as! String, "window": command["window"] as! String,
                                     "at": ProcessInfo.processInfo.systemUptime, "under_driver": true])
                cu26Source?.onEvent?(OwnerTakeoverEvent(
                    kind: OwnerTakeoverEventKind(rawValue: command["kind"] as! String)!,
                    location: CGPoint(x: (command["x"] as! NSNumber).doubleValue, y: 10)))
                return ["ok": true]
            case "cu26InjectEvent":
                cu26OwnKeyFocus = (command["own_key_focus"] as? Bool) ?? false
                let kindRaw = (command["kind"] as? String) ?? "click"
                let kind = OwnerTakeoverEventKind(rawValue: kindRaw) ?? .click
                let x = (command["x"] as? NSNumber)?.doubleValue ?? 10
                let y = (command["y"] as? NSNumber)?.doubleValue ?? 10
                let sourcePID = pid_t(fixtureInt(command["source_pid"]) ?? 0)
                let userData = (command["user_data"] as? NSNumber)?.int64Value ?? 0
                let isEscape = (command["is_escape"] as? Bool) ?? false
                let ev = OwnerTakeoverEvent(
                    kind: kind,
                    location: CGPoint(x: x, y: y),
                    sourcePID: sourcePID,
                    userData: userData,
                    isEscape: isEscape
                )
                cu26Source?.onEvent?(ev)
                return cu26StateSnapshot()
            case "cu26InjectFault":
                let raw = (command["fault"] as? String) ?? "tap_disabled"
                let fault = OwnerTakeoverSourceFault(rawValue: raw) ?? .tapDisabled
                cu26Source?.onFault?(fault)
                return cu26StateSnapshot()
            case "cu26SetTapState":
                if let listen = command["listen"] as? Bool { cu26Source?.listenAccess = listen }
                if let running = command["running"] as? Bool { cu26Source?.isRunning = running }
                if let secure = command["secure"] as? Bool { cu26Source?.secureInput = secure }
                if (command["checkHealth"] as? Bool) ?? true {
                    cu20Coordinator?.ownerTakeoverMonitor?.checkHealth()
                }
                return cu26StateSnapshot()
            case "cu26RemoveWindow":
                if let wid = fixtureInt(command["window_id"]) {
                    cu21Windows.removeAll { $0.windowID == wid }
                    cu23OnScreenWindows.removeAll { $0.windowID == wid }
                    cu23AllWindows.removeAll { $0.windowID == wid }
                    cu26Windows?.removeAll { $0.windowID == wid }
                }
                return cu26StateSnapshot()
            case "cu26BumpWindowRevision":
                if let pid = fixtureInt(command["pid"]),
                   let wid = fixtureInt(command["window_id"]) {
                    let start = fixtureInt(command["start"]) ?? (cu21ProcessStarts[pid_t(pid)] ?? 0)
                    cu20Coordinator?.ownerWindowRevisions.bumpWindow(
                        OwnerTakeoverWindowKey(pid: pid_t(pid), processStartNs: start, windowID: wid)
                    )
                }
                return cu26StateSnapshot()
            case "cu26Resume":
                let key = (command["key"] as? String) ?? "A"
                cu20Workers[key]?.resume()
                return cu26StateSnapshot()
            case "cu26State":
                return cu26StateSnapshot()
            case "cu27Configure":
                let planner = CU27FakeSplitPlanner()
                planner.hold = (command["hold"] as? Bool) ?? false
                if let planObj = command["plan"],
                   let data = try? JSONSerialization.data(withJSONObject: planObj) {
                    planner.queuedPlanData = data
                }
                if let errStr = command["error"] as? String {
                    planner.queuedError = .failed(errStr)
                }
                cu27Planner = planner
                cu27LastJoin = nil
                cu27LastDecision = nil
                cu20Coordinator?.splitPlanner = planner
                if let obs = command["observedTexts"] as? [String] {
                    cu20Coordinator?.splitObservedTextsProvider = { obs }
                } else {
                    cu20Coordinator?.splitObservedTextsProvider = { [] }
                }
                if let targetMap = command["targets"] as? [String: [String: Any]] {
                    cu20Coordinator?.splitTargetResolver = { target in
                        let key = target.app ?? target.origin ?? ""
                        guard let spec = targetMap[key] else {
                            return TaskSplitTargetResolution(processKey: nil, isKnown: false)
                        }
                        return TaskSplitTargetResolution(
                            processKey: spec["processKey"] as? String,
                            isKnown: (spec["isKnown"] as? Bool) ?? false,
                            writeKey: spec["writeKey"] as? String
                        )
                    }
                }
                if (command["useLedger"] as? Bool) == true {
                    let cap = fixtureInt(command["cap"]) ?? 10_000
                    let reqs = fixtureInt(command["requests"]) ?? 4
                    let rets = fixtureInt(command["retries"]) ?? 2
                    let toks = fixtureInt(command["tokens"]) ?? 40_000
                    let ledger = CloudSpendLedger(limits: CloudSpendLimits(
                        runCapMicroUSD: cap,
                        dailyCapMicroUSD: max(cap * 5, 50_000),
                        maxConcurrentCalls: 2,
                        maxRequestsPerRun: reqs,
                        maxRetriesPerRun: rets,
                        maxTokensPerRun: toks
                    ))
                    cu27Ledger = ledger
                    cu20Coordinator?.splitSpendLedger = ledger
                    cu20Coordinator?.splitDefaultBudget = TaskSplitBudget(
                        remainingMicroUSD: cap,
                        remainingRequests: reqs,
                        remainingRetries: rets,
                        remainingTokens: toks,
                        minPerGoalMicroUSD: fixtureInt(command["minCap"]) ?? 1_000,
                        minPerGoalRequests: fixtureInt(command["minRequests"]) ?? 1
                    )
                }
                if let workerA = cu20Workers["A"] {
                    cu20Coordinator?.setFocusedWorker(workerA)
                }
                return cu27StateSnapshot()
            case "cu27DeliverPlan":
                let data: Data?
                if let planObj = command["plan"] {
                    data = try? JSONSerialization.data(withJSONObject: planObj)
                } else {
                    data = cu27Planner?.queuedPlanData
                }
                let err: TaskSplitPlanError? = (command["error"] as? String).map { .failed($0) }
                cu27Planner?.deliverHeld(planData: data, error: err)
                return cu27StateSnapshot()
            case "cu27ReserveBudgetCheck":
                guard let ledger = cu27Ledger,
                      let runID = command["run_id"] as? String,
                      let reqID = command["request_id"] as? String,
                      let bound = fixtureInt(command["bound"]) else {
                    return ["ok": false]
                }
                let res = ledger.reserve(requestID: reqID, runID: runID, upperBoundMicroUSD: bound, estimatedTokens: 100)
                switch res {
                case .success:
                    return ["ok": true, "allowed": true]
                case .failure(let refusal):
                    return ["ok": true, "allowed": false, "refusal": refusal.rawValue]
                }
            case "cu27State":
                return cu27StateSnapshot()
            case "cu28State":
                return cu28StateSnapshot()
            case "cu28Route":
                guard let coord = cu20Coordinator else { return ["ok": false] }
                let fromKey = (command["from"] as? String) ?? "A"
                guard let source = cu20Workers[fromKey] else { return ["ok": false] }
                let text = (command["text"] as? String) ?? ""
                let isSpeech = (command["isSpeech"] as? Bool) ?? false
                let pendingInterrupt = (command["pendingInterrupt"] as? Bool) ?? false
                let decision = coord.routeAndDispatch(
                    text: text,
                    from: source,
                    isSpeech: isSpeech,
                    pendingSpeechInterrupt: pendingInterrupt
                )
                var snap = cu28StateSnapshot()
                snap["decision"] = cu28DecisionString(decision)
                return snap
            case "cu28VoiceStop":
                guard let workerA = cu20Workers["A"] else { return ["ok": false] }
                let isPartial = (command["partial"] as? Bool) ?? false
                let text = (command["text"] as? String) ?? "stop"
                workerA.liveRequestDriver.receive(.started)
                if isPartial {
                    workerA.liveRequestDriver.receive(.partial(text: text, start: 0.0, end: 0.4))
                } else {
                    workerA.liveRequestDriver.receive(.final(text: text, start: 0.0, end: 0.4))
                }
                return cu28StateSnapshot()
            case "cu28VoiceFinished":
                guard let workerA = cu20Workers["A"] else { return ["ok": false] }
                let text = (command["text"] as? String) ?? ""
                workerA.liveRequestDriver.receive(.started)
                workerA.liveRequestDriver.receive(.final(text: text, start: 0.0, end: 0.8))
                workerA.liveRequestDriver.receive(.ended(reason: .stopped))
                return cu28StateSnapshot()
            case "cu28AnswerQuestion":
                guard let coord = cu20Coordinator else { return ["ok": false] }
                let rawSlot = ((command["slot"] as? String) ?? "").uppercased()
                guard let slot = TaskSlot(rawValue: rawSlot) else { return ["ok": false, "sent": false] }
                let qid = command["questionID"] as? String
                let sent = coord.answerRouteQuestion(questionID: qid, slot: slot)
                var snap = cu28StateSnapshot()
                snap["sent"] = sent
                return snap
            case "cu28DismissQuestion":
                cu20Coordinator?.dismissRouteQuestion(reason: "escape")
                return cu28StateSnapshot()
            case "cu28Expire":
                cu20Coordinator?.expireControlsIfNeeded()
                return cu28StateSnapshot()
            case "cu28ApproveCard":
                let key = (command["key"] as? String) ?? "A"
                let cardID = (command["cardID"] as? String) ?? ""
                let kind = (command["source"] as? String) ?? "click"
                let source: ApprovalConfirmSource
                if kind == "key" {
                    let at = (command["pressedAt"] as? NSNumber)?.doubleValue ?? cu23Clock
                    source = .buttonKeyPress(at: at)
                } else {
                    let down = (command["pointerDownAt"] as? NSNumber)?.doubleValue ?? cu23Clock
                    source = .buttonClick(pointerDownAt: down)
                }
                let ok = cu20Workers[key]?.approveForegroundOnce(cardID: cardID, source: source) ?? false
                var snap = cu28StateSnapshot()
                snap["approved"] = ok
                return snap
            case "cu28DeclineCard":
                let key = (command["key"] as? String) ?? "A"
                let cardID = (command["cardID"] as? String) ?? ""
                cu20Workers[key]?.stayPaused(cardID: cardID)
                return cu28StateSnapshot()
            case "cu28Resume":
                let key = (command["key"] as? String) ?? "A"
                cu20Workers[key]?.resume()
                return cu28StateSnapshot()
            case "cu28StopAll":
                cu20Coordinator?.stopAll()
                return cu28StateSnapshot()
            case "cu28StopWorker":
                let key = (command["key"] as? String) ?? "A"
                cu20Workers[key]?.stop()
                return cu28StateSnapshot()
            case "cu28MicOffSubmit":
                guard let coord = cu20Coordinator, let source = cu20Workers["A"] else {
                    return ["ok": false]
                }
                let text = (command["text"] as? String) ?? ""
                let decision = coord.routeAndDispatch(text: text, from: source, isSpeech: false)
                var snap = cu28StateSnapshot()
                snap["decision"] = cu28DecisionString(decision)
                snap["typed_only_available"] = TypedOnlySpeechSource().providerDisplayName == nil
                return snap
            case "cu30Setup":
                cu20Coordinator?.shutdown()
                cu20Workers.removeAll()
                cu20LogDirs.removeAll()
                cu20Phases.removeAll()
                cu20Steps.removeAll()
                cu20DevEvents.removeAll()
                cu20FrontGates.removeAll()
                cu20ClickGates.removeAll()
                cu20SpeakingGates.removeAll()
                cu20DocGates.removeAll()
                cu30BrowserChild = nil
                cu30BrowserFactoryInstalled = false
                cu30BrowserStartedFlagPath = nil
                cu23FrontPid = 300
                cu23ClipboardCount = 7
                cu23RaiseCalls = 0
                cu23Clock = 100.0
                cu23OverlayAvailable = true
                cu23ModalByPid = [100: false, 200: false, 300: false]
                cu23ProcessStarts = [100: 1111, 200: 2222, 300: 3333]
                cu23Bundles = [100: "local.deskagent.fixture", 200: "com.example.AppB", 300: "com.example.AppC"]
                cu23Names = [100: "Fixture", 200: "AppB", 300: "AppC"]
                cu23OnScreenWindows = [
                    FrontWindowInfo(windowID: 301, pid: 300, layer: 0,
                                    bounds: CGRect(x: 900, y: 0, width: 400, height: 300),
                                    isOnScreen: true, ownerName: "AppC", title: "Owner C", zIndex: 0),
                    FrontWindowInfo(windowID: 101, pid: 100, layer: 0,
                                    bounds: CGRect(x: 0, y: 0, width: 600, height: 400),
                                    isOnScreen: true, ownerName: "Fixture", title: "Records", zIndex: 1),
                    FrontWindowInfo(windowID: 201, pid: 200, layer: 0,
                                    bounds: CGRect(x: 620, y: 0, width: 260, height: 400),
                                    isOnScreen: true, ownerName: "AppB", title: "Doc B", zIndex: 2),
                ]
                cu23AllWindows = cu23OnScreenWindows
                let basePath = (command["dir"] as? String) ?? NSTemporaryDirectory()
                let baseURL = URL(fileURLWithPath: basePath, isDirectory: true)
                let single = (command["single"] as? Bool) ?? false
                let withSupport = (command["withSupport"] as? Bool) ?? false
                let withBgWorker = (command["withBgWorker"] as? Bool) ?? true
                let coord = single
                    ? TaskCoordinator()
                    : twoWorkerCoordinator()
                coord.clock = { cu23Clock }
                if withSupport {
                    let proven: [ProvenBackgroundAction]
                    if let raw = command["proven"] as? [[String: Any]] {
                        proven = raw.compactMap { entry in
                            guard let b = entry["bundle_id"] as? String,
                                  let r = entry["role"] as? String,
                                  let a = entry["action"] as? String else { return nil }
                            return ProvenBackgroundAction(bundleID: b, role: r, action: a)
                        }
                    } else {
                        proven = [ProvenBackgroundAction(bundleID: "local.deskagent.fixture", role: "AXCheckBox", action: "AXPress")]
                    }
                    let sup = CU23FakeBackgroundSupport(proven)
                    cu23Support = sup
                    coord.backgroundActionSupport = sup
                } else {
                    cu23Support = nil
                }
                coord.splitNativeBundleIDResolver = { name in
                    let lower = name.lowercased()
                    for (pid, appName) in cu23Names where appName.lowercased() == lower {
                        return cu23Bundles[pid]
                    }
                    return nil
                }
                final class CU30CountingRaiser: WindowRaising {
                    var listFn: () -> [FrontWindowInfo] = { [] }
                    var onRaise: (Int) -> Void = { _ in }
                    func bringToFront(pid: Int, windowID: Int, completion: @escaping (Bool) -> Void) {
                        _ = windowID
                        onRaise(pid)
                        completion(true)
                    }
                    func listWindows(pid: Int?, completion: @escaping ([FrontWindowInfo]) -> Void) {
                        let list = listFn()
                        completion(pid.map { p in list.filter { Int($0.pid) == p } } ?? list)
                    }
                }
                let raiser = CU30CountingRaiser()
                raiser.listFn = { cu23AllWindows }
                raiser.onRaise = { pid in
                    cu23RaiseCalls += 1
                    cu23FrontPid = pid_t(pid)
                }
                cu20Coordinator = coord

                func attachWorker(key: String, mode: WorkerActionMode) -> PromptAgent? {
                    let suffix = key == "A" ? nil : "worker-\(key)"
                    let logDir = baseURL.appendingPathComponent("runs-\(key)", isDirectory: true)
                    cu20LogDirs[key] = logDir
                    let log = RunLog(directory: logDir, stateFileSuffix: suffix, workerID: suffix)
                    cu20RunLogs[key] = log
                    guard let w = try? coord.createWorker(runLog: log, gates: nil, actionMode: mode) else {
                        return nil
                    }
                    cu20Workers[key] = w
                    cu20Phases[key] = []
                    cu20Steps[key] = []
                    cu20DevEvents[key] = []
                    w.onPhaseChanged = { p in cu20Phases[key]?.append("\(p)") }
                    w.onStep = { s in cu20Steps[key]?.append(s) }
                    #if DESKAGENT_DEV_HARNESS
                    w.onDevToolEvent = { row in cu20DevEvents[key]?.append(row) }
                    #endif
                    w.groundingProcessStartNs = { pid in cu23ProcessStarts[pid] ?? 0 }
                    w.groundingAppIdentity = { pid in
                        guard let b = cu23Bundles[pid] else { return nil }
                        return PromptAgent.GroundingAppIdentity(name: cu23Names[pid] ?? "", bundleID: b, bundlePath: "")
                    }
                    if let bg = w.backgroundWindowGate {
                        bg.frontmostPid = { cu23FrontPid }
                        bg.windows = { cu23OnScreenWindows }
                        bg.allWindows = { cu23AllWindows }
                        bg.processStartNs = { pid in cu23ProcessStarts[pid] ?? 0 }
                        bg.bundleIDForPid = { pid in cu23Bundles[pid] }
                        bg.appNameForPid = { pid in cu23Names[pid] }
                        bg.clipboardChangeCount = { cu23ClipboardCount }
                        bg.modalState = { pid in cu23ModalByPid[pid] ?? false }
                        bg.overlayCheckAvailable = { cu23OverlayAvailable }
                        bg.clock = { cu23Clock }
                        bg.frontGate.frontmostPid = { cu23FrontPid }
                        bg.frontGate.windows = { cu23OnScreenWindows }
                        bg.frontGate.allWindows = { cu23AllWindows }
                        bg.frontGate.runningApps = {
                            cu23Bundles.map { pid, bid in
                                FrontRunningApp(pid: pid, name: cu23Names[pid] ?? "", bundleID: bid)
                            }
                        }
                        bg.frontGate.raiser = raiser
                        bg.frontGate.appNameForPid = { pid in cu23Names[pid] }
                        bg.clickGate.windows = { cu23OnScreenWindows }
                        bg.clickGate.allWindows = { cu23AllWindows }
                        cu20FrontGates[key] = bg.frontGate
                        cu20ClickGates[key] = bg.clickGate
                    } else if let fg = w.gates.compactMap({ $0 as? FrontWindowGate }).first {
                        fg.frontmostPid = { cu23FrontPid }
                        fg.windows = { cu23OnScreenWindows }
                        fg.allWindows = { cu23AllWindows }
                        fg.runningApps = {
                            cu23Bundles.map { pid, bid in
                                FrontRunningApp(pid: pid, name: cu23Names[pid] ?? "", bundleID: bid)
                            }
                        }
                        fg.raiser = raiser
                        fg.appNameForPid = { pid in cu23Names[pid] }
                        cu20FrontGates[key] = fg
                    }
                    if let cg = w.gates.compactMap({ $0 as? PanelClickGate }).first {
                        cg.windows = { cu23OnScreenWindows }
                        cg.allWindows = { cu23AllWindows }
                        cu20ClickGates[key] = cg
                    }
                    cu20SpeakingGates[key] = w.speakingGate
                    if let dg = w.gates.compactMap({ $0 as? DocumentGuard }).first {
                        cu20DocGates[key] = dg
                        dg.isDocument = { args in (args["bundle_id"] as? String) == "com.apple.TextEdit" }
                        dg.hasText = { _, _ in true }
                    }
                    return w
                }

                if let workerA = attachWorker(key: "A", mode: .foreground) {
                    coord.setFocusedWorker(workerA)
                }
                if !single && withBgWorker && withSupport {
                    _ = attachWorker(key: "B", mode: .background)
                }
                return cu30StateSnapshot()
            case "cu30Configure":
                guard let coord = cu20Coordinator else { return ["ok": false] }
                let planner = CU27FakeSplitPlanner()
                planner.hold = (command["hold"] as? Bool) ?? false
                if let planObj = command["plan"],
                   let data = try? JSONSerialization.data(withJSONObject: planObj) {
                    planner.queuedPlanData = data
                }
                cu27Planner = planner
                coord.splitPlanner = planner
                if let qTimeout = (command["queueTimeout"] as? NSNumber)?.doubleValue {
                    coord.mixedQueueWaitTimeout = qTimeout
                }
                if let targetMap = command["targets"] as? [String: [String: Any]] {
                    coord.splitTargetResolver = { target in
                        let key = target.app ?? target.origin ?? ""
                        guard let spec = targetMap[key] else {
                            return TaskSplitTargetResolution(processKey: nil, isKnown: false)
                        }
                        return TaskSplitTargetResolution(
                            processKey: spec["processKey"] as? String,
                            isKnown: (spec["isKnown"] as? Bool) ?? false,
                            writeKey: spec["writeKey"] as? String
                        )
                    }
                }
                let withFactory = (command["withBrowserFactory"] as? Bool) ?? true
                cu30BrowserFactoryInstalled = withFactory
                if let flagPath = command["browserStartedFlag"] as? String {
                    cu30BrowserStartedFlagPath = flagPath
                } else {
                    cu30BrowserStartedFlagPath = nil
                }
                if withFactory {
                    let fakeBrowser = CU30FakeBrowserChild()
                    fakeBrowser.onStarted = {
                        if let path = cu30BrowserStartedFlagPath {
                            try? "ok".write(toFile: path, atomically: true, encoding: .utf8)
                        }
                    }
                    cu30BrowserChild = fakeBrowser
                    coord.browserSplitChildFactory = { _ in fakeBrowser }
                } else {
                    cu30BrowserChild = nil
                    coord.browserSplitChildFactory = nil
                }
                if let workerA = cu20Workers["A"] {
                    coord.setFocusedWorker(workerA)
                }
                return cu30StateSnapshot()
            case "cu30FinishBrowser":
                guard let browser = cu30BrowserChild, let goal = browser.goal else {
                    return ["ok": false]
                }
                let status = (command["status"] as? String) ?? "verified"
                let code = command["error_code"] as? String
                let outcome: TaskSplitChildOutcome
                switch status {
                case "verified":
                    let targetOrigin = goal.targets.compactMap(\.origin).first ?? "http://127.0.0.1:41234"
                    let nowNs = DispatchTime.now().uptimeNanoseconds
                    var facts: [TaskSplitFact] = []
                    if let rawFacts = command["facts"] as? [[String: Any]] {
                        for item in rawFacts {
                            guard let name = item["name"] as? String,
                                  let typeRaw = item["type"] as? String,
                                  let ftype = TaskSplitFactType(rawValue: typeRaw),
                                  let val = item["value"] as? String else { continue }
                            let src = (item["source"] as? String) ?? targetOrigin
                            let checkID = (item["check_id"] as? String) ?? "catalog_reader.offer"
                            let ref = (item["evidence_ref"] as? String) ?? "catalog:shop-a:1:r1"
                            let ev = TaskSplitFactEvidence(
                                checkID: checkID,
                                evidenceRef: ref,
                                runID: "cu30-browser",
                                childID: goal.id,
                                targetID: targetOrigin,
                                observedNs: nowNs,
                                lastChangeNs: 0
                            )
                            if let fact = TaskSplitFactValidator.validate(
                                name: name,
                                type: ftype,
                                rawValue: val,
                                source: src,
                                evidence: ev,
                                expectedRunID: "cu30-browser",
                                expectedChildID: goal.id,
                                allowedTargets: [targetOrigin]
                            ) {
                                facts.append(fact)
                            }
                        }
                    }
                    let req = Set(goal.produces.map(\.name))
                    let got = Set(facts.map(\.name))
                    if req.isSubset(of: got) {
                        outcome = TaskSplitChildOutcome(state: .verified, verifiedFacts: facts, independentlyVerified: true)
                    } else {
                        outcome = TaskSplitChildOutcome(state: .failed(code: "missing_fact"))
                    }
                case "cancelled":
                    outcome = TaskSplitChildOutcome(state: .stopped(reason: code ?? "cancelled"))
                default:
                    outcome = TaskSplitChildOutcome(state: .failed(code: code ?? "failed"))
                }
                browser.finish(outcome: outcome)
                return cu30StateSnapshot()
            case "cu30StopBrowser":
                cu30BrowserChild?.stop(reason: (command["reason"] as? String) ?? "Stopped.")
                return cu30StateSnapshot()
            case "cu30PauseBrowser":
                cu30BrowserChild?.pause()
                return cu30StateSnapshot()
            case "cu30ResumeBrowser":
                cu30BrowserChild?.resume()
                return cu30StateSnapshot()
            case "cu30SetWorld":
                if let fpid = fixtureInt(command["frontmost_pid"]) {
                    cu23FrontPid = pid_t(fpid)
                }
                if let clip = fixtureInt(command["clipboard_count"]) {
                    cu23ClipboardCount = clip
                }
                if let modalMap = command["modal_by_pid"] as? [String: Bool] {
                    for (k, v) in modalMap {
                        if let pid = Int32(k) { cu23ModalByPid[pid] = v }
                    }
                }
                if let startsMap = command["process_starts"] as? [String: Any] {
                    for (k, v) in startsMap {
                        if let pid = Int32(k), let start = fixtureInt(v) {
                            cu23ProcessStarts[pid] = start
                        }
                    }
                }
                if let rawWins = command["windows"] as? [[String: Any]] {
                    cu23OnScreenWindows = cu23ParseWindows(rawWins)
                    cu23AllWindows = cu23OnScreenWindows
                }
                return cu30StateSnapshot()
            case "cu30TaskButton":
                // The same calls the row buttons of the panel make.
                guard let coord = cu20Coordinator,
                      let slot = TaskSlot(rawValue: command["slot"] as! String) else { return ["ok": false] }
                switch command["button"] as! String {
                case "pause": coord.pauseTask(in: slot)
                case "resume": coord.resumeTask(in: slot)
                default: coord.stopTask(in: slot)
                }
                return cu30StateSnapshot()
            case "cu30Say":
                guard let coord = cu20Coordinator, let source = cu20Workers["A"] else { return ["ok": false] }
                coord.routeAndDispatch(text: command["text"] as! String, from: source, isSpeech: false)
                var snapshot = cu30StateSnapshot()
                snapshot["route_notice"] = coord.routeNotice as Any? ?? NSNull()
                return snapshot
            case "cu30StopAll":
                cu20Coordinator?.stopAll()
                return cu30StateSnapshot()
            case "cu30OwnerEdit":
                let key = (command["key"] as? String) ?? "B"
                let pid = fixtureInt(command["pid"]) ?? 100
                let wid = fixtureInt(command["window_id"]) ?? 101
                let start = cu23ProcessStarts[pid_t(pid)] ?? 1111
                let winKey = OwnerTakeoverWindowKey(pid: pid_t(pid), processStartNs: start, windowID: wid)
                cu20Coordinator?.ownerWindowRevisions.bumpWindow(winKey)
                cu20Coordinator?.leases.markOwnerInput(
                    app: LeaseAppKey(pid: pid_t(pid), processStartNs: start),
                    displayLabel: cu23Names[pid_t(pid)] ?? "Fixture"
                )
                cu20Workers[key]?.pauseForOwnerInput(
                    reason: "Paused: you used Fixture.",
                    reasonCode: .ownerWindowHit,
                    window: winKey,
                    appName: "Fixture",
                    eventKind: "click",
                    forPauseAll: false
                )
                return cu30StateSnapshot()
            case "cu30State":
                return cu30StateSnapshot()
            case "cu32SwitchMatrix":
                let suite = "local.deskagent.test.cu32.\(UUID().uuidString)"
                guard let defaults = UserDefaults(suiteName: suite) else { return ["ok": false] }
                defer { defaults.removePersistentDomain(forName: suite) }

                var strictFailures: [String] = []
                let badValues: [Any] = ["true", "false", 1, 0, ["true"], ["enabled": true]]
                for (index, bad) in badValues.enumerated() {
                    defaults.set(bad, forKey: ParallelModeSettings.sceneBatchingEnabledKey)
                    defaults.set(bad, forKey: ParallelModeSettings.backgroundWorkEnabledKey)
                    defaults.set(bad, forKey: ParallelModeSettings.concurrencyEnabledKey)
                    if !ParallelModeSettings.isSceneBatchingEnabled(in: defaults) {
                        strictFailures.append("batch_bad_\(index)")
                    }
                    if ParallelModeSettings.isBackgroundWorkEnabled(in: defaults) {
                        strictFailures.append("bg_bad_\(index)")
                    }
                    if ParallelModeSettings.isConcurrencyEnabled(in: defaults) {
                        strictFailures.append("conc_bad_\(index)")
                    }
                }
                defaults.removePersistentDomain(forName: suite)

                var combinations: [[String: Any]] = []
                for batch in [false, true] {
                    for cloud in [false, true] {
                        for bg in [false, true] {
                            for conc in [false, true] {
                                ParallelModeSettings.setSceneBatchingEnabled(batch, in: defaults)
                                CloudSpeechSettings.setMode(cloud ? .cloud : .onDevice, in: defaults)
                                ParallelModeSettings.setBackgroundWorkEnabled(bg, in: defaults)
                                ParallelModeSettings.setConcurrencyEnabled(conc, in: defaults)
                                let gotBatch = ParallelModeSettings.isSceneBatchingEnabled(in: defaults)
                                let gotCloud = ParallelModeSettings.isCloudVoiceEnabled(in: defaults)
                                let gotBg = ParallelModeSettings.isBackgroundWorkEnabled(in: defaults)
                                let gotConc = ParallelModeSettings.isConcurrencyEnabled(in: defaults)
                                let speechModeRaw = CloudSpeechSettings.mode(in: defaults).rawValue
                                combinations.append([
                                    "want": [batch, cloud, bg, conc],
                                    "got": [gotBatch, gotCloud, gotBg, gotConc],
                                    "speech_mode": speechModeRaw,
                                    "match": gotBatch == batch && gotCloud == cloud && gotBg == bg && gotConc == conc,
                                ])
                            }
                        }
                    }
                }
                return [
                    "ok": strictFailures.isEmpty && combinations.allSatisfy { ($0["match"] as? Bool) == true },
                    "strict_failures": strictFailures,
                    "combination_count": combinations.count,
                    "combinations": combinations,
                    "single_speech_key": CloudSpeechSettings.modeKey,
                ]
            case "cu32BlockedStatus":
                let concStatus = ParallelModeSettings.concurrencyStatus(
                    requested: true,
                    sessionsProven: false
                )
                let bgStatus = ParallelModeSettings.backgroundWorkStatus(
                    requested: true,
                    backgroundActionsProven: false
                )
                let coord = TaskCoordinator(
                    maxWorkers: 2,
                    driverSessionsProven: false,
                    concurrencyRequested: true,
                    backgroundWorkRequested: true
                )
                let dir = URL(fileURLWithPath: command["dir"] as! String, isDirectory: true)
                let log = RunLog(directory: dir)
                let w = try! coord.createWorker(runLog: log, gates: [PassThroughGate()])
                log.startRun(input: "typed", chars: 4, model: "haiku", text: "test", generation: 0)
                coord.logBlockedParallelSwitchesIfNeeded(on: w)
                log.endRun(outcome: "done", ok: true, messageChars: 2, message: "ok")
                let files = ((try? FileManager.default.contentsOfDirectory(at: dir, includingPropertiesForKeys: nil)) ?? [])
                    .filter { $0.pathExtension == "jsonl" }
                    .sorted { $0.lastPathComponent < $1.lastPathComponent }
                var loggedEvents: [[String: Any]] = []
                if let first = files.first,
                   let text = try? String(contentsOf: first, encoding: .utf8) {
                    for line in text.split(separator: "\n") {
                        if let obj = try? JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: Any],
                           obj["event"] as? String == "task_control" {
                            loggedEvents.append(obj)
                        }
                    }
                }
                return [
                    "ok": true,
                    "max_workers": coord.maxWorkers,
                    "conc_requested": concStatus.requested,
                    "conc_effective": concStatus.effective,
                    "conc_reason": concStatus.reason as Any? ?? NSNull(),
                    "bg_requested": bgStatus.requested,
                    "bg_effective": bgStatus.effective,
                    "bg_reason": bgStatus.reason as Any? ?? NSNull(),
                    "coord_conc_reason": coord.concurrencyStatus.reason as Any? ?? NSNull(),
                    "coord_bg_reason": coord.backgroundWorkStatus.reason as Any? ?? NSNull(),
                    "task_control_events": loggedEvents,
                ]
            case "cu32InstallCursorRecorder":
                cu32ReleasedCursors = []
                cu20Coordinator?.onReleaseBrowserCursors = { workerID in
                    cu32ReleasedCursors.append(workerID)
                }
                return ["ok": true]
            case "cu32Focus":
                guard let coord = cu20Coordinator,
                      let key = command["key"] as? String,
                      let w = cu20Workers[key] else { return ["ok": false] }
                return ["ok": coord.setFocusedWorker(w)]
            case "cu32Route":
                // Typed words as the panel sends them, from the focused worker.
                guard let coord = cu20Coordinator, let source = cu20Workers["A"] else { return ["ok": false] }
                _ = coord.routeAndDispatch(
                    text: command["text"] as? String ?? "", from: source, isSpeech: false)
                return ["ok": true, "route_notice": coord.routeNotice as Any? ?? NSNull(),
                        "A": cu20WorkerState("A"), "B": cu20WorkerState("B")]
            case "cu32DisableConcurrency":
                guard let coord = cu20Coordinator else { return ["ok": false] }
                let reason = (command["reason"] as? String) ?? "Concurrency was turned off."
                if let limit = (command["drainTimeout"] as? NSNumber)?.doubleValue {
                    coord.concurrencyDrainTimeout = limit
                }
                let changed = coord.disableConcurrency(reason: reason)
                var workersOut: [String: Any] = [:]
                for (key, w) in cu20Workers.sorted(by: { $0.key < $1.key }) {
                    workersOut[key] = [
                        "worker_id": w.workerID,
                        "phase": "\(w.phase)",
                        "message": w.message,
                        "paused": w.paused,
                        "draining": w.drainingForConcurrencyOff,
                        "wait_notice": w.waitNotice as Any? ?? NSNull(),
                        "has_foreground_prompt": w.foregroundPrompt != nil,
                        "has_bg_pending": w.backgroundWindowGate?.pendingForegroundRequest != nil,
                        "has_bg_grant": w.backgroundWindowGate?.activeForegroundGrant != nil,
                        "has_acting_in_flight": w.hasActingToolInFlight,
                    ]
                }
                let browserStopped = cu30BrowserChild?.stopped ?? false
                let browserStarts = cu30BrowserChild?.startCount ?? 0
                let secondCreateRejected: Bool
                do {
                    _ = try coord.createWorker()
                    secondCreateRejected = false
                } catch {
                    secondCreateRejected = true
                }
                return [
                    "ok": true,
                    "changed": changed,
                    "worker_limit": coord.workerLimit,
                    "status_effective": coord.concurrencyStatus.effective,
                    "status_reason": coord.concurrencyStatus.reason as Any? ?? NSNull(),
                    "route_notice": coord.routeNotice as Any? ?? NSNull(),
                    "rows": TaskControlsBuilder.buildRows(coord.taskRowInputs()).map {
                        ["slot": $0.slot.rawValue, "state": "\($0.state)", "activity": $0.activity,
                         "stop": $0.showStop] as [String: Any]
                    },
                    "concurrency_disabled": coord.concurrencyDisabled,
                    "released_cursors": cu32ReleasedCursors,
                    "runner_active": coord.activeSplitRunner?.isActive ?? false,
                    "active_leases": coord.leases.activeHandles().count,
                    "panel_reservations": coord.panelReservations.activeCount,
                    "approval_active": coord.approvalQueue?.activeCard != nil,
                    "approval_queued": coord.approvalQueue?.queuedCards.count ?? 0,
                    "route_question_open": coord.routeQuestionState?.current != nil,
                    "browser_stopped": browserStopped,
                    "browser_start_count": browserStarts,
                    "split_state": coord.activeSplitRunner.map { "\($0.state)" } as Any? ?? NSNull(),
                    "second_create_rejected": secondCreateRejected,
                    "workers": workersOut,
                    "state": cu30StateSnapshot(),
                ]
            default: fatalError("unknown command")
            }
            return state()
        }

        DispatchQueue.global().async {
            while let line = readLine() {
                let command = try! JSONSerialization.jsonObject(with: Data(line.utf8)) as! [String: Any]
                DispatchQueue.main.sync {
                    let data = try! JSONSerialization.data(withJSONObject: perform(command))
                    print(String(decoding: data, as: UTF8.self))
                    fflush(stdout)
                }
            }
            DispatchQueue.main.sync {
                cu20Coordinator?.shutdown()
                agent.shutdown()
                UserDefaults.standard.removeObject(forKey: "promptModel")
                exit(0)
            }
        }
        RunLoop.main.run()
    }
}

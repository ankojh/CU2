import CoreGraphics
import Foundation

// MARK: - Driver seam

/// Ready-only driver capability for CU-11 grounding observations.
/// Keeps `FrontWindow.swift` free of references to grounding types.
protocol GroundingToolDispatching: InstantToolDispatching {
    /// Monotonic epoch bumped whenever the underlying MCP connection resets or relaunches.
    var connectionEpoch: Int { get }
}

extension DriverMCPClient: GroundingToolDispatching {}

// MARK: - Request & observation model

/// Pure description of the control a caller wants to locate.
struct GroundingRequest: Equatable {
    let role: String
    let name: String
    let ancestorName: String?
    let action: String
    let targetTabID: String?

    init(
        role: String,
        name: String,
        ancestorName: String? = nil,
        action: String = "click",
        targetTabID: String? = nil
    ) {
        self.role = role
        self.name = name
        self.ancestorName = ancestorName
        self.action = action
        self.targetTabID = targetTabID
    }

    var normalizedRole: String {
        ControlGroundingNormalizer.normalizeRole(role)
    }

    var normalizedName: String {
        ControlGroundingNormalizer.normalizeName(name)
    }

    var normalizedAncestorName: String? {
        guard let ancestorName else { return nil }
        let normalized = ControlGroundingNormalizer.normalizeName(ancestorName)
        return normalized.isEmpty ? nil : normalized
    }

    var normalizedAction: String {
        ControlGroundingNormalizer.normalizeAction(action)
    }
}

enum ControlGroundingNormalizer {
    static func normalizeRole(_ raw: String) -> String {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if trimmed.hasPrefix("ax"), trimmed.count > 2 {
            return String(trimmed.dropFirst(2))
        }
        return trimmed
    }

    static func normalizeName(_ raw: String) -> String {
        var text = raw.split(whereSeparator: { $0.isWhitespace }).joined(separator: " ")
        if text.count >= 2, text.hasPrefix("\""), text.hasSuffix("\"") {
            text = String(text.dropFirst().dropLast()).trimmingCharacters(in: .whitespacesAndNewlines)
        }
        return text.lowercased()
    }

    static func normalizeAction(_ raw: String) -> String {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if trimmed.hasPrefix("ax"), trimmed.count > 2 {
            return String(trimmed.dropFirst(2))
        }
        return trimmed
    }

    static func sanitizeCode(_ raw: String, fallback: String) -> String {
        let lower = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        var out = String.UnicodeScalarView()
        for scalar in lower.unicodeScalars {
            let v = scalar.value
            if (v >= 0x61 && v <= 0x7A) || (v >= 0x30 && v <= 0x39) || v == 0x5F {
                out.append(scalar)
            } else if v == 0x2D || v == 0x20 {
                out.append(UnicodeScalar(0x5F)!)
            }
            if out.count >= 48 { break }
        }
        let cleaned = String(out).trimmingCharacters(in: CharacterSet(charactersIn: "_"))
        return cleaned.isEmpty ? fallback : cleaned
    }
}

/// One element parsed from `get_window_state(tree_format: "elements")`.
/// `value` fields are deliberately dropped during parsing and never stored.
struct GroundedElement: Equatable {
    let elementIndex: Int
    let elementToken: String
    let role: String
    let label: String
    let actions: [String]
    let frame: CGRect?
    let parentIndex: Int?
    let depth: Int
    let enabled: Bool
    let isSecure: Bool
    let isFormSubmit: Bool
    let tabID: String?

    init(
        elementIndex: Int,
        elementToken: String,
        role: String,
        label: String,
        actions: [String],
        frame: CGRect? = nil,
        parentIndex: Int? = nil,
        depth: Int = 0,
        enabled: Bool = true,
        isSecure: Bool = false,
        isFormSubmit: Bool = false,
        tabID: String? = nil
    ) {
        self.elementIndex = elementIndex
        self.elementToken = elementToken
        self.role = role
        self.label = label
        self.actions = actions
        self.frame = frame
        self.parentIndex = parentIndex
        self.depth = depth
        self.enabled = enabled
        self.isSecure = isSecure
        self.isFormSubmit = isFormSubmit
        self.tabID = tabID
    }
}

/// Privacy-safe browser tab entry identified strictly by target `tab_id`.
/// Titles are intentionally discarded so renamed tabs can never match by old title.
struct GroundedTab: Equatable {
    let tabID: String
    let active: Bool

    init(tabID: String, active: Bool) {
        self.tabID = tabID
        self.active = active
    }
}

enum GroundingCoverageTier: String, Equatable {
    case complete
    case partial
    case weak
    case empty
    case unavailable
}

/// Simple, deterministic tree-coverage summary used to decide whether uniqueness
/// can be proven. `score` is strictly diagnostic and never breaks ties.
///
/// Rules (evaluated in order):
/// 1. Degraded or refused driver read -> `.unavailable` (`score = 0.0`).
/// 2. Empty tree without a narrowing query -> `.empty` (`score = 0.0`, `empty_tree` -> `visualNeeded`).
/// 3. Empty tree after a complete narrowing query -> `.complete` (`score = 1.0`, `not_found`).
/// 4. Truncated tree (`truncated == true`, `elements_complete == false`, or non-empty
///    `truncation_reason`) -> `.partial` (`score < 0.5`, cannot prove uniqueness).
/// 5. Only container roles (window/group/scroll area/web area/unknown) or zero labeled
///    elements -> `.weak` (`score <= 0.05`, `blank_canvas` or `unlabelled_tree` -> `visualNeeded`).
/// 6. Complete tree with at least one non-container element and at least one labeled
///    element -> `.complete` (`score` in `[0.5, 1.0]`). When a lookup on such a tree
///    finds no matching control (and no non-actionable match), an unlabelled leaf
///    container, image, canvas, or unknown element covering at least
///    `opaqueRegionAreaThreshold` (40%) of the window area yields
///    `visualNeeded("opaque_region")` instead of `unavailable("not_found")`.
struct GroundingCoverage: Equatable {
    let tier: GroundingCoverageTier
    let elementCount: Int
    let labeledCount: Int
    let nonContainerCount: Int
    let labeledNonContainerCount: Int
    let interactiveCount: Int
    let isTruncated: Bool
    let score: Double
    let reasonCode: String
    let opaqueRegionFraction: Double

    /// Minimum share of window area covered by a single unlabelled leaf container,
    /// image, canvas, or unknown element to classify an unmatched lookup as `opaque_region`.
    static let opaqueRegionAreaThreshold: Double = 0.40

    private static let containerRoles: Set<String> = [
        "window", "group", "scrollarea", "splitgroup", "unknown",
        "webarea", "layoutarea", "genericcontainer", "opaqueprovidergroup",
        "rootwebarea", "region",
    ]

    private static let opaqueRegionRoles: Set<String> = containerRoles.union([
        "image", "imageview", "canvas", "drawing", "graphicsview", "graphics",
    ])

    /// Largest unlabelled leaf element with a container, image, canvas, or unknown role,
    /// returning its element index, clipped screen-coordinate frame, and share of window area.
    static func largestOpaqueLeaf(in observation: GroundingObservation) -> (elementIndex: Int, frame: CGRect, fraction: Double)? {
        let elements = observation.elements
        guard !elements.isEmpty else { return nil }
        let windowRect: CGRect? = elements
            .filter { ControlGroundingNormalizer.normalizeRole($0.role) == "window" }
            .compactMap(\.frame)
            .filter { $0.width > 0 && $0.height > 0 }
            .max(by: { $0.width * $0.height < $1.width * $1.height })
            ?? elements.compactMap(\.frame)
                .filter { $0.width > 0 && $0.height > 0 }
                .reduce(nil as CGRect?) { acc, rect in
                    acc.map { $0.union(rect) } ?? rect
                }
        guard let bounds = windowRect, bounds.width > 0, bounds.height > 0 else { return nil }
        let windowArea = Double(bounds.width * bounds.height)
        guard windowArea.isFinite, windowArea > 0 else { return nil }

        let parentIndices = Set(elements.compactMap(\.parentIndex))
        var best: (elementIndex: Int, frame: CGRect, fraction: Double)?
        for element in elements {
            guard !parentIndices.contains(element.elementIndex) else { continue }
            let role = ControlGroundingNormalizer.normalizeRole(element.role)
            guard role != "window", opaqueRegionRoles.contains(role) else { continue }
            guard ControlGroundingNormalizer.normalizeName(element.label).isEmpty else { continue }
            guard let frame = element.frame, frame.width > 0, frame.height > 0 else { continue }
            let intersection = frame.intersection(bounds)
            guard !intersection.isNull, !intersection.isEmpty,
                  intersection.width.isFinite, intersection.height.isFinite else { continue }
            let fraction = min(1.0, max(0.0, Double(intersection.width * intersection.height) / windowArea))
            if best == nil || fraction > best!.fraction {
                best = (element.elementIndex, intersection, fraction)
            }
        }
        return best
    }

    static func largestOpaqueLeafFrame(in observation: GroundingObservation) -> CGRect? {
        largestOpaqueLeaf(in: observation)?.frame
    }

    /// Largest fraction of the window area covered by an unlabelled leaf element
    /// with a container, image, canvas, or unknown role.
    static func largestOpaqueLeafFraction(in observation: GroundingObservation) -> Double {
        largestOpaqueLeaf(in: observation)?.fraction ?? 0.0
    }

    private static let interactiveRoles: Set<String> = [
        "button", "link", "checkbox", "radiobutton", "radio", "switch",
        "tab", "menuitem", "menuitemcheckbox", "menuitemradio", "option",
        "popupbutton", "combobox", "textfield", "textarea", "searchfield",
        "slider", "stepper", "incrementor", "menubutton", "disclosuretriangle",
    ]

    static func evaluate(observation: GroundingObservation) -> GroundingCoverage {
        if let unavailableCode = observation.unavailableCode {
            return GroundingCoverage(
                tier: .unavailable,
                elementCount: observation.elements.count,
                labeledCount: 0,
                nonContainerCount: 0,
                labeledNonContainerCount: 0,
                interactiveCount: 0,
                isTruncated: observation.isTruncated,
                score: 0.0,
                reasonCode: unavailableCode,
                opaqueRegionFraction: 0.0
            )
        }
        let elements = observation.elements
        if elements.isEmpty {
            if observation.query != nil && !observation.isTruncated {
                return GroundingCoverage(
                    tier: .complete,
                    elementCount: 0,
                    labeledCount: 0,
                    nonContainerCount: 0,
                    labeledNonContainerCount: 0,
                    interactiveCount: 0,
                    isTruncated: false,
                    score: 1.0,
                    reasonCode: "query_empty",
                    opaqueRegionFraction: 0.0
                )
            }
            if observation.isTruncated {
                return GroundingCoverage(
                    tier: .partial,
                    elementCount: 0,
                    labeledCount: 0,
                    nonContainerCount: 0,
                    labeledNonContainerCount: 0,
                    interactiveCount: 0,
                    isTruncated: true,
                    score: 0.0,
                    reasonCode: "truncated_tree",
                    opaqueRegionFraction: 0.0
                )
            }
            return GroundingCoverage(
                tier: .empty,
                elementCount: 0,
                labeledCount: 0,
                nonContainerCount: 0,
                labeledNonContainerCount: 0,
                interactiveCount: 0,
                isTruncated: false,
                score: 0.0,
                reasonCode: "empty_tree",
                opaqueRegionFraction: 0.0
            )
        }

        var labeledCount = 0
        var nonContainerCount = 0
        var labeledNonContainerCount = 0
        var interactiveCount = 0
        for element in elements {
            let role = ControlGroundingNormalizer.normalizeRole(element.role)
            let hasLabel = !ControlGroundingNormalizer.normalizeName(element.label).isEmpty
            if hasLabel { labeledCount += 1 }
            if !containerRoles.contains(role) {
                nonContainerCount += 1
                if hasLabel { labeledNonContainerCount += 1 }
            }
            if interactiveRoles.contains(role) {
                interactiveCount += 1
            }
        }

        let opaqueFraction = largestOpaqueLeafFraction(in: observation)

        if observation.isTruncated {
            let ratio = Double(labeledCount) / Double(max(1, elements.count))
            return GroundingCoverage(
                tier: .partial,
                elementCount: elements.count,
                labeledCount: labeledCount,
                nonContainerCount: nonContainerCount,
                labeledNonContainerCount: labeledNonContainerCount,
                interactiveCount: interactiveCount,
                isTruncated: true,
                score: min(0.49, ratio * 0.5),
                reasonCode: "truncated_tree",
                opaqueRegionFraction: opaqueFraction
            )
        }

        if nonContainerCount == 0 {
            return GroundingCoverage(
                tier: .weak,
                elementCount: elements.count,
                labeledCount: labeledCount,
                nonContainerCount: 0,
                labeledNonContainerCount: 0,
                interactiveCount: interactiveCount,
                isTruncated: false,
                score: 0.0,
                reasonCode: "blank_canvas",
                opaqueRegionFraction: opaqueFraction
            )
        }

        if labeledCount == 0 {
            return GroundingCoverage(
                tier: .weak,
                elementCount: elements.count,
                labeledCount: 0,
                nonContainerCount: nonContainerCount,
                labeledNonContainerCount: 0,
                interactiveCount: interactiveCount,
                isTruncated: false,
                score: 0.05,
                reasonCode: "unlabelled_tree",
                opaqueRegionFraction: opaqueFraction
            )
        }

        let ratio = Double(labeledNonContainerCount) / Double(max(1, nonContainerCount))
        return GroundingCoverage(
            tier: .complete,
            elementCount: elements.count,
            labeledCount: labeledCount,
            nonContainerCount: nonContainerCount,
            labeledNonContainerCount: labeledNonContainerCount,
            interactiveCount: interactiveCount,
            isTruncated: false,
            score: 0.5 + 0.5 * ratio,
            reasonCode: "complete",
            opaqueRegionFraction: opaqueFraction
        )
    }
}

/// One immutable window observation bound to session epoch, PID, process start
/// time, window ID, bundle ID, snapshot ID, and monotonic revision.
struct GroundingObservation: Equatable {
    let snapshotID: String
    let sessionEpoch: Int
    let pid: pid_t
    let processStartNs: Int
    let windowID: Int
    let bundleID: String
    let revision: UInt64
    let elements: [GroundedElement]
    let tabs: [GroundedTab]
    let isTruncated: Bool
    let truncationReason: String?
    let query: String?
    let degradedReason: String?
    let refusalCode: String?
    let isDocumentApp: Bool
    let documentHasText: Bool?
    let isProtectedOSApp: Bool
    let isOwnPanel: Bool

    init(
        snapshotID: String,
        sessionEpoch: Int,
        pid: pid_t,
        processStartNs: Int,
        windowID: Int,
        bundleID: String,
        revision: UInt64,
        elements: [GroundedElement],
        tabs: [GroundedTab] = [],
        isTruncated: Bool = false,
        truncationReason: String? = nil,
        query: String? = nil,
        degradedReason: String? = nil,
        refusalCode: String? = nil,
        isDocumentApp: Bool = false,
        documentHasText: Bool? = nil,
        isProtectedOSApp: Bool = false,
        isOwnPanel: Bool = false
    ) {
        self.snapshotID = snapshotID
        self.sessionEpoch = sessionEpoch
        self.pid = pid
        self.processStartNs = processStartNs
        self.windowID = windowID
        self.bundleID = bundleID
        self.revision = revision
        self.elements = elements
        self.tabs = tabs
        self.isTruncated = isTruncated
        self.truncationReason = truncationReason
        self.query = query
        self.degradedReason = degradedReason
        self.refusalCode = refusalCode
        self.isDocumentApp = isDocumentApp
        self.documentHasText = documentHasText
        self.isProtectedOSApp = isProtectedOSApp
        self.isOwnPanel = isOwnPanel
    }

    var unavailableCode: String? {
        if let refusalCode, !refusalCode.isEmpty {
            return ControlGroundingNormalizer.sanitizeCode(refusalCode, fallback: "driver_refused")
        }
        if let degradedReason, !degradedReason.isEmpty {
            return ControlGroundingNormalizer.sanitizeCode(degradedReason, fallback: "ax_degraded")
        }
        return nil
    }

    var coverage: GroundingCoverage {
        GroundingCoverage.evaluate(observation: self)
    }
}

// MARK: - Bound handle & exhaustive result

/// Handle bound to one exact observation, driver session epoch, process start time,
/// window ID, bundle ID, and observation revision.
/// `init` is `fileprivate` so callers cannot forge a handle from a bare token or index.
struct GroundedControlHandle: Equatable {
    let snapshotID: String
    let elementToken: String
    let elementIndex: Int
    let sessionEpoch: Int
    let pid: pid_t
    let processStartNs: Int
    let windowID: Int
    let bundleID: String
    let observationRevision: UInt64
    let role: String
    let tabID: String?

    fileprivate init(
        snapshotID: String,
        elementToken: String,
        elementIndex: Int,
        sessionEpoch: Int,
        pid: pid_t,
        processStartNs: Int,
        windowID: Int,
        bundleID: String,
        observationRevision: UInt64,
        role: String,
        tabID: String?
    ) {
        self.snapshotID = snapshotID
        self.elementToken = elementToken
        self.elementIndex = elementIndex
        self.sessionEpoch = sessionEpoch
        self.pid = pid
        self.processStartNs = processStartNs
        self.windowID = windowID
        self.bundleID = bundleID
        self.observationRevision = observationRevision
        self.role = role
        self.tabID = tabID
    }
}

/// Live identity snapshot validated against a `GroundedControlHandle` right before use.
struct GroundingHandleContext: Equatable {
    let sessionEpoch: Int
    let pid: pid_t
    let processStartNs: Int
    let windowID: Int
    let bundleID: String
    let latestSnapshotID: String?
    let latestObservationRevision: UInt64?
    let presentTokens: Set<String>?
    let elementRoleAtIndex: String?
    let elementLabelAtIndex: String?
    let expectedLabel: String?
    let activeTabID: String?

    init(
        sessionEpoch: Int,
        pid: pid_t,
        processStartNs: Int,
        windowID: Int,
        bundleID: String,
        latestSnapshotID: String? = nil,
        latestObservationRevision: UInt64? = nil,
        presentTokens: Set<String>? = nil,
        elementRoleAtIndex: String? = nil,
        elementLabelAtIndex: String? = nil,
        expectedLabel: String? = nil,
        activeTabID: String? = nil
    ) {
        self.sessionEpoch = sessionEpoch
        self.pid = pid
        self.processStartNs = processStartNs
        self.windowID = windowID
        self.bundleID = bundleID
        self.latestSnapshotID = latestSnapshotID
        self.latestObservationRevision = latestObservationRevision
        self.presentTokens = presentTokens
        self.elementRoleAtIndex = elementRoleAtIndex
        self.elementLabelAtIndex = elementLabelAtIndex
        self.expectedLabel = expectedLabel
        self.activeTabID = activeTabID
    }
}

enum ControlGroundingValidator {
    /// Returns `nil` when every binding matches, or a stable `stale` code otherwise.
    static func validate(handle: GroundedControlHandle, against context: GroundingHandleContext) -> String? {
        guard !handle.snapshotID.isEmpty,
              !handle.elementToken.isEmpty,
              handle.elementToken.hasPrefix(handle.snapshotID + ":") else {
            return "invalid_handle"
        }
        if handle.sessionEpoch != context.sessionEpoch {
            return "epoch_mismatch"
        }
        if handle.pid != context.pid {
            return "pid_mismatch"
        }
        if handle.processStartNs <= 0 || context.processStartNs <= 0 || handle.processStartNs != context.processStartNs {
            return "process_reused"
        }
        if handle.windowID != context.windowID {
            return "window_mismatch"
        }
        if handle.bundleID.isEmpty || context.bundleID.isEmpty
            || handle.bundleID.lowercased() != context.bundleID.lowercased() {
            return "bundle_mismatch"
        }
        if let latestSnap = context.latestSnapshotID, latestSnap != handle.snapshotID {
            return "snapshot_superseded"
        }
        if let latestRev = context.latestObservationRevision, latestRev != handle.observationRevision {
            return "revision_mismatch"
        }
        if let present = context.presentTokens, !present.contains(handle.elementToken) {
            return "control_missing"
        }
        if let expectedTab = handle.tabID, let currentTab = context.activeTabID, expectedTab != currentTab {
            return "tab_mismatch"
        }
        if let roleAtIndex = context.elementRoleAtIndex,
           ControlGroundingNormalizer.normalizeRole(roleAtIndex) != ControlGroundingNormalizer.normalizeRole(handle.role) {
            return "control_replaced"
        }
        if let labelAtIndex = context.elementLabelAtIndex,
           let expectedLabel = context.expectedLabel,
           ControlGroundingNormalizer.normalizeName(labelAtIndex) != ControlGroundingNormalizer.normalizeName(expectedLabel) {
            return "control_replaced"
        }
        return nil
    }

    /// Validates a handle against a freshly observed window snapshot.
    static func validate(
        handle: GroundedControlHandle,
        against observation: GroundingObservation,
        expectedLabel: String? = nil
    ) -> String? {
        if let unavailable = observation.unavailableCode {
            return unavailable
        }
        let tokens = Set(observation.elements.map(\.elementToken))
        let atIndex = observation.elements.first(where: { $0.elementIndex == handle.elementIndex })
        let activeTab = observation.tabs.first(where: { $0.active })?.tabID
        let context = GroundingHandleContext(
            sessionEpoch: observation.sessionEpoch,
            pid: observation.pid,
            processStartNs: observation.processStartNs,
            windowID: observation.windowID,
            bundleID: observation.bundleID,
            latestSnapshotID: observation.snapshotID,
            latestObservationRevision: observation.revision,
            presentTokens: tokens,
            elementRoleAtIndex: atIndex?.role,
            elementLabelAtIndex: atIndex?.label,
            expectedLabel: expectedLabel,
            activeTabID: activeTab
        )
        return validate(handle: handle, against: context)
    }
}

/// Exhaustive grounding result. Callers must handle every case; there is no best guess.
enum GroundingResult: Equatable {
    case resolved(handle: GroundedControlHandle, evidence: FastPathTargetEvidence)
    case ambiguous(candidateCount: Int, code: String)
    case visualNeeded(code: String)
    case unavailable(code: String)
    case stale(code: String)

    var outcomeName: String {
        switch self {
        case .resolved: return "resolved"
        case .ambiguous: return "ambiguous"
        case .visualNeeded: return "visual_needed"
        case .unavailable: return "unavailable"
        case .stale: return "stale"
        }
    }

    var code: String {
        switch self {
        case .resolved: return "resolved"
        case .ambiguous(_, let code): return code
        case .visualNeeded(let code): return code
        case .unavailable(let code): return code
        case .stale(let code): return code
        }
    }

    var candidateCount: Int {
        switch self {
        case .resolved: return 1
        case .ambiguous(let count, _): return count
        case .visualNeeded, .unavailable, .stale: return 0
        }
    }
}

// MARK: - Pure resolver

enum ControlGroundingResolver {
    private static let clickCompatibleActions: Set<String> = [
        "press", "click", "confirm", "pick", "open",
    ]
    private static let textWriteActions: Set<String> = ["set_value", "type_text"]
    private static let editableTextRoles = Set(
        FastPathClassifier.editableTextRoles.map(ControlGroundingNormalizer.normalizeRole)
    )

    static func resolve(request: GroundingRequest, observation: GroundingObservation) -> GroundingResult {
        guard !request.normalizedRole.isEmpty, !request.normalizedName.isEmpty else {
            return .unavailable(code: "invalid_request")
        }
        if let unavailableCode = observation.unavailableCode {
            return .unavailable(code: unavailableCode)
        }
        guard !observation.snapshotID.isEmpty,
              observation.pid > 0,
              observation.processStartNs > 0,
              observation.windowID > 0,
              !observation.bundleID.isEmpty else {
            return .stale(code: "invalid_observation")
        }
        var verifiedActiveTabID: String?
        if let targetTabID = request.targetTabID, !targetTabID.isEmpty {
            guard !observation.tabs.isEmpty else {
                return .unavailable(code: "tab_unverified")
            }
            let matchingTabs = observation.tabs.filter { $0.tabID == targetTabID }
            if matchingTabs.isEmpty {
                return .stale(code: "tab_not_found")
            }
            if matchingTabs.count > 1 {
                return .ambiguous(candidateCount: matchingTabs.count, code: "ambiguous_tab_id")
            }
            let activeTabs = observation.tabs.filter(\.active)
            guard activeTabs.count == 1, activeTabs[0].tabID == targetTabID else {
                return .stale(code: "tab_not_active")
            }
            verifiedActiveTabID = activeTabs[0].tabID
        }

        let coverage = observation.coverage
        switch coverage.tier {
        case .unavailable:
            return .unavailable(code: coverage.reasonCode)
        case .empty, .weak:
            return .visualNeeded(code: coverage.reasonCode)
        case .partial, .complete:
            break
        }

        let byIndex = Dictionary(
            observation.elements.map { ($0.elementIndex, $0) },
            uniquingKeysWith: { first, _ in first }
        )
        let wantRole = request.normalizedRole
        let wantName = request.normalizedName
        let wantAncestor = request.normalizedAncestorName
        let wantAction = request.normalizedAction
        let expectedPrefix = observation.snapshotID + ":"

        var matches: [GroundedElement] = []
        var nonActionableMatchCount = 0
        for element in observation.elements {
            guard !element.elementToken.isEmpty,
                  element.elementToken.hasPrefix(expectedPrefix) else {
                continue
            }
            let tokenParts = element.elementToken.split(separator: ":", maxSplits: 1, omittingEmptySubsequences: false)
            guard tokenParts.count == 2,
                  String(tokenParts[0]) == observation.snapshotID,
                  let tokenIndex = Int(tokenParts[1]),
                  tokenIndex == element.elementIndex else {
                continue
            }
            guard ControlGroundingNormalizer.normalizeRole(element.role) == wantRole else { continue }
            guard ControlGroundingNormalizer.normalizeName(element.label) == wantName else { continue }
            if let verifiedActiveTabID, let elTabID = element.tabID, elTabID != verifiedActiveTabID {
                continue
            }
            if let wantAncestor {
                guard hasAncestor(of: element, matching: wantAncestor, in: byIndex) else { continue }
            }
            guard element.enabled && elementSupportsAction(element, intended: wantAction) else {
                nonActionableMatchCount += 1
                continue
            }
            matches.append(element)
        }

        if matches.count > 1 {
            let code = coverage.isTruncated ? "ambiguous_truncated" : "ambiguous_candidates"
            return .ambiguous(candidateCount: matches.count, code: code)
        }
        if coverage.isTruncated {
            // A truncated tree cannot prove uniqueness; a second match may be missing.
            return .visualNeeded(code: "truncated_tree")
        }
        guard matches.count == 1, let chosen = matches.first else {
            if nonActionableMatchCount > 0 {
                return .unavailable(code: "not_actionable")
            }
            if coverage.opaqueRegionFraction >= GroundingCoverage.opaqueRegionAreaThreshold {
                return .visualNeeded(code: "opaque_region")
            }
            return .unavailable(code: "not_found")
        }

        let handle = GroundedControlHandle(
            snapshotID: observation.snapshotID,
            elementToken: chosen.elementToken,
            elementIndex: chosen.elementIndex,
            sessionEpoch: observation.sessionEpoch,
            pid: observation.pid,
            processStartNs: observation.processStartNs,
            windowID: observation.windowID,
            bundleID: observation.bundleID,
            observationRevision: observation.revision,
            role: chosen.role,
            tabID: chosen.tabID ?? verifiedActiveTabID
        )
        let isProtectedOS = observation.isProtectedOSApp
            || FastPathClassifier.isProtectedOSBundle(observation.bundleID)
        let evidence = FastPathTargetEvidence(
            bundleID: observation.bundleID,
            role: chosen.role,
            label: chosen.label,
            isDocumentApp: observation.isDocumentApp,
            documentHasText: observation.documentHasText,
            isProtectedOSApp: isProtectedOS,
            isOwnPanel: observation.isOwnPanel,
            isSecureField: chosen.isSecure || chosen.role == "AXSecureTextField",
            isFormSubmit: chosen.isFormSubmit,
            knownSnapshot: true
        )
        return .resolved(handle: handle, evidence: evidence)
    }

    private static func elementSupportsAction(_ element: GroundedElement, intended: String) -> Bool {
        // Writing text is not an accessibility action, so no element lists it. The role decides.
        if textWriteActions.contains(intended) {
            return editableTextRoles.contains(ControlGroundingNormalizer.normalizeRole(element.role))
        }
        guard !intended.isEmpty, !element.actions.isEmpty else { return false }
        let normalized = Set(element.actions.map(ControlGroundingNormalizer.normalizeAction))
        if normalized.contains(intended) { return true }
        if intended == "click" {
            return !normalized.isDisjoint(with: clickCompatibleActions)
        }
        return false
    }

    private static func hasAncestor(
        of element: GroundedElement,
        matching normalizedAncestor: String,
        in byIndex: [Int: GroundedElement]
    ) -> Bool {
        var visited: Set<Int> = [element.elementIndex]
        var cursor = element.parentIndex
        while let idx = cursor {
            guard visited.insert(idx).inserted else { return false }
            guard let parent = byIndex[idx] else { return false }
            if ControlGroundingNormalizer.normalizeName(parent.label) == normalizedAncestor {
                return true
            }
            cursor = parent.parentIndex
        }
        return false
    }
}

// MARK: - Parser for `get_window_state(tree_format: "elements")`

enum GroundingTreeParser {
    private static let refusalCodes: Set<String> = [
        "window_owner_pid_mismatch",
        "window_id_not_found",
    ]

    /// Builds `get_window_state` arguments that never request a screenshot.
    static func observationArguments(pid: pid_t, windowID: Int, query: String? = nil) -> [String: Any] {
        var args: [String: Any] = [
            "pid": Int(pid),
            "window_id": windowID,
            "include_screenshot": false,
            "tree_format": "elements",
        ]
        if let query, !query.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            args["query"] = query
        }
        return args
    }

    /// Parses a driver reply, dropping `value` fields immediately on arrival.
    static func parse(
        reply: DriverToolReply,
        pid: pid_t,
        windowID: Int,
        bundleID: String,
        processStartNs: Int,
        sessionEpoch: Int,
        revision: UInt64,
        query: String? = nil,
        isDocumentApp: Bool = false,
        documentHasText: Bool? = nil,
        isProtectedOSApp: Bool = false,
        isOwnPanel: Bool = false
    ) -> GroundingObservation {
        func unavailable(_ code: String) -> GroundingObservation {
            GroundingObservation(
                snapshotID: "",
                sessionEpoch: sessionEpoch,
                pid: pid,
                processStartNs: processStartNs,
                windowID: windowID,
                bundleID: bundleID,
                revision: revision,
                elements: [],
                query: query,
                refusalCode: code,
                isDocumentApp: isDocumentApp,
                documentHasText: documentHasText,
                isProtectedOSApp: isProtectedOSApp,
                isOwnPanel: isOwnPanel
            )
        }

        let topDict: [String: Any]
        switch reply {
        case .noReply:
            return unavailable("no_reply")
        case .rpcError(let err):
            if let code = extractRefusalCode(from: err) {
                return unavailable(code)
            }
            return unavailable("rpc_error")
        case .result(let optDict):
            guard let dict = optDict else {
                return unavailable("no_reply")
            }
            topDict = dict
        }

        let payload = (topDict["structuredContent"] as? [String: Any]) ?? topDict

        if (topDict["isError"] as? Bool) == true || (payload["isError"] as? Bool) == true {
            if let code = extractRefusalCode(from: payload) ?? extractRefusalCode(from: topDict) {
                return unavailable(code)
            }
            return unavailable("driver_error")
        }

        if let code = extractRefusalCode(from: payload) ?? extractRefusalCode(from: topDict) {
            return unavailable(code)
        }

        if let respPid = intValue(payload["pid"]), respPid != Int(pid) {
            return unavailable("window_owner_pid_mismatch")
        }
        if let respWid = intValue(payload["window_id"]), respWid != windowID {
            return unavailable("window_id_not_found")
        }

        let degraded = (payload["degraded_reason"] as? String) ?? (topDict["degraded_reason"] as? String)
        let snapshotID = (payload["snapshot_id"] as? String) ?? (topDict["snapshot_id"] as? String) ?? ""
        let truncationReason = (payload["truncation_reason"] as? String) ?? (topDict["truncation_reason"] as? String)
        let explicitTruncated = (payload["truncated"] as? Bool) ?? (topDict["truncated"] as? Bool) ?? false
        let elementsComplete = (payload["elements_complete"] as? Bool) ?? (topDict["elements_complete"] as? Bool)
        let isTruncated = explicitTruncated
            || (elementsComplete == false)
            || !(truncationReason?.isEmpty ?? true)

        let rawElements = (payload["elements"] as? [[String: Any]])
            ?? (topDict["elements"] as? [[String: Any]])
            ?? []
        var elements: [GroundedElement] = []
        elements.reserveCapacity(rawElements.count)
        for item in rawElements {
            // Explicitly drop `value` fields immediately: only structural metadata and
            // in-memory `label` are read for deterministic matching.
            guard let index = intValue(item["element_index"]),
                  let role = item["role"] as? String, !role.isEmpty else {
                continue
            }
            let rawToken = (item["element_token"] as? String) ?? ""
            let label = (item["label"] as? String) ?? ""
            let actions = parseActions(item["actions"])
            let frame = parseFrame(item["frame"])
            let parentIndex = intValue(item["parent_index"])
            let depth = intValue(item["depth"]) ?? 0
            let enabled: Bool
            if let flag = item["enabled"] as? Bool {
                enabled = flag
            } else if let flag = item["is_enabled"] as? Bool {
                enabled = flag
            } else if let disabled = item["disabled"] as? Bool {
                enabled = !disabled
            } else {
                enabled = true
            }
            let isSecure = (item["secure"] as? Bool) == true
                || (item["is_secure"] as? Bool) == true
                || role == "AXSecureTextField"
            let isFormSubmit = (item["is_form_submit"] as? Bool) == true
            let tabID = item["tab_id"] as? String
            elements.append(GroundedElement(
                elementIndex: index,
                elementToken: rawToken,
                role: role,
                label: label,
                actions: actions,
                frame: frame,
                parentIndex: parentIndex,
                depth: depth,
                enabled: enabled,
                isSecure: isSecure,
                isFormSubmit: isFormSubmit,
                tabID: tabID
            ))
        }

        let rawTabs = (payload["tabs"] as? [[String: Any]])
            ?? (topDict["tabs"] as? [[String: Any]])
            ?? []
        let tabs: [GroundedTab] = rawTabs.compactMap { tab in
            guard let id = tab["tab_id"] as? String, !id.isEmpty else { return nil }
            let active = (tab["active"] as? Bool) ?? false
            // Tab title is deliberately ignored so renamed tabs never match by title.
            return GroundedTab(tabID: id, active: active)
        }

        return GroundingObservation(
            snapshotID: snapshotID,
            sessionEpoch: sessionEpoch,
            pid: pid,
            processStartNs: processStartNs,
            windowID: windowID,
            bundleID: bundleID,
            revision: revision,
            elements: elements,
            tabs: tabs,
            isTruncated: isTruncated,
            truncationReason: truncationReason,
            query: query,
            degradedReason: degraded,
            refusalCode: nil,
            isDocumentApp: isDocumentApp,
            documentHasText: documentHasText,
            isProtectedOSApp: isProtectedOSApp,
            isOwnPanel: isOwnPanel
        )
    }

    private static func extractRefusalCode(from dict: [String: Any]) -> String? {
        for key in ["error_code", "code", "refusal_code", "reason_code", "status", "error"] {
            if let text = dict[key] as? String, refusalCodes.contains(text) {
                return text
            }
        }
        if let message = dict["message"] as? String {
            for candidate in refusalCodes where message.contains(candidate) {
                return candidate
            }
        }
        if let content = dict["content"] as? [[String: Any]] {
            for entry in content {
                if let text = entry["text"] as? String {
                    for candidate in refusalCodes where text.contains(candidate) {
                        return candidate
                    }
                }
            }
        }
        return nil
    }

    private static func parseActions(_ raw: Any?) -> [String] {
        guard let list = raw as? [Any] else { return [] }
        return list.compactMap { $0 as? String }
    }

    /// Parses rectangles using either `width`/`height` or `w`/`h`.
    /// Rejects malformed values or conflicting full/short extent keys.
    static func parseFrame(_ raw: Any?) -> CGRect? {
        guard let dict = raw as? [String: Any],
              let x = doubleValue(dict["x"]),
              let y = doubleValue(dict["y"]),
              x.isFinite, y.isFinite else {
            return nil
        }
        guard let width = parseExtent(full: dict["width"], short: dict["w"]),
              let height = parseExtent(full: dict["height"], short: dict["h"]),
              width.isFinite, height.isFinite, width >= 0, height >= 0 else {
            return nil
        }
        return CGRect(x: x, y: y, width: width, height: height)
    }

    private static func parseExtent(full: Any?, short: Any?) -> Double? {
        let hasFull = full != nil && !(full is NSNull)
        let hasShort = short != nil && !(short is NSNull)
        if hasFull && hasShort {
            guard let f = doubleValue(full), let s = doubleValue(short), abs(f - s) <= 1e-6 else {
                return nil
            }
            return f
        }
        if hasFull { return doubleValue(full) }
        if hasShort { return doubleValue(short) }
        return nil
    }

    static func intValue(_ value: Any?) -> Int? {
        if let number = value as? NSNumber {
            if CFGetTypeID(number) == CFBooleanGetTypeID() { return nil }
            return number.intValue
        }
        if let i = value as? Int { return i }
        if let s = value as? String { return Int(s) }
        return nil
    }

    static func doubleValue(_ value: Any?) -> Double? {
        if let number = value as? NSNumber {
            if CFGetTypeID(number) == CFBooleanGetTypeID() { return nil }
            return number.doubleValue
        }
        if let d = value as? Double { return d }
        if let i = value as? Int { return Double(i) }
        return nil
    }
}

// MARK: - Isolated evidence store (never touches SpeakingGate or FrontWindowGate snapshots)

/// Stores validated CU-11 grounding handles and their local `FastPathTargetEvidence`
/// completely separately from the cloud route's `SpeakingGate` and `FrontWindowGate` caches.
final class GroundingEvidenceStore {
    struct Entry {
        let handle: GroundedControlHandle
        let evidence: FastPathTargetEvidence
    }

    private struct WindowKey: Hashable {
        let pid: pid_t
        let windowID: Int
    }

    private struct WindowLatest {
        let snapshotID: String
        let revision: UInt64
        let sessionEpoch: Int
    }

    private var byToken: [String: Entry] = [:]
    private var latestByWindow: [WindowKey: WindowLatest] = [:]
    private var revisionCounter: UInt64 = 0

    func nextRevision() -> UInt64 {
        revisionCounter &+= 1
        return revisionCounter
    }

    func recordObservation(
        snapshotID: String,
        revision: UInt64,
        sessionEpoch: Int,
        pid: pid_t,
        windowID: Int
    ) {
        let key = WindowKey(pid: pid, windowID: windowID)
        // A new snapshot for the same window invalidates all older tokens for that window.
        byToken = byToken.filter { _, entry in
            !(entry.handle.pid == pid && entry.handle.windowID == windowID)
        }
        if !snapshotID.isEmpty {
            latestByWindow[key] = WindowLatest(
                snapshotID: snapshotID,
                revision: revision,
                sessionEpoch: sessionEpoch
            )
        } else {
            latestByWindow.removeValue(forKey: key)
        }
    }

    @discardableResult
    func recordResolved(handle: GroundedControlHandle, evidence: FastPathTargetEvidence) -> Bool {
        let key = WindowKey(pid: handle.pid, windowID: handle.windowID)
        guard let latest = latestByWindow[key],
              !latest.snapshotID.isEmpty,
              latest.snapshotID == handle.snapshotID,
              latest.revision == handle.observationRevision,
              latest.sessionEpoch == handle.sessionEpoch else {
            return false
        }
        byToken[handle.elementToken] = Entry(handle: handle, evidence: evidence)
        return true
    }

    func invalidateWindow(pid: pid_t, windowID: Int) {
        let key = WindowKey(pid: pid, windowID: windowID)
        latestByWindow.removeValue(forKey: key)
        byToken = byToken.filter { _, entry in
            !(entry.handle.pid == pid && entry.handle.windowID == windowID)
        }
    }

    func clear() {
        byToken.removeAll()
        latestByWindow.removeAll()
    }

    func target(for token: String) -> (pid: pid_t, windowID: Int)? {
        guard let entry = byToken[token] else { return nil }
        return (entry.handle.pid, entry.handle.windowID)
    }

    func latestSnapshot(pid: pid_t, windowID: Int) -> (snapshotID: String, revision: UInt64, sessionEpoch: Int)? {
        guard let latest = latestByWindow[WindowKey(pid: pid, windowID: windowID)] else { return nil }
        return (latest.snapshotID, latest.revision, latest.sessionEpoch)
    }

    func validatedEvidence(
        for envelope: CommandEnvelope,
        sessionEpoch: Int?,
        processStartNs: (pid_t) -> Int,
        bundleID: (pid_t) -> String?
    ) -> FastPathTargetEvidence? {
        guard let token = envelope.target.elementToken,
              let entry = byToken[token] else {
            return nil
        }
        let handle = entry.handle
        if let claimedPid = envelope.target.pid, claimedPid != Int64(handle.pid) {
            return nil
        }
        if let claimedWid = envelope.target.windowID, claimedWid != Int64(handle.windowID) {
            return nil
        }
        if let claimedBundle = envelope.target.bundleID, !claimedBundle.isEmpty,
           claimedBundle.lowercased() != handle.bundleID.lowercased() {
            return nil
        }
        guard let epoch = sessionEpoch,
              let latest = latestByWindow[WindowKey(pid: handle.pid, windowID: handle.windowID)],
              let liveBundle = bundleID(handle.pid), !liveBundle.isEmpty else {
            return nil
        }
        let context = GroundingHandleContext(
            sessionEpoch: epoch,
            pid: handle.pid,
            processStartNs: processStartNs(handle.pid),
            windowID: handle.windowID,
            bundleID: liveBundle,
            latestSnapshotID: latest.snapshotID,
            latestObservationRevision: latest.revision
        )
        guard ControlGroundingValidator.validate(handle: handle, against: context) == nil else {
            return nil
        }
        return entry.evidence
    }
}

// MARK: - Envelope builder (label never authorizes a click)

enum ControlGroundingEnvelopeBuilder {
    static let branch = "grounding"

    /// Converts a resolved handle into a typed `click` envelope carrying `element_token`
    /// with NO `x`/`y` coordinates and NO spoofable `name`/`label` args.
    /// The CU-08 classifier and dispatcher decide strictly from local evidence.
    static func clickEnvelope(
        from handle: GroundedControlHandle,
        requestID: String,
        generation: Int64,
        revision: Int64,
        idempotencyKey: String,
        deadlineMs: Int64 = 5_000
    ) -> CommandEnvelope? {
        let targetJSON: JSONValue = .object([
            "kind": .string(CommandTargetKind.node.rawValue),
            "pid": .int(Int64(handle.pid)),
            "window_id": .int(Int64(handle.windowID)),
            "element_token": .string(handle.elementToken),
            "frame_id": .null,
            "bundle_id": .string(handle.bundleID),
            "tab_id": handle.tabID.map(JSONValue.string) ?? .null,
        ])
        let payload: JSONValue = .object([
            "v": .int(CommandEnvelope.protocolVersion),
            "request": .string(requestID),
            "branch": .string(branch),
            "generation": .int(max(0, generation)),
            "target": targetJSON,
            "revision": .int(max(0, revision)),
            "verb": .string(CommandVerb.click.rawValue),
            "args": .object([:]),
            "expected_change": .object([
                "kind": .string(ExpectedChangeKind.stateChange.rawValue),
                "summary": .null,
            ]),
            "deadline_ms": .int(max(1, min(CommandEnvelope.maxDeadlineMs, deadlineMs))),
            "idempotency_key": .string(idempotencyKey),
        ])
        return try? CommandEnvelope.validate(json: payload)
    }

    /// Derives driver `tools/call` arguments directly from the validated envelope,
    /// enforcing that `element_token` is present and pixel coordinates are absent.
    static func driverArguments(from envelope: CommandEnvelope) -> [String: Any]? {
        guard envelope.verb == .click,
              let bridged = FastPathPanelBridge.toolAndArguments(for: envelope) else {
            return nil
        }
        var args = bridged.arguments
        guard let token = args["element_token"] as? String, !token.isEmpty,
              args["x"] == nil, args["y"] == nil else {
            return nil
        }
        if FrontWindowGate.deliveryModeTools.contains(bridged.tool) {
            args["delivery_mode"] = "foreground"
        }
        return args
    }
}

// MARK: - Narrow-once and reobserve-once coordinator

enum ControlGroundingCoordinator {
    /// Runs grounding through a ready-only driver connection:
    /// - Enforces Stop/pause before every read and after every reply.
    /// - Never sends `include_screenshot: true`.
    /// - Narrows at most once with `query` when a tree is truncated.
    /// - Reobserves at most once on `stale`, and never when `actionMayHaveBeenSent` is true.
    static func run(
        request: GroundingRequest,
        pid: pid_t,
        windowID: Int,
        bundleID: String,
        driver: GroundingToolDispatching,
        store: GroundingEvidenceStore,
        processStartNs: @escaping (pid_t) -> Int,
        isStopped: @escaping () -> Bool,
        isPaused: @escaping () -> Bool,
        timeout: TimeInterval,
        actionMayHaveBeenSent: Bool = false,
        isDocumentApp: Bool = false,
        documentHasText: Bool? = nil,
        isProtectedOSApp: Bool = false,
        isOwnPanel: Bool = false,
        onFinished: @escaping (GroundingResult, GroundingCoverage?, Bool, Bool) -> Void
    ) {
        var didReobserve = false
        var didNarrow = false

        func finish(_ result: GroundingResult, coverage: GroundingCoverage?) {
            if case .resolved(let handle, let evidence) = result,
               !store.recordResolved(handle: handle, evidence: evidence) {
                onFinished(.stale(code: "snapshot_superseded"), coverage, didReobserve, didNarrow)
                return
            }
            onFinished(result, coverage, didReobserve, didNarrow)
        }

        func attempt(query: String?) {
            if isPaused() {
                finish(.unavailable(code: "paused"), coverage: nil)
                return
            }
            if isStopped() {
                finish(.unavailable(code: "stopped"), coverage: nil)
                return
            }
            guard driver.isReadyForInstantCall else {
                driver.warmConnection()
                finish(.unavailable(code: "driver_cold"), coverage: nil)
                return
            }
            let startNs = processStartNs(pid)
            guard startNs > 0 else {
                finish(.unavailable(code: "process_unavailable"), coverage: nil)
                return
            }
            let epoch = driver.connectionEpoch
            let revision = store.nextRevision()
            let args = GroundingTreeParser.observationArguments(pid: pid, windowID: windowID, query: query)
            let sent = driver.callToolReplyIfReady("get_window_state", arguments: args, timeout: timeout) { reply in
                if isPaused() {
                    finish(.unavailable(code: "paused"), coverage: nil)
                    return
                }
                if isStopped() {
                    finish(.unavailable(code: "stopped"), coverage: nil)
                    return
                }
                let postEpoch = driver.connectionEpoch
                let postStartNs = processStartNs(pid)
                let staleResult: GroundingResult?
                if postEpoch != epoch {
                    staleResult = .stale(code: "epoch_mismatch")
                } else if postStartNs != startNs {
                    staleResult = .stale(code: "process_reused")
                } else {
                    staleResult = nil
                }
                if let staleResult {
                    if !didReobserve && !actionMayHaveBeenSent {
                        didReobserve = true
                        attempt(query: nil)
                    } else {
                        finish(staleResult, coverage: nil)
                    }
                    return
                }

                let observation = GroundingTreeParser.parse(
                    reply: reply,
                    pid: pid,
                    windowID: windowID,
                    bundleID: bundleID,
                    processStartNs: startNs,
                    sessionEpoch: epoch,
                    revision: revision,
                    query: query,
                    isDocumentApp: isDocumentApp,
                    documentHasText: documentHasText,
                    isProtectedOSApp: isProtectedOSApp,
                    isOwnPanel: isOwnPanel
                )
                store.recordObservation(
                    snapshotID: observation.snapshotID,
                    revision: observation.revision,
                    sessionEpoch: observation.sessionEpoch,
                    pid: pid,
                    windowID: windowID
                )
                let coverage = observation.coverage
                let result = ControlGroundingResolver.resolve(request: request, observation: observation)

                if case .ambiguous = result {
                    finish(result, coverage: coverage)
                    return
                }
                if !didNarrow && coverage.isTruncated && !request.normalizedName.isEmpty {
                    didNarrow = true
                    attempt(query: request.name)
                    return
                }
                if case .stale = result, !didReobserve && !actionMayHaveBeenSent {
                    didReobserve = true
                    attempt(query: nil)
                    return
                }
                finish(result, coverage: coverage)
            }
            if !sent {
                driver.warmConnection()
                finish(.unavailable(code: "driver_cold"), coverage: nil)
            }
        }

        attempt(query: nil)
    }
}

import AppKit
import Foundation
import SwiftUI

// Real AppKit/SwiftUI view-tree accessibility harness for PanelView.swift & TaskControls.swift.
// Uses minimal stand-ins for PromptAgent, PanelVoice, LiveRequest, and TaskCoordinator
// so it compiles with only TaskControls.swift + PanelView.swift.

enum WorkerActionMode: Equatable {
    case foreground
    case background
}

struct BackgroundForegroundRequest: Equatable {
    let promptLine: String
}

enum SpeechSourceState: Equatable {
    case idle
    case connecting
    case sending
    case stopped
}

struct SpeechTranscript: Equatable {
    var settled: String = ""
    var guess: String = ""
    var text: String { settled + guess }
    var isEmpty: Bool { settled.isEmpty && guess.isEmpty }
}

enum LiveRequest {
    static func isQuestion(_ text: String) -> Bool {
        text.trimmingCharacters(in: .whitespacesAndNewlines).hasSuffix("?")
    }
}

final class PromptAgent: ObservableObject {
    enum Phase: Equatable {
        case idle, running, done, stopped, failed
    }

    struct Step: Identifiable, Equatable {
        let id: Int
        let text: String
    }

    @Published var phase: Phase = .idle
    @Published var paused = false
    @Published var message = ""
    @Published var hasAccess: Bool? = true
    @Published var drawAccessMissing = false
    @Published var requestingAccess = false
    @Published var heardNotSent = false
    @Published var steps: [Step] = []
    @Published var waitNotice: String? = nil
    @Published var pauseReason: String? = nil
    var actionMode: WorkerActionMode = .foreground
    @Published var foregroundPrompt: BackgroundForegroundRequest? = nil
}

final class PanelVoice: ObservableObject {
    @Published var isAvailable = false
    @Published var status: String? = nil
    @Published var permissionDenied = false
    @Published var sourceState: SpeechSourceState = .idle
    @Published var providerDisplayName: String? = nil
    @Published var isListening = false
    @Published var transcript = SpeechTranscript()
}

final class TaskCoordinator {
    var isSingleWorker: Bool
    var isPlanningSplit = false
    var approvalQueue: TaskApprovalQueue?
    var routeQuestionState: TaskRouteQuestionState?
    var routeNotice: String?
    var rowInputs: [TaskRowInput] = []

    init(isSingleWorker: Bool = false, clock: @escaping () -> TimeInterval = { 0 }) {
        self.isSingleWorker = isSingleWorker
        if !isSingleWorker {
            self.approvalQueue = TaskApprovalQueue(clock: clock)
            self.routeQuestionState = TaskRouteQuestionState(clock: clock)
        }
    }

    func taskRowInputs() -> [TaskRowInput] {
        isSingleWorker ? [] : rowInputs
    }
}

private var failures: [String] = []
private var passedCount = 0

private func check(_ condition: @autoclosure () -> Bool, _ message: String) {
    if condition() {
        passedCount += 1
    } else {
        failures.append(message)
    }
}

private struct A11yNode {
    let identifier: String
    let label: String
    let value: String
    let role: String
    let frame: NSRect
    let object: NSObject
}

/// SwiftUI's own nodes answer the accessibility messages without declaring the
/// protocol, so they are asked by selector, as an accessibility client does.
private func ask(_ object: NSObject, _ name: String) -> Any? {
    let selector = Selector((name))
    guard object.responds(to: selector) else { return nil }
    return object.perform(selector)?.takeUnretainedValue()
}

private func frame(of object: NSObject) -> NSRect {
    let selector = Selector(("accessibilityFrame"))
    guard object.responds(to: selector), let method = object.method(for: selector) else { return .zero }
    typealias FrameMethod = @convention(c) (AnyObject, Selector) -> NSRect
    return unsafeBitCast(method, to: FrameMethod.self)(object, selector)
}

private func press(_ object: NSObject) -> Bool {
    let selector = Selector(("accessibilityPerformPress"))
    guard object.responds(to: selector), let method = object.method(for: selector) else { return false }
    typealias PressMethod = @convention(c) (AnyObject, Selector) -> Bool
    return unsafeBitCast(method, to: PressMethod.self)(object, selector)
}

private func collectNodes(from element: Any) -> [A11yNode] {
    guard let object = element as? NSObject else { return [] }
    var result: [A11yNode] = []
    let id = ask(object, "accessibilityIdentifier") as? String ?? ""
    let label = ask(object, "accessibilityLabel") as? String ?? ""
    let value = ask(object, "accessibilityValue").map { "\($0)" } ?? ""
    let role = ask(object, "accessibilityRole") as? String ?? ""
    if !id.isEmpty || !label.isEmpty || role == NSAccessibility.Role.textField.rawValue {
        result.append(A11yNode(identifier: id, label: label, value: value, role: role,
                               frame: frame(of: object), object: object))
    }
    for child in ask(object, "accessibilityChildren") as? [Any] ?? [] {
        result.append(contentsOf: collectNodes(from: child))
    }
    return result
}

private func pumpRunLoop(seconds: TimeInterval = 0.05) {
    RunLoop.main.run(until: Date().addingTimeInterval(seconds))
}

@main
struct TaskControlsA11yHarnessMain {
    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.prohibited)

        let now: TimeInterval = 100.0
        var announcements: [String] = []
        let controlsUI = TaskControlsUI()
        controlsUI.announce = { announcements.append($0) }

        var shownCard = ApprovalCard(
            id: "a11y-card-1",
            kind: .foregroundOnce,
            slot: .a,
            target: "Notes",
            recipient: nil,
            preview: "Notes needs to come to the front.",
            confirmTitle: "Bring forward once",
            declineTitle: "Stay paused",
            lifetime: 30.0,
            binding: ApprovalCardBinding(
                workerID: "wA", runID: 1, pid: 100, processStartNs: 10, windowID: 101, argumentsDigest: "abc"
            )
        )
        shownCard.shownAt = now
        shownCard.expiresAt = now + 30.0

        controlsUI.now = now
        controlsUI.showStopAll = true
        controlsUI.showRows = true
        controlsUI.activeCard = shownCard
        controlsUI.pendingQuestion = TaskRouteQuestion(
            id: "q-1",
            candidates: [.a, .b],
            text: "no, the other file",
            reason: "Both tasks are in Notes. Which one?",
            createdAt: now,
            expiresAt: now + 30.0,
            pendingSpeechInterrupt: false
        )
        controlsUI.rows = [
            TaskControlsBuilder.buildRow(TaskRowInput(
                slot: .a, targetName: "Notes", isRunning: true, isPaused: true, hasPendingApproval: true,
                approvalReason: "Notes needs to come to the front."
            )),
            TaskControlsBuilder.buildRow(TaskRowInput(
                slot: .b, targetName: "Safari", isRunning: true, isPaused: false, hasPendingApproval: false,
                lastStep: "Searching docs"
            )),
        ]

        var confirmed: [(String, ApprovalConfirmSource)] = []
        let multiView = MultiTaskPanelContainer(
            controlsUI: controlsUI,
            controlsActions: TaskControlsActions(approveCard: { id, source in confirmed.append((id, source)) }),
            controlsClock: { now },
            reduceMotion: true,
            isCollapsed: false,
            presentation: PanelPresentation(state: .ready, placeholder: "Speak or type"),
            actions: .noop,
            draft: .constant(""),
            isFocused: false,
            focusBinding: nil,
            onSubmit: {}
        )
        .frame(width: PanelMetrics.width)

        let host = NSHostingView(rootView: multiView)
        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: PanelMetrics.width, height: 640),
            styleMask: [.borderless],
            backing: .buffered,
            defer: false
        )
        window.contentView = host
        window.layoutIfNeeded()
        host.layoutSubtreeIfNeeded()
        // SwiftUI builds its tree only once an assistive app announces itself.
        (app as AnyObject).accessibilitySetValue?(
            true, forAttribute: NSAccessibility.Attribute(rawValue: "AXEnhancedUserInterface"))
        pumpRunLoop()

        let nodes = collectNodes(from: host)
        let byID = Dictionary(grouping: nodes, by: \.identifier)
        func node(_ id: String) -> A11yNode? { byID[id]?.first }

        check(node("deskagent.controls.stop_all") != nil, "Stop All node present in real view tree")
        check(node("deskagent.controls.stop_all")?.label == "Stop All tasks", "Stop All accessibility label")
        check(node("deskagent.controls.stop_all")?.role == NSAccessibility.Role.button.rawValue, "Stop All role is button")

        check(node("deskagent.controls.approval.confirm") != nil, "approval confirm button present")
        check(node("deskagent.controls.approval.confirm")?.label.contains("task A") == true, "confirm label names task A")
        check(node("deskagent.controls.approval.confirm")?.value == "Available shortly", "confirm value reflects < 0.5s delay")
        check(node("deskagent.controls.approval.confirm")?.role == NSAccessibility.Role.button.rawValue, "confirm role is button")

        check(node("deskagent.controls.row.a.stop")?.label == "Stop task A, Notes", "Stop A label")
        check(node("deskagent.controls.row.a.resume") == nil, "Resume A hidden while approval open")
        check(node("deskagent.controls.row.b.stop")?.label == "Stop task B, Safari", "Stop B label")
        check(node("deskagent.controls.row.b.pause")?.label == "Pause task B, Safari", "Pause B label")
        check(node("deskagent.controls.question.a") != nil && node("deskagent.controls.question.b") != nil,
              "question answer buttons present")

        // Verify vertical order (AppKit screen coordinates: larger midY is higher on screen).
        if let stopAll = node("deskagent.controls.stop_all"),
           let confirm = node("deskagent.controls.approval.confirm"),
           let question = node("deskagent.controls.question"),
           let rowA = node("deskagent.controls.row.a"),
           let rowB = node("deskagent.controls.row.b"),
           let field = nodes.first(where: { $0.role == NSAccessibility.Role.textField.rawValue }) {
            check(stopAll.frame.midY > confirm.frame.midY, "Stop All is above approval card")
            check(confirm.frame.midY > question.frame.midY, "Approval card is above question")
            check(question.frame.midY > rowA.frame.midY, "Question is above row A")
            check(rowA.frame.midY > rowB.frame.midY, "Row A is above row B")
            check(rowB.frame.midY > field.frame.midY, "Row B is above text field")
        } else {
            check(false, "missing expected ordered nodes: \(nodes.map { "\($0.identifier)|\($0.label)|\($0.role)" })")
        }

        // VoiceOver's press arrives as a press on this card's button, made now.
        check(confirmed.isEmpty, "nothing confirmed by showing the card")
        if let confirm = node("deskagent.controls.approval.confirm") { _ = press(confirm.object) }
        pumpRunLoop()
        check(confirmed.count == 1 && confirmed.first?.0 == "a11y-card-1"
            && confirmed.first?.1 == .buttonKeyPress(at: now), "VoiceOver press names the card: \(confirmed)")

        // Single-worker card renders zero multi-task controls.
        let singleView = PanelCardView(
            presentation: PanelPresentation(state: .ready, placeholder: "Speak or type"),
            actions: .noop,
            draft: .constant(""),
            isFocused: false,
            focusBinding: nil,
            snapshot: false,
            onSubmit: {}
        )
        .frame(width: PanelMetrics.width)
        let singleHost = NSHostingView(rootView: singleView)
        window.contentView = singleHost
        singleHost.layoutSubtreeIfNeeded()
        pumpRunLoop()
        let singleNodes = collectNodes(from: singleHost)
        check(!singleNodes.isEmpty, "single-worker view tree was read")
        check(!singleNodes.contains(where: { $0.identifier.hasPrefix("deskagent.controls.") }),
              "single-worker view tree has zero multi-task controls")

        // CardActionNSButton rejects Return/Enter; VoiceOver's press, which has no
        // mouse-down, counts as a key press now and so obeys the 0.5 s delay.
        let btn = CardActionNSButton(frame: NSRect(x: 0, y: 0, width: 120, height: 28))
        btn.clock = { now }
        var captured: [ApprovalConfirmSource] = []
        btn.onConfirm = { captured.append($0) }
        btn.performClick(nil)
        check(captured == [.buttonKeyPress(at: now)], "press without a mouse-down is a press on the button")
        captured.removeAll()
        if let returnEv = NSEvent.keyEvent(
            with: .keyDown, location: .zero, modifierFlags: [], timestamp: 0,
            windowNumber: 0, context: nil, characters: "\r", charactersIgnoringModifiers: "\r",
            isARepeat: false, keyCode: 36
        ) {
            btn.keyDown(with: returnEv)
        }
        check(captured.isEmpty, "Return key never confirms CardActionNSButton")

        // TaskControlsUI announces each new card and question exactly once.
        let announceCoord = TaskCoordinator(isSingleWorker: false, clock: { now })
        let announceUI = TaskControlsUI()
        var posted: [String] = []
        announceUI.announce = { posted.append($0) }
        announceCoord.routeQuestionState?.ask(candidates: [.a, .b], text: "no, the other", reason: "Which task?")
        announceUI.refresh(from: announceCoord, clock: { now })
        announceUI.refresh(from: announceCoord, clock: { now + 0.2 })
        check(posted.count == 1, "question announced once across repeated refreshes")

        // Single-worker coordinator keeps queue and question state nil.
        let singleCoord = TaskCoordinator(isSingleWorker: true, clock: { now })
        check(singleCoord.approvalQueue == nil && singleCoord.routeQuestionState == nil,
              "single-worker coordinator creates no queue or question state")
        _ = announcements

        let payload: [String: Any] = [
            "ok": failures.isEmpty,
            "passed": passedCount,
            "failures": failures,
        ]
        let data = try! JSONSerialization.data(withJSONObject: payload)
        print(String(decoding: data, as: UTF8.self))
        exit(failures.isEmpty ? 0 : 1)
    }
}

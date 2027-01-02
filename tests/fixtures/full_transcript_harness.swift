// Test host for the multi-line live transcript and the speech-triggered unfold,
// driven by tests/desktop/test_full_transcript.py. It compiles the real
// SpeechEvents, SpeechActivityGate, PanelVoice, PanelPlacement, TaskControls and
// PanelView sources.
// Usage: harness <layout|hold|followUp|unfoldedState|clickGuard|resizedFrame|visibility|placement> [json].
// It prints one JSON object of observations; the Python test makes the assertions.
// No microphone, no speech recognition, no window on screen.
import AppKit
import Foundation
import SwiftUI

enum WorkerActionMode: Equatable {
    case foreground
    case background
}

struct BackgroundForegroundRequest: Equatable {
    let promptLine: String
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

final class TaskCoordinator {
    var isSingleWorker = true
    var isPlanningSplit = false
    var approvalQueue: TaskApprovalQueue?
    var routeQuestionState: TaskRouteQuestionState?
    var routeNotice: String?

    func taskRowInputs() -> [TaskRowInput] { [] }
}

private final class SilentSpeechSource: SpeechSource {
    var isListening = false
    var onEvent: ((SpeechEvent) -> Void)?
    func start() {}
    func stop() {}
}

/// PanelVoice names SpeechInput for its default source; the real one needs a microphone.
enum SpeechInput {
    static var isSupported: Bool { false }
    static func make() -> SpeechSource { SilentSpeechSource() }
}

private final class FixedSpeechSource: PanelSpeechSource {
    let isListening: Bool
    let transcript: SpeechTranscript
    var onChange: (() -> Void)?
    init(isListening: Bool, transcript: SpeechTranscript) {
        self.isListening = isListening
        self.transcript = transcript
    }
    func startListening() {}
    func stopListening() {}
}

private func emit(_ payload: [String: Any]) {
    let data = try! JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys])
    print(String(decoding: data, as: UTF8.self))
}

private func orNull(_ value: Any?) -> Any { value ?? NSNull() }

private func number(_ value: Any?) -> Double {
    (value as? NSNumber)?.doubleValue ?? 0
}

private func flag(_ value: Any?) -> Bool {
    (value as? NSNumber)?.boolValue ?? false
}

// MARK: - Layout

private let widths: [CGFloat] = [TranscriptLayout.besideMicWidth, TranscriptLayout.fullWidth]

/// The height SwiftUI gives the production TranscriptLine at `width`.
/// `availableWidth` only decides whether the line caps itself and scrolls, and
/// zero measures as no height, so it yields the natural, uncapped height of the same Text.
@MainActor
private func rendered(_ transcript: SpeechTranscript, width: CGFloat, availableWidth: CGFloat) -> Double {
    let view = TranscriptLine(transcript: transcript, secondary: false, availableWidth: availableWidth)
        .frame(width: width)
    let host = NSHostingView(rootView: view)
    host.layoutSubtreeIfNeeded()
    return Double(host.fittingSize.height)
}

@MainActor
private func measure(_ transcript: SpeechTranscript) -> [String: Any] {
    var result: [String: Any] = [:]
    for width in widths {
        result[String(Int(width))] = [
            "height": Double(TranscriptLayout.height(of: transcript, width: width)),
            "needsScroll": TranscriptLayout.needsScroll(for: transcript, width: width),
            "natural": transcript.isEmpty ? 0 : rendered(transcript, width: width, availableWidth: 0),
            "visible": transcript.isEmpty ? 0 : rendered(transcript, width: width, availableWidth: width),
        ] as [String: Any]
    }
    return result
}

private func fontRuns(_ transcript: SpeechTranscript) -> [[String: Any]] {
    let text = TranscriptLayout.attributedString(for: transcript)
    var runs: [[String: Any]] = []
    text.enumerateAttribute(.font, in: NSRange(location: 0, length: text.length)) { value, range, _ in
        let font = value as? NSFont
        runs.append([
            "text": (text.string as NSString).substring(with: range),
            "italic": font?.fontDescriptor.symbolicTraits.contains(.italic) ?? false,
            "size": Double(font?.pointSize ?? 0),
        ])
    }
    return runs
}

@MainActor
private func layout() {
    let vocabulary = ["open", "Notes", "and", "write", "a", "short", "checklist", "for", "Saturday",
                      "morning", "with", "coffee", "groceries", "then", "message", "Sam"]
    let words = (0..<140).map { vocabulary[$0 % vocabulary.count] }
    let wordSweep = (1...words.count).map { count -> [String: Any] in
        var row = measure(SpeechTranscript(settled: words.prefix(count).joined(separator: " ")))
        row["words"] = count
        return row
    }
    let lineSweep = (1...18).map { count -> [String: Any] in
        var row = measure(SpeechTranscript(settled: Array(repeating: "line", count: count).joined(separator: "\n")))
        row["lines"] = count
        return row
    }
    let long = words.joined(separator: " ")
    let guessSweep = (1...words.count).map { count -> [String: Any] in
        var row = measure(SpeechTranscript(guess: words.prefix(count).joined(separator: " ")))
        row["words"] = count
        return row
    }
    let samples = ["listening-wrapped", "listening-long", "working-while-listening-long",
                   "needs-an-answer-while-listening"]
    var sampleRows: [String: Any] = [:]
    for id in samples {
        guard let sample = PanelSamples.all.first(where: { $0.id == id }) else { continue }
        let p = sample.presentation
        var row = measure(p.transcript ?? SpeechTranscript())
        row["visibleCount"] = (p.showsMainTranscript ? 1 : 0) + (p.secondaryTranscriptDisplay != nil ? 1 : 0)
        row["listening"] = p.listening
        row["hasReal"] = p.hasRealTranscript
        sampleRows[id] = row
    }
    emit([
        "maxHeight": Double(TranscriptLayout.maxHeight),
        "maxVisibleLines": TranscriptLayout.maxVisibleLines,
        "lineHeight": Double(TranscriptLayout.lineHeight),
        "fontSize": Double(TranscriptLayout.fontSize),
        "widths": widths.map { Int($0) },
        "empty": measure(SpeechTranscript()),
        "short": measure(SpeechTranscript(settled: "Open ", guess: "Notes")),
        "words": wordSweep,
        "lines": lineSweep,
        "guessWords": guessSweep,
        "settledShort": measure(SpeechTranscript(settled: "Open Notes ")),
        "settledShortLongGuess": measure(SpeechTranscript(settled: "Open Notes ", guess: long)),
        "runs": fontRuns(SpeechTranscript(settled: "Open Notes ", guess: "and write")),
        "samples": sampleRows,
    ])
}

// MARK: - Speech hold

private final class FakeClock {
    var now: TimeInterval = 0
}

private func speechEvent(_ name: String, _ step: [String: Any]) -> SpeechEvent {
    let text = (step["text"] as? String) ?? "hello"
    switch name {
    case "started": return .started
    case "level": return .level(Float(number(step["level"])))
    case "partial": return .partial(text: text, start: 0, end: 1)
    case "final": return .final(text: text, start: 0, end: 1)
    case "ended": return .ended(reason: SpeechEndReason(rawValue: step["reason"] as! String)!)
    default: fatalError("unknown event \(name)")
    }
}

private func hold(_ steps: [[String: Any]]) {
    let clock = FakeClock()
    var hold = SpeechTranscriptHold(clock: { clock.now })
    var results: [[String: Any]] = []
    for step in steps {
        clock.now = number(step["t"])
        var became: Bool?
        let op = step["op"] as! String
        if op == "reset" {
            hold.reset()
        } else if op != "observe" {
            became = hold.consume(speechEvent(op, step),
                                  isListening: flag(step["listening"]),
                                  transcriptHasText: flag(step["hasText"]))
        }
        results.append([
            "became": orNull(became),
            "active": hold.isActive(),
            "remaining": orNull(hold.remaining()),
            "expiresAt": orNull(hold.expiresAt),
        ])
    }
    emit(["duration": hold.duration, "results": results])
}

private func followUp(_ cases: [[String: Any]]) {
    let results = cases.map { c -> Any in
        let delay = SpeechHoldFollowUp.nextCheckDelay(
            holdRemaining: (c["holdRemaining"] as? NSNumber)?.doubleValue,
            unfoldedBySpeech: flag(c["unfoldedBySpeech"]),
            panelVisible: flag(c["panelVisible"]),
            isCollapsed: flag(c["isCollapsed"]),
            ownerExpanded: flag(c["ownerExpanded"]),
            asking: flag(c["asking"]),
            dragOverride: flag(c["dragOverride"]),
            canFoldWhenDragged: flag(c["canFoldWhenDragged"]),
            fastTimerRunning: flag(c["fastTimerRunning"])
        )
        return orNull(delay)
    }
    emit(["retryInterval": SpeechHoldFollowUp.retryInterval, "results": results])
}

private func unfoldedState(_ cases: [[String: Any]]) {
    let results = cases.map { c -> Bool in
        SpeechHoldFollowUp.nextUnfoldedBySpeech(
            current: flag(c["current"]),
            planCollapsed: flag(c["planCollapsed"]),
            holding: flag(c["holding"]),
            hoverExpanded: flag(c["hoverExpanded"]),
            ownerOrAsking: flag(c["ownerOrAsking"]),
            dragOverride: flag(c["dragOverride"]),
            hasDraggedReturnOrigin: flag(c["hasDraggedReturnOrigin"])
        )
    }
    emit(["results": results])
}

private func clickGuard(_ steps: [[String: Any]]) {
    var guardState = PanelGrowthClickGuard()
    var results: [[String: Any]] = []
    for step in steps {
        let op = step["op"] as! String
        let effective: Bool
        switch op {
        case "ignores":
            effective = guardState.setIgnoresMouse(flag(step["value"]))
        case "action":
            effective = guardState.setPointerActionActive(flag(step["value"]))
        case "resize":
            effective = guardState.contentWillResize(
                newHeight: CGFloat(number(step["newHeight"])),
                currentHeight: CGFloat(number(step["currentHeight"]))
            )
        default:
            fatalError("unknown op \(op)")
        }
        results.append([
            "effective": effective,
            "ignoresMouse": guardState.ignoresMouse,
            "pointerActionActive": guardState.pointerActionActive,
            "grewDuringAction": guardState.grewDuringAction,
        ])
    }
    emit(["results": results])
}

private func resizedFrame(_ cases: [[String: Any]]) {
    let results = cases.map { c -> [Double] in
        let current = rect(c["current"])!
        let next = PanelPlacement.resizedAppKitFrame(
            current: current,
            width: CGFloat(number(c["width"])),
            height: CGFloat(number(c["height"])),
            visibleMinY: (c["visibleMinY"] as? NSNumber).map { CGFloat($0.doubleValue) }
        )
        return [Double(next.minX), Double(next.minY), Double(next.width), Double(next.height)]
    }
    emit(["results": results])
}

// MARK: - Visibility

private let states: [(String, PanelState)] = [
    ("ready", .ready), ("listening", .listening), ("working", .working),
    ("workingWhileListening", .workingWhileListening), ("needsAnswer", .needsAnswer),
    ("done", .done), ("problem", .problem), ("paused", .paused),
    ("collapsedMicOn", .collapsed(micOn: true)), ("collapsedMicOff", .collapsed(micOn: false)),
]

private func describe(_ p: PanelPresentation) -> [String: Any] {
    let secondary = p.secondaryTranscriptDisplay
    return [
        "main": p.showsMainTranscript,
        "secondary": orNull(secondary.map { $0.transcript.text }),
        "secondaryStyle": orNull(secondary.map { $0.secondary }),
        "hasReal": p.hasRealTranscript,
    ]
}

private func visibility() {
    let real = SpeechTranscript(settled: "Open ", guess: "Notes")
    let kinds: [(String, SpeechTranscript?, Bool)] = [
        ("real", real, false),
        ("placeholder", SpeechTranscript(guess: "Listening — speak now…"), true),
        ("empty", SpeechTranscript(), false),
        ("nil", nil, false),
    ]
    var matrix: [[String: Any]] = []
    for (name, state) in states {
        for inputActive in [false, true] {
            for listening in [false, true] {
                for (kind, transcript, placeholder) in kinds {
                    let p = PanelPresentation(
                        state: state, transcript: transcript, transcriptIsPlaceholder: placeholder,
                        inputActive: inputActive, listening: listening)
                    var row = describe(p)
                    row["state"] = name
                    row["inputActive"] = inputActive
                    row["listening"] = listening
                    row["kind"] = kind
                    matrix.append(row)
                }
            }
        }
    }

    var live: [[String: Any]] = []
    for (name, state) in states {
        for inputActive in [false, true] {
            for listening in [false, true] {
                for hasText in [false, true] {
                    let agent = PromptAgent()
                    agent.message = state == .needsAnswer ? "Which folder?" : ""
                    let voice = PanelVoice(source: FixedSpeechSource(
                        isListening: listening,
                        transcript: hasText ? real : SpeechTranscript()))
                    let p = PanelPresentation.live(
                        agent: agent, voice: voice, ui: PanelUI(), state: state, inputActive: inputActive)
                    var row = describe(p)
                    row["state"] = name
                    row["inputActive"] = inputActive
                    row["listening"] = listening
                    row["hasText"] = hasText
                    row["presentationListening"] = p.listening
                    row["message"] = orNull(p.message)
                    row["transcript"] = orNull(p.transcript.map { $0.text })
                    row["placeholder"] = p.transcriptIsPlaceholder
                    live.append(row)
                }
            }
        }
    }
    emit(["matrix": matrix, "live": live])
}

// MARK: - Placement

private func rect(_ value: Any?) -> CGRect? {
    guard let v = value as? [NSNumber], v.count == 4 else { return nil }
    return CGRect(x: v[0].doubleValue, y: v[1].doubleValue, width: v[2].doubleValue, height: v[3].doubleValue)
}

private func point(_ value: Any?) -> CGPoint? {
    guard let v = value as? [NSNumber], v.count == 2 else { return nil }
    return CGPoint(x: v[0].doubleValue, y: v[1].doubleValue)
}

private func placement(_ cases: [[String: Any]]) {
    let defaultDisplay = PanelDisplay(
        frame: CGRect(x: 0, y: 0, width: 1440, height: 900),
        visibleFrame: CGRect(x: 0, y: 25, width: 1440, height: 875))
    let results = cases.map { c -> [String: Any] in
        let displays: [PanelDisplay]
        if let rawDisplays = c["displays"] as? [[String: Any]] {
            displays = rawDisplays.map { d in
                PanelDisplay(frame: rect(d["frame"])!, visibleFrame: rect(d["visibleFrame"])!)
            }
        } else {
            displays = [defaultDisplay]
        }
        let plan = PanelPlacement.plan(PanelPlacementInput(
            displays: displays,
            targetWindow: rect(c["target"]),
            panelSize: CGSize(width: PanelMetrics.width, height: 200),
            collapsedSize: PanelMetrics.collapsedSize,
            currentFrame: rect(c["current"]),
            isCollapsed: flag(c["collapsed"]),
            isHovered: flag(c["hovered"]),
            pointer: point(c["pointer"]),
            ownerTyping: flag(c["typing"]),
            lastMoveAt: (c["lastMoveAt"] as? NSNumber)?.doubleValue,
            now: number(c["now"]),
            dragOverride: flag(c["drag"]),
            holdExpanded: flag(c["hold"]),
            speechHoldOnly: flag(c["speechHoldOnly"]),
            returnToCollapsedOrigin: point(c["returnToCollapsedOrigin"])))
        let frame = plan.frame.map { [Double($0.minX), Double($0.minY), Double($0.width), Double($0.height)] }
        return [
            "frame": orNull(frame),
            "collapsed": plan.collapsed,
            "side": orNull(plan.side.map { $0.rawValue }),
            "displayIndex": orNull(plan.displayIndex),
        ]
    }
    emit(["moveInterval": PanelPlacement.moveInterval, "results": results])
}

@main
struct FullTranscriptHarnessMain {
    @MainActor
    static func main() {
        NSApplication.shared.setActivationPolicy(.prohibited)
        let arguments = CommandLine.arguments
        func payload() -> [[String: Any]] {
            try! JSONSerialization.jsonObject(with: Data(arguments[2].utf8)) as! [[String: Any]]
        }
        switch arguments[1] {
        case "layout": layout()
        case "hold": hold(payload())
        case "followUp": followUp(payload())
        case "unfoldedState": unfoldedState(payload())
        case "clickGuard": clickGuard(payload())
        case "resizedFrame": resizedFrame(payload())
        case "visibility": visibility()
        case "placement": placement(payload())
        default: fatalError("unknown section")
        }
    }
}

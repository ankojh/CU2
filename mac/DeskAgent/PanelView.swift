import AppKit
import SwiftUI

enum PanelMetrics {
    static let width: CGFloat = 264
    static let collapsedWidth: CGFloat = 50
    static let collapsedSize = CGSize(width: 50, height: 46)
    static let cornerRadius: CGFloat = 16
    static let horizontalPadding: CGFloat = 12
    static let verticalPadding: CGFloat = 10
    static let listening = Color(red: 214.0 / 255.0, green: 51.0 / 255.0, blue: 108.0 / 255.0)
}

/// The one state enum that drives the panel's view.
enum PanelState: Equatable {
    case ready
    case listening
    case working
    case workingWhileListening
    case needsAnswer
    case done
    case problem
    case paused
    case collapsed(micOn: Bool)

    var isCollapsed: Bool {
        if case .collapsed = self { return true }
        return false
    }

    var canonicalMicOn: Bool {
        switch self {
        case .listening, .workingWhileListening, .needsAnswer:
            return true
        case .collapsed(let on):
            return on
        default:
            return false
        }
    }
}

struct PanelStateInput: Equatable {
    var phase: PromptAgent.Phase
    var paused: Bool
    var message: String
    var hasAccess: Bool?
    var listening: Bool
    var shrinkDone: Bool
    var isCollapsed: Bool
    var drawAccessMissing: Bool = false
}

extension PanelState {
    static func resolve(_ input: PanelStateInput) -> PanelState {
        let base = expandedState(input)
        if input.isCollapsed { return .collapsed(micOn: base.canonicalMicOn) }
        return base
    }

    private static func expandedState(_ input: PanelStateInput) -> PanelState {
        if input.hasAccess == false { return .problem }
        if input.drawAccessMissing { return .problem }
        switch input.phase {
        case .running:
            if input.paused { return .paused }
            return input.listening ? .workingWhileListening : .working
        case .done:
            if isQuestion(input.message) { return .needsAnswer }
            if input.listening { return .listening }
            return input.shrinkDone ? .ready : .done
        case .stopped:
            if input.listening { return .listening }
            return input.shrinkDone ? .ready : .done
        case .failed:
            if input.listening { return .listening }
            return .problem
        case .idle:
            return input.listening ? .listening : .ready
        }
    }

    static func isQuestion(_ text: String) -> Bool {
        LiveRequest.isQuestion(text)
    }
}

/// View-only state shared between the panel controller and SwiftUI.
final class PanelUI: ObservableObject {
    @Published var isCollapsed = false
    @Published var showSteps = false
    @Published var shrinkDone = false
    @Published var focusTick = 0
    @Published var blurTick = 0
    @Published var inputOpen = false
    @Published var inputFocused = false
    @Published var inputActive = false
    @Published var panelIsKey = false
    @Published var ownerExpanded = false
    @Published var reduceMotion = false
}

struct PanelActions {
    var toggleListening: () -> Void = {}
    var stop: () -> Void = {}
    var resume: () -> Void = {}
    var approveForegroundOnce: () -> Void = {}
    var stayPaused: () -> Void = {}
    var submit: (String) -> Void = { _ in }
    var toggleSteps: () -> Void = {}
    var requestAccess: () -> Void = {}
    var openDrawAccessSettings: () -> Void = {}
    var focusInput: () -> Void = {}
    var sizeChanged: (CGSize) -> Void = { _ in }

    static let noop = PanelActions()
}

/// Everything the card renders, derived from the state enum and the agent/voice.
struct PanelPresentation: Equatable {
    var state: PanelState = .ready
    var step: String?
    var waitNotice: String? = nil
    var foregroundPromptLine: String? = nil
    var transcript: SpeechTranscript?
    var transcriptIsSecondary = false
    var transcriptIsPlaceholder = false
    var message: String?
    var steps: [String] = []
    var showSteps = false
    var accessMissing = false
    var drawAccessMissing = false
    var requestingAccess = false
    var placeholder = "Speak or type"
    var inputActive = false
    var speechStatus: String?
    var speechDenied = false
    var speechSourceState: SpeechSourceState = .idle
    var cloudProviderName: String?
    var micAvailable = true
    var micOn = false
    var listening = false
    var heardNotSent = false
    var showStop = false
    var showContinue = false
}

extension PanelPresentation {
    static func live(agent: PromptAgent, voice: PanelVoice, ui: PanelUI,
                     state: PanelState, inputActive: Bool) -> PanelPresentation {
        var p = PanelPresentation(state: state)
        p.inputActive = inputActive
        p.micAvailable = voice.isAvailable
        p.speechStatus = voice.status
        p.speechDenied = voice.permissionDenied
        p.speechSourceState = voice.sourceState
        p.cloudProviderName = voice.providerDisplayName
        p.listening = voice.isListening
        p.heardNotSent = agent.heardNotSent
        if !voice.transcript.isEmpty { p.transcript = voice.transcript }
        let cloudActive = voice.sourceState == .connecting || voice.sourceState == .sending
        switch state {
        case .collapsed(let on):
            p.micOn = on || cloudActive
        case .listening, .workingWhileListening, .paused:
            p.micOn = voice.isListening || cloudActive
        default:
            p.micOn = cloudActive
        }

        switch state {
        case .ready:
            p.placeholder = "Speak or type"
        case .listening:
            let waiting = voice.providerDisplayName.map { "Listening (\($0)) — speak now…" } ?? "Listening — speak now…"
            if voice.transcript.isEmpty {
                p.transcript = SpeechTranscript(guess: waiting)
                p.transcriptIsPlaceholder = true
            } else {
                p.transcript = voice.transcript
            }
            p.placeholder = "Speak or type"
        case .working:
            p.step = agent.steps.last?.text ?? "Working…"
            p.waitNotice = agent.waitNotice
            p.steps = Array(agent.steps.suffix(4)).map(\.text)
            p.showSteps = ui.showSteps
            p.showStop = true
            p.placeholder = "Add to this task…"
        case .workingWhileListening:
            p.step = agent.steps.last?.text ?? "Working…"
            p.waitNotice = agent.waitNotice
            p.steps = Array(agent.steps.suffix(4)).map(\.text)
            p.showSteps = ui.showSteps
            p.showStop = true
            p.transcriptIsSecondary = true
            if voice.transcript.isEmpty {
                p.transcript = SpeechTranscript(guess: "Listening — speak now…")
                p.transcriptIsPlaceholder = true
            } else {
                p.transcript = quoted(voice.transcript)
            }
            p.placeholder = "Add to this task…"
        case .needsAnswer:
            p.message = agent.message
            p.placeholder = "Type your answer…"
        case .done:
            p.message = agent.message.isEmpty ? "Done." : agent.message
            p.placeholder = "Ask for something else…"
        case .problem:
            if agent.hasAccess == false {
                p.accessMissing = true
                p.requestingAccess = agent.requestingAccess
                p.message = "Let DeskAgent see and use your Mac. Turn on both switches for Cua Driver in Settings."
            } else if agent.drawAccessMissing {
                p.drawAccessMissing = true
                p.message = "Turn on Accessibility for DeskAgent in Settings to draw."
            } else {
                p.message = agent.message.isEmpty ? "Something went wrong. Try again." : agent.message
            }
            p.placeholder = "Ask for something else…"
        case .paused:
            if agent.actionMode == .background, let request = agent.foregroundPrompt {
                p.message = request.promptLine
                p.foregroundPromptLine = request.promptLine
                p.showContinue = false
                p.placeholder = "Waiting for your choice…"
            } else {
                p.message = agent.pauseReason ?? "Paused. Say or press continue."
                p.showContinue = true
                p.placeholder = "Say or type continue…"
            }
        case .collapsed:
            break
        }
        return p
    }

    var hasRealTranscript: Bool {
        guard let transcript else { return false }
        return !transcript.isEmpty && !transcriptIsPlaceholder
    }

    /// True when the top row beside the mic shows the transcript instead of the input or message.
    var showsMainTranscript: Bool {
        state == .listening && !inputActive
    }

    /// The transcript shown below the top row (full card width), or nil when none should appear there.
    /// Guarantees that whenever `listening` is true, the real transcript is non-empty, and the panel
    /// is expanded, the transcript is rendered exactly once (either in the top row or here).
    var secondaryTranscriptDisplay: (transcript: SpeechTranscript, secondary: Bool)? {
        guard !state.isCollapsed else { return nil }
        switch state {
        case .listening:
            guard inputActive, hasRealTranscript, let transcript else { return nil }
            return (transcript, false)
        case .workingWhileListening:
            if inputActive {
                guard hasRealTranscript, let transcript else { return nil }
                return (transcript, transcriptIsSecondary)
            }
            guard let transcript, !transcript.isEmpty else { return nil }
            return (transcript, transcriptIsSecondary)
        case .ready:
            guard (inputActive || listening), hasRealTranscript, let transcript else { return nil }
            return (transcript, false)
        case .working, .needsAnswer, .done, .problem, .paused:
            guard listening, hasRealTranscript, let transcript else { return nil }
            return (transcript, transcriptIsSecondary)
        case .collapsed:
            return nil
        }
    }

    private static func quoted(_ transcript: SpeechTranscript) -> SpeechTranscript {
        SpeechTranscript(settled: "“" + transcript.settled,
                         guess: transcript.guess + "”")
    }
}

struct PanelSizeKey: PreferenceKey {
    static var defaultValue: CGSize = .zero
    static func reduce(value: inout CGSize, nextValue: () -> CGSize) { value = nextValue() }
}

// MARK: - Live root

/// View-only state for the two-worker task controls, question, and approval card.
/// Never allocated when `TaskCoordinator.isSingleWorker` is true.
final class TaskControlsUI: ObservableObject {
    @Published var showStopAll = false
    @Published var showRows = false
    @Published var rows: [TaskRowModel] = []
    @Published var activeCard: ApprovalCard?
    @Published var pendingQuestion: TaskRouteQuestion?
    @Published var routeNotice: String?
    @Published var now: TimeInterval = 0
    @Published var isPlanningSplit = false

    private var lastAnnouncedCardID: String?
    private var lastAnnouncedQuestionID: String?
    var announce: ((String) -> Void)?

    var showsAny: Bool {
        showStopAll || showRows || activeCard != nil || pendingQuestion != nil || routeNotice != nil
    }

    /// Something on screen waits for the owner.
    var isAsking: Bool {
        pendingQuestion != nil || activeCard?.kind == .foregroundOnce
    }

    /// Something on screen counts down or disappears by itself.
    var needsClock: Bool {
        activeCard != nil || pendingQuestion != nil || routeNotice != nil
    }

    func refresh(from coordinator: TaskCoordinator, clock: () -> TimeInterval) {
        guard !coordinator.isSingleWorker else { return }
        let currentNow = clock()
        let inputs = coordinator.taskRowInputs()
        let nextRows = TaskControlsBuilder.buildRows(inputs)
        let nextShowRows = TaskControlsBuilder.shouldShowRows(inputs: inputs)
        let nextShowStopAll = TaskControlsBuilder.shouldShowStopAll(
            inputs: inputs,
            isPlanningSplit: coordinator.isPlanningSplit
        )
        let nextCard = coordinator.approvalQueue?.activeCard
        let nextQuestion = coordinator.routeQuestionState?.current
        let nextNotice = coordinator.routeNotice

        now = currentNow
        rows = nextRows
        showRows = nextShowRows
        showStopAll = nextShowStopAll
        isPlanningSplit = coordinator.isPlanningSplit
        activeCard = nextCard
        pendingQuestion = nextQuestion
        routeNotice = nextNotice

        if let card = nextCard {
            if lastAnnouncedCardID != card.id {
                lastAnnouncedCardID = card.id
                let who = card.slot?.displayName ?? "Guarded session"
                let text = "Approval needed for \(who), \(card.target). Recipient: \(card.recipient). \(card.preview)"
                postAnnouncement(text)
            }
        } else {
            lastAnnouncedCardID = nil
        }

        if let question = nextQuestion {
            if lastAnnouncedQuestionID != question.id {
                lastAnnouncedQuestionID = question.id
                postAnnouncement(question.reason)
            }
        } else {
            lastAnnouncedQuestionID = nil
        }
    }

    private func postAnnouncement(_ message: String) {
        if let announce {
            announce(message)
            return
        }
        guard let app = NSApp else { return }
        NSAccessibility.post(
            element: app,
            notification: .announcementRequested,
            userInfo: [
                .announcement: message,
                .priority: NSAccessibilityPriorityLevel.high.rawValue,
            ]
        )
    }
}

struct TaskControlsActions {
    var stopAll: () -> Void = {}
    var pauseTask: (TaskSlot) -> Void = { _ in }
    var resumeTask: (TaskSlot) -> Void = { _ in }
    var stopTask: (TaskSlot) -> Void = { _ in }
    var approveCard: (_ cardID: String, _ source: ApprovalConfirmSource) -> Void = { _, _ in }
    var declineCard: (_ cardID: String) -> Void = { _ in }
    var answerQuestion: (_ questionID: String, _ slot: TaskSlot) -> Void = { _, _ in }
    var dismissQuestion: () -> Void = {}

    static let noop = TaskControlsActions()
}

struct PanelRootView: View {
    @ObservedObject var agent: PromptAgent
    @ObservedObject var voice: PanelVoice
    @ObservedObject var ui: PanelUI
    let actions: PanelActions
    var controlsUI: TaskControlsUI? = nil
    var controlsActions: TaskControlsActions = .noop
    var controlsClock: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }
    @State private var draft = ""
    @FocusState private var focused: Bool

    private var state: PanelState {
        PanelState.resolve(PanelStateInput(
            phase: agent.phase,
            paused: agent.paused,
            message: agent.message,
            hasAccess: agent.hasAccess,
            listening: voice.isListening,
            shrinkDone: ui.shrinkDone,
            isCollapsed: ui.isCollapsed,
            drawAccessMissing: agent.drawAccessMissing))
    }

    private var inputActive: Bool {
        ui.inputOpen || !draft.isEmpty
    }

    var body: some View {
        let state = self.state
        let presentation = PanelPresentation.live(
            agent: agent, voice: voice, ui: ui, state: state, inputActive: inputActive)
        Group {
            if let controlsUI {
                MultiTaskPanelContainer(
                    controlsUI: controlsUI,
                    controlsActions: controlsActions,
                    controlsClock: controlsClock,
                    reduceMotion: ui.reduceMotion,
                    isCollapsed: state.isCollapsed,
                    presentation: presentation,
                    actions: actions,
                    draft: $draft,
                    isFocused: focused && ui.panelIsKey,
                    focusBinding: $focused,
                    onSubmit: submitDraft
                )
            } else {
                PanelCardView(
                    presentation: presentation,
                    actions: actions,
                    draft: $draft,
                    isFocused: focused && ui.panelIsKey,
                    focusBinding: $focused,
                    snapshot: false,
                    onSubmit: submitDraft)
            }
        }
        .frame(width: state.isCollapsed ? PanelMetrics.collapsedWidth : PanelMetrics.width)
        .fixedSize(horizontal: false, vertical: true)
        .animation(ui.reduceMotion ? nil : .easeInOut(duration: 0.15), value: presentation)
        .background(GeometryReader { proxy in
            Color.clear.preference(key: PanelSizeKey.self, value: proxy.size)
        })
        .onPreferenceChange(PanelSizeKey.self) { size in
            DispatchQueue.main.async { actions.sizeChanged(size) }
        }
        .onChange(of: ui.focusTick) { _, _ in focusField() }
        .onChange(of: ui.blurTick) { _, _ in
            focused = false
            draft = ""
            ui.inputOpen = false
        }
        .onChange(of: ui.panelIsKey) { _, isKey in
            // Losing the keyboard with nothing typed closes the field and lets
            // placement/done-shrink proceed. Unsent text stays visible but no
            // longer counts as typing after the key-quiet window.
            if !isKey && draft.isEmpty {
                focused = false
                ui.inputOpen = false
            }
        }
        .onChange(of: focused) { _, value in
            DispatchQueue.main.async { ui.inputFocused = value }
        }
        .onChange(of: inputActive) { _, value in
            DispatchQueue.main.async { ui.inputActive = value }
        }
        .onAppear { ui.inputActive = inputActive }
    }

    /// Focuses the input once the field exists in the view tree.
    private func focusField() {
        DispatchQueue.main.async {
            focused = true
            DispatchQueue.main.async {
                focused = true
            }
        }
    }

    private func submitDraft() {
        let value = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !value.isEmpty else { return }
        draft = ""
        ui.inputOpen = false
        actions.submit(value)
    }
}

// MARK: - Card

struct PanelCardView: View {
    let presentation: PanelPresentation
    let actions: PanelActions
    @Binding var draft: String
    let isFocused: Bool
    let focusBinding: FocusState<Bool>.Binding?
    let snapshot: Bool
    let onSubmit: () -> Void
    var suppressInlineForegroundPrompt: Bool = false
    var alwaysShowInputWhenMulti: Bool = false
    @FocusState private var stepFocused: Bool
    @State private var messageExpanded = false
    @Environment(\.colorScheme) private var colorScheme

    private var state: PanelState { presentation.state }

    var body: some View {
        Group {
            if state.isCollapsed {
                collapsedBody
            } else {
                expandedBody
            }
        }
        .frame(width: state.isCollapsed ? PanelMetrics.collapsedWidth : PanelMetrics.width)
        .background(PanelCardBackground(snapshot: snapshot))
        .clipShape(RoundedRectangle(cornerRadius: PanelMetrics.cornerRadius, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: PanelMetrics.cornerRadius, style: .continuous)
                .strokeBorder(
                    presentation.listening
                        ? PanelMetrics.listening.opacity(0.95)
                        : Color.primary.opacity(0.18),
                    lineWidth: presentation.listening ? 2 : 1)
        )
        .shadow(color: snapshot ? Color.black.opacity(0.22) : Color.clear,
                radius: snapshot ? 15 : 0, x: 0, y: snapshot ? 10 : 0)
        .onChange(of: presentation.message) { _, _ in messageExpanded = false }
        .onChange(of: presentation.state) { _, _ in messageExpanded = false }
    }

    private var collapsedBody: some View {
        ZStack(alignment: .topTrailing) {
            MicButton(on: presentation.micOn, action: actions.toggleListening)
                .hiddenIfUnavailable(presentation.micAvailable)
                .padding(.horizontal, PanelMetrics.horizontalPadding)
                .padding(.vertical, PanelMetrics.verticalPadding)
                .frame(width: PanelMetrics.collapsedWidth, height: PanelMetrics.collapsedSize.height)
            if presentation.listening {
                Circle()
                    .fill(PanelMetrics.listening)
                    .frame(width: 9, height: 9)
                    .overlay(Circle().strokeBorder(Color.white, lineWidth: 1.5))
                    .padding(5)
                    .accessibilityHidden(true)
            }
        }
    }

    private var showRecordingBanner: Bool {
        presentation.listening
            || presentation.speechSourceState == .connecting
            || presentation.speechSourceState == .sending
    }

    private var showInputRow: Bool {
        if state == .workingWhileListening {
            return presentation.inputActive
        }
        return state != .ready && state != .listening && !state.isCollapsed
            && (presentation.inputActive || alwaysShowInputWhenMulti)
    }

    private var expandedBody: some View {
        VStack(alignment: .leading, spacing: 7) {
            if showRecordingBanner {
                listeningBanner
            }
            HStack(alignment: presentation.showsMainTranscript ? .top : .center, spacing: 9) {
                MicButton(on: presentation.micOn, action: actions.toggleListening)
                    .hiddenIfUnavailable(presentation.micAvailable)
                mainArea
                trailingButton
            }
            if showInputRow {
                inputField(presentation.placeholder)
            }
            if let row = presentation.secondaryTranscriptDisplay {
                TranscriptLine(transcript: row.transcript,
                               secondary: row.secondary,
                               availableWidth: TranscriptLayout.fullWidth,
                               snapshot: snapshot)
                    .contentShape(Rectangle())
                    .onTapGesture { actions.focusInput() }
            }
            if presentation.heardNotSent {
                HStack(spacing: 6) {
                    Image(systemName: "speaker.slash.fill")
                        .font(.system(size: 10, weight: .semibold))
                    Text("Heard, not sent")
                        .font(.system(size: 11, weight: .semibold))
                    Spacer(minLength: 0)
                }
                .foregroundStyle(.secondary)
                .padding(.horizontal, 8)
                .padding(.vertical, 4)
                .background(
                    RoundedRectangle(cornerRadius: 6, style: .continuous)
                        .fill(Color.primary.opacity(0.07))
                )
                .accessibilityElement(children: .ignore)
                .accessibilityLabel("Heard, not sent")
            }
            if let status = presentation.speechStatus {
                HStack {
                    Text(status).font(.caption).foregroundStyle(.secondary)
                    if presentation.speechDenied {
                        Button("Settings") {
                            if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone") {
                                NSWorkspace.shared.open(url)
                            }
                        }.buttonStyle(PanelButtonStyle())
                    }
                }
            }
            if presentation.showSteps && !presentation.steps.isEmpty {
                stepsList
            }
            if presentation.accessMissing || presentation.drawAccessMissing {
                accessRow
            }
            if !suppressInlineForegroundPrompt && presentation.foregroundPromptLine != nil {
                HStack(spacing: 8) {
                    PanelButton(
                        title: "Bring forward once",
                        action: actions.approveForegroundOnce,
                        help: "Bring this app to the front once for this action"
                    )
                    PanelButton(
                        title: "Stay paused",
                        action: actions.stayPaused,
                        help: "Keep this task paused"
                    )
                }
            }
        }
        .padding(.horizontal, PanelMetrics.horizontalPadding)
        .padding(.vertical, PanelMetrics.verticalPadding)
    }

    private var listeningBanner: some View {
        let bannerText: String
        let bannerColor: Color
        if let provider = presentation.cloudProviderName {
            switch presentation.speechSourceState {
            case .connecting:
                bannerText = "Connecting to \(provider)…"
                bannerColor = Color.orange.opacity(0.92)
            case .sending:
                bannerText = "Sending audio to \(provider)…"
                bannerColor = PanelMetrics.listening
            default:
                bannerText = "Listening — audio sent to \(provider)"
                bannerColor = PanelMetrics.listening
            }
        } else {
            bannerText = "Listening — speech goes to DeskAgent"
            bannerColor = PanelMetrics.listening
        }
        return HStack(spacing: 6) {
            Circle()
                .fill(Color.white)
                .frame(width: 7, height: 7)
            Text(bannerText)
                .font(.system(size: 11, weight: .semibold))
                .foregroundStyle(.white)
                .lineLimit(1)
                .minimumScaleFactor(0.8)
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 5)
        .background(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .fill(bannerColor)
        )
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(bannerText)
    }

    @ViewBuilder private var mainArea: some View {
        switch state {
        case .ready:
            inputField(presentation.placeholder)
        case .listening:
            if presentation.inputActive {
                inputField(presentation.placeholder)
            } else {
                TranscriptLine(transcript: presentation.transcript ?? SpeechTranscript(guess: "Listening — speak now…"),
                               secondary: false,
                               availableWidth: presentation.micAvailable
                                   ? TranscriptLayout.besideMicWidth
                                   : TranscriptLayout.fullWidth,
                               snapshot: snapshot)
                    .padding(.top, TranscriptLayout.firstLineTopPadding)
                    .contentShape(Rectangle())
                    .onTapGesture { actions.focusInput() }
            }
        case .working, .workingWhileListening:
            VStack(alignment: .leading, spacing: 3) {
                stepButton
                if let notice = presentation.waitNotice, !notice.isEmpty {
                    Text(notice)
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityLabel(notice)
                }
            }
        case .needsAnswer, .done, .problem, .paused:
            messageArea
        case .collapsed:
            EmptyView()
        }
    }

    private var stepButton: some View {
        Button(action: {
            actions.toggleSteps()
            actions.focusInput()
        }) {
            Text(presentation.step ?? "Working…")
                .font(.system(size: 13, weight: .semibold))
                .foregroundStyle(.primary)
                .lineLimit(1)
                .truncationMode(.tail)
                .frame(maxWidth: .infinity, alignment: .leading)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .focused($stepFocused)
        .overlay(
            RoundedRectangle(cornerRadius: 5, style: .continuous)
                .strokeBorder(Color(nsColor: .keyboardFocusIndicatorColor),
                              lineWidth: stepFocused ? 2 : 0)
                .padding(-2)
        )
        .accessibilityLabel("Current step: \(presentation.step ?? "Working")")
        .accessibilityHint(presentation.showSteps ? "Hide recent steps" : "Show recent steps")
    }

    private static let expandedMessageHeight: CGFloat = 180

    /// Natural height of the message at the panel's text width; used to decide
    /// whether the expanded view fits or needs a scroll area.
    private static func messageHeight(_ text: String) -> CGFloat {
        let font = NSFont.systemFont(ofSize: 13)
        let rect = (text as NSString).boundingRect(
            with: NSSize(width: 205, height: CGFloat.greatestFiniteMagnitude),
            options: [.usesLineFragmentOrigin, .usesFontLeading],
            attributes: [.font: font])
        return ceil(rect.height)
    }

    @ViewBuilder private var messageArea: some View {
        let message = presentation.message ?? ""
        if messageExpanded {
            let needsScroll = Self.messageHeight(message) > Self.expandedMessageHeight
            let content = Text(message)
                .font(.system(size: 13))
                .foregroundStyle(.primary)
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: .infinity, alignment: .leading)
            if needsScroll {
                ScrollView(.vertical, showsIndicators: true) {
                    content
                }
                .frame(height: Self.expandedMessageHeight)
                .accessibilityLabel(message)
            } else {
                content
                    .accessibilityLabel(message)
            }
        } else {
            Button(action: {
                messageExpanded = true
                actions.focusInput()
            }) {
                Text(message)
                    .font(.system(size: 13))
                    .foregroundStyle(.primary)
                    .multilineTextAlignment(.leading)
                    .lineLimit(presentation.inputActive ? 2 : 3)
                    .fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel(message)
            .accessibilityHint("Show the full message")
        }
    }

    @ViewBuilder private var trailingButton: some View {
        if presentation.showStop {
            PanelButton(title: "Stop", action: actions.stop, help: "Stop now (⌥⇧Esc)")
        } else if presentation.showContinue {
            PanelButton(title: "Continue", action: actions.resume, help: "Continue after being paused")
        }
    }

    @ViewBuilder private func inputField(_ placeholder: String) -> some View {
        if snapshot {
            Text(draft.isEmpty ? placeholder : draft)
                .font(.system(size: 13))
                .foregroundStyle(draft.isEmpty ? Color.secondary : Color.primary)
                .lineLimit(1)
                .frame(maxWidth: .infinity, alignment: .leading)
        } else {
            field(placeholder)
                .overlay(
                    RoundedRectangle(cornerRadius: 6, style: .continuous)
                        .strokeBorder(Color(nsColor: .keyboardFocusIndicatorColor),
                                      lineWidth: isFocused ? 2 : 0)
                        .padding(.horizontal, -4)
                        .padding(.vertical, -3)
                )
        }
    }

    @ViewBuilder private func field(_ placeholder: String) -> some View {
        let base = TextField("", text: $draft, prompt: Text(placeholder).foregroundStyle(.secondary))
            .textFieldStyle(.plain)
            .font(.system(size: 13))
            .foregroundStyle(.primary)
            .lineLimit(1)
            .onSubmit { onSubmit() }
            .accessibilityLabel(placeholder)
        if let focusBinding {
            base.focused(focusBinding)
        } else {
            base
        }
    }

    private var stepsList: some View {
        VStack(alignment: .leading, spacing: 4) {
            ForEach(Array(presentation.steps.enumerated()), id: \.offset) { index, title in
                HStack(spacing: 6) {
                    Image(systemName: index == presentation.steps.count - 1 ? "circle.dotted" : "checkmark")
                        .font(.system(size: 10, weight: .semibold))
                        .foregroundStyle(.secondary)
                        .frame(width: 12)
                    Text(title)
                        .font(.system(size: 12))
                        .foregroundStyle(index == presentation.steps.count - 1 ? Color.primary : Color.secondary)
                        .lineLimit(1)
                        .truncationMode(.tail)
                }
            }
        }
        .padding(.top, 1)
        .accessibilityElement(children: .combine)
        .accessibilityLabel("Recent steps: " + presentation.steps.joined(separator: ", "))
    }

    private var accessRow: some View {
        if presentation.drawAccessMissing {
            PanelButton(
                title: "Open Accessibility Settings…",
                action: actions.openDrawAccessSettings,
                help: "Open System Settings to turn on Accessibility for DeskAgent")
        } else {
            PanelButton(
                title: presentation.requestingAccess ? "Waiting for both switches…" : "Turn On Access…",
                action: actions.requestAccess,
                help: "Open the one-time setup for Screen Recording and Accessibility")
        }
    }
}

// MARK: - Two-worker controls (never rendered in single-worker mode)

struct MultiTaskPanelContainer: View {
    @ObservedObject var controlsUI: TaskControlsUI
    let controlsActions: TaskControlsActions
    let controlsClock: () -> TimeInterval
    let reduceMotion: Bool
    let isCollapsed: Bool
    let presentation: PanelPresentation
    let actions: PanelActions
    @Binding var draft: String
    let isFocused: Bool
    let focusBinding: FocusState<Bool>.Binding?
    let onSubmit: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            if !isCollapsed && controlsUI.showsAny {
                TaskMultiControlsView(
                    controlsUI: controlsUI,
                    actions: controlsActions,
                    clock: controlsClock,
                    reduceMotion: reduceMotion
                )
            }
            PanelCardView(
                presentation: presentation,
                actions: actions,
                draft: $draft,
                isFocused: isFocused,
                focusBinding: focusBinding,
                snapshot: false,
                onSubmit: onSubmit,
                suppressInlineForegroundPrompt: true,
                alwaysShowInputWhenMulti: controlsUI.showsAny
            )
        }
        .animation(reduceMotion ? nil : .easeInOut(duration: 0.15), value: controlsUI.showsAny)
    }
}

struct TaskMultiControlsView: View {
    @ObservedObject var controlsUI: TaskControlsUI
    let actions: TaskControlsActions
    let clock: () -> TimeInterval
    let reduceMotion: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: 7) {
            // Fixed Tab order 1: Stop All (largest and first control).
            if controlsUI.showStopAll {
                Button(action: actions.stopAll) {
                    Text("Stop All")
                        .font(.system(size: 14, weight: .bold))
                        .foregroundStyle(.white)
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 6)
                        .background(
                            RoundedRectangle(cornerRadius: 8, style: .continuous)
                                .fill(Color(red: 0.72, green: 0.14, blue: 0.14))
                        )
                        .overlay(
                            RoundedRectangle(cornerRadius: 8, style: .continuous)
                                .strokeBorder(Color.white.opacity(0.35), lineWidth: 1)
                        )
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Stop All tasks")
                .accessibilityValue(controlsUI.isPlanningSplit ? "Planning" : "Active")
                .accessibilityIdentifier("deskagent.controls.stop_all")
            }

            // Fixed Tab order 2: Serialized approval card (at most one visible).
            // Guarded session approvals present their own AppKit sheet while holding the queue slot.
            if let card = controlsUI.activeCard, card.kind == .foregroundOnce {
                ApprovalCardPanelView(
                    card: card,
                    now: controlsUI.now,
                    clock: clock,
                    onApprove: { source in actions.approveCard(card.id, source) },
                    onDecline: { actions.declineCard(card.id) }
                )
            }

            // Fixed Tab order 3: Ambiguous route question (holds words unsent).
            if let question = controlsUI.pendingQuestion {
                RouteQuestionPanelView(
                    question: question,
                    rows: controlsUI.rows,
                    onAnswer: { slot in actions.answerQuestion(question.id, slot) },
                    onCancel: actions.dismissQuestion
                )
            }

            // Fixed Tab order 4: Task rows A then B.
            if controlsUI.showRows {
                ForEach(controlsUI.rows.sorted(by: { $0.slot < $1.slot })) { row in
                    TaskRowPanelView(
                        row: row,
                        onPause: { actions.pauseTask(row.slot) },
                        onResume: { actions.resumeTask(row.slot) },
                        onStop: { actions.stopTask(row.slot) }
                    )
                }
            }

            if let notice = controlsUI.routeNotice, !notice.isEmpty {
                Text(notice)
                    .font(.system(size: 11, weight: .medium))
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityLabel(notice)
                    .accessibilityIdentifier("deskagent.controls.route_notice")
            }
        }
        .padding(.horizontal, PanelMetrics.horizontalPadding)
        .padding(.vertical, PanelMetrics.verticalPadding)
        .background(PanelCardBackground(snapshot: false))
        .clipShape(RoundedRectangle(cornerRadius: PanelMetrics.cornerRadius, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: PanelMetrics.cornerRadius, style: .continuous)
                .strokeBorder(Color.primary.opacity(0.18), lineWidth: 1)
        )
        .animation(reduceMotion ? nil : .easeInOut(duration: 0.15), value: controlsUI.activeCard?.id)
        .animation(reduceMotion ? nil : .easeInOut(duration: 0.15), value: controlsUI.pendingQuestion?.id)
    }
}

struct TaskSlotBadge: View {
    let slot: TaskSlot

    private var fill: Color {
        switch slot {
        case .a: return Color(red: 0.05, green: 0.45, blue: 0.56)
        case .b: return Color(red: 0.71, green: 0.33, blue: 0.04)
        }
    }

    var body: some View {
        ZStack {
            if slot == .a {
                Circle()
                    .fill(fill)
                    .frame(width: 20, height: 20)
                    .overlay(Circle().strokeBorder(Color.white.opacity(0.85), lineWidth: 1.5))
            } else {
                DiamondShape()
                    .fill(fill)
                    .frame(width: 22, height: 22)
                    .overlay(DiamondShape().stroke(Color.white.opacity(0.85), lineWidth: 1.5))
            }
            Text(slot.rawValue)
                .font(.system(size: 11, weight: .bold))
                .foregroundStyle(.white)
        }
        .frame(width: 22, height: 22)
        .accessibilityHidden(true)
    }
}

struct DiamondShape: Shape {
    func path(in rect: CGRect) -> Path {
        var path = Path()
        let cx = rect.midX
        let cy = rect.midY
        path.move(to: CGPoint(x: cx, y: rect.minY))
        path.addLine(to: CGPoint(x: rect.maxX, y: cy))
        path.addLine(to: CGPoint(x: cx, y: rect.maxY))
        path.addLine(to: CGPoint(x: rect.minX, y: cy))
        path.closeSubpath()
        return path
    }
}

struct TaskRowPanelView: View {
    let row: TaskRowModel
    let onPause: () -> Void
    let onResume: () -> Void
    let onStop: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(alignment: .center, spacing: 6) {
                TaskSlotBadge(slot: row.slot)
                VStack(alignment: .leading, spacing: 1) {
                    Text(row.targetName.isEmpty ? row.slot.displayName : "\(row.slot.displayName) · \(row.targetName)")
                        .font(.system(size: 12, weight: .semibold))
                        .foregroundStyle(.primary)
                        .lineLimit(1)
                    Text(row.state.displayLabel)
                        .font(.system(size: 10, weight: .medium))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
                Spacer(minLength: 0)
            }
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(row.rowAccessibilityLabel)
            .accessibilityValue(row.state.displayLabel)
            .accessibilityIdentifier("deskagent.controls.row.\(row.slot.rawValue.lowercased())")

            if !row.activity.isEmpty {
                Text(row.activity)
                    .font(.system(size: 11))
                    .foregroundStyle(.primary)
                    .lineLimit(2)
                    .accessibilityHidden(true)
            }
            if let waitReason = row.waitReason, !waitReason.isEmpty {
                Text(waitReason)
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
                    .accessibilityHidden(true)
            }
            if row.hasButtons {
                HStack(spacing: 6) {
                    if row.showPause {
                        Button("Pause", action: onPause)
                            .buttonStyle(PanelButtonStyle())
                            .accessibilityLabel(row.pauseAccessibilityLabel)
                            .accessibilityValue(row.state.displayLabel)
                            .accessibilityIdentifier("deskagent.controls.row.\(row.slot.rawValue.lowercased()).pause")
                    }
                    if row.showResume {
                        Button("Resume", action: onResume)
                            .buttonStyle(PanelButtonStyle())
                            .accessibilityLabel(row.resumeAccessibilityLabel)
                            .accessibilityValue(row.state.displayLabel)
                            .accessibilityIdentifier("deskagent.controls.row.\(row.slot.rawValue.lowercased()).resume")
                    }
                    if row.showStop {
                        Button("Stop", action: onStop)
                            .buttonStyle(PanelButtonStyle())
                            .accessibilityLabel(row.stopAccessibilityLabel)
                            .accessibilityValue(row.state.displayLabel)
                            .accessibilityIdentifier("deskagent.controls.row.\(row.slot.rawValue.lowercased()).stop")
                    }
                }
            }
        }
        .padding(7)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .fill(Color.primary.opacity(0.05))
        )
        .overlay(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .strokeBorder(Color.primary.opacity(0.14), lineWidth: 1)
        )
    }
}

struct RouteQuestionPanelView: View {
    let question: TaskRouteQuestion
    let rows: [TaskRowModel]
    let onAnswer: (TaskSlot) -> Void
    let onCancel: () -> Void

    private func buttonTitle(for slot: TaskSlot) -> String {
        if let target = rows.first(where: { $0.slot == slot })?.targetName, !target.isEmpty {
            return "\(slot.displayName) (\(target))"
        }
        return slot.displayName
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(question.reason)
                .font(.system(size: 12, weight: .semibold))
                .foregroundStyle(.primary)
                .fixedSize(horizontal: false, vertical: true)
                .accessibilityLabel(question.reason)
                .accessibilityIdentifier("deskagent.controls.question")
            HStack(spacing: 6) {
                ForEach(question.candidates, id: \.self) { slot in
                    Button(buttonTitle(for: slot)) {
                        onAnswer(slot)
                    }
                    .buttonStyle(PanelButtonStyle())
                    .accessibilityLabel("Send to \(buttonTitle(for: slot))")
                    .accessibilityIdentifier("deskagent.controls.question.\(slot.rawValue.lowercased())")
                }
                Button("Drop", action: onCancel)
                    .buttonStyle(PanelButtonStyle())
                    .accessibilityLabel("Drop unsent message")
                    .accessibilityIdentifier("deskagent.controls.question.drop")
            }
        }
        .padding(7)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .fill(Color.primary.opacity(0.07))
        )
        .overlay(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .strokeBorder(Color.primary.opacity(0.25), lineWidth: 1)
        )
    }
}

struct ApprovalCardPanelView: View {
    let card: ApprovalCard
    let now: TimeInterval
    let clock: () -> TimeInterval
    let onApprove: (ApprovalConfirmSource) -> Void
    let onDecline: () -> Void

    private var remaining: TimeInterval {
        card.remainingSeconds(now: now)
    }

    private var readyToConfirm: Bool {
        card.isConfirmDelayElapsed(now: now)
    }

    private var slotTitle: String {
        card.slot?.displayName ?? "Guarded session"
    }

    private var confirmA11yLabel: String {
        "\(card.confirmTitle) for \(card.slot?.lowerLabel ?? "guarded session"), \(card.target)"
    }

    private var declineA11yLabel: String {
        "\(card.declineTitle) for \(card.slot?.lowerLabel ?? "guarded session"), \(card.target)"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack(spacing: 6) {
                if let slot = card.slot {
                    TaskSlotBadge(slot: slot)
                }
                Text("\(slotTitle) · \(card.target)")
                    .font(.system(size: 12, weight: .semibold))
                    .foregroundStyle(.primary)
                    .lineLimit(1)
            }
            Text("Recipient: \(card.recipient)")
                .font(.system(size: 11))
                .foregroundStyle(.secondary)
                .lineLimit(1)
            Text(card.preview)
                .font(.system(size: 11))
                .foregroundStyle(.primary)
                .fixedSize(horizontal: false, vertical: true)
            Text(String(format: "Expires in %.0f s", ceil(remaining)))
                .font(.system(size: 10, weight: .medium))
                .foregroundStyle(.secondary)
            HStack(spacing: 6) {
                ApprovalActionButton(
                    cardID: card.id,
                    title: card.declineTitle,
                    accessibilityLabelText: declineA11yLabel,
                    accessibilityValueText: "Available",
                    accessibilityIdentifierText: "deskagent.controls.approval.decline",
                    clock: clock,
                    onConfirm: nil,
                    onSimpleAction: onDecline
                )
                .fixedSize(horizontal: true, vertical: false)
                ApprovalActionButton(
                    cardID: card.id,
                    title: card.confirmTitle,
                    accessibilityLabelText: confirmA11yLabel,
                    accessibilityValueText: readyToConfirm ? "Ready" : "Available shortly",
                    accessibilityIdentifierText: "deskagent.controls.approval.confirm",
                    clock: clock,
                    onConfirm: onApprove,
                    onSimpleAction: nil
                )
                .fixedSize(horizontal: true, vertical: false)
            }
        }
        .padding(8)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .fill(Color.primary.opacity(0.08))
        )
        .overlay(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .strokeBorder(Color.primary.opacity(0.35), lineWidth: 1.5)
        )
        .accessibilityElement(children: .contain)
        .accessibilityLabel("Approval card for \(slotTitle), \(card.target)")
        .accessibilityIdentifier("deskagent.controls.approval")
    }
}

/// AppKit button tracking its own `mouseDown` timestamp and ignoring Return/Enter.
/// Guarantees a click that started before a card appeared (or a Return key press
/// in the text field) can never confirm an approval card.
final class CardActionNSButton: NSButton {
    var cardID: String = ""
    var clock: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }
    var onConfirm: ((ApprovalConfirmSource) -> Void)?
    var onSimpleAction: (() -> Void)?
    private var lastMouseDownAt: TimeInterval?
    private var mouseTracking = false

    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        bezelStyle = .rounded
        keyEquivalent = ""
        target = self
        action = #selector(handleClick)
        setContentHuggingPriority(.required, for: .horizontal)
        setContentCompressionResistancePriority(.required, for: .horizontal)
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) {
        fatalError("init(coder:) is not supported")
    }

    func resetMouseDown() {
        lastMouseDownAt = nil
    }

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    override func mouseDown(with event: NSEvent) {
        lastMouseDownAt = clock()
        mouseTracking = true
        // Returns when the button is released; the action is sent before that.
        super.mouseDown(with: event)
        mouseTracking = false
    }

    override func keyDown(with event: NSEvent) {
        switch event.keyCode {
        case 36, 76:
            // Return/Enter never confirms an approval card.
            NSSound.beep()
            return
        case 49:
            // Spacebar directly on this focused button confirms with its press time.
            if let onConfirm {
                onConfirm(.buttonKeyPress(at: clock()))
            } else {
                onSimpleAction?()
            }
            return
        default:
            super.keyDown(with: event)
        }
    }

    @objc private func handleClick() {
        guard mouseTracking else {
            // VoiceOver's press on this very button: there is no mouse-down.
            if let onConfirm { onConfirm(.buttonKeyPress(at: clock())) } else { onSimpleAction?() }
            return
        }
        // Nil when the card changed while the button was held down.
        let down = lastMouseDownAt ?? -1
        lastMouseDownAt = nil
        if let onConfirm {
            onConfirm(.buttonClick(pointerDownAt: down))
        } else {
            onSimpleAction?()
        }
    }
}

struct ApprovalActionButton: NSViewRepresentable {
    let cardID: String
    let title: String
    let accessibilityLabelText: String
    let accessibilityValueText: String
    let accessibilityIdentifierText: String
    let clock: () -> TimeInterval
    let onConfirm: ((ApprovalConfirmSource) -> Void)?
    let onSimpleAction: (() -> Void)?

    func makeNSView(context: Context) -> CardActionNSButton {
        _ = context
        let button = CardActionNSButton(frame: .zero)
        button.cardID = cardID
        button.title = title
        button.clock = clock
        button.onConfirm = onConfirm
        button.onSimpleAction = onSimpleAction
        describe(button)
        return button
    }

    func updateNSView(_ nsView: CardActionNSButton, context: Context) {
        _ = context
        if nsView.cardID != cardID {
            nsView.cardID = cardID
            nsView.resetMouseDown()
        }
        nsView.title = title
        nsView.clock = clock
        nsView.onConfirm = onConfirm
        nsView.onSimpleAction = onSimpleAction
        describe(nsView)
    }

    /// VoiceOver reads a button's cell, not the view around it.
    private func describe(_ button: CardActionNSButton) {
        guard let cell = button.cell else { return }
        cell.setAccessibilityRole(.button)
        cell.setAccessibilityLabel(accessibilityLabelText)
        cell.setAccessibilityValue(accessibilityValueText)
        cell.setAccessibilityIdentifier(accessibilityIdentifierText)
    }
}

// MARK: - Pieces

struct PanelCardBackground: View {
    let snapshot: Bool
    @Environment(\.colorScheme) private var colorScheme

    var body: some View {
        let shape = RoundedRectangle(cornerRadius: PanelMetrics.cornerRadius, style: .continuous)
        if snapshot {
            shape.fill(colorScheme == .dark ? Color(white: 0.16) : Color.white)
        } else {
            shape.fill(.regularMaterial)
        }
    }
}

struct PanelButtonStyle: ButtonStyle {
    @Environment(\.colorScheme) private var colorScheme

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.system(size: 13))
            .foregroundStyle(.primary)
            .lineLimit(1)
            .padding(.horizontal, 9)
            .padding(.vertical, 3)
            .background(
                RoundedRectangle(cornerRadius: 7, style: .continuous)
                    .fill(background(pressed: configuration.isPressed))
            )
            .overlay(
                RoundedRectangle(cornerRadius: 7, style: .continuous)
                    .strokeBorder(Color.primary.opacity(0.22), lineWidth: 1)
            )
            .opacity(configuration.isPressed ? 0.82 : 1)
    }

    private func background(pressed: Bool) -> Color {
        if colorScheme == .dark {
            return Color(white: pressed ? 0.25 : 0.20)
        }
        return Color(white: pressed ? 0.91 : 0.965)
    }
}

struct PanelButton: View {
    let title: String
    let action: () -> Void
    var help: String?
    @FocusState private var focused: Bool

    var body: some View {
        Button(action: action) {
            Text(title)
        }
        .buttonStyle(PanelButtonStyle())
        .fixedSize(horizontal: true, vertical: false)
        .focused($focused)
        .overlay(
            RoundedRectangle(cornerRadius: 7, style: .continuous)
                .strokeBorder(Color(nsColor: .keyboardFocusIndicatorColor),
                              lineWidth: focused ? 2 : 0)
                .padding(-2)
        )
        .accessibilityLabel(title)
        .help(help ?? title)
    }
}

struct MicButton: View {
    let on: Bool
    let action: () -> Void
    @FocusState private var focused: Bool
    @Environment(\.colorScheme) private var colorScheme

    var body: some View {
        Button(action: action) {
            MicGlyph(color: on ? Color.white : Color.primary.opacity(0.82))
                .frame(width: 14, height: 14)
                .frame(width: 26, height: 26)
                .background(Circle().fill(on ? PanelMetrics.listening : offBackground))
                .overlay(Circle().strokeBorder(on ? PanelMetrics.listening : Color.primary.opacity(0.22),
                                               lineWidth: 1))
        }
        .buttonStyle(.plain)
        .focused($focused)
        .overlay(
            Circle()
                .strokeBorder(Color(nsColor: .keyboardFocusIndicatorColor), lineWidth: focused ? 2 : 0)
                .padding(-2)
        )
        .accessibilityLabel(on ? "Stop listening" : "Start listening")
        .help(on ? "Stop listening" : "Start listening")
    }

    private var offBackground: Color {
        colorScheme == .dark ? Color(white: 0.20) : Color(white: 0.955)
    }
}

/// The canvas microphone glyph: a rounded capsule, a lower arc and a short stem.
struct MicGlyph: View {
    let color: Color

    var body: some View {
        Canvas { context, size in
            let s = min(size.width, size.height) / 24.0
            let capsule = Path(roundedRect: CGRect(x: 9 * s, y: 3 * s, width: 6 * s, height: 11 * s),
                               cornerRadius: 3 * s)
            var arc = Path()
            arc.move(to: CGPoint(x: 5 * s, y: 11 * s))
            let k = 3.866 * s
            arc.addCurve(to: CGPoint(x: 12 * s, y: 18 * s),
                         control1: CGPoint(x: 5 * s, y: 11 * s + k),
                         control2: CGPoint(x: 8.134 * s, y: 18 * s))
            arc.addCurve(to: CGPoint(x: 19 * s, y: 11 * s),
                         control1: CGPoint(x: 15.866 * s, y: 18 * s),
                         control2: CGPoint(x: 19 * s, y: 11 * s + k))
            arc.move(to: CGPoint(x: 12 * s, y: 18 * s))
            arc.addLine(to: CGPoint(x: 12 * s, y: 21 * s))
            let style = StrokeStyle(lineWidth: 2.4 * s, lineCap: .round, lineJoin: .round)
            context.stroke(capsule, with: .color(color), style: style)
            context.stroke(arc, with: .color(color), style: style)
        }
        .frame(width: 14, height: 14)
    }
}

/// Pure layout and measurement helpers for the live speech transcript.
enum TranscriptLayout {
    static let fontSize: CGFloat = 13
    static let maxVisibleLines = 11
    /// Single-line height of the transcript font so the cap lands on a whole number of lines.
    static let lineHeight: CGFloat = {
        let regularFont = NSFont.systemFont(ofSize: fontSize)
        let rect = NSAttributedString(string: "Ag", attributes: [.font: regularFont]).boundingRect(
            with: NSSize(width: CGFloat.greatestFiniteMagnitude, height: CGFloat.greatestFiniteMagnitude),
            options: [.usesLineFragmentOrigin, .usesFontLeading],
            context: nil
        )
        return ceil(rect.height)
    }()
    static let maxHeight: CGFloat = lineHeight * CGFloat(maxVisibleLines)
    static let fullWidth: CGFloat = PanelMetrics.width - PanelMetrics.horizontalPadding * 2
    static let micDiameter: CGFloat = 26
    static let topRowSpacing: CGFloat = 9
    static let besideMicWidth: CGFloat = fullWidth - micDiameter - topRowSpacing
    /// Vertical offset centering a single 13pt line beside the 26pt mic button.
    static let firstLineTopPadding: CGFloat = 5

    static func attributedString(for transcript: SpeechTranscript) -> NSAttributedString {
        let regularFont = NSFont.systemFont(ofSize: fontSize)
        let italicDescriptor = regularFont.fontDescriptor.withSymbolicTraits(.italic)
        let italicFont = NSFont(descriptor: italicDescriptor, size: fontSize)
            ?? NSFontManager.shared.convert(regularFont, toHaveTrait: .italicFontMask)
        let result = NSMutableAttributedString()
        if !transcript.settled.isEmpty {
            result.append(NSAttributedString(string: transcript.settled, attributes: [.font: regularFont]))
        }
        if !transcript.guess.isEmpty {
            result.append(NSAttributedString(string: transcript.guess, attributes: [.font: italicFont]))
        }
        return result
    }

    static func height(of transcript: SpeechTranscript, width: CGFloat) -> CGFloat {
        guard !transcript.isEmpty, width > 0 else { return 0 }
        let rect = attributedString(for: transcript).boundingRect(
            with: NSSize(width: width, height: CGFloat.greatestFiniteMagnitude),
            options: [.usesLineFragmentOrigin, .usesFontLeading],
            context: nil
        )
        return ceil(rect.height)
    }

    static func needsScroll(for transcript: SpeechTranscript, width: CGFloat, maxHeight: CGFloat = maxHeight) -> Bool {
        height(of: transcript, width: width) > maxHeight
    }
}

struct TranscriptLine: View {
    let transcript: SpeechTranscript
    let secondary: Bool
    let availableWidth: CGFloat
    var snapshot: Bool = false

    private var attributed: AttributedString {
        var whole = AttributedString()
        var settled = AttributedString(transcript.settled)
        settled.foregroundColor = secondary ? Color.secondary : Color.primary
        settled.font = .system(size: TranscriptLayout.fontSize)
        whole.append(settled)
        if !transcript.guess.isEmpty {
            var guess = AttributedString(transcript.guess)
            guess.foregroundColor = Color.secondary
            guess.font = .system(size: TranscriptLayout.fontSize).italic()
            whole.append(guess)
        }
        return whole
    }

    var body: some View {
        let needsScroll = TranscriptLayout.needsScroll(for: transcript, width: availableWidth)
        let content = Text(attributed)
            .multilineTextAlignment(.leading)
            .fixedSize(horizontal: false, vertical: true)
            .frame(maxWidth: .infinity, alignment: .leading)
        if needsScroll {
            if snapshot {
                content
                    .frame(height: TranscriptLayout.maxHeight, alignment: .bottom)
                    .clipped()
                    .accessibilityLabel(transcript.text)
            } else {
                ScrollView(.vertical, showsIndicators: true) {
                    content
                }
                .defaultScrollAnchor(.bottom)
                .frame(height: TranscriptLayout.maxHeight)
                .accessibilityLabel(transcript.text)
            }
        } else {
            content
                .accessibilityLabel(transcript.text)
        }
    }
}

// MARK: - Snapshot samples

struct PanelSample: Identifiable {
    let id: String
    let presentation: PanelPresentation
}

enum PanelSamples {
    static let all: [PanelSample] = [
        PanelSample(id: "ready", presentation: PanelPresentation(
            state: .ready, placeholder: "Speak or type", micOn: false)),
        PanelSample(id: "speech-readying", presentation: PanelPresentation(
            state: .ready, speechStatus: "Getting speech ready…")),
        PanelSample(id: "speech-denied", presentation: PanelPresentation(
            state: .ready, speechStatus: "Microphone access is off.", speechDenied: true)),
        PanelSample(id: "speech-typing", presentation: PanelPresentation(
            state: .listening,
            transcript: SpeechTranscript(settled: "Open TextEdit ", guess: "and write three"),
            inputActive: true, micOn: true)),
        PanelSample(id: "listening", presentation: PanelPresentation(
            state: .listening,
            transcript: SpeechTranscript(settled: "Open TextEdit ", guess: "and write three"),
            micOn: true)),
        PanelSample(id: "listening-wrapped", presentation: PanelPresentation(
            state: .listening,
            transcript: SpeechTranscript(
                settled: "Open Notes, create a new note titled Weekend Plan, and add a short checklist for Saturday morning ",
                guess: "starting with coffee and groceries"),
            micOn: true,
            listening: true)),
        PanelSample(id: "listening-long", presentation: PanelPresentation(
            state: .listening,
            transcript: SpeechTranscript(
                settled: "Open Notes and draft a message to Sam about the move next Friday. Let him know the movers arrive at eight in the morning, the elevator reservation is confirmed from eight until noon, and we still need two extra rolls of packing tape plus a marker for the kitchen boxes. Also ask if he can bring the folding table we borrowed last summer and confirm whether parking near the back gate will be open before ten, because the truck is a little too tall for the garage entrance on Elm Street. We should double-check the lease addendum for the deposit walkthrough too, and remind him to forward the utility transfer email if he sees it before Thursday afternoon ",
                guess: "so everything is ready before they arrive"),
            micOn: true,
            listening: true)),
        PanelSample(id: "working-while-listening", presentation: PanelPresentation(
            state: .workingWhileListening,
            step: "Opening TextEdit",
            transcript: SpeechTranscript(settled: "“…write three startup ideas”"),
            transcriptIsSecondary: true,
            micOn: true, showStop: true)),
        PanelSample(id: "working-while-listening-long", presentation: PanelPresentation(
            state: .workingWhileListening,
            step: "Drafting email in Mail",
            transcript: SpeechTranscript(
                settled: "“Also make sure to mention that we can meet on Tuesday afternoon instead of Monday morning, since the design review was moved to eleven, and attach the updated budget sheet from last week with the travel numbers corrected for the conference trip ",
                guess: "before sending the draft”"),
            transcriptIsSecondary: true,
            micOn: true, listening: true, showStop: true)),
        PanelSample(id: "working", presentation: PanelPresentation(
            state: .working,
            step: "Typing “A tool shed…”",
            micOn: false, showStop: true)),
        PanelSample(id: "needs-an-answer", presentation: PanelPresentation(
            state: .needsAnswer,
            message: "What is your landlord’s email address?",
            micOn: true)),
        PanelSample(id: "needs-an-answer-while-listening", presentation: PanelPresentation(
            state: .needsAnswer,
            transcript: SpeechTranscript(
                settled: "Use landlord at oakstreet dot example and keep the subject line short ",
                guess: "about the leaky sink"),
            message: "What is your landlord’s email address?",
            micOn: true,
            listening: true)),
        PanelSample(id: "done", presentation: PanelPresentation(
            state: .done,
            message: "Wrote five ideas in TextEdit.",
            micOn: false)),
        PanelSample(id: "problem", presentation: PanelPresentation(
            state: .problem,
            message: "The page wouldn’t load. Try again?",
            micOn: false)),
        PanelSample(id: "collapsed", presentation: PanelPresentation(
            state: .collapsed(micOn: true), micOn: true)),
    ]
}

private extension View {
    @ViewBuilder func hiddenIfUnavailable(_ available: Bool) -> some View {
        if available { self }
    }
}

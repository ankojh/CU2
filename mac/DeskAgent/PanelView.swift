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
    case holdingRiskyStep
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
        case .listening, .workingWhileListening, .needsAnswer, .holdingRiskyStep:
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
    var holdingRiskyStep: Bool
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
            if input.holdingRiskyStep { return .holdingRiskyStep }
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
    @Published var holdingRiskyStep = false
    @Published var holdMessage: String?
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
        case .holdingRiskyStep:
            p.micOn = true
        default:
            p.micOn = cloudActive
        }

        switch state {
        case .ready:
            p.placeholder = "Speak or type"
        case .listening:
            let waiting = voice.providerDisplayName.map { "Listening (\($0)) — speak now…" } ?? "Listening — speak now…"
            p.transcript = voice.transcript.isEmpty
                ? SpeechTranscript(guess: waiting)
                : voice.transcript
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
            p.transcript = voice.transcript.isEmpty
                ? SpeechTranscript(guess: "Listening — speak now…")
                : quoted(voice.transcript)
            p.placeholder = "Add to this task…"
        case .needsAnswer:
            p.message = agent.message
            p.placeholder = "Type your answer…"
        case .holdingRiskyStep:
            p.message = ui.holdMessage ?? "Ready to send. Finish speaking first."
            p.showStop = true
            p.placeholder = "Add to this task…"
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

struct PanelRootView: View {
    @ObservedObject var agent: PromptAgent
    @ObservedObject var voice: PanelVoice
    @ObservedObject var ui: PanelUI
    let actions: PanelActions
    @State private var draft = ""
    @FocusState private var focused: Bool

    private var state: PanelState {
        PanelState.resolve(PanelStateInput(
            phase: agent.phase,
            paused: agent.paused,
            message: agent.message,
            hasAccess: agent.hasAccess,
            listening: voice.isListening,
            holdingRiskyStep: ui.holdingRiskyStep,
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
        PanelCardView(
            presentation: presentation,
            actions: actions,
            draft: $draft,
            isFocused: focused && ui.panelIsKey,
            focusBinding: $focused,
            snapshot: false,
            onSubmit: submitDraft)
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

    private var expandedBody: some View {
        VStack(alignment: .leading, spacing: 7) {
            if showRecordingBanner {
                listeningBanner
            }
            HStack(alignment: .center, spacing: 9) {
                MicButton(on: presentation.micOn, action: actions.toggleListening)
                    .hiddenIfUnavailable(presentation.micAvailable)
                mainArea
                trailingButton
            }
            if state == .workingWhileListening {
                if presentation.inputActive {
                    inputField(presentation.placeholder)
                } else if let transcript = presentation.transcript {
                    TranscriptLine(transcript: transcript,
                                   secondary: presentation.transcriptIsSecondary)
                        .contentShape(Rectangle())
                        .onTapGesture { actions.focusInput() }
                }
            } else if state != .ready && state != .listening && !state.isCollapsed
                        && presentation.inputActive {
                inputField(presentation.placeholder)
            }
            if (state == .ready || state == .listening) && presentation.inputActive, let transcript = presentation.transcript,
               !transcript.isEmpty {
                TranscriptLine(transcript: transcript, secondary: false)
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
            if presentation.foregroundPromptLine != nil {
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
                               secondary: false)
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
        case .needsAnswer, .holdingRiskyStep, .done, .problem, .paused:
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

struct TranscriptLine: View {
    let transcript: SpeechTranscript
    let secondary: Bool

    private var attributed: AttributedString {
        var whole = AttributedString()
        var settled = AttributedString(transcript.settled)
        settled.foregroundColor = secondary ? Color.secondary : Color.primary
        settled.font = .system(size: 13)
        whole.append(settled)
        if !transcript.guess.isEmpty {
            var guess = AttributedString(transcript.guess)
            guess.foregroundColor = Color.secondary
            guess.font = .system(size: 13).italic()
            whole.append(guess)
        }
        return whole
    }

    var body: some View {
        Text(attributed)
            .lineLimit(1)
            .truncationMode(.head)
            .frame(maxWidth: .infinity, alignment: .leading)
            .accessibilityLabel(transcript.text)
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
        PanelSample(id: "working-while-listening", presentation: PanelPresentation(
            state: .workingWhileListening,
            step: "Opening TextEdit",
            transcript: SpeechTranscript(settled: "“…write three startup ideas”"),
            transcriptIsSecondary: true,
            micOn: true, showStop: true)),
        PanelSample(id: "working", presentation: PanelPresentation(
            state: .working,
            step: "Typing “A tool shed…”",
            micOn: false, showStop: true)),
        PanelSample(id: "needs-an-answer", presentation: PanelPresentation(
            state: .needsAnswer,
            message: "What is your landlord’s email address?",
            micOn: true)),
        PanelSample(id: "holding-a-risky-step", presentation: PanelPresentation(
            state: .holdingRiskyStep,
            message: "Ready to send. Finish speaking first.",
            micOn: true, showStop: true)),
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

import AppKit
import Carbon.HIToolbox
import SwiftUI

/// The floating "What do you want me to do?" bar.
final class PromptBar: NSObject, NSWindowDelegate, PanelKeyboardState {
    let agent: PromptAgent
    private let panel: PromptPanel
    private let focus = PromptFocus()
    private var top: CGPoint?
    private var keyMonitor: Any?
    private var lastPanelKeyAt: TimeInterval?
    private let clock: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }

    init(agent: PromptAgent) {
        self.agent = agent
        panel = PromptPanel(contentRect: NSRect(x: 0, y: 0, width: PromptBarView.width, height: 76),
                            styleMask: [.borderless, .nonactivatingPanel, .fullSizeContentView],
                            backing: .buffered, defer: false)
        super.init()
        panel.title = "DeskAgent"
        panel.isFloatingPanel = true
        panel.level = .floating
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.hidesOnDeactivate = false
        panel.isMovableByWindowBackground = true
        panel.isReleasedWhenClosed = false
        panel.delegate = self
        panel.onEscape = { [weak self] in self?.escape() }
        let view = PromptBarView(
            agent: agent, focus: focus,
            submit: { [weak self] in self?.submit($0) },
            close: { [weak self] in self?.hide() },
            resized: { [weak self] in self?.resize(to: $0) })
        panel.contentView = NSHostingView(rootView: view)
        agent.panelKeyboard = self
        keyMonitor = NSEvent.addLocalMonitorForEvents(matching: [.keyDown]) { [weak self] event in
            if let self, event.window === self.panel {
                self.lastPanelKeyAt = self.clock()
            }
            return event
        }
    }

    deinit {
        if let keyMonitor { NSEvent.removeMonitor(keyMonitor) }
    }

    // MARK: - PanelKeyboardState

    var hasKeyboard: Bool { panel.isKeyWindow }

    func secondsSinceLastKey() -> TimeInterval? {
        guard let lastPanelKeyAt else { return nil }
        return clock() - lastPanelKeyAt
    }

    func handBackKeyboard() {
        panel.resignKey()
        if panel.isKeyWindow {
            panel.orderOut(nil)
            panel.orderFrontRegardless()
        }
    }

    var isVisible: Bool { panel.isVisible }

    func toggle() {
        if panel.isVisible && panel.isKeyWindow && agent.phase != .running { hide() } else { show() }
    }

    func show() {
        if !panel.isVisible {
            let mouse = NSEvent.mouseLocation
            let screen = NSScreen.screens.first { $0.frame.contains(mouse) } ?? NSScreen.main
            if let area = screen?.visibleFrame {
                top = CGPoint(x: area.midX - panel.frame.width / 2, y: area.maxY - area.height * 0.18)
                panel.setFrameTopLeftPoint(top!)
            }
            if agent.hasAccess != true { agent.refreshAccess() }
        }
        panel.makeKeyAndOrderFront(nil)
        focus.request += 1
    }

    func hide() { panel.orderOut(nil) }

    private func escape() {
        if agent.phase == .running { agent.stop() } else { hide() }
    }

    private func submit(_ text: String) {
        // The panel never activates DeskAgent, so this is the app the user was in.
        let front = NSWorkspace.shared.frontmostApplication
        var context = ""
        if let front, front.processIdentifier != ProcessInfo.processInfo.processIdentifier {
            context = "The owner is currently in \(front.localizedName ?? "an app"), pid \(front.processIdentifier)."
        }
        agent.run(text, context: context)
        // Give the keyboard back to the user's app while the task runs.
        if agent.phase == .running {
            panel.orderOut(nil)
            panel.orderFrontRegardless()
        }
    }

    private func resize(to height: CGFloat) {
        guard abs(panel.frame.height - height) > 0.5 else { return }
        let origin = CGPoint(x: panel.frame.minX, y: panel.frame.maxY)
        panel.setContentSize(NSSize(width: PromptBarView.width, height: height))
        panel.setFrameTopLeftPoint(origin)
        panel.invalidateShadow()
    }
}

final class PromptFocus: ObservableObject {
    @Published var request = 0
}

private final class PromptPanel: NSPanel {
    var onEscape: (() -> Void)?
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }
    override func cancelOperation(_ sender: Any?) { onEscape?() }
}

private struct HeightKey: PreferenceKey {
    static var defaultValue: CGFloat = 0
    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) { value = max(value, nextValue()) }
}

struct PromptBarView: View {
    static let width: CGFloat = 620
    @ObservedObject var agent: PromptAgent
    @ObservedObject var focus: PromptFocus
    let submit: (String) -> Void
    let close: () -> Void
    let resized: (CGFloat) -> Void
    @State private var text = ""
    @FocusState private var typing: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            inputRow
            if agent.paused && agent.hasAccess != false {
                Divider()
                pausedRow
            } else if agent.hasAccess == false {
                Divider()
                accessRow
            } else if agent.phase != .idle {
                Divider()
                progress
            }
        }
        .frame(width: Self.width)
        .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 16, style: .continuous).strokeBorder(.separator))
        .fixedSize(horizontal: false, vertical: true)
        .background(GeometryReader { Color.clear.preference(key: HeightKey.self, value: $0.size.height) })
        .onPreferenceChange(HeightKey.self) { height in DispatchQueue.main.async { resized(height) } }
        .frame(maxHeight: .infinity, alignment: .top)
        .onChange(of: focus.request) { _, _ in typing = true }
        .onAppear { typing = true }
    }

    private var running: Bool { agent.phase == .running }

    private var placeholder: String {
        if agent.paused { return "Say or press continue" }
        if running { return "Working…" }
        return agent.phase == .idle ? "What do you want me to do?" : "Reply, or ask for something else"
    }

    private var inputRow: some View {
        HStack(spacing: 12) {
            TextField(placeholder, text: $text)
                .textFieldStyle(.plain)
                .font(.system(size: 20))
                .focused($typing)
                .disabled((running && !agent.paused) || agent.hasAccess == false)
                .onSubmit(send)
                .accessibilityLabel("What do you want me to do?")
            if agent.paused && agent.hasAccess != false {
                Button("Continue") { agent.resume() }
                    .buttonStyle(.borderedProminent)
            }
            if running {
                ProgressView().controlSize(.small)
                Button("Stop") { agent.stop() }
                    .help("Stop now (⌥⇧Esc)")
            } else {
                if agent.phase != .idle {
                    Button("New") { agent.newConversation(); typing = true }
                        .help("Forget this conversation and start fresh")
                }
                Button(action: close) { Image(systemName: "xmark") }
                    .buttonStyle(.plain)
                    .foregroundStyle(.secondary)
                    .accessibilityLabel("Hide")
            }
        }
        .padding(.horizontal, 20)
        .padding(.vertical, 18)
    }

    private var pausedRow: some View {
        Text("Paused. Say or press continue.")
            .font(.system(size: 15))
            .foregroundStyle(.secondary)
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, 20)
            .padding(.vertical, 14)
    }

    private var accessRow: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("One-time setup: let DeskAgent see and use your Mac").font(.headline)
            Text("macOS asks you to turn on Accessibility and Screen Recording for Cua Driver, the helper that clicks and types. This bar unlocks as soon as both are on.")
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            Button(agent.requestingAccess ? "Waiting for both switches…" : "Turn On Access…") { agent.requestAccess() }
                .buttonStyle(.borderedProminent)
                .disabled(agent.requestingAccess)
        }
        .padding(20)
    }

    private var progress: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(agent.prompt).foregroundStyle(.secondary).lineLimit(2)
            ForEach(agent.steps.suffix(4)) { step in
                Label(step.text, systemImage: running && step == agent.steps.last ? "circle.dotted" : "checkmark")
                    .foregroundStyle(running && step == agent.steps.last ? .primary : .secondary)
                    .lineLimit(1)
            }
            if !agent.message.isEmpty {
                ScrollView {
                    Text(agent.message)
                        .font(.system(size: 15))
                        .foregroundStyle(agent.phase == .failed ? Color.red : Color.primary)
                        .textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .frame(maxHeight: 220)
                .fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(20)
    }

    private func send() {
        let value = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !value.isEmpty, !running || agent.paused else { return }
        text = ""
        submit(value)
    }
}

/// System-wide shortcuts through Carbon, which need no extra permission.
final class GlobalHotKeys {
    private var handlers: [UInt32: () -> Void] = [:]
    private var references: [UInt32: EventHotKeyRef] = [:]
    private var installed: EventHandlerRef?

    init() {
        var type = EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed))
        InstallEventHandler(GetApplicationEventTarget(), { _, event, context in
            guard let event, let context else { return noErr }
            var identifier = EventHotKeyID()
            GetEventParameter(event, EventParamName(kEventParamDirectObject), EventParamType(typeEventHotKeyID),
                              nil, MemoryLayout<EventHotKeyID>.size, nil, &identifier)
            Unmanaged<GlobalHotKeys>.fromOpaque(context).takeUnretainedValue().handlers[identifier.id]?()
            return noErr
        }, 1, &type, Unmanaged.passUnretained(self).toOpaque(), &installed)
    }

    @discardableResult
    func register(id: UInt32, key: Int, modifiers: Int, action: @escaping () -> Void) -> Bool {
        var reference: EventHotKeyRef?
        let identifier = EventHotKeyID(signature: OSType(0x4441_4B59), id: id)
        guard RegisterEventHotKey(UInt32(key), UInt32(modifiers), identifier, GetApplicationEventTarget(), 0,
                                  &reference) == noErr, let reference else { return false }
        handlers[id] = action
        references[id] = reference
        return true
    }
}

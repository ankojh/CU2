import AppKit
import Foundation

protocol LiveRequestPanel: AnyObject {
    var holdingRiskyStep: Bool { get set }
    var holdMessage: String? { get set }
}

/// Main-thread adapter. Trusted markers enter only through addLiveMessage;
/// ordinary typed input is sanitized by PromptAgent.add.
final class LiveRequestDriver {
    private weak var agent: PromptAgent?
    weak var panelUI: LiveRequestPanel?
    var awaitingAnswer: Bool {
        get { request.awaitingAnswer }
        set { request.awaitingAnswer = newValue }
    }
    private var request: LiveRequest
    private var timer: Timer?
    private let openApp: (String) -> Void
    var inspectFront: () -> Void = { _ = FrontWindowInfo.onScreen() }

    init(agent: PromptAgent, installedApps: [String]? = nil,
         now: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime },
         openApp: ((String) -> Void)? = nil) {
        self.agent = agent
        let apps = Self.installedApplications()
        request = LiveRequest(installedApps: installedApps ?? Array(apps.keys), now: now)
        self.openApp = openApp ?? { name in
            guard let url = apps[name] else { return }
            let config = NSWorkspace.OpenConfiguration()
            config.activates = true
            NSWorkspace.shared.openApplication(at: url, configuration: config) { app, _ in
                DispatchQueue.main.async { app?.activate(options: [.activateAllWindows]) }
            }
        }
        agent.speakingGate.onHold = { [weak self] holding in
            self?.panelUI?.holdingRiskyStep = holding
            self?.panelUI?.holdMessage = holding ? "Ready for that step. Finish speaking first." : nil
        }
    }
    deinit { timer?.invalidate() }
    func receive(_ event: SpeechEvent) {
        apply(request.receive(event))
        if timer == nil {
            timer = Timer.scheduledTimer(withTimeInterval: 0.05, repeats: true) { [weak self] _ in self?.tick() }
        }
    }
    func tick() { apply(request.tick()) }
    private func apply(_ commands: [LiveRequest.Command]) {
        let finished = commands.contains { if case .send(let text) = $0 { return text.hasPrefix("[finished speaking]") }; return false }
        for command in commands {
            switch command {
            case .warm: agent?.prewarm()
            case .inspectFront: inspectFront()
            case .openApp(let name): openApp(name)
            case .send(let text): agent?.addLiveMessage(text)
            case .interrupt: agent?.interruptSpeechBatch()
            case .stop: agent?.stop()
            case .speaking(let speaking):
                if speaking { agent?.speechGeneration += 1; agent?.speakingGate.isSpeaking = true }
                else if !finished { agent?.speakingGate.isSpeaking = false }
            }
        }
    }
    private static func installedApplications() -> [String: URL] {
        var result: [String: URL] = [:]
        let roots = ["/System/Applications", "/Applications", NSHomeDirectory() + "/Applications"]
        for root in roots {
            guard let walker = FileManager.default.enumerator(at: URL(fileURLWithPath: root),
                includingPropertiesForKeys: [.isDirectoryKey], options: [.skipsHiddenFiles]) else { continue }
            for case let url as URL in walker where url.pathExtension == "app" {
                walker.skipDescendants()
                let name = url.deletingPathExtension().lastPathComponent
                // Ambiguous duplicate display names cannot qualify as exact matches.
                if let old = result[name], old != url { continue }
                result[name] = url
            }
        }
        return result
    }
}

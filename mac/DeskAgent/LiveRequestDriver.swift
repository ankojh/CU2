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
        get { request.awaitingAnswerActive }
        set { request.awaitingAnswer = newValue }
    }
    var partialsPrepareOnly: Bool {
        get { request.partialsPrepareOnly }
        set { request.partialsPrepareOnly = newValue }
    }
    var onFinishedSpeech: ((TimeInterval) -> Void)?
    private var lastRecognizedWords = ""
    private var latestAudioEnd: TimeInterval = 0
    private var request: LiveRequest
    private var timer: Timer?
    private let appNames: [String]
    var installedAppNames: [String] { appNames }
    private let exactTargets: [String: URL]
    private let openApp: (String, @escaping (Bool) -> Void) -> Void
    var inspectFront: () -> Void = { _ = FrontWindowInfo.onScreen() }

    init(agent: PromptAgent, installedApps: [String]? = nil,
         now: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime },
         openApp: ((String) -> Void)? = nil,
         openAppAsync: ((String, @escaping (Bool) -> Void) -> Void)? = nil) {
        self.agent = agent
        let apps = Self.installedApplications()
        exactTargets = openApp == nil && openAppAsync == nil ? apps : [:]
        appNames = installedApps ?? Array(apps.keys)
        request = LiveRequest(installedApps: appNames, now: now)
        self.openApp = { name, done in
            if let openAppAsync { openAppAsync(name, done); return }
            if let openApp { openApp(name); done(true); return }
            guard let url = apps[name] else { done(false); return }
            let config = NSWorkspace.OpenConfiguration()
            config.activates = true
            NSWorkspace.shared.openApplication(at: url, configuration: config) { app, _ in
                DispatchQueue.main.async {
                    guard let app else { done(false); return }
                    done(app.activate(options: [.activateAllWindows]))
                }
            }
        }
        agent.speakingGate.onHold = { [weak self] holding in
            self?.panelUI?.holdingRiskyStep = holding
            self?.panelUI?.holdMessage = holding ? "Ready for that step. Finish speaking first." : nil
        }
    }
    deinit { timer?.invalidate() }
    func receive(_ event: SpeechEvent) {
        request.taskActive = agent?.phase == .running
        request.followUpPending = agent?.followUpPending ?? false
        switch event {
        case .started:
            agent?.ownerStartedSpeaking()
            latestAudioEnd = 0
            lastRecognizedWords = ""
            agent?.captureScene()
        case .partial(let text, _, let end), .final(let text, _, let end):
            agent?.ownerStartedSpeaking()
            latestAudioEnd = max(latestAudioEnd, end)
            let words = LiveRequest.normalized(text)
            if words != lastRecognizedWords { agent?.speakingGate.wordsChanged(); lastRecognizedWords = words }
        default: break
        }
        apply(request.receive(event))
        updateTimer()
    }
    private func updateTimer() {
        guard request.needsTimer else { timer?.invalidate(); timer = nil; return }
        if timer == nil {
            timer = Timer.scheduledTimer(withTimeInterval: 0.05, repeats: true) { [weak self] _ in self?.tick() }
        }
    }
    func tick() {
        request.taskActive = agent?.phase == .running
        request.followUpPending = agent?.followUpPending ?? false
        apply(request.tick())
        updateTimer()
    }
    func cancelUtterance() {
        request.cancelUtterance()
        agent?.speechGeneration += 1
        agent?.speakingGate.isSpeaking = false
        panelUI?.holdingRiskyStep = false
        panelUI?.holdMessage = nil
        updateTimer()
    }
    /// Exact, unambiguous app-only requests share the speech launch path.
    /// Anything containing another instruction stays with the model.
    #if DESKAGENT_DEV_HARNESS
    static var enableTypedOpen = false
    #endif
    func typedOpenApp(_ text: String) -> String? {
        #if DESKAGENT_DEV_HARNESS
        guard Self.enableTypedOpen else { return nil }
        #endif
        guard !InstantCommandParser.containsQuotes(text) else { return nil }
        let words = LiveRequest.words(text)
        let prefixes = [["open"], ["launch"], ["switch", "to"], ["go", "to"]]
        let matches = appNames.filter { name in
            prefixes.contains { words == $0 + LiveRequest.words(name) }
        }
        return matches.count == 1 ? matches[0] : nil
    }

    func openExactApp(_ name: String, completion: @escaping (Bool) -> Void) {
        openApp(name, completion)
    }

    /// Only an exact typed open has a known foreground goal. A launch during
    /// a longer task may be preparation. Never infer a change from activate().
    func exactOpenProbe(_ name: String) -> () -> Bool {
        guard let target = exactTargets[name],
              let previous = NSWorkspace.shared.frontmostApplication?.bundleURL,
              previous != target else { return { false } }
        let start = ProcessInfo.processInfo.systemUptime
        return {
            guard NSWorkspace.shared.frontmostApplication?.bundleURL == target else { return false }
            let elapsed = ProcessInfo.processInfo.systemUptime - start
            let input: [CGEventType] = [.keyDown, .keyUp, .flagsChanged, .mouseMoved, .scrollWheel,
                .leftMouseDown, .leftMouseUp, .rightMouseDown, .rightMouseUp, .otherMouseDown,
                .otherMouseUp, .leftMouseDragged, .rightMouseDragged, .otherMouseDragged]
            return input.allSatisfy {
                CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: $0) > elapsed
            }
        }
    }

    private func apply(_ commands: [LiveRequest.Command]) {
        let finished = commands.contains { if case .send(let text) = $0 { return text.hasPrefix("[finished speaking]") }; return false }
        for command in commands {
            switch command {
            case .warm: agent?.prewarm()
            case .inspectFront: inspectFront()
            case .openApp(let name):
                let actionID = agent?.recordInstantOpen(name)
                openApp(name) { [weak self] ok in
                    if let actionID { self?.agent?.recordInstantOpenResult(actionID, ok: ok) }
                }
            case .send(let text):
                agent?.addLiveMessage(text)
                if text.hasPrefix("[finished speaking]") { onFinishedSpeech?(latestAudioEnd) }
            case .interrupt: agent?.interruptSpeechBatch()
            case .stop: agent?.stop()
            case .speaking(let speaking):
                if speaking {
                    agent?.ownerStartedSpeaking()
                    agent?.speechGeneration += 1
                    agent?.speakingGate.isSpeaking = true
                } else if !finished {
                    agent?.speakingGate.isSpeaking = false
                }
            case .dropped:
                agent?.noteHeardNotSent()
            }
        }
    }
    private static func installedApplications() -> [String: URL] {
        var result: [String: URL] = [:]
        var ambiguous: Set<String> = []
        let roots = ["/System/Applications", "/Applications", NSHomeDirectory() + "/Applications"]
        for root in roots {
            guard let walker = FileManager.default.enumerator(at: URL(fileURLWithPath: root),
                includingPropertiesForKeys: [.isDirectoryKey], options: [.skipsHiddenFiles]) else { continue }
            for case let url as URL in walker where url.pathExtension == "app" {
                walker.skipDescendants()
                let name = url.deletingPathExtension().lastPathComponent
                // Ambiguous duplicate display names cannot qualify as exact matches.
                if let old = result[name], old != url { ambiguous.insert(name) }
                result[name] = url
            }
        }
        for name in ambiguous { result.removeValue(forKey: name) }
        return result
    }
}

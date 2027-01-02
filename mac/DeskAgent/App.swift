import AppKit
import ApplicationServices
import Carbon.HIToolbox
import CoreGraphics
import Darwin
import Foundation
import Security

func canonicalDiagnosticJSON(_ value: [String: Any]) -> String {
    if let data = try? JSONSerialization.data(withJSONObject: value, options: [.sortedKeys]),
       let text = String(data: data, encoding: .utf8) {
        return text
    }
    return "{}"
}

@main
enum DeskAgentHost {
    static func main() {
        signal(SIGPIPE, SIG_IGN)
        #if DESKAGENT_DEV_HARNESS
        if CommandLine.arguments.contains("--speech-live-ready") {
            print(canonicalDiagnosticJSON(["ready": SpeechLiveCheck.ready()]))
            return
        }
        if CommandLine.arguments.contains("--speech-live-check") {
            SpeechLiveCheck.run()
            return
        }
        #endif
        if CommandLine.arguments.contains("--request-access") {
            // Run only when the owner asks: macOS lists DeskAgent under
            // Accessibility and shows its own prompt. The owner turns it on.
            let key = kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String
            let trusted = AXIsProcessTrustedWithOptions([key: true] as CFDictionary)
            print(canonicalDiagnosticJSON(["accessibility_trusted": trusted, "prompted": !trusted]))
            RunLoop.main.run(until: Date().addingTimeInterval(2))
            Darwin.exit(0)
        }
        if CommandLine.arguments.contains("--check-access") {
            // Quiet: never prompts; reports DeskAgent's own Accessibility trust.
            let key = kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String
            let trusted = AXIsProcessTrustedWithOptions([key: false] as CFDictionary)
            var report: [String: Any] = [
                "accessibility_trusted": trusted,
                "microphone_authorization": SpeechInput.microphoneAuthorizationStatus(),
                "prompted": false,
                "bundle_id": Bundle.main.bundleIdentifier ?? "",
                "executable": Bundle.main.executablePath ?? "",
                "pid": Int(getpid()),
            ]
            #if DESKAGENT_DEV_HARNESS
            report["dev_harness"] = "DESKAGENT_DEV_HARNESS_BUILD"
            #endif
            print(canonicalDiagnosticJSON(report))
            return
        }
        if CommandLine.arguments.contains("--mcp-tools") {
            DrawMCP.run()
        }
        _ = DrawGuard.runIfRequested()
        if CommandLine.arguments.contains("--mcp-request") {
            print(ProposalPort.request())
            return
        }
        if CommandLine.arguments.contains("--bridge-selftest") {
            let resources = Bundle.main.resourceURL ?? URL(fileURLWithPath: ".")
            var python = resources.appendingPathComponent("python/bin/python3.12").path
            var worker = resources.appendingPathComponent("worker/worker.py").path
            var site = resources.appendingPathComponent("site-packages").path
            #if DEBUG
            // Test-only path overrides exist solely in Debug builds; Release
            // always launches the bundled worker and never an external path.
            let environment = ProcessInfo.processInfo.environment
            python = environment["DESKAGENT_SELFTEST_PYTHON"] ?? python
            worker = environment["DESKAGENT_SELFTEST_WORKER"] ?? worker
            site = environment["DESKAGENT_SELFTEST_SITE"] ?? site
            #else
            if ProcessInfo.processInfo.environment.keys.contains(where: { $0.hasPrefix("DESKAGENT_SELFTEST_") }) {
                print("{\"selftest\":\"refused\",\"error\":\"external_overrides_disabled_in_release\"}")
                Darwin.exit(3)
            }
            #endif
            let code = BridgeSelfTest.run(pythonPath: python, workerScript: worker, sitePackages: site)
            Darwin.exit(code)
        }
        if CommandLine.arguments.contains("--probe-selftest") {
            let permissions = PermissionsController()
            let probe = WindowProbe()
            let report: [String: Any] = [
                "permissions": permissions.permissionReportSnapshot(),
                "displays": probe.displaysPayload(),
                "front": probe.frontWindowPayload(),
                "session": probe.sessionPayload(),
                "cua": PermissionsController.verifyCuaInstallation().dictionary,
            ]
            print(canonicalDiagnosticJSON(report))
            Darwin.exit(0)
        }
        if let index = CommandLine.arguments.firstIndex(of: "--transcribe") {
            LocalTranscribeCommand.run(Array(CommandLine.arguments.dropFirst(index + 1)))
            SpeechTranscribeCommand.run(Array(CommandLine.arguments.dropFirst(index + 1)))
        }
        if let index = CommandLine.arguments.firstIndex(of: "--ask") {
            PromptCommand.run(CommandLine.arguments.dropFirst(index + 1).joined(separator: " "))
        }
        if CommandLine.arguments.contains("--last-run") {
            RunLog.printLastRun()
            return
        }
        if let index = CommandLine.arguments.firstIndex(of: "--panel-snapshots") {
            let directory = CommandLine.arguments.dropFirst(index + 1).first ?? ""
            guard !directory.isEmpty else {
                print("usage: DeskAgent --panel-snapshots <folder>")
                Darwin.exit(2)
            }
            let code = MainActor.assumeIsolated { PanelSnapshots.run(directory: directory) }
            Darwin.exit(code)
        }
        let application = NSApplication.shared
        let delegate = AppDelegate()
        application.delegate = delegate
        application.setActivationPolicy(.accessory)
        application.run()
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private let permissions = PermissionsController()
    private let windowProbe = WindowProbe()
    private let inputWatch = InputWatch()
    private let approvalController = ApprovalController()
    private var activeGuardedCardID: String?
    private let keyStore = KeyStore()
    private let sessionController = SessionController()
    private let browserTargetBounds = BrowserTargetBoundsStore()
    private var workerCursors: WorkerCursorController?
    private let promptAgent = PromptAgent()
    #if DESKAGENT_DEV_HARNESS
    private lazy var devSpeechFile = DevSpeechFile.requested()
    private lazy var promptBar = PromptBar(agent: promptAgent, speech: devSpeechFile.map { $0 as SpeechSource } ?? SpeechInput.make())
    #else
    private lazy var promptBar = PromptBar(agent: promptAgent)
    #endif
    private var drawService: DrawService?
    private let hotKeys = GlobalHotKeys()
    private var modelMenuItems: [NSMenuItem] = []
    private var speechModeMenuItems: [NSMenuItem] = []
    private var speechLanguageMenuItem: NSMenuItem?
    private var directAPIMenuItem: NSMenuItem?
    private var updateSeparatorMenuItem: NSMenuItem?
    private var updateActionMenuItem: NSMenuItem?
    private var updateBuildMenuItem: NSMenuItem?
    private var readyUpdateRevision: String?
    /// Apps the worker has targeted in this session. Only their exit stops it.
    private var controlledPIDs = Set<pid_t>()
    private var bridge: StrictBridge?
    private var statusItem: NSStatusItem?
    private var statusMenuItem: NSMenuItem?
    private var currentAppMenuItem: NSMenuItem?
    private var operationMenuItem: NSMenuItem?
    private var stopMenuItem: NSMenuItem?
    private var startMenuItem: NSMenuItem?
    private var runMenuItem: NSMenuItem?
    private var captureLearningMenuItem: NSMenuItem?
    private var reviewLearningMenuItem: NSMenuItem?
    private var liveEvalMenuItem: NSMenuItem?
    private var liveEvalWindow: NSWindow?
    private var liveEvalCapField: NSTextField?
    private var liveEvalErrorLabel: NSTextField?
    private var reviewWindow: NSWindow?
    private var operationText = "Idle"
    private var statusText = "Ready"
    private var lastPermissions: [String: Bool] = [:]
    private var sessionStarted = false
    private var stopLatched = false
    private var stopReason: String?
    private let stopLock = NSLock()
    private var heartbeatTimer: Timer?
    private var currentFrontmostApp = "—"
    private var setupWindow: NSWindow?
    private var desktopLaneBlockedReason: String?
    private var cuaWindowStateStatus = "not_run"
    private var heartbeatCounter = 0
    private var proposalPort: CFMessagePort?

    private func proposeFields(_ fields: [String: String],
                               source: SessionController.ProposalSource) -> String {
        let ready = sessionStarted && !stopLatched && bridge?.isHandshakeComplete == true
            && bridge?.isStopped == false && bridge?.isFenced == false
        return sessionController.propose(fields, ready: ready, stopped: stopLatched,
                                         idle: !sessionStarted && bridge == nil, source: source)
    }

    fileprivate func handleProposal(_ data: Data) -> String {
        guard let fields = try? JSONDecoder().decode([String: String].self, from: data)
        else { return "invalid" }
        if fields == ["action": "result"], stopLatched, let reason = stopReason,
           ["lock", "permission_lost", "operator_stop", "pointer_motion", "unknown_origin",
            "app_exit", "tap_unhealthy", "escape", "proposal_dispatch_failed"].contains(reason) {
            return "stopped_" + reason
        }
        return proposeFields(fields, source: .mcp)
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        _ = notification
        if LocalSpeechEngine.isBuiltIn {
            SpeechInput.makeLocal = { LocalSpeechInput(fallback: $0) }
            LocalSpeechEngine.shared.onChange = { [weak self] in self?.updateMenuPresentation() }
        }
        do {
            _ = try ApplicationSupportDirectory.ensure()
        } catch {
            statusText = "Blocked: unsafe Application Support directory"
        }
        sessionController.onOperationChanged = { [weak self] value in
            DispatchQueue.main.async {
                self?.operationText = value
                self?.updateMenuPresentation()
            }
        }
        sessionController.onStatusChanged = { [weak self] value in
            DispatchQueue.main.async {
                self?.statusText = value
                self?.updateMenuPresentation()
            }
        }
        NSApp.mainMenu = EditCommands.mainMenu()
        buildMenu()
        proposalPort = ProposalPort.listen()
        wireCallbacks()
        let cursors = WorkerCursorController(
            panelWindowIDs: { [weak self] in
                guard let self, self.promptBar.isVisible, let wid = self.promptBar.windowID else {
                    return []
                }
                return [wid]
            }
        )
        browserTargetBounds.setObserver(cursors)
        workerCursors = cursors
        promptAgent.visualCropIgnoredWindowIDs = { [weak self] in
            self?.workerCursors?.windowIDs ?? []
        }
        promptAgent.coordinator.onReleaseBrowserCursors = { [weak self] workerID in
            self?.workerCursors?.browserWorkerDidEnd(workerID)
        }
        promptAgent.coordinator.passThroughWindowIDsProvider = { [weak self] in
            guard let self else { return [] }
            var ids = self.workerCursors?.windowIDs ?? []
            if self.promptAgent.coordinator.panelReservations.isIgnoringMouse,
               let panel = self.promptBar.windowID {
                ids.insert(panel)
            }
            return ids
        }
        promptAgent.coordinator.browserTakeoverTargetsProvider = { [weak self] in
            guard let self else { return [] }
            return self.browserTargetBounds.allBounds().values.compactMap { entry in
                guard let pid = entry.browserPID, pid > 0 else { return nil }
                let startNs = SceneReader.processLaunchTimeNs(pid: pid)
                return OwnerTakeoverTarget(
                    workerID: entry.worker,
                    pid: pid,
                    processStartNs: startNs,
                    windowID: nil,
                    displayName: RunLog.appName(tool: "click", input: ["pid": Int(pid)]),
                    isBrowserWorker: true
                )
            }
        }
        installObservers()
        refreshPermissionBaseline()
        permissions.recheckCuaIdentity()
        updateMenuPresentation()
        let timer = Timer(timeInterval: DeskAgentHostConstants.heartbeatInterval,
                          repeats: true) { [weak self] _ in self?.heartbeatTick() }
        RunLoop.main.add(timer, forMode: .common)
        heartbeatTimer = timer
        DispatchQueue.main.async { [weak self] in self?.refreshFrontmostApp() }
        setUpDrawing()
        startPromptBar()
    }

    /// One private drawing socket per running instance. The socket path and its
    /// per-instance token go to the CLI only in its environment. In a
    /// dev-harness build, DESKAGENT_DRAW_RECORD writes events to a file instead
    /// of posting them, and DESKAGENT_DRAW_SCRIPT runs one scripted request.
    private func setUpDrawing() {
        var recorderPath: String?
        #if DESKAGENT_DEV_HARNESS
        let env = ProcessInfo.processInfo.environment
        let recorder = env[DrawRecorder.environmentKey]?.trimmingCharacters(in: .whitespacesAndNewlines)
        if let recorder, !recorder.isEmpty { recorderPath = recorder }
        #endif
        let runtime = DrawRuntime(
            executablePath: DrawWire.ownExecutablePath(),
            recorderPath: recorderPath,
            windowLookup: { pid, windowID in
                // On-screen windows only: much cheaper than the all-window list
                // (checked every few samples while drawing) and a closed or
                // minimised target still counts as lost.
                let all = FrontWindowInfo.onScreen()
                guard let window = all.first(where: {
                    $0.pid == pid && $0.windowID == windowID && $0.layer == 0
                }) else { return nil }
                return DrawWindowSnapshot(bounds: window.bounds, onScreen: window.isOnScreen)
            },
            webContentFrame: { pid, windowID, windowFrame in
                DrawWebArea.contentFrame(pid: pid, windowID: windowID, windowFrame: windowFrame)
            })
        let permits = DrawPermitStore()
        do {
            let service = try DrawService(runtime: runtime, permits: permits)
            service.validatePermitLease = { [weak self] epoch, owner, pid, windowID, processStartNs in
                guard let self else { return false }
                return self.promptAgent.coordinator.validateDrawPermitLease(
                    epoch: epoch, owner: owner, pid: pid, windowID: windowID,
                    processStartNs: processStartNs
                )
            }
            service.acquireStandaloneLease = { [weak self] pid, windowID in
                self?.promptAgent.coordinator.acquireStandaloneDrawLease(pid: pid, windowID: windowID)
            }
            service.releaseStandaloneLease = { [weak self] epoch, outcome in
                self?.promptAgent.coordinator.releaseStandaloneDrawLease(epoch: epoch, outcome: outcome)
            }
            try service.start()
            service.onAccessMissing = { [weak self] in self?.promptAgent.noteDrawAccessMissing() }
            service.onAccessRestored = { [weak self] in self?.promptAgent.clearDrawAccessMissing() }
            drawService = service
        } catch {
            drawService = nil
        }
        promptAgent.drawEnvironment = { [weak self] owner in self?.drawService?.environment(forOwner: owner) ?? [:] }
        promptAgent.releaseDrawCredentials = { [weak self] owner in self?.drawService?.forget(owner: owner) }
        promptAgent.cancelDrawing = { [weak self] in self?.drawService?.cancelAll() }
        promptAgent.cancelDrawingForOwner = { [weak self] owner in self?.drawService?.cancelAll(owner: owner) }
        promptAgent.cancelDrawingForEpoch = { [weak self] epoch in self?.drawService?.cancelAll(epoch: epoch) }
        promptAgent.lastDrawEventAt = { [weak self] owner in self?.drawService?.lastEventTime(owner: owner) }
        promptAgent.coordinator.onEmergencyStop = { [weak self] in
            self?.invalidateApprovals(reason: "operator_stop")
        }
        promptAgent.drawPermits = permits
        #if DESKAGENT_DEV_HARNESS
        // Dev-harness seam for the recorded drawing checks: draw a JSON request
        // straight through the real service (and optionally cancel it after
        // `stop_after_ms`, the same call Stop makes). Inert unless set.
        if let script = env["DESKAGENT_DRAW_SCRIPT"], !script.isEmpty {
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.2) { [weak self] in
                self?.runDrawScript(path: script)
            }
        }
        #endif
    }

    #if DESKAGENT_DEV_HARNESS
    private func runDrawScript(path: String) {
        guard let service = drawService,
              let data = try? Data(contentsOf: URL(fileURLWithPath: path)),
              let script = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let arguments = script["arguments"] as? [String: Any] else { return }
        let stopAfter = (script["stop_after_ms"] as? NSNumber)?.doubleValue
        let resultFile = script["result_file"] as? String
        let delay = (script["delay_ms"] as? NSNumber)?.doubleValue ?? 0
        let start = {
            service.performScripted(arguments: arguments,
                                    stopAfter: stopAfter.map { $0 / 1000.0 }) { response in
                if let resultFile,
                   let out = try? JSONSerialization.data(withJSONObject: response, options: [.sortedKeys]) {
                    try? out.write(to: URL(fileURLWithPath: resultFile), options: .atomic)
                }
                print(canonicalDiagnosticJSON(response))
                fflush(stdout)
            }
        }
        if delay > 0 {
            DispatchQueue.main.asyncAfter(deadline: .now() + delay / 1000.0, execute: start)
        } else {
            start()
        }
    }
    #endif

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        promptBar.show()
        return false
    }

    /// Shared direct-API spend ledger; performs no file access while direct mode is off.
    private var directSpendLedger: CloudSpendLedger?

    private func sharedDirectSpendLedger(dailyCapMicroUSD: Int) -> CloudSpendLedger {
        if let existing = directSpendLedger, existing.limits.dailyCapMicroUSD == dailyCapMicroUSD {
            return existing
        }
        let limits = CloudSpendLimits(
            runCapMicroUSD: promptAgent.directAPIRunCapMicroUSD,
            dailyCapMicroUSD: dailyCapMicroUSD
        )
        let created = CloudSpendLedger(
            fileURL: CloudSpendLedger.defaultFileURL(),
            limits: limits
        )
        directSpendLedger = created
        return created
    }

    private func startPromptBar() {
        AppNotes.ensureStarterNotes()
        promptAgent.recoverInstantReceipts()
        promptAgent.onPhaseChanged = { [weak self] _ in self?.updateMenuPresentation() }
        promptAgent.onSkillProposal = { [weak self] fields in
            guard let self else { return "unavailable" }
            return self.proposeFields(fields, source: .promptBar)
        }
        promptAgent.directAPIEnabled = { CloudPlannerSettings.isDirectAPIEnabled() }
        promptAgent.directDailyCapProvider = { CloudPlannerSettings.dailyCapMicroUSD() }
        promptAgent.coordinator.splitSpendLedgerProvider = { [weak self] in
            guard let self else { return nil }
            guard CloudPlannerSettings.isDirectAPIEnabled(),
                  case .valid(let dailyCap) = CloudPlannerSettings.dailyCapMicroUSD() else {
                return nil
            }
            return self.sharedDirectSpendLedger(dailyCapMicroUSD: dailyCap)
        }
        promptAgent.coordinator.splitPlannerFactory = { [weak self] ledger, runID in
            guard let self else {
                return DirectTaskSplitPlanner(isEnabled: { false }, ledger: ledger, runID: runID)
            }
            let keyStore = self.keyStore
            return DirectTaskSplitPlanner(
                credentialProvider: { try keyStore.retrieve(keyId: SessionController.apiKeyID) },
                isEnabled: { CloudPlannerSettings.isDirectAPIEnabled() },
                ledger: ledger,
                runID: runID
            )
        }
        promptAgent.directPlannerFactory = { [weak self] in
            guard let self else {
                return AnthropicDirectPlanner(isEnabled: { false })
            }
            guard case .valid(let dailyCap) = CloudPlannerSettings.dailyCapMicroUSD() else {
                return AnthropicDirectPlanner(isEnabled: { false })
            }
            let keyStore = self.keyStore
            let ledger = self.sharedDirectSpendLedger(dailyCapMicroUSD: dailyCap)
            return AnthropicDirectPlanner(
                credentialProvider: { try keyStore.retrieve(keyId: SessionController.apiKeyID) },
                isEnabled: { CloudPlannerSettings.isDirectAPIEnabled() },
                ledger: ledger
            )
        }
        #if DESKAGENT_DEV_HARNESS
        if devSpeechFile == nil {
            configureSpeechMode()
        }
        #else
        configureSpeechMode()
        #endif
        hotKeys.register(id: 1, key: kVK_Space, modifiers: optionKey | shiftKey) { [weak self] in
            self?.promptBar.toggleSpeech()
        }
        hotKeys.register(id: 2, key: kVK_Escape, modifiers: optionKey | shiftKey) { [weak self] in
            self?.stopMenuClicked()
        }
        #if DESKAGENT_DEV_HARNESS
        let autorun = (ProcessInfo.processInfo.environment["DESKAGENT_AUTORUN_PROMPT"] ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        if let source = devSpeechFile {
            source.install(agent: promptAgent, voice: promptBar.voice)
        } else if autorun.isEmpty {
            promptAgent.prepare()
        } else {
            // Dev-harness seam: run one prompt as soon as access is verified.
            promptAgent.prepare { [weak self] in
                guard let self else { return }
                DispatchQueue.main.asyncAfter(deadline: .now() + 1.0) {
                    self.promptAgent.run(autorun)
                }
            }
        }
        #else
        promptAgent.prepare()
        #endif
        promptBar.show()
        if ProcessInfo.processInfo.environment["DESKAGENT_HARNESS_PANEL_OPEN"] == "1" {
            // Hidden live harness: close, then open through the shortcut's toggle path.
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) { [weak self] in self?.promptBar.hide() }
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.6) { [weak self] in self?.promptBar.toggle() }
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        _ = notification
        promptBar.voice.stopListening(reason: .quit)
        browserTargetBounds.reset()
        promptAgent.coordinator.shutdown()
        drawService?.stop()
        drawService = nil
        if let proposalPort { CFMessagePortInvalidate(proposalPort) }
        heartbeatTimer?.invalidate()
        heartbeatTimer = nil
        invalidateApprovals(reason: "shutdown")
        inputWatch.stop()
        sessionController.unbind()
        bridge?.shutdown()
        bridge = nil
    }

    // MARK: - Menu bar host

    private func buildMenu() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item.button?.title = "DA"
        item.button?.toolTip = "DeskAgent"
        let menu = NSMenu()
        menu.autoenablesItems = false
        menu.delegate = self
        item.menu = menu
        statusItem = item

        let ask = NSMenuItem(title: "Ask DeskAgent…", action: #selector(askMenuClicked), keyEquivalent: " ")
        ask.keyEquivalentModifierMask = [.option, .shift]
        ask.target = self
        menu.addItem(ask)
        let stop = NSMenuItem(title: "Stop", action: #selector(stopMenuClicked), keyEquivalent: "\u{1b}")
        stop.keyEquivalentModifierMask = [.option, .shift]
        stop.target = self
        stop.isEnabled = true
        stopMenuItem = stop
        menu.addItem(stop)
        menu.addItem(.separator())
        for (model, name) in PromptAgent.models {
            let title: String
            switch model {
            case ModelRouter.auto: title = "Auto Model"
            case ModelRouter.fast: title = "Fast Model"
            default: title = "Smart Model (Slower)"
            }
            let choice = NSMenuItem(title: title,
                                    action: #selector(modelMenuClicked(_:)), keyEquivalent: "")
            choice.representedObject = model
            choice.target = self
            modelMenuItems.append(choice)
            menu.addItem(choice)
        }
        let notes = NSMenuItem(title: "Open Notes Folder", action: #selector(openNotesMenuClicked(_:)),
                               keyEquivalent: "")
        notes.target = self
        menu.addItem(notes)
        let directAPI = NSMenuItem(title: "Use Direct Anthropic API (Experimental)…",
                                   action: #selector(directAPIMenuClicked),
                                   keyEquivalent: "")
        directAPI.target = self
        directAPIMenuItem = directAPI
        menu.addItem(directAPI)
        menu.addItem(.separator())

        let speechMode = NSMenuItem(title: "Speech Mode", action: nil, keyEquivalent: "")
        let speechModeChoices = NSMenu()
        for (title, tag) in [
            ("On-Device (Mac only)", "on_device"),
            ("Cloud: OpenAI Realtime…", "cloud:openai"),
            ("Cloud: Gemini Live…", "cloud:gemini"),
            ("Typed Only (Mic Off)", "typed_only"),
        ] {
            let item = NSMenuItem(title: title, action: #selector(speechModeClicked(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = tag
            speechModeMenuItems.append(item)
            speechModeChoices.addItem(item)
        }
        speechMode.submenu = speechModeChoices
        menu.addItem(speechMode)
        if SpeechInput.isSupported {
            let language = NSMenuItem(title: "Speech Language", action: nil, keyEquivalent: "")
            let choices = NSMenu()
            for (title, identifier) in [("Mac Language and Region", ""), ("English (India)", "en_IN"), ("English (US)", "en_US")] {
                let item = NSMenuItem(title: title, action: #selector(speechLanguageClicked(_:)), keyEquivalent: "")
                item.target = self
                item.representedObject = identifier
                item.state = (UserDefaults.standard.string(forKey: "speechLocale") ?? "") == identifier ? .on : .off
                choices.addItem(item)
            }
            language.submenu = choices
            speechLanguageMenuItem = language
            menu.addItem(language)
        }
        menu.addItem(.separator())

        // The approval-based worker session, kept apart from everyday use.
        let advanced = NSMenu()
        advanced.autoenablesItems = false
        advanced.delegate = self
        let advancedItem = NSMenuItem(title: "Advanced", action: nil, keyEquivalent: "")
        advancedItem.submenu = advanced
        menu.addItem(advancedItem)
        let status = NSMenuItem(title: "Status: Ready", action: nil, keyEquivalent: "")
        status.isEnabled = false
        statusMenuItem = status
        advanced.addItem(status)
        let current = NSMenuItem(title: "Current app: —", action: nil, keyEquivalent: "")
        current.isEnabled = false
        currentAppMenuItem = current
        advanced.addItem(current)
        let operation = NSMenuItem(title: "Operation: Idle", action: nil, keyEquivalent: "")
        operation.isEnabled = false
        operationMenuItem = operation
        advanced.addItem(operation)
        advanced.addItem(.separator())

        let start = NSMenuItem(title: "Start Secure Session…", action: #selector(startMenuClicked), keyEquivalent: "")
        start.target = self
        start.isEnabled = true
        startMenuItem = start
        advanced.addItem(start)
        let run = NSMenuItem(title: "Run Task…", action: #selector(runTaskMenuClicked), keyEquivalent: "")
        run.target = self
        run.isEnabled = false
        runMenuItem = run
        advanced.addItem(run)
        let captureLearning = NSMenuItem(title: "Capture Learning Session…", action: #selector(captureLearningMenuClicked), keyEquivalent: "")
        captureLearning.target = self
        captureLearning.isEnabled = false
        captureLearningMenuItem = captureLearning
        advanced.addItem(captureLearning)
        let reviewLearning = NSMenuItem(title: "Review Learning Procedures…", action: #selector(reviewLearningMenuClicked), keyEquivalent: "")
        reviewLearning.target = self
        reviewLearning.isEnabled = false
        reviewLearningMenuItem = reviewLearning
        advanced.addItem(reviewLearning)
        let liveEval = NSMenuItem(title: "Run Live Qualification…", action: #selector(liveEvalMenuClicked), keyEquivalent: "")
        liveEval.target = self
        liveEval.isEnabled = false
        liveEvalMenuItem = liveEval
        advanced.addItem(liveEval)
        let review = NSMenuItem(title: "Review Current Run", action: #selector(reviewMenuClicked), keyEquivalent: "")
        review.target = self
        advanced.addItem(review)
        let setup = NSMenuItem(title: "Setup Permissions and Cua Driver…", action: #selector(setupMenuClicked), keyEquivalent: "")
        setup.target = self
        advanced.addItem(setup)
        let verify = NSMenuItem(title: "Verify Setup After Relaunch…", action: #selector(verifySetupMenuClicked), keyEquivalent: "")
        verify.target = self
        advanced.addItem(verify)
        let storeCredential = NSMenuItem(title: "Store Provider Credential…", action: #selector(storeCredentialMenuClicked), keyEquivalent: "")
        storeCredential.target = self
        advanced.addItem(storeCredential)
        let deleteCredential = NSMenuItem(title: "Delete Provider Credential…", action: #selector(deleteCredentialMenuClicked), keyEquivalent: "")
        deleteCredential.target = self
        advanced.addItem(deleteCredential)
        let storeSpeechCredential = NSMenuItem(title: "Store Cloud Speech Key…", action: #selector(storeSpeechCredentialMenuClicked), keyEquivalent: "")
        storeSpeechCredential.target = self
        advanced.addItem(storeSpeechCredential)
        let deleteSpeechCredential = NSMenuItem(title: "Delete Cloud Speech Key…", action: #selector(deleteSpeechCredentialMenuClicked), keyEquivalent: "")
        deleteSpeechCredential.target = self
        advanced.addItem(deleteSpeechCredential)
        let updateSeparator = NSMenuItem.separator()
        updateSeparator.isHidden = true
        updateSeparatorMenuItem = updateSeparator
        menu.addItem(updateSeparator)
        let updateAction = NSMenuItem(title: "", action: #selector(installUpdateMenuClicked), keyEquivalent: "")
        updateAction.target = self
        updateAction.isHidden = true
        updateAction.isEnabled = false
        updateActionMenuItem = updateAction
        menu.addItem(updateAction)
        let updateBuild = NSMenuItem(title: "", action: nil, keyEquivalent: "")
        updateBuild.isHidden = true
        updateBuild.isEnabled = false
        updateBuildMenuItem = updateBuild
        menu.addItem(updateBuild)
        menu.addItem(.separator())
        let quit = NSMenuItem(title: "Quit DeskAgent", action: #selector(quitMenuClicked), keyEquivalent: "q")
        quit.target = self
        menu.addItem(quit)
        refreshUpdateMenu()
    }

    private func updateMenuPresentation() {
        statusMenuItem?.title = "Status: \(statusText)"
        currentAppMenuItem?.title = "Current app: \(currentFrontmostApp)"
        operationMenuItem?.title = "Operation: \(operationText)"
        stopMenuItem?.isEnabled = true
        startMenuItem?.title = sessionStarted ? "Restart Secure Session…" : "Start Secure Session…"
        runMenuItem?.isEnabled = sessionStarted && !stopLatched && (bridge?.isHandshakeComplete ?? false)
        captureLearningMenuItem?.isEnabled = sessionStarted && !stopLatched && (bridge?.isHandshakeComplete ?? false)
        reviewLearningMenuItem?.isEnabled = sessionStarted && !stopLatched && (bridge?.isHandshakeComplete ?? false)
        liveEvalMenuItem?.isEnabled = sessionStarted && !stopLatched && (bridge?.isHandshakeComplete ?? false)
        for item in modelMenuItems {
            item.state = item.representedObject as? String == promptAgent.model ? .on : .off
            item.isEnabled = promptAgent.phase != .running
        }
        if let directAPIMenuItem {
            directAPIMenuItem.state = CloudPlannerSettings.isDirectAPIEnabled() ? .on : .off
            directAPIMenuItem.isEnabled = promptAgent.phase != .running
        }
        let currentSpeechMode = CloudSpeechSettings.mode()
        let currentSpeechProvider = CloudSpeechSettings.provider()
        let activeSpeechTag: String
        switch currentSpeechMode {
        case .onDevice: activeSpeechTag = "on_device"
        case .typedOnly: activeSpeechTag = "typed_only"
        case .cloud: activeSpeechTag = "cloud:\(currentSpeechProvider?.rawValue ?? "")"
        }
        for item in speechModeMenuItems {
            item.state = (item.representedObject as? String) == activeSpeechTag ? .on : .off
            if item.representedObject as? String == "on_device" {
                switch LocalSpeechEngine.shared.state {
                case .downloading(let percent): item.title = "On-Device (downloading better speech, \(percent)%)"
                case .failed: item.title = "On-Device (Apple speech; better speech did not load)"
                default: item.title = "On-Device (Mac only)"
                }
            }
        }
        speechLanguageMenuItem?.isHidden = (currentSpeechMode != .onDevice)
        let busy = sessionStarted || promptAgent.phase == .running
        statusItem?.button?.title = busy ? "DA•" : "DA"
    }

    private func refreshFrontmostApp() {
        if let app = NSWorkspace.shared.frontmostApplication {
            let name = app.localizedName ?? app.bundleIdentifier ?? "Unknown"
            let bundle = app.bundleIdentifier ?? ""
            currentFrontmostApp = bundle.isEmpty ? name : "\(name) (\(bundle))"
        } else {
            currentFrontmostApp = "None"
        }
        updateMenuPresentation()
    }

    // MARK: - Callbacks and observers

    private func wireCallbacks() {
        sessionController.onStartApprovedProposal = { [weak self] intent in
            guard let self, !self.sessionStarted, self.bridge == nil, !self.stopLatched else { return }
            self.startSession(approved: intent)
        }
        inputWatch.onPriorityStop = { [weak self] reason in
            self?.signalStopImmediately(reason: reason)
        }
        inputWatch.onEvent = { [weak self] body in
            self?.bridge?.sendEvent(body)
        }
        inputWatch.onTapDisconnected = { [weak self] in
            self?.statusText = "Input tap disconnected"
            DispatchQueue.main.async { self?.updateMenuPresentation() }
        }
        approvalController.onFenceChanged = { [weak self] fenced in
            self?.inputWatch.setApprovalModeFenced(fenced)
        }
        approvalController.onStopRequested = { [weak self] in
            self?.signalStopImmediately(reason: "operator_denied_or_escape")
        }
        if !promptAgent.coordinator.isSingleWorker {
            approvalController.approveGuard = { [weak self] pointerDownAt, pressedAt in
                guard let self,
                      let cardID = self.activeGuardedCardID,
                      let queue = self.promptAgent.coordinator.approvalQueue else {
                    return false
                }
                let decision = queue.confirm(
                    cardID: cardID,
                    source: pointerDownAt.map { ApprovalConfirmSource.buttonClick(pointerDownAt: $0) }
                        ?? .buttonKeyPress(at: pressedAt)
                )
                if case .approved = decision {
                    return true
                }
                return false
            }
            approvalController.onFinished = { [weak self] approved, expired, _ in
                guard let self else { return }
                let finishedID = self.activeGuardedCardID
                self.activeGuardedCardID = nil
                guard let finishedID else { return }
                if approved {
                    self.promptAgent.coordinator.forgetGuardedApproval(id: finishedID)
                    return
                }
                self.promptAgent.coordinator.approvalQueue?.cancelCard(
                    id: finishedID,
                    reason: expired ? .expired : .stopped
                )
            }
        }
    }

    /// Closes the guarded session's sheet and, with two workers, drops its cards
    /// still waiting behind another one.
    private func invalidateApprovals(reason: String) {
        approvalController.invalidate(reason: reason)
        promptAgent.coordinator.cancelGuardedApprovals()
    }

    private func installObservers() {
        let workspace = NSWorkspace.shared.notificationCenter
        let appCenter = NotificationCenter.default
        let distributed = DistributedNotificationCenter.default()
        let stopNames: [(NotificationCenter, Notification.Name, String)] = [
            (workspace, NSWorkspace.sessionDidResignActiveNotification, "lock"),
            (workspace, NSWorkspace.willSleepNotification, "sleep"),
            (workspace, NSWorkspace.willPowerOffNotification, "app_exit"),
            (workspace, NSWorkspace.activeSpaceDidChangeNotification, "space_switch"),
            (appCenter, NSApplication.didChangeScreenParametersNotification, "display_change"),
        ]
        for (center, name, reason) in stopNames {
            center.addObserver(forName: name, object: nil, queue: .main) { [weak self] _ in
                if reason == "lock" || reason == "sleep" { self?.promptAgent.coordinator.stopAll(reason: "Stopped because the Mac locked or slept.") }
                self?.signalStopImmediately(reason: reason)
            }
        }
        workspace.addObserver(forName: NSWorkspace.didTerminateApplicationNotification, object: nil, queue: .main) { [weak self] note in
            // The bundled Chromium quits after every browser task, and other apps
            // quit all the time. Only losing an app under control is a reason to stop.
            guard let self, self.sessionStarted, !self.stopLatched,
                  let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication,
                  self.controlledPIDs.contains(app.processIdentifier) else { return }
            self.signalStopImmediately(reason: "app_exit")
        }
        for name in ["com.apple.screenIsLocked", "com.apple.screensaver.didstart"] {
            distributed.addObserver(forName: Notification.Name(name), object: nil, queue: .main) { [weak self] _ in
                self?.promptAgent.coordinator.stopAll(reason: "Stopped because the screen locked.")
                self?.signalStopImmediately(reason: "lock")
            }
        }
        workspace.addObserver(forName: NSWorkspace.didWakeNotification, object: nil, queue: .main) { [weak self] _ in
            self?.statusText = "Resumed: fresh observation required"
            self?.refreshPermissionBaseline()
            self?.updateMenuPresentation()
        }
    }

    private func refreshPermissionBaseline() {
        let snapshot = permissions.permissionReportSnapshot()
        lastPermissions = [
            "accessibility": snapshot["accessibility_trusted"] as? Bool ?? false,
            "screen_recording": snapshot["screen_recording"] as? Bool ?? false,
            "listen_access": snapshot["listen_access"] as? Bool ?? false,
        ]
    }

    // MARK: - Heartbeat, permission loss and session lifecycle

    func menuWillOpen(_ menu: NSMenu) {
        refreshIdlePermissionStatus()
        refreshFrontmostApp()
        refreshUpdateMenu()
    }

    /// Idle equivalent of the permission part of heartbeatTick: keeps the menu's
    /// "Status: Permission lost: …" current when opened, without polling.
    private func refreshIdlePermissionStatus() {
        guard !sessionStarted, bridge == nil else { return }
        let snapshot = permissions.permissionReportSnapshot()
        let now = [
            "accessibility": snapshot["accessibility_trusted"] as? Bool ?? false,
            "screen_recording": snapshot["screen_recording"] as? Bool ?? false,
            "listen_access": snapshot["listen_access"] as? Bool ?? false,
        ]
        var lost: [String] = []
        for (key, wasGranted) in lastPermissions where wasGranted && now[key] == false {
            lost.append(key)
        }
        lastPermissions = now
        if !lost.isEmpty {
            statusText = "Permission lost: \(lost.joined(separator: ","))"
            updateMenuPresentation()
        }
    }

    private func heartbeatTick() {
        heartbeatCounter += 1
        if !sessionStarted && bridge == nil {
            // Idle with no secure session: nothing needs signature verification
            // or permission polling. The menu refreshes the front app when opened.
            return
        }
        let session = windowProbe.sessionPayload()["session"] as? [String: Any] ?? [:]
        let unlocked = session["unlocked"] as? Bool ?? false
        let tap: [String: Any] = sessionStarted ? sessionTapSnapshot(unlocked) : [:]
        let snapshot = permissions.permissionReportSnapshot()
        let now = [
            "accessibility": snapshot["accessibility_trusted"] as? Bool ?? false,
            "screen_recording": snapshot["screen_recording"] as? Bool ?? false,
            "listen_access": snapshot["listen_access"] as? Bool ?? false,
        ]
        var lost: [String] = []
        for (key, wasGranted) in lastPermissions where wasGranted && now[key] == false {
            lost.append(key)
        }
        if !lost.isEmpty {
            lastPermissions = now
            statusText = "Permission lost: \(lost.joined(separator: ","))"
            signalStopImmediately(reason: "permission_lost")
        } else {
            lastPermissions = now
        }
        if heartbeatCounter % 4 == 0 {
            inputWatch.setVerifiedAgentPIDs(permissions.verifiedCuaProcessIdentities())
        }
        if !unlocked && sessionStarted && !stopLatched {
            signalStopImmediately(reason: "lock")
        }
        if desktopLaneBlockedReason == nil && (tap["healthy"] as? Bool) == false && sessionStarted && !stopLatched {
            inputWatch.onPriorityStop?("tap_unhealthy")
        }
        if !sessionStarted {
            refreshFrontmostApp()
        }
    }

    private func makeBridge(approved: [String: Any]? = nil) throws -> StrictBridge {
        let root = try ApplicationSupportDirectory.ensure()
        let sessionDirectory = try ApplicationSupportDirectory.sessionDirectory(under: root)
        let resources = Bundle.main.resourceURL ?? URL(fileURLWithPath: ".")
        let python = resources.appendingPathComponent("python/bin/python3.12").path
        let worker = resources.appendingPathComponent("worker/worker.py").path
        let site = resources.appendingPathComponent("site-packages").path
        let candidate = StrictBridge()
        let nonce = Data((0..<DeskAgentHostConstants.nonceBytes).map { _ in UInt8.random(in: 0...255) })
        try candidate.configure(
            pythonPath: python,
            workerScript: worker,
            sitePackages: site,
            homeDirectory: sessionDirectory.path,
            nonce: nonce,
            heartbeatProvider: { [weak self] in self?.heartbeatBody() ?? [:] }
        )
        candidate.setOnStopped { [weak self] reason in
            self?.sessionEnded(reason: reason)
        }
        candidate.setOnMessage { [weak self] message in
            self?.handleWorkerMessage(message)
        }
        candidate.setOnReady { [weak self, weak candidate] in
            DispatchQueue.main.async {
                guard let self, let candidate, self.bridge === candidate, !self.stopLatched else { return }
                if let approved {
                    candidate.setOnReady {}
                    do {
                        try candidate.sendTrustedIntent(approved)
                    } catch {
                        self.signalStopImmediately(reason: "proposal_dispatch_failed")
                    }
                    return
                }
                self.sessionController.noteReady(desktopBlockedReason: self.desktopLaneBlockedReason)
                self.updateMenuPresentation()
            }
        }
        candidate.setOnRequest { [weak self] message, reply in
            self?.handleWorkerRequest(message, reply: reply)
        }
        return candidate
    }

    // A missing grant at startup disables desktop control. Only a subsequent
    // loss is a stop event. Never invent a healthy tap for the local lanes.
    private func sessionTapSnapshot(_ unlocked: Bool) -> [String: Any] {
        if desktopLaneBlockedReason != nil {
            return ["healthy": false, "enabled": false, "listen_access": false,
                    "session_unlocked": unlocked, "injection_separable": false]
        }
        return inputWatch.heartbeatSnapshot(sessionUnlocked: unlocked)
    }

    private func heartbeatBody() -> [String: Any] {
        let session = windowProbe.sessionPayload()["session"] as? [String: Any] ?? [:]
        let unlocked = session["unlocked"] as? Bool ?? false
        let tap = sessionTapSnapshot(unlocked)
        let perms = permissions.permissionReportSnapshot()
        var body: [String: Any] = [
            "tap_healthy": tap["healthy"] as? Bool ?? false,
            "tap_enabled": tap["enabled"] as? Bool ?? false,
            "listen_access": tap["listen_access"] as? Bool ?? false,
            "session_unlocked": tap["session_unlocked"] as? Bool ?? false,
            "injection_separable": tap["injection_separable"] as? Bool ?? false,
            "accessibility_trusted": perms["accessibility_trusted"] as? Bool ?? false,
            "screen_recording": perms["screen_recording"] as? Bool ?? false,
            "permissions": perms,
        ]
        return body
    }

    @objc private func startMenuClicked() {
        let alert = NSAlert()
        alert.messageText = "Start a fresh DeskAgent session?"
        alert.informativeText = "This launches the bundled arm64 Python 3.12 worker inside the signed native host. Stop is always available and starting again always uses a fresh session and epoch."
        alert.addButton(withTitle: "Start")
        alert.addButton(withTitle: "Cancel")
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        startSession()
    }

    private func startSession(approved: [String: Any]? = nil) {
        if let existing = bridge {
            existing.shutdown()
            bridge = nil
        }
        stopLatched = false
        stopReason = nil
        controlledPIDs = []
        desktopLaneBlockedReason = nil
        cuaWindowStateStatus = "not_run"
        sessionStarted = true
        refreshPermissionBaseline()
        inputWatch.setVerifiedAgentPIDs(permissions.verifiedCuaProcessIdentities())
        refreshFrontmostApp()
        sessionController.beginSession()
        operationText = "Starting secure session"
        statusText = "Launching bundled worker"
        updateMenuPresentation()
        do {
            guard permissions.listenAccessGranted() else {
                throw InputWatchError.unavailable("input_monitoring_unavailable")
            }
            try inputWatch.start()
        } catch {
            // Desktop input monitoring denied: keep the independent browser and
            // workspace/tool lanes available with explicit desktop-disabled status.
            desktopLaneBlockedReason = "input_tap_unavailable"
            statusText = "Desktop input monitoring unavailable; launching browser/tools lanes"
        }
        do {
            let created = try makeBridge(approved: approved)
            bridge = created
            sessionController.bind(bridge: created)
            try created.launch()
        } catch {
            sessionStarted = false
            sessionController.unbind()
            operationText = "Not started"
            statusText = "Blocked: \(error)"
            if let failed = bridge {
                failed.shutdown()
            }
            bridge = nil
            updateMenuPresentation()
        }
    }

    private func sessionEnded(reason: String) {
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            self.sessionStarted = false
            self.browserTargetBounds.reset()
            self.sessionController.sessionEnded(reason: reason)
            self.sessionController.unbind()
            self.invalidateApprovals(reason: reason)
            self.inputWatch.setApprovalModeFenced(false)
            self.refreshFrontmostApp()
            self.operationText = "Stopped"
            self.statusText = "Stopped: \(reason)"
            self.updateMenuPresentation()
        }
    }

    /// Callable from the CGEvent-tap thread: fence and signal the priority stop
    /// pipe immediately, then update UI after the signal.
    private func signalStopImmediately(reason: String) {
        // With nothing running there is nothing to stop. Latching here left the
        // app "stopped" after every screen lock until it was relaunched.
        guard sessionStarted || bridge != nil else { return }
        stopLock.lock()
        let already = stopLatched
        stopLatched = true
        stopReason = reason
        let activeBridge = bridge
        stopLock.unlock()
        activeBridge?.signalPriorityStop(reason: reason)
        sessionController.noteStopFenced(reason: reason)
        if already { return }
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            self.finishStop(reason: reason)
        }
    }

    private func finishStop(reason: String) {
        browserTargetBounds.stop()
        invalidateApprovals(reason: reason)
        inputWatch.setApprovalModeFenced(false)
        sessionController.finishStop(reason: reason)
        refreshFrontmostApp()
        updateMenuPresentation()
        if let activeBridge = bridge {
            activeBridge.stop(reason: reason, terminateAfter: 1.0)
        }
        sessionStarted = false
        updateMenuPresentation()
    }

    @objc private func speechLanguageClicked(_ sender: NSMenuItem) {
        guard let identifier = sender.representedObject as? String else { return }
        promptBar.voice.stopListening()
        if identifier.isEmpty { UserDefaults.standard.removeObject(forKey: "speechLocale") }
        else { SpeechInput.localeIdentifier = identifier }
        sender.menu?.items.forEach { $0.state = $0 === sender ? .on : .off }
    }

    private func configureSpeechMode() {
        let mode = CloudSpeechSettings.mode()
        promptAgent.liveRequestDriver.partialsPrepareOnly = (mode == .cloud)
        switch mode {
        case .onDevice:
            LocalSpeechEngine.shared.prepare()
            promptBar.voice.replaceSource(SpeechInput.make(), silenceTimeout: 120)
        case .typedOnly:
            promptBar.voice.replaceSource(TypedOnlySpeechSource(), isAvailable: false, silenceTimeout: 120)
        case .cloud:
            guard let provider = CloudSpeechSettings.provider() else {
                promptBar.voice.replaceSource(TypedOnlySpeechSource(), isAvailable: false, silenceTimeout: 120)
                return
            }
            let cloud = makeCloudSpeechSource(provider: provider)
            promptBar.voice.replaceSource(cloud, isAvailable: true, silenceTimeout: provider.silenceTimeoutSeconds)
        }
    }

    private func makeCloudSpeechSource(provider: CloudSpeechProvider) -> CloudSpeechSource {
        let dailyCap: Int
        if case .valid(let stored) = CloudPlannerSettings.dailyCapMicroUSD() {
            dailyCap = stored
        } else {
            dailyCap = CloudSpendLimits.defaultDailyCapMicroUSD
        }
        let ledger = sharedDirectSpendLedger(dailyCapMicroUSD: dailyCap)
        let keyStore = self.keyStore
        let source = CloudSpeechSource(
            provider: provider,
            credentialProvider: { try? keyStore.retrieve(keyId: provider.keyID) },
            consentChecker: { CloudSpeechSettings.hasConsent(for: provider) },
            ledger: ledger
        )
        source.onLog = { [weak self] entry in
            self?.promptAgent.recordCloudSpeech(entry.dictionary())
        }
        return source
    }

    @objc private func speechModeClicked(_ sender: NSMenuItem) {
        guard let tag = sender.representedObject as? String else { return }
        promptBar.voice.stopListening()
        switch tag {
        case "on_device":
            CloudSpeechSettings.setMode(.onDevice)
            configureSpeechMode()
        case "typed_only":
            CloudSpeechSettings.setMode(.typedOnly)
            configureSpeechMode()
        case "cloud:openai", "cloud:gemini":
            let provider: CloudSpeechProvider = tag == "cloud:openai" ? .openai : .gemini
            guard let storedKey = try? keyStore.retrieve(keyId: provider.keyID),
                  !storedKey.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
                let alert = NSAlert()
                alert.messageText = "API key required"
                alert.informativeText = "Store a \(provider.displayName) API key in Keychain first (Advanced → Store Cloud Speech Key…)."
                alert.addButton(withTitle: "OK")
                alert.runModal()
                updateMenuPresentation()
                return
            }
            let dailyCap: Int
            if case .valid(let stored) = CloudPlannerSettings.dailyCapMicroUSD() {
                dailyCap = stored
            } else {
                dailyCap = CloudSpendLimits.defaultDailyCapMicroUSD
            }
            let alert = NSAlert()
            alert.messageText = CloudSpeechSettings.consentDialogTitle(for: provider)
            alert.informativeText = CloudSpeechSettings.consentDialogMessage(for: provider, dailyCapMicroUSD: dailyCap)
            let enable = alert.addButton(withTitle: "Turn On")
            let cancel = alert.addButton(withTitle: "Cancel")
            enable.keyEquivalent = ""
            cancel.keyEquivalent = "\u{1b}"
            if alert.runModal() == .alertFirstButtonReturn {
                CloudSpeechSettings.setProvider(provider)
                CloudSpeechSettings.grantConsent(for: provider)
                CloudSpeechSettings.setMode(.cloud)
                configureSpeechMode()
            }
        default:
            break
        }
        updateMenuPresentation()
    }

    private func pickSpeechProvider(title: String) -> CloudSpeechProvider? {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = "Choose which cloud speech provider's Keychain API key to manage."
        alert.addButton(withTitle: CloudSpeechProvider.openai.displayName)
        alert.addButton(withTitle: CloudSpeechProvider.gemini.displayName)
        let cancel = alert.addButton(withTitle: "Cancel")
        cancel.keyEquivalent = "\u{1b}"
        let response = alert.runModal()
        if response == .alertFirstButtonReturn { return .openai }
        if response == .alertSecondButtonReturn { return .gemini }
        return nil
    }

    @objc private func storeSpeechCredentialMenuClicked() {
        guard let provider = pickSpeechProvider(title: "Store Cloud Speech API Key") else { return }
        let alert = NSAlert()
        alert.messageText = "Store API key for \(provider.displayName)"
        alert.informativeText = "Stored only in macOS Keychain under \(provider.keyID). Separate from Anthropic's API key."
        let input = NSSecureTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        alert.accessoryView = input
        let save = alert.addButton(withTitle: "Save")
        let cancel = alert.addButton(withTitle: "Cancel")
        save.keyEquivalent = ""
        cancel.keyEquivalent = "\u{1b}"
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        let secret = input.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !secret.isEmpty else { return }
        do {
            try keyStore.store(keyId: provider.keyID, secret: secret)
            statusText = "Stored Keychain key for \(provider.displayName)"
        } catch {
            statusText = "Failed to store Keychain key for \(provider.displayName)"
        }
        updateMenuPresentation()
    }

    @objc private func deleteSpeechCredentialMenuClicked() {
        guard let provider = pickSpeechProvider(title: "Delete Cloud Speech API Key") else { return }
        if CloudSpeechSettings.provider() == provider {
            promptBar.voice.stopListening()
            CloudSpeechSettings.revokeConsent()
            if CloudSpeechSettings.mode() == .cloud {
                CloudSpeechSettings.setMode(.typedOnly)
                configureSpeechMode()
            }
        }
        do {
            try keyStore.delete(keyId: provider.keyID)
            statusText = "Deleted Keychain key for \(provider.displayName)"
        } catch {
            statusText = "Failed to delete Keychain key for \(provider.displayName)"
        }
        updateMenuPresentation()
    }

    @objc private func askMenuClicked() {
        promptBar.show()
    }

    @objc private func modelMenuClicked(_ sender: NSMenuItem) {
        guard let model = sender.representedObject as? String else { return }
        promptAgent.model = model
        updateMenuPresentation()
    }

    @objc private func openNotesMenuClicked(_ sender: NSMenuItem) {
        AppNotes.openFolder()
    }

    @objc private func directAPIMenuClicked() {
        guard promptAgent.phase != .running else { return }
        if CloudPlannerSettings.isDirectAPIEnabled() {
            CloudPlannerSettings.setDirectAPIEnabled(false)
            promptAgent.invalidateDirectPlanner()
            updateMenuPresentation()
            return
        }
        guard let storedKey = try? keyStore.retrieve(keyId: SessionController.apiKeyID),
              !storedKey.isEmpty else {
            let alert = NSAlert()
            alert.messageText = "API key required"
            alert.informativeText = "Direct Anthropic API mode requires an API key stored in Keychain first (Advanced → Store Provider Credential…). Claude Code's sign-in is never reused."
            alert.addButton(withTitle: "OK")
            alert.runModal()
            updateMenuPresentation()
            return
        }
        let alert = NSAlert()
        alert.messageText = "Turn on Direct Anthropic API mode?"
        alert.informativeText = CloudSpendLimits.optInAlertInformativeText(
            runCapMicroUSD: CloudSpendLimits.defaultRunCapMicroUSD,
            dailyCapMicroUSD: CloudSpendLimits.defaultDailyCapMicroUSD
        )
        let enable = alert.addButton(withTitle: "Turn On")
        let cancel = alert.addButton(withTitle: "Cancel")
        enable.keyEquivalent = ""
        cancel.keyEquivalent = "\u{1b}"
        if alert.runModal() == .alertFirstButtonReturn {
            CloudPlannerSettings.setDailyCapMicroUSD(CloudSpendLimits.defaultDailyCapMicroUSD)
            CloudPlannerSettings.setDirectAPIEnabled(true)
        }
        updateMenuPresentation()
    }

    @objc private func stopMenuClicked() {
        promptAgent.coordinator.stopAll()
        signalStopImmediately(reason: "operator_stop")
    }

    @objc private func runTaskMenuClicked() {
        sessionController.presentRunPrompt()
    }

    @objc private func captureLearningMenuClicked() {
        sessionController.presentCaptureLearningPrompt()
    }

    @objc private func reviewLearningMenuClicked() {
        sessionController.presentLearningProceduresPrompt()
    }

    @objc private func liveEvalMenuClicked() {
        presentLiveEvalPrompt()
    }

    private func presentLiveEvalPrompt() {
        guard Thread.isMainThread else {
            DispatchQueue.main.async { [weak self] in self?.presentLiveEvalPrompt() }
            return
        }
        guard let activeBridge = bridge, activeBridge.isHandshakeComplete,
              !activeBridge.isStopped, !activeBridge.isFenced, !stopLatched, sessionStarted else {
            statusText = "Start the secure session before live qualification"
            updateMenuPresentation()
            return
        }
        if liveEvalWindow != nil {
            liveEvalWindow?.makeKeyAndOrderFront(nil)
            return
        }
        let panel = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 500, height: 260),
            styleMask: [.titled, .closable],
            backing: .buffered,
            defer: false
        )
        panel.title = "DeskAgent · Guarded Live Qualification"
        panel.isReleasedWhenClosed = false
        panel.center()
        let stack = NSStackView()
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 10
        stack.translatesAutoresizingMaskIntoConstraints = false
        let note = NSTextField(labelWithString: "Runs the guarded macOS evaluation using only this signed host's approval sheet and Keychain credential bridge. No script, path, command or secret is accepted here. This can make paid provider calls and requires explicit local approvals.")
        note.maximumNumberOfLines = 4
        note.lineBreakMode = .byWordWrapping
        note.font = NSFont.systemFont(ofSize: 11)
        note.textColor = .secondaryLabelColor
        stack.addArrangedSubview(note)
        let capLabel = NSTextField(labelWithString: "Maximum spend cap (USD, 0–100)")
        capLabel.font = NSFont.systemFont(ofSize: 11)
        stack.addArrangedSubview(capLabel)
        let cap = NSTextField(frame: NSRect(x: 0, y: 0, width: 160, height: 24))
        cap.stringValue = "15"
        stack.addArrangedSubview(cap)
        let error = NSTextField(labelWithString: "")
        error.textColor = .systemRed
        error.maximumNumberOfLines = 2
        stack.addArrangedSubview(error)
        let buttons = NSStackView()
        buttons.orientation = .horizontal
        buttons.spacing = 12
        let cancel = NSButton(title: "Cancel", target: self, action: #selector(cancelLiveEvalPrompt))
        cancel.keyEquivalent = ""
        let send = NSButton(title: "Run Guarded Live Qualification", target: self, action: #selector(sendLiveEvalIntent))
        send.keyEquivalent = ""
        buttons.addArrangedSubview(cancel)
        buttons.addArrangedSubview(send)
        stack.addArrangedSubview(buttons)
        let content = NSView(frame: panel.contentView?.bounds ?? .zero)
        content.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 18),
            stack.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -18),
            stack.topAnchor.constraint(equalTo: content.topAnchor, constant: 16),
        ])
        panel.contentView = content
        panel.defaultButtonCell = nil
        panel.initialFirstResponder = nil
        liveEvalWindow = panel
        liveEvalCapField = cap
        liveEvalErrorLabel = error
        NSApp.activate(ignoringOtherApps: true)
        panel.makeKeyAndOrderFront(nil)
    }

    @objc private func cancelLiveEvalPrompt() {
        liveEvalWindow?.orderOut(nil)
        liveEvalWindow?.close()
        liveEvalWindow = nil
        liveEvalCapField = nil
        liveEvalErrorLabel = nil
    }

    private func liveEvalError(_ message: String) {
        liveEvalErrorLabel?.stringValue = message
    }

    @objc private func sendLiveEvalIntent() {
        guard let activeBridge = bridge, activeBridge.isHandshakeComplete,
              !activeBridge.isStopped, !activeBridge.isFenced, !stopLatched, sessionStarted else {
            liveEvalError("Session is not ready or has been stopped; start a fresh session.")
            return
        }
        let raw = (liveEvalCapField?.stringValue ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        guard let cap = Double(raw), cap.isFinite, cap > 0, cap <= 100 else {
            liveEvalError("Spend cap must be a number greater than 0 and at most 100 USD.")
            return
        }
        let intent: [String: Any] = [
            "v": 1,
            "purpose": "live_eval",
            "action": "run",
            "platform": "macos",
            "spend_cap_usd": cap,
        ]
        guard JSONSerialization.isValidJSONObject(intent),
              let encoded = try? JSONSerialization.data(withJSONObject: intent, options: [.sortedKeys]),
              encoded.count <= SessionController.maxIntentBytes else {
            liveEvalError("Live qualification intent exceeds the private control frame limit.")
            return
        }
        do {
            try activeBridge.sendTrustedIntent(intent)
        } catch {
            liveEvalError("Could not send live qualification intent to the verified worker.")
            return
        }
        cancelLiveEvalPrompt()
        operationText = "Live qualification request sent"
        statusText = "Waiting for host approvals / live qualification result"
        updateMenuPresentation()
    }

    @objc private func storeCredentialMenuClicked() {
        sessionController.presentCredentialDialog()
    }

    @objc private func deleteCredentialMenuClicked() {
        sessionController.deleteCredential()
    }

    @objc private func reviewMenuClicked() {
        showReviewWindow()
    }

    private func showReviewWindow() {
        refreshIdlePermissionStatus()
        refreshFrontmostApp()
        if let existing = reviewWindow {
            existing.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
            return
        }
        let panel = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 480, height: 260),
            styleMask: [.titled, .closable],
            backing: .buffered,
            defer: false
        )
        panel.title = "DeskAgent · Review"
        panel.center()
        panel.isReleasedWhenClosed = false
        let stack = NSStackView()
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 10
        stack.translatesAutoresizingMaskIntoConstraints = false
        let lines = sessionController.reviewLines(
            approvalActive: approvalController.isActive,
            currentApp: currentFrontmostApp
        )
        for line in lines {
            let label = NSTextField(labelWithString: line)
            label.maximumNumberOfLines = 2
            label.lineBreakMode = .byTruncatingTail
            stack.addArrangedSubview(label)
        }
        let close = NSButton(title: "Close", target: self, action: #selector(closeReviewWindow))
        close.keyEquivalent = ""
        stack.addArrangedSubview(close)
        let content = NSView(frame: panel.contentView?.bounds ?? .zero)
        content.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 18),
            stack.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -18),
            stack.topAnchor.constraint(equalTo: content.topAnchor, constant: 18),
        ])
        panel.contentView = content
        reviewWindow = panel
        NSApp.activate(ignoringOtherApps: true)
        panel.makeKeyAndOrderFront(nil)
    }

    @objc private func closeReviewWindow() {
        reviewWindow?.orderOut(nil)
        reviewWindow?.close()
        reviewWindow = nil
    }

    @objc private func setupMenuClicked() {
        permissions.beginExplicitSetup()
        defer { permissions.endExplicitSetup() }
        let verification = permissions.recheckCuaIdentity()
        var lines = permissions.setupExplanations()
        lines.append("CuaDriver verification: \(verification.detail)")
        if verification.signatureValid && verification.releaseIdentity {
            _ = permissions.accessibilityTrusted(prompt: true)
            _ = try? permissions.requestScreenRecordingDuringSetup()
            if let doctor = try? permissions.runCuaDoctorDuringSetup(configuration: verification) {
                lines.append("cua-driver doctor exit code: \(doctor.0)")
            } else {
                lines.append("cua-driver doctor could not run.")
            }
            if let grant = try? permissions.offerCuaPermissionsGrantDuringSetup(configuration: verification) {
                lines.append("cua-driver permissions grant exit code: \(grant.0)")
            } else {
                lines.append("cua-driver permissions grant could not run.")
            }
            _ = try? permissions.requestInputMonitoringDuringSetup()
            lines.append("System Settings will require you to enable Accessibility and Screen & System Audio Recording for CuaDriver yourself. After changes, fully quit and relaunch DeskAgent, then use Verify Setup After Relaunch.")
        } else {
            lines.append("CuaDriver.app is missing, unsigned or has an unexpected identity. Install the pinned official arm64 release into /Applications/CuaDriver.app; DeskAgent will not start an unverified driver.")
        }
        showSetupText(title: "DeskAgent · Explicit Setup", text: lines.joined(separator: "\n\n"))
    }

    @objc private func verifySetupMenuClicked() {
        var lines: [String] = []
        let verification = permissions.recheckCuaIdentity()
        let caps = buildCapabilitiesReport()
        let checks = caps["checks"] as? [String: Bool] ?? [:]
        for key in checks.keys.sorted() {
            lines.append("\(key): \((checks[key] ?? false) ? "ready" : "blocked")")
        }
        lines.append("CuaDriver: \(verification.detail)")
        let window = windowProbe.frontWindowPayload()
        let matches = window["matches"] as? [[String: Any]] ?? []
        let session = windowProbe.sessionPayload()["session"] as? [String: Any] ?? [:]
        if matches.count == 1, (session["unlocked"] as? Bool ?? false), !(window["protected_surface"] as? Bool ?? false) {
            lines.append("Host AX/CG foreground window read (WindowProbe, NOT Cua get_window_state): verified 1 unique window frame.")
        } else {
            lines.append("Host AX/CG foreground window read (WindowProbe, NOT Cua get_window_state): blocked (no unique, unlocked, non-protected foreground window).")
        }
        lines.append("Cua get_window_state verification: \(cuaWindowStateStatus) (an AX/CG read never substitutes for the CuaDriver window-state read).")
        if let active = bridge, active.isHandshakeComplete {
            lines.append("Requested Cua get_window_state verification from the bundled worker; status updates on completion.")
            active.sendTask(["action": "verify_cua_window_state"]) { _ in }
        }
        lines.append("Accessibility permission is checked only for DeskAgent itself; grants are never inferred for another process.")
        showSetupText(title: "DeskAgent · Setup Verification", text: lines.joined(separator: "\n"))
    }

    private func showSetupText(title: String, text: String) {
        if let existing = setupWindow {
            existing.orderOut(nil)
            existing.close()
            setupWindow = nil
        }
        let panel = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 620, height: 420),
            styleMask: [.titled, .closable],
            backing: .buffered,
            defer: false
        )
        panel.title = title
        panel.center()
        panel.isReleasedWhenClosed = false
        let scroll = NSScrollView(frame: NSRect(x: 16, y: 58, width: 588, height: 346))
        scroll.hasVerticalScroller = true
        scroll.borderType = .bezelBorder
        let textView = NSTextView(frame: scroll.bounds)
        textView.isEditable = false
        textView.string = text
        textView.font = NSFont.systemFont(ofSize: 12)
        textView.textContainerInset = NSSize(width: 8, height: 8)
        scroll.documentView = textView
        let content = NSView(frame: NSRect(x: 0, y: 0, width: 620, height: 420))
        content.addSubview(scroll)
        let close = NSButton(title: "Close", target: self, action: #selector(closeSetupWindow))
        close.keyEquivalent = ""
        close.frame = NSRect(x: 526, y: 14, width: 78, height: 30)
        content.addSubview(close)
        panel.contentView = content
        setupWindow = panel
        NSApp.activate(ignoringOtherApps: true)
        panel.makeKeyAndOrderFront(nil)
    }

    @objc private func closeSetupWindow() {
        setupWindow?.orderOut(nil)
        setupWindow?.close()
        setupWindow = nil
    }

    private func refreshUpdateMenu() {
        let dir = UpdaterMenu.defaultDirectory()
        let view = UpdaterMenu.presentation(status: UpdaterMenu.loadStatus(from: dir))
        readyUpdateRevision = view.readyRevision
        updateSeparatorMenuItem?.isHidden = !view.isVisible
        if let title = view.actionTitle {
            updateActionMenuItem?.title = title
            updateActionMenuItem?.isEnabled = view.actionEnabled
            updateActionMenuItem?.isHidden = !view.isVisible
        } else {
            updateActionMenuItem?.isEnabled = false
            updateActionMenuItem?.isHidden = true
        }
        if let buildTitle = view.buildTitle, view.isVisible {
            updateBuildMenuItem?.title = buildTitle
            updateBuildMenuItem?.isHidden = false
        } else {
            updateBuildMenuItem?.isHidden = true
        }
    }

    @objc private func installUpdateMenuClicked() {
        guard let revision = readyUpdateRevision else { return }
        let dir = UpdaterMenu.defaultDirectory()
        if UpdaterMenu.requestInstallNow(in: dir, revision: revision) {
            readyUpdateRevision = nil
            updateActionMenuItem?.title = "Installing update…"
            updateActionMenuItem?.isEnabled = false
        }
    }

    @objc private func quitMenuClicked() {
        NSApp.terminate(nil)
    }

    // MARK: - Worker bridge requests

    func handleWorkerMessage(_ message: BridgeMessage) {
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            if message.kind == "event" {
                let eventType = message.body["type"] as? String ?? ""
                if eventType == "cua_window_state" {
                    let ok = message.body["ok"] as? Bool ?? false
                    let snapshot = message.body["snapshot_id"] as? String ?? ""
                    self.cuaWindowStateStatus = ok && !snapshot.isEmpty
                        ? "verified snapshot \(snapshot.prefix(48))"
                        : "blocked (\(message.body["error"] as? String ?? "unavailable"))"
                } else if eventType == BrowserTargetBoundsStore.eventTypeBounds {
                    _ = self.browserTargetBounds.ingest(message.body)
                    return
                } else if eventType == BrowserTargetBoundsStore.eventTypeWorkerStarted {
                    _ = self.browserTargetBounds.handleStartedEvent(message.body)
                    return
                } else if eventType == BrowserTargetBoundsStore.eventTypeWorkerEnded {
                    _ = self.browserTargetBounds.handleEndedEvent(message.body)
                    return
                } else if eventType == "approval_cancel" {
                    self.invalidateApprovals(reason: "approval_cancel")
                    self.sessionController.handleEvent(message.body)
                    self.updateMenuPresentation()
                    return
                } else if eventType == "live_eval_result" {
                    let ok = (message.body["ok"] as? Bool) ?? false
                    let status = SessionController.sanitize(
                        message.body["status"] as? String ?? "BLOCKED",
                        maxLength: 64
                    )
                    let reason = SessionController.sanitize(
                        message.body["reason"] as? String ?? "",
                        maxLength: 140
                    )
                    let suffix = reason == "—" ? "" : " (\(reason))"
                    self.operationText = ok ? "Live qualification: \(status)" : "Live qualification blocked"
                    self.statusText = ok
                        ? "Live qualification \(status)\(suffix)"
                        : "Live qualification blocked: \(reason)"
                    self.updateMenuPresentation()
                    return
                } else {
                    self.sessionController.handleEvent(message.body)
                }
                if eventType != "session_status" && eventType != "run_complete" {
                    if let operation = message.body["active_operation"] as? String, !operation.isEmpty {
                        self.operationText = String(operation.prefix(120))
                    }
                    if let status = message.body["status"] as? String, !status.isEmpty {
                        self.statusText = String(status.prefix(120))
                    }
                }
                self.updateMenuPresentation()
            } else if message.kind == "stopped" {
                let reason = message.body["reason"] as? String ?? "stopped"
                self.sessionEnded(reason: reason)
            }
        }
    }

    private func handleWorkerRequest(_ message: BridgeMessage, reply: @escaping ([String: Any]) -> Void) {
        switch message.kind {
        case "status":
            handleStatusRequest(message.body, reply: reply)
        case "front_window":
            let action = message.body["action"] as? String ?? "current"
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                if action == "list" {
                    reply(self.windowProbe.listWindowsPayload())
                } else {
                    reply(self.windowProbe.frontWindowPayload())
                }
            }
        case "approve":
            DispatchQueue.main.async { [weak self] in
                guard let self else {
                    reply(["ok": false, "error": "host_unavailable"])
                    return
                }
                if self.promptAgent.coordinator.isSingleWorker {
                    self.approvalController.present(prompt: message.body, reply: reply)
                    return
                }
                guard let fields = ApprovalController.validatedCardFields(from: message.body) else {
                    reply(["ok": false, "error": "invalid_approval_prompt"])
                    return
                }
                var replied = false
                let replyOnce: ([String: Any]) -> Void = { payload in
                    guard !replied else { return }
                    replied = true
                    reply(payload)
                }
                let accepted = self.promptAgent.coordinator.enqueueGuardedApproval(
                    id: fields.id,
                    target: fields.target,
                    recipient: fields.recipient,
                    preview: fields.preview,
                    onShow: { [weak self] in
                        // The card before this one may still be closing its sheet.
                        DispatchQueue.main.async { [weak self] in
                            guard let self else {
                                replyOnce(["ok": false, "error": "host_unavailable"])
                                return
                            }
                            let queue = self.promptAgent.coordinator.approvalQueue
                            guard queue?.activeCard?.id == fields.id else { return }
                            if !self.approvalController.isActive {
                                self.activeGuardedCardID = fields.id
                                self.approvalController.present(prompt: message.body, reply: replyOnce)
                                if self.approvalController.isActive { return }
                                self.activeGuardedCardID = nil
                            }
                            queue?.cancelCard(id: fields.id, reason: .invalidBinding)
                        }
                    },
                    onCancel: { [weak self] reason in
                        if let self, self.activeGuardedCardID == fields.id {
                            // Never leave a sheet on screen that can no longer be answered.
                            self.activeGuardedCardID = nil
                            self.approvalController.invalidate(reason: reason.rawValue)
                        }
                        replyOnce(["ok": false, "error": "approval_cancelled", "reason": reason.rawValue])
                    }
                )
                if !accepted {
                    replyOnce(["ok": false, "error": "approval_already_active"])
                }
            }
        case "task":
            DispatchQueue.main.async { [weak self] in
                if let operation = message.body["operation"] as? String, !operation.isEmpty {
                    self?.sessionController.noteOperation(String(operation.prefix(120)))
                }
                self?.updateMenuPresentation()
            }
            reply(["ok": true, "accepted": true])
        case "cancel", "shutdown":
            reply(["ok": true, "received": true])
            DispatchQueue.main.async { [weak self] in
                self?.signalStopImmediately(reason: message.kind)
            }
        default:
            reply(["ok": false, "error": "unsupported_request"])
        }
    }

    private func handleStatusRequest(_ body: [String: Any], reply: @escaping ([String: Any]) -> Void) {
        let action = body["action"] as? String ?? ""
        switch action {
        case "capabilities":
            reply(buildCapabilitiesReport())
        case "session":
            reply(windowProbe.sessionPayload())
        case "displays":
            reply(windowProbe.displaysPayload())
        case "focused_control":
            let pid = (body["pid"] as? NSNumber)?.int32Value ?? 0
            var bounds: CGRect? = nil
            if let raw = body["bounds"] as? [String: Any],
               let x = (raw["x"] as? NSNumber)?.doubleValue,
               let y = (raw["y"] as? NSNumber)?.doubleValue,
               let width = (raw["width"] as? NSNumber)?.doubleValue,
               let height = (raw["height"] as? NSNumber)?.doubleValue {
                bounds = CGRect(x: x, y: y, width: width, height: height)
            }
            DispatchQueue.main.async { [weak self] in
                guard let self else {
                    reply(["ok": false, "error": "host_unavailable"])
                    return
                }
                if pid > 0 { self.controlledPIDs.insert(pid) }
                reply(self.windowProbe.focusedControlPayload(pid: pid, bounds: bounds))
            }
        case "workspace":
            let path = body["path"] as? String ?? ""
            if let report = WorkspaceCapabilities.inspect(path: path) {
                reply(["ok": true, "volume": report.dictionary])
            } else {
                reply(["ok": false, "error": "workspace_unavailable"])
            }
        case "watch_start":
            do {
                inputWatch.setVerifiedAgentPIDs(permissions.verifiedCuaProcessIdentities())
                try inputWatch.start()
                let session = windowProbe.sessionPayload()["session"] as? [String: Any] ?? [:]
                reply(["ok": true, "input_tap": inputWatch.heartbeatSnapshot(sessionUnlocked: session["unlocked"] as? Bool ?? false)])
            } catch {
                reply(["ok": false, "error": "tap_unavailable"])
            }
        case "watch_stop":
            inputWatch.stop()
            reply(["ok": true])
        case "watch_health":
            let session = windowProbe.sessionPayload()["session"] as? [String: Any] ?? [:]
            reply(["ok": true, "input_tap": inputWatch.heartbeatSnapshot(sessionUnlocked: session["unlocked"] as? Bool ?? false)])
        case "permissions":
            guard permissions.isExplicitSetupActive else {
                reply(["ok": false, "error": "setup_required"])
                return
            }
            let permission = body["permission"] as? String ?? ""
            var granted = false
            switch permission {
            case "accessibility":
                granted = permissions.accessibilityTrusted(prompt: true)
            case "screen_recording":
                granted = (try? permissions.requestScreenRecordingDuringSetup()) ?? false
            case "input_monitoring":
                granted = (try? permissions.requestInputMonitoringDuringSetup()) ?? false
            default:
                reply(["ok": false, "error": "unknown_permission"])
                return
            }
            reply(["ok": true, "permission": permission, "granted": granted,
                   "explanation": permissions.explanation(for: permission)])
        case "request_credential":
            let keyId = body["key_id"] as? String ?? ""
            guard !keyId.isEmpty, keyId.count <= 128, let active = bridge else {
                reply(["ok": false, "error": "invalid_credential_request"])
                return
            }
            do {
                try keyStore.releaseCredential(keyId: keyId, bridge: active)
                reply(["ok": true, "released": true])
            } catch {
                reply(["ok": false, "error": "credential_unavailable"])
            }
        case "cua_setup":
            guard permissions.isExplicitSetupActive else {
                reply(["ok": false, "error": "setup_required"])
                return
            }
            let verification = permissions.recheckCuaIdentity()
            let step = body["step"] as? String ?? "doctor"
            var result: (Int32, String) = (127, "")
            if step == "permissions_grant" {
                result = (try? permissions.offerCuaPermissionsGrantDuringSetup(configuration: verification)) ?? (127, "")
            } else {
                result = (try? permissions.runCuaDoctorDuringSetup(configuration: verification)) ?? (127, "")
            }
            reply(["ok": result.0 == 0, "exit_code": Int(result.0), "explanation": permissions.setupExplanations()])
        case "fixture_anchor":
            let verified = body["verified"] as? Bool ?? false
            reply(["ok": verified, "verified": verified])
        default:
            reply(["ok": false, "error": "unsupported_action"])
        }
    }

    private func buildCapabilitiesReport() -> [String: Any] {
        let session = windowProbe.sessionPayload()["session"] as? [String: Any] ?? [:]
        let perms = permissions.permissionReportSnapshot()
        let displays = windowProbe.displaysPayload()["displays"] ?? []
        let verification = permissions.lastCuaVerification ?? permissions.recheckCuaIdentity()
        let unlocked = session["unlocked"] as? Bool ?? false
        let input = inputWatch.heartbeatSnapshot(sessionUnlocked: unlocked)
        let version = ProcessInfo.processInfo.operatingSystemVersion
        var systemInfo = utsname()
        uname(&systemInfo)
        let machine = withUnsafeBytes(of: &systemInfo.machine) { raw -> String in
            let bytes = raw.bindMemory(to: CChar.self)
            guard let base = bytes.baseAddress else { return "unknown" }
            return String(cString: base)
        }
        var cua = verification.dictionary
        cua["app_present"] = FileManager.default.fileExists(atPath: CuaPin.appPath)
        let displayCount = (displays as? [[String: Any]])?.count ?? 0
        var report: [String: Any] = [
            "ok": true,
            "platform": "macos",
            "os_version": "\(version.majorVersion).\(version.minorVersion).\(version.patchVersion)",
            "os_major": version.majorVersion,
            "os_minor": version.minorVersion,
            "arch": machine,
            "hardware": hardwareModel(),
            "window_server": displayCount > 0 && !(session.isEmpty),
            "permissions": perms,
            "session": session,
            "input_tap": input,
            "cua": cua,
            "displays": displays,
        ]
        var checks: [String: Bool] = [
            "os_version": version.majorVersion >= 14,
            "arch_arm64": machine == "arm64",
            "window_server": report["window_server"] as? Bool ?? false,
            "session_unlocked": unlocked,
            "accessibility_trusted": perms["accessibility_trusted"] as? Bool ?? false,
            "screen_recording": perms["screen_recording"] as? Bool ?? false,
            "listen_access": perms["listen_access"] as? Bool ?? false,
            "input_tap": input["healthy"] as? Bool ?? false,
        ]
        report["checks"] = checks
        // Explicit lane status: a denied desktop permission never blocks the
        // managed Chromium browser or workspace/tool lanes.
        report["lanes"] = [
            "desktop": ["status": checks.values.allSatisfy { $0 } ? "available" : "blocked"],
            "browser": ["status": "available", "note": "independent of desktop permissions"],
            "tools": ["status": "available", "note": "workspace/file lane remains independent"],
        ]
        return report
    }

    private func hardwareModel() -> String {
        var size = 0
        sysctlbyname("hw.model", nil, &size, nil, 0)
        guard size > 0 else { return "unknown" }
        var buffer = [CChar](repeating: 0, count: size)
        if sysctlbyname("hw.model", &buffer, &size, nil, 0) == 0 {
            return String(cString: buffer)
        }
        return "unknown"
    }
}

/// The rendezvous name is random per launch and published only inside the
/// private support directory. The port accepts untrusted proposals, never
/// approvals. All replies are fixed labels, never window or document data.
enum ProposalPort {
    static func endpoint() throws -> URL {
        try ApplicationSupportDirectory.ensure().appendingPathComponent("proposal-port")
    }

    static func request() -> String {
        let data = FileHandle.standardInput.readData(ofLength: 8193)
        guard !data.isEmpty, data.count <= 8192,
              let name = try? String(contentsOf: endpoint(), encoding: .utf8),
              UUID(uuidString: name) != nil,
              let remote = CFMessagePortCreateRemote(nil, name as CFString)
        else { return "offline" }
        var reply: Unmanaged<CFData>?
        let rc = CFMessagePortSendRequest(remote, 1, data as CFData, 1, 3,
                                          CFRunLoopMode.defaultMode.rawValue, &reply)
        guard rc == kCFMessagePortSuccess, let bytes = reply?.takeRetainedValue()
        else { return "offline" }
        return String(data: bytes as Data, encoding: .utf8) ?? "unknown"
    }

    static func listen() -> CFMessagePort? {
        let name = UUID().uuidString
        guard let port = CFMessagePortCreateLocal(nil, name as CFString, { _, _, data, _ in
            guard let data, CFDataGetLength(data) <= 8192,
                  let host = NSApp.delegate as? AppDelegate else { return nil }
            let state = host.handleProposal(data as Data)
            return Unmanaged.passRetained(Data(state.utf8) as CFData)
        }, nil, nil), let source = CFMessagePortCreateRunLoopSource(nil, port, 0)
        else { return nil }
        do {
            try name.write(to: endpoint(), atomically: true, encoding: .utf8)
        } catch { return nil }
        CFRunLoopAddSource(CFRunLoopGetMain(), source, .defaultMode)
        return port
    }
}

/// `DeskAgent --ask "open Notes"` runs one prompt in Terminal through the same
/// engine as the prompt bar.
enum PromptCommand {
    static func run(_ prompt: String) -> Never {
        guard !prompt.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            print("Usage: DeskAgent --ask \"what you want done\"")
            Darwin.exit(2)
        }
        let agent = PromptAgent(origin: .command)
        let started = Date()
        func line(_ text: String) {
            print(String(format: "%5.1fs  %@", Date().timeIntervalSince(started), text))
            fflush(stdout)
        }
        agent.onStep = { line($0) }
        agent.onPhaseChanged = { phase in
            guard phase != .running else { return }
            line(agent.message)
            agent.shutdown()
            Darwin.exit(phase == .done ? 0 : 5)
        }
        if Self.screenIsLocked() {
            line("The Mac is locked. Unlock it, then try again.")
            Darwin.exit(5)
        }
        let stopForLock = {
            if agent.phase == .running {
                agent.coordinator.stopAll(reason: "Stopped because the Mac locked.")
            } else {
                line("Stopped because the Mac locked.")
                agent.coordinator.shutdown()
                Darwin.exit(5)
            }
        }
        let workspace = NSWorkspace.shared.notificationCenter
        let distributed = DistributedNotificationCenter.default()
        var lockObservers: [NSObjectProtocol] = []
        lockObservers.append(workspace.addObserver(
            forName: NSWorkspace.sessionDidResignActiveNotification, object: nil, queue: .main
        ) { _ in stopForLock() })
        for name in ["com.apple.screenIsLocked", "com.apple.screensaver.didstart"] {
            lockObservers.append(distributed.addObserver(
                forName: Notification.Name(name), object: nil, queue: .main
            ) { _ in stopForLock() })
        }
        agent.prepare {
            if agent.hasAccess == false {
                line("Open DeskAgent and choose Turn On Access first.")
                Darwin.exit(3)
            }
            if Self.screenIsLocked() {
                line("The Mac is locked. Unlock it, then try again.")
                agent.shutdown()
                Darwin.exit(5)
            }
            agent.run(prompt)
        }
        // A real main run loop (not dispatchMain) keeps AppKit's frontmost-app
        // and activation state current for the front-window gate.
        withExtendedLifetime(lockObservers) {
            RunLoop.main.run()
        }
        Darwin.exit(0)
    }

    static func screenIsLocked() -> Bool {
        let session = CGSessionCopyCurrentDictionary() as? [String: Any]
        return (session?["CGSSessionScreenIsLocked"] as? Bool) == true
    }
}

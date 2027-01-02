import AppKit
import Carbon.HIToolbox
import Combine
import SwiftUI

/// The small side panel: 264 points wide at the screen edge. It floats over
/// normal and full-screen windows, never activates DeskAgent, never keeps the
/// keyboard while the agent works, and gets out of the mouse's way while an
/// action could land on it.
final class PromptBar: NSObject, NSWindowDelegate, PanelKeyboardState, PanelMouseShield {
    let agent: PromptAgent
    let voice: PanelVoice
    let ui = PanelUI()
    /// Only created when `!agent.coordinator.isSingleWorker`.
    private let controlsUI: TaskControlsUI?
    private var controlsTimer: Timer?
    private var wasAsking = false
    private let panel: SidePanelWindow
    private var liveSpeechListener: UUID?
    private var speechHoldListener: UUID?
    private lazy var speechHold = SpeechTranscriptHold(clock: clock)
    private var speechHoldWorkItem: DispatchWorkItem?
    private var unfoldedBySpeech = false
    private var draggedCollapsedOrigin: CGPoint?
    private var keyMonitor: Any?
    private var lastPanelKeyAt: TimeInterval?
    private let clock: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }
    private var cancellables = Set<AnyCancellable>()
    private var timer: Timer?
    private var doneTimer: DispatchWorkItem?
    private var hasPositioned = false
    private var dragOverride = false
    private var lastAutoMoveAt: TimeInterval?
    private var expandedHeight: CGFloat = PanelMetrics.collapsedSize.height
    private var hoverExpanded = false
    private var isApplyingPlacement = false
    private var clickGuard = PanelGrowthClickGuard()
    /// The work window captured when the panel was opened or during a run; idle
    /// placement never follows whatever app happens to be in front.
    private var placementTarget: CGRect?

    init(agent: PromptAgent, speech: SpeechSource? = nil) {
        self.agent = agent
        let initial: SpeechSource
        if let speech {
            initial = speech
        } else {
            let mode = CloudSpeechSettings.mode()
            initial = SpeechModeFactory.make(
                mode: mode,
                onDeviceFactory: { SpeechInput.make() },
                // Upgraded immediately by AppDelegate.configureSpeechMode() with KeyStore + Ledger.
                cloudFactory: { TypedOnlySpeechSource() }
            )
        }
        self.voice = PanelVoice(speechSource: initial)
        let singleWorker = agent.coordinator.isSingleWorker
        self.controlsUI = singleWorker ? nil : TaskControlsUI()
        panel = SidePanelWindow(
            contentRect: NSRect(x: 0, y: 0, width: PanelMetrics.width,
                                height: PanelMetrics.collapsedSize.height),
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

        let actions = PanelActions(
            toggleListening: { [weak self] in self?.toggleListening() },
            stop: { [weak self] in self?.agent.coordinator.stopAll() },
            resume: { [weak self] in self?.resume() },
            approveForegroundOnce: { [weak self] in _ = self?.agent.approveForegroundOnce() },
            stayPaused: { [weak self] in self?.agent.stayPaused() },
            submit: { [weak self] in self?.submit($0) },
            toggleSteps: { [weak self] in self?.ui.showSteps.toggle() },
            requestAccess: { [weak self] in self?.agent.requestAccess() },
            openDrawAccessSettings: { [weak self] in self?.agent.openDrawAccessSettings() },
            focusInput: { [weak self] in self?.requestInput() },
            sizeChanged: { [weak self] in self?.contentSizeChanged($0) })
        let controlsActions: TaskControlsActions
        if singleWorker {
            controlsActions = .noop
        } else {
            controlsActions = TaskControlsActions(
                stopAll: { [weak self] in
                    guard let self else { return }
                    self.agent.coordinator.logTaskControl(code: "stop_all", reason: "typed", on: self.agent)
                    self.agent.coordinator.stopAll()
                },
                pauseTask: { [weak self] slot in
                    self?.agent.coordinator.pauseTask(in: slot)
                },
                resumeTask: { [weak self] slot in
                    self?.agent.coordinator.resumeTask(in: slot)
                },
                stopTask: { [weak self] slot in
                    guard let self else { return }
                    let code = slot == .a ? "stop_task_a" : "stop_task_b"
                    self.agent.coordinator.logTaskControl(code: code, reason: "typed", on: self.agent)
                    self.agent.coordinator.stopTask(in: slot)
                },
                approveCard: { [weak self] cardID, source in
                    guard let self,
                          let card = self.agent.coordinator.approvalQueue?.activeCard,
                          card.id == cardID,
                          card.kind == .foregroundOnce,
                          let worker = self.agent.coordinator.activeWorkers().first(where: { $0.workerID == card.binding.workerID }) else {
                        return
                    }
                    _ = worker.approveForegroundOnce(cardID: cardID, source: source)
                },
                declineCard: { [weak self] cardID in
                    guard let self,
                          let card = self.agent.coordinator.approvalQueue?.activeCard,
                          card.id == cardID,
                          card.kind == .foregroundOnce,
                          let worker = self.agent.coordinator.activeWorkers().first(where: { $0.workerID == card.binding.workerID }) else {
                        return
                    }
                    worker.stayPaused(cardID: cardID)
                },
                answerQuestion: { [weak self] questionID, slot in
                    _ = self?.agent.coordinator.answerRouteQuestion(questionID: questionID, slot: slot)
                },
                dismissQuestion: { [weak self] in
                    self?.agent.coordinator.dismissRouteQuestion(reason: "escape")
                }
            )
        }
        let root = PanelRootView(
            agent: agent,
            voice: voice,
            ui: ui,
            actions: actions,
            controlsUI: controlsUI,
            controlsActions: controlsActions,
            controlsClock: { [weak agent] in
                agent?.coordinator.clock() ?? ProcessInfo.processInfo.systemUptime
            }
        )
        panel.contentView = NSHostingView(rootView: root)

        if !singleWorker {
            agent.coordinator.onTaskControlsChanged = { [weak self] in
                self?.refreshControlsUI()
            }
            refreshControlsUI()
        }

        // Ticket 07: PanelVoice (ticket 06) owns recognition; the live driver owns submission.
        agent.coordinator.setFocusedWorker(agent)
        agent.liveRequestDriver.onFinishedSpeech = { [weak voice] end in voice?.beginNextTranscript(after: end) }
        liveSpeechListener = voice.addEventListener { [weak agent] event in
            agent?.liveRequestDriver.receive(event)
        }
        speechHoldListener = voice.addEventListener { [weak self] event in
            self?.speechEventReceived(event)
        }
        agent.panelKeyboard = self
        agent.panelShield = self
        ui.reduceMotion = NSWorkspace.shared.accessibilityDisplayShouldReduceMotion

        keyMonitor = NSEvent.addLocalMonitorForEvents(matching: [.keyDown]) { [weak self] event in
            if let self, event.window === self.panel {
                self.lastPanelKeyAt = self.clock()
                self.agent.ownerStartedTyping()
            }
            return event
        }

        agent.$phase
            .receive(on: RunLoop.main)
            .sink { [weak self] phase in self?.phaseChanged(phase) }
            .store(in: &cancellables)

        NotificationCenter.default.publisher(for: NSApplication.didChangeScreenParametersNotification)
            .receive(on: RunLoop.main)
            .sink { [weak self] _ in self?.screensChanged() }
            .store(in: &cancellables)
    }

    deinit {
        timer?.invalidate()
        controlsTimer?.invalidate()
        doneTimer?.cancel()
        speechHoldWorkItem?.cancel()
        if let speechHoldListener { voice.removeEventListener(speechHoldListener) }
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
        ui.panelIsKey = panel.isKeyWindow
        ui.ownerExpanded = false
    }

    // MARK: - PanelMouseShield

    var panelFrameInScreenPoints: CGRect {
        ScreenSpace.topLeft(fromAppKit: panel.frame, primaryHeight: primaryHeight())
    }

    var isPanelVisible: Bool { panel.isVisible }

    func setIgnoresMouseEvents(_ ignores: Bool) {
        panel.ignoresMouseEvents = clickGuard.setIgnoresMouse(ignores)
    }

    func setPointerActionActive(_ active: Bool) {
        panel.ignoresMouseEvents = clickGuard.setPointerActionActive(active)
    }

    // MARK: - Show, hide, focus

    var isVisible: Bool { panel.isVisible }

    var windowID: Int? {
        let number = panel.windowNumber
        return number > 0 ? number : nil
    }

    #if DESKAGENT_DEV_HARNESS
    // No access probe, prewarm or agent run in the isolated speech check.
    func showForSpeechCheck() {
        // Ticket 07 connects submission during init. The diagnostic records no
        // requests, even if the room contains recognizable speech.
        if let liveSpeechListener { voice.removeEventListener(liveSpeechListener) }
        liveSpeechListener = nil
        agent.liveRequestDriver.onFinishedSpeech = nil
        ui.ownerExpanded = true
        ui.inputOpen = true
        panel.makeKeyAndOrderFront(nil)
        ui.panelIsKey = panel.isKeyWindow
        positionInitialIfNeeded()
        requestInput()
    }
    func typeForSpeechCheck(_ value: String) -> Bool {
        guard let field = panel.firstResponder as? NSTextView else { return false }
        field.insertText(value, replacementRange: NSRange(location: NSNotFound, length: 0))
        return field.string == value
    }
    #endif

    func toggleSpeech() {
        if voice.isActive { voice.stopListening() }
        else { show(); if voice.isAvailable { voice.startListening() } }
    }

    func toggle() {
        if panel.isVisible && panel.isKeyWindow && agent.phase != .running {
            hide()
        } else {
            show()
        }
    }

    /// Opening the panel always expands it with a focused field (unless access is
    /// missing) and places it once on the display holding the work. It stays expanded
    /// while it has the keyboard, whatever window is underneath.
    func show() {
        agent.captureScene()
        if !panel.isVisible {
            if agent.hasAccess != true { agent.refreshAccess() }
        }
        placementTarget = currentWorkWindowBounds()
        unfoldedBySpeech = false
        draggedCollapsedOrigin = nil
        ui.ownerExpanded = true
        let accessMissing = agent.hasAccess == false
        if !accessMissing { ui.inputOpen = true }
        panel.makeKeyAndOrderFront(nil)
        ui.panelIsKey = panel.isKeyWindow
        if !hasPositioned {
            positionInitialIfNeeded()
        } else {
            tick()
        }
        if accessMissing {
            focusExistingInput()
        } else {
            requestInput()
        }
        updateTimer()
    }

    func hide() {
        // A hidden panel must never keep an invisible microphone open.
        if voice.isActive { voice.stopListening() }
        speechHold.reset()
        unfoldedBySpeech = false
        draggedCollapsedOrigin = nil
        cancelSpeechHoldTimer()
        panel.orderOut(nil)
        ui.panelIsKey = false
        ui.ownerExpanded = false
        updateTimer()
    }

    /// Focuses the field if one is already on screen (ready state or an open input line).
    private func focusExistingInput() {
        ui.focusTick += 1
    }

    /// Opens/focuses the input line (ready field, step click, message tap, or show).
    private func requestInput() {
        ui.inputOpen = true
        ui.focusTick += 1
    }

    /// "Typing" means keys in the panel during the last 1.5 s. An open field with
    /// unsent text that the owner has walked away from no longer counts as typing.
    private var ownerIsTyping: Bool {
        if let since = secondsSinceLastKey(), since >= 0, since < 1.5 { return true }
        return false
    }

    private func escape() {
        if !agent.coordinator.isSingleWorker {
            let hadQuestion = agent.coordinator.routeQuestionState?.current != nil
            if hadQuestion {
                agent.coordinator.dismissRouteQuestion(reason: "escape")
            }
            if agent.coordinator.hasAnyActiveWorker
                || agent.coordinator.isPlanningSplit
                || agent.coordinator.approvalQueue?.activeCard != nil {
                agent.coordinator.stopAll()
            } else if !hadQuestion {
                hide()
            }
            return
        }
        if agent.phase == .running || agent.coordinator.isPlanningSplit {
            agent.coordinator.stopAll()
        } else {
            hide()
        }
    }

    private func toggleListening() {
        agent.captureScene()
        toggleSpeech()
        // The field keeps its focus and typed draft while speech changes.
    }

    private func resume() {
        agent.resume()
        ui.blurTick += 1
        giveBackKeyboard()
    }

    private func submit(_ text: String) {
        let value = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !value.isEmpty else { return }
        if !agent.coordinator.isSingleWorker {
            var context = ""
            let front = NSWorkspace.shared.frontmostApplication
            if let front, front.processIdentifier != ProcessInfo.processInfo.processIdentifier {
                context = "The owner is currently in \(front.localizedName ?? "an app"), pid \(front.processIdentifier)."
            }
            let decision = agent.coordinator.routeAndDispatch(
                text: value,
                from: agent,
                context: context,
                isSpeech: false
            )
            // Keep the panel open when asking a routing question or displaying a notice.
            if case .ask = decision {
                refreshControlsUI()
                return
            }
            if agent.coordinator.routeNotice != nil {
                refreshControlsUI()
                return
            }
            ui.blurTick += 1
            giveBackKeyboard()
            return
        }
        if agent.phase == .running {
            // Follow-up text joins the running turn.
            agent.add(value)
        } else {
            // The panel never activates DeskAgent, so this is the app the user was in.
            var context = ""
            let front = NSWorkspace.shared.frontmostApplication
            if let front, front.processIdentifier != ProcessInfo.processInfo.processIdentifier {
                context = "The owner is currently in \(front.localizedName ?? "an app"), pid \(front.processIdentifier)."
            }
            agent.run(value, context: context)
        }
        ui.blurTick += 1
        giveBackKeyboard()
    }

    private func refreshControlsUI() {
        guard !agent.coordinator.isSingleWorker, let controlsUI else { return }
        controlsUI.refresh(from: agent.coordinator, clock: { [weak agent] in
            agent?.coordinator.clock() ?? ProcessInfo.processInfo.systemUptime
        })
        revealIfAsking()
        let needsTimer = controlsUI.needsClock
        if needsTimer && controlsTimer == nil {
            let created = Timer(timeInterval: 0.2, repeats: true) { [weak self] _ in
                guard let self else { return }
                self.agent.coordinator.expireControlsIfNeeded()
                self.controlsUI?.refresh(from: self.agent.coordinator, clock: { [weak agent = self.agent] in
                    agent?.coordinator.clock() ?? ProcessInfo.processInfo.systemUptime
                })
                if self.controlsUI?.needsClock != true {
                    self.controlsTimer?.invalidate()
                    self.controlsTimer = nil
                }
            }
            RunLoop.main.add(created, forMode: .common)
            controlsTimer = created
        } else if !needsTimer {
            controlsTimer?.invalidate()
            controlsTimer = nil
        }
    }

    /// A card or question counts down, so it must be on screen. Shows and unfolds
    /// the panel without taking the keyboard.
    private func revealIfAsking() {
        let asking = controlsUI?.isAsking ?? false
        guard asking != wasAsking else { return }
        wasAsking = asking
        if asking && !panel.isVisible { panel.orderFrontRegardless() }
        scheduleTick()
    }

    /// Unfolds a visible panel without taking the keyboard when recognised words arrive,
    /// and schedules a single wake-up at expiry instead of rescheduling on every partial.
    private func speechEventReceived(_ event: SpeechEvent) {
        if case .ended = event {
            let hadHold = speechHold.isActive()
            speechHold.reset()
            cancelSpeechHoldTimer()
            if hadHold || unfoldedBySpeech {
                scheduleTick()
            }
            return
        }
        guard panel.isVisible else { return }
        let becameActive = speechHold.consume(
            event,
            isListening: voice.isListening,
            transcriptHasText: !voice.transcript.isEmpty
        )
        guard speechHold.isActive() else { return }
        if becameActive {
            scheduleTick()
        }
        syncSpeechHoldTimer()
    }

    private func syncSpeechHoldTimer() {
        let delay = SpeechHoldFollowUp.nextCheckDelay(
            holdRemaining: speechHold.remaining(),
            unfoldedBySpeech: unfoldedBySpeech,
            panelVisible: panel.isVisible,
            isCollapsed: ui.isCollapsed,
            ownerExpanded: ui.ownerExpanded,
            asking: controlsUI?.isAsking ?? false,
            dragOverride: dragOverride,
            canFoldWhenDragged: draggedCollapsedOrigin != nil,
            fastTimerRunning: timer != nil
        )
        guard let delay else {
            cancelSpeechHoldTimer()
            return
        }
        if speechHoldWorkItem == nil {
            scheduleSpeechHoldTimer(after: delay)
        }
    }

    private func scheduleSpeechHoldTimer(after delay: TimeInterval) {
        speechHoldWorkItem?.cancel()
        let item = DispatchWorkItem { [weak self] in
            guard let self else { return }
            self.speechHoldWorkItem = nil
            if let remaining = self.speechHold.remaining() {
                self.scheduleSpeechHoldTimer(after: remaining)
            } else {
                self.tick()
                self.updateTimer()
                self.syncSpeechHoldTimer()
            }
        }
        speechHoldWorkItem = item
        DispatchQueue.main.asyncAfter(deadline: .now() + max(0.01, delay), execute: item)
    }

    private func cancelSpeechHoldTimer() {
        speechHoldWorkItem?.cancel()
        speechHoldWorkItem = nil
    }

    /// Gives the keyboard back to the user's app; the panel stays visible and may
    /// collapse again now that it no longer has the keyboard.
    private func giveBackKeyboard() {
        panel.resignKey()
        if panel.isKeyWindow {
            panel.orderOut(nil)
            panel.orderFrontRegardless()
        }
        ui.panelIsKey = panel.isKeyWindow
        ui.ownerExpanded = false
    }

    // MARK: - Fast timer

    /// Fast placement ticks only run during a run or while hover needs them (a
    /// collapsed panel or one expanded by hover). An idle, expanded panel has no timer.
    private func updateTimer() {
        let running = agent.phase == .running
        let hover = ui.isCollapsed || hoverExpanded
        let needed = panel.isVisible && (running || hover)
        if needed {
            if timer == nil {
                let created = Timer(timeInterval: 0.15, repeats: true) { [weak self] _ in self?.tick() }
                RunLoop.main.add(created, forMode: .common)
                timer = created
            }
        } else {
            timer?.invalidate()
            timer = nil
        }
        syncSpeechHoldTimer()
    }

    private func scheduleTick() {
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            self.tick()
            self.updateTimer()
            if self.ownerIsTyping {
                // Re-check once after the key-quiet window so an idle panel that
                // was held open by recent keys still collapses/moves.
                DispatchQueue.main.asyncAfter(deadline: .now() + 1.6) { [weak self] in
                    guard let self else { return }
                    self.tick()
                    self.updateTimer()
                }
            }
        }
    }

    // MARK: - Done shrinks to ready after 8 s

    private func phaseChanged(_ phase: PromptAgent.Phase) {
        doneTimer?.cancel()
        doneTimer = nil
        if phase != .done && phase != .stopped {
            ui.shrinkDone = false
        }
        if phase != .running {
            ui.showSteps = false
        }
        if phase == .running {
            if panel.isKeyWindow {
                // While the agent acts the panel does not hold the keyboard.
                giveBackKeyboard()
                ui.blurTick += 1
            }
            placementTarget = currentWorkWindowBounds()
            tick()
            updateTimer()
        } else {
            updateTimer()
        }
        if phase == .done || phase == .stopped {
            if phase == .done && PanelState.isQuestion(agent.message) {
                ui.shrinkDone = false
                return
            }
            ui.shrinkDone = false
            scheduleDoneShrink(after: 8.0)
        }
    }

    private func scheduleDoneShrink(after delay: TimeInterval) {
        doneTimer?.cancel()
        let item = DispatchWorkItem { [weak self] in self?.shrinkIfIdle() }
        doneTimer = item
        DispatchQueue.main.asyncAfter(deadline: .now() + max(0, delay), execute: item)
    }

    private func shrinkIfIdle() {
        doneTimer = nil
        guard agent.phase == .done || agent.phase == .stopped else { return }
        if agent.phase == .done && PanelState.isQuestion(agent.message) { return }
        if ownerIsTyping {
            scheduleDoneShrink(after: 1.5)
            return
        }
        ui.shrinkDone = true
    }

    // MARK: - Placement

    private func primaryScreen() -> NSScreen? {
        let screens = NSScreen.screens
        return screens.first(where: { $0.frame.origin == .zero }) ?? screens.first
    }

    private func primaryHeight() -> CGFloat {
        primaryScreen()?.frame.height ?? 0
    }

    private func currentDisplays(primaryHeight: CGFloat) -> [PanelDisplay] {
        NSScreen.screens.map { screen in
            PanelDisplay(
                frame: ScreenSpace.topLeft(fromAppKit: screen.frame, primaryHeight: primaryHeight),
                visibleFrame: ScreenSpace.topLeft(fromAppKit: screen.visibleFrame, primaryHeight: primaryHeight),
                scale: screen.backingScaleFactor)
        }
    }

    /// The window holding the work: the front-window gate's active target while
    /// it has one, otherwise the frontmost app's front window. Used only when
    /// opened, at run start and during a run.
    private func currentWorkWindowBounds() -> CGRect? {
        if let bounds = agent.currentTargetWindowBounds() { return bounds }
        guard let front = NSWorkspace.shared.frontmostApplication,
              front.processIdentifier != ProcessInfo.processInfo.processIdentifier else { return nil }
        return FrontWindowInfo.onScreen().first {
            $0.pid == front.processIdentifier && $0.layer == 0 && $0.isOnScreen
                && $0.bounds.width >= 100 && $0.bounds.height >= 80
        }?.bounds
    }

    private func positionInitialIfNeeded() {
        tick()
        guard !hasPositioned, let primary = primaryScreen() else { return }
        let height = primary.frame.height
        let displays = currentDisplays(primaryHeight: height)
        guard let first = displays.first else { return }
        let frame = PanelPlacement.frame(
            side: .right, size: CGSize(width: PanelMetrics.width, height: expandedHeight), display: first)
        apply(topLeftFrame: frame, collapsed: false)
    }

    private func tick() {
        if !panel.isVisible && hasPositioned { return }
        // A pointer action is in flight: never reposition the panel until it ends.
        if clickGuard.pointerActionActive { return }
        let screens = NSScreen.screens
        guard let primary = primaryScreen() else { return }
        let height = primary.frame.height
        let displays = screens.map { screen in
            PanelDisplay(
                frame: ScreenSpace.topLeft(fromAppKit: screen.frame, primaryHeight: height),
                visibleFrame: ScreenSpace.topLeft(fromAppKit: screen.visibleFrame, primaryHeight: height),
                scale: screen.backingScaleFactor)
        }
        guard !displays.isEmpty else { return }

        let reduce = NSWorkspace.shared.accessibilityDisplayShouldReduceMotion
        if ui.reduceMotion != reduce { ui.reduceMotion = reduce }

        let pointer = ScreenSpace.topLeftPoint(fromAppKit: NSEvent.mouseLocation, primaryHeight: height)
        let currentFrame = ScreenSpace.topLeft(fromAppKit: panel.frame, primaryHeight: height)
        let running = agent.phase == .running
        let target: CGRect?
        if running {
            let live = currentWorkWindowBounds()
            if let live { placementTarget = live }
            target = live ?? placementTarget
        } else {
            target = placementTarget
        }
        let collapsed = ui.isCollapsed
        var hovered = false
        if collapsed {
            hovered = currentFrame.contains(pointer)
        } else if hoverExpanded {
            hovered = currentFrame.contains(pointer)
        }
        let holding = speechHold.isActive()
        let ownerOrAsking = ui.ownerExpanded || (controlsUI?.isAsking ?? false)
        let speechHoldOnly = holding && !ownerOrAsking
        let input = PanelPlacementInput(
            displays: displays,
            targetWindow: target,
            panelSize: CGSize(width: PanelMetrics.width, height: expandedHeight),
            collapsedSize: PanelMetrics.collapsedSize,
            currentFrame: hasPositioned ? currentFrame : nil,
            isCollapsed: collapsed,
            isHovered: hovered,
            isHoverExpanded: hoverExpanded,
            pointer: pointer,
            ownerTyping: ownerIsTyping,
            lastMoveAt: lastAutoMoveAt,
            now: clock(),
            dragOverride: dragOverride,
            holdExpanded: ownerOrAsking || holding,
            speechHoldOnly: speechHoldOnly,
            returnToCollapsedOrigin: dragOverride ? draggedCollapsedOrigin : nil)
        let plan = PanelPlacement.plan(input)
        let collapsedBefore = ui.isCollapsed
        let hoverBefore = hoverExpanded
        if let frame = plan.frame {
            let hoverToggle = (collapsed && hovered && !plan.collapsed)
                || (hoverExpanded && !hovered && plan.collapsed)
            if dragOverride && collapsedBefore && !plan.collapsed && speechHoldOnly && !hovered {
                draggedCollapsedOrigin = currentFrame.origin
            }
            apply(topLeftFrame: frame, collapsed: plan.collapsed)
            hasPositioned = true
            if collapsed && hovered && !plan.collapsed { hoverExpanded = true }
            if plan.collapsed || (hoverExpanded && !hovered && !plan.collapsed) {
                hoverExpanded = false
            }
            if plan.collapsed { draggedCollapsedOrigin = nil }
            if !hoverToggle { lastAutoMoveAt = clock() }
        } else if hoverExpanded && !hovered {
            hoverExpanded = false
        }
        if plan.collapsed || ownerOrAsking || (dragOverride && draggedCollapsedOrigin == nil) {
            draggedCollapsedOrigin = nil
        }
        unfoldedBySpeech = SpeechHoldFollowUp.nextUnfoldedBySpeech(
            current: unfoldedBySpeech,
            planCollapsed: plan.collapsed,
            holding: holding,
            hoverExpanded: hoverExpanded,
            ownerOrAsking: ownerOrAsking,
            dragOverride: dragOverride,
            hasDraggedReturnOrigin: draggedCollapsedOrigin != nil
        )
        if unfoldedBySpeech && !holding && !ui.isCollapsed {
            var probe = input
            probe.isCollapsed = ui.isCollapsed
            probe.ownerTyping = false
            probe.pointer = nil
            probe.lastMoveAt = nil
            probe.isHoverExpanded = false
            if !PanelPlacement.plan(probe).collapsed {
                unfoldedBySpeech = false
            }
        }
        if ui.isCollapsed != collapsedBefore || hoverExpanded != hoverBefore {
            updateTimer()
        }
        syncSpeechHoldTimer()
    }

    private func apply(topLeftFrame frame: CGRect, collapsed: Bool) {
        let appKitFrame = ScreenSpace.appKit(fromTopLeft: frame, primaryHeight: primaryHeight())
        isApplyingPlacement = true
        if ui.isCollapsed != collapsed { ui.isCollapsed = collapsed }
        panel.setFrame(appKitFrame, display: true)
        isApplyingPlacement = false
        panel.invalidateShadow()
    }

    private func contentSizeChanged(_ size: CGSize) {
        guard size.width > 0, size.height > 0 else { return }
        if ui.isCollapsed { return }
        let height = ceil(size.height)
        guard abs(height - expandedHeight) > 0.5 else { return }
        let previousHeight = expandedHeight
        expandedHeight = height
        guard hasPositioned, panel.frame.width > 100 else { return }
        let current = panel.frame
        let newFrame = PanelPlacement.resizedAppKitFrame(
            current: current,
            width: PanelMetrics.width,
            height: height,
            visibleMinY: panel.screen?.visibleFrame.minY)
        // The hosting view may already have resized the window, so compare with the last known height too.
        if clickGuard.contentWillResize(newHeight: height, currentHeight: min(previousHeight, current.height)) {
            panel.ignoresMouseEvents = true
        }
        isApplyingPlacement = true
        panel.setFrame(newFrame, display: true)
        isApplyingPlacement = false
        panel.invalidateShadow()
    }

    private func screensChanged() {
        // A display went away (or changed): rescue the panel if it is off-screen,
        // even when idle or dragged. Otherwise idle placement stays put.
        tick()
        updateTimer()
    }

    // MARK: - NSWindowDelegate

    func windowDidMove(_ notification: Notification) {
        guard !isApplyingPlacement else { return }
        // A move with the mouse button down is the owner dragging the panel:
        // position placement stays out of the way until the app is relaunched.
        if NSEvent.pressedMouseButtons != 0 {
            dragOverride = true
            draggedCollapsedOrigin = nil
        }
    }

    func windowDidBecomeKey(_ notification: Notification) {
        ui.panelIsKey = true
        unfoldedBySpeech = false
        draggedCollapsedOrigin = nil
        if ui.isCollapsed {
            // Clicking the collapsed panel opens it expanded with the field focused.
            ui.ownerExpanded = true
            if agent.hasAccess != false { ui.inputOpen = true }
            tick()
            updateTimer()
            focusExistingInput()
        } else {
            // Clicking the panel while the owner is in another app starts typing a follow-up.
            ui.ownerExpanded = true
            syncSpeechHoldTimer()
            focusExistingInput()
        }
    }

    func windowDidResignKey(_ notification: Notification) {
        ui.panelIsKey = false
        ui.ownerExpanded = false
        scheduleTick()
    }
}

private final class SidePanelWindow: NSPanel {
    var onEscape: (() -> Void)?
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }
    override func cancelOperation(_ sender: Any?) { onEscape?() }

    override func performKeyEquivalent(with event: NSEvent) -> Bool {
        super.performKeyEquivalent(with: event) || EditCommands.perform(event, on: firstResponder)
    }

    override func sendEvent(_ event: NSEvent) {
        // A click on the inactive panel makes it key (without activating DeskAgent),
        // so the owner can click the panel and type a follow-up straight away.
        if event.type == .leftMouseDown && !isKeyWindow {
            makeKey()
        }
        super.sendEvent(event)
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

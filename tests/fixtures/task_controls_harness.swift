import Foundation

// Standalone pure-Swift unit harness for mac/DeskAgent/TaskControls.swift.
// Compiles with Foundation only (zero AppKit, zero PromptAgent).

private var failures: [String] = []
private var passedCount = 0

private func check(_ condition: @autoclosure () -> Bool, _ message: String) {
    if condition() {
        passedCount += 1
    } else {
        failures.append(message)
    }
}

private func runRowModelTests() {
    let idleA = TaskControlsBuilder.buildRow(TaskRowInput(
        slot: .a, targetName: "Notes", isRunning: false, isPaused: false, hasPendingApproval: false
    ))
    check(idleA.state == .idle, "idle row state")
    check(!idleA.hasButtons, "idle row offers no buttons")
    check(idleA.badgeShapeName == "circle", "task A uses circle badge")

    let idleB = TaskControlsBuilder.buildRow(TaskRowInput(
        slot: .b, targetName: "Safari", isRunning: false, isPaused: false, hasPendingApproval: false
    ))
    check(idleB.badgeShapeName == "diamond", "task B uses diamond badge")
    check(!TaskControlsBuilder.shouldShowRows(inputs: [
        TaskRowInput(slot: .a, targetName: "Notes", isRunning: false, isPaused: false, hasPendingApproval: false),
        TaskRowInput(slot: .b, targetName: "Safari", isRunning: false, isPaused: false, hasPendingApproval: false),
    ]), "rows hidden when both idle")
    check(!TaskControlsBuilder.shouldShowStopAll(inputs: [
        TaskRowInput(slot: .a, targetName: "Notes", isRunning: false, isPaused: false, hasPendingApproval: false),
    ], isPlanningSplit: false), "Stop All hidden when nothing runs or plans")
    check(TaskControlsBuilder.shouldShowStopAll(inputs: [], isPlanningSplit: true),
          "Stop All shown while planning split")

    let workingB = TaskControlsBuilder.buildRow(TaskRowInput(
        slot: .b, targetName: "Notes", isRunning: true, isPaused: false, hasPendingApproval: false,
        lastStep: "Opening note"
    ))
    check(workingB.state == .working, "working state")
    check(workingB.showPause && !workingB.showResume && workingB.showStop, "working row buttons")
    check(workingB.stopAccessibilityLabel == "Stop task B, Notes", "stop label names task and target")
    check(workingB.pauseAccessibilityLabel == "Pause task B, Notes", "pause label names task and target")
    check(workingB.activity == "Opening note", "activity uses last step")
    check(workingB.waitReason == nil, "working has no wait reason")

    let waitingA = TaskControlsBuilder.buildRow(TaskRowInput(
        slot: .a, targetName: "Mail", isRunning: true, isPaused: false, hasPendingApproval: false,
        lastStep: "Reading inbox", waitNotice: "Waiting: computer control is restarting."
    ))
    check(waitingA.state == .waiting, "waitNotice puts row in waiting state")
    check(waitingA.waitReason == "Waiting: computer control is restarting.", "wait reason carried through")
    check(waitingA.showPause && !waitingA.showResume && waitingA.showStop, "waiting row buttons")

    let pausedA = TaskControlsBuilder.buildRow(TaskRowInput(
        slot: .a, targetName: "Notes", isRunning: true, isPaused: true, hasPendingApproval: false,
        pauseReason: "Paused: you used Notes."
    ))
    check(pausedA.state == .paused, "paused state")
    check(!pausedA.showPause && pausedA.showResume && pausedA.showStop, "paused row offers Resume and Stop")
    check(pausedA.resumeAccessibilityLabel == "Resume task A, Notes", "resume label names task and target")
    check(pausedA.waitReason == "Paused: you used Notes.", "pause reason preserved")

    let approvalA = TaskControlsBuilder.buildRow(TaskRowInput(
        slot: .a, targetName: "Mail", isRunning: true, isPaused: true, hasPendingApproval: true,
        approvalReason: "Mail needs to come to the front."
    ))
    check(approvalA.state == .waitingForApproval, "approval row state")
    check(!approvalA.showPause && !approvalA.showResume && approvalA.showStop,
          "generic Resume hidden when approval card is open")
    check(approvalA.waitReason == "Mail needs to come to the front.", "approval reason shown")

    let doneRow = TaskControlsBuilder.buildRow(TaskRowInput(
        slot: .a, targetName: "Notes", isRunning: false, isPaused: false, hasPendingApproval: false,
        message: "Saved draft.", terminalState: .done
    ))
    check(doneRow.state == .done && !doneRow.hasButtons, "done row offers no buttons")
    check(doneRow.activity == "Saved draft.", "done row shows message")

    // Single worker registered: rows never shown even if active.
    check(!TaskControlsBuilder.shouldShowRows(inputs: [
        TaskRowInput(slot: .a, targetName: "Notes", isRunning: true, isPaused: false, hasPendingApproval: false),
    ]), "rows hidden when fewer than two workers are registered")

    let twoWithOneActive = [
        TaskRowInput(slot: .b, targetName: "Safari", isRunning: false, isPaused: false, hasPendingApproval: false),
        TaskRowInput(slot: .a, targetName: "Notes", isRunning: true, isPaused: false, hasPendingApproval: false),
    ]
    check(TaskControlsBuilder.shouldShowRows(inputs: twoWithOneActive), "rows shown with 2 workers and 1 active")
    let ordered = TaskControlsBuilder.buildRows(twoWithOneActive)
    check(ordered.map(\.slot) == [.a, .b], "rows ordered A then B")
}

private func runRouterTests() {
    let bothBusy = [
        TaskRouteTarget(slot: .a, targetName: "Notes", isBusy: true),
        TaskRouteTarget(slot: .b, targetName: "Safari", isBusy: true),
    ]
    let onlyABusy = [
        TaskRouteTarget(slot: .a, targetName: "Notes", isBusy: true),
        TaskRouteTarget(slot: .b, targetName: "Safari", isBusy: false),
    ]
    let sharedTarget = [
        TaskRouteTarget(slot: .a, targetName: "Safari", isBusy: true),
        TaskRouteTarget(slot: .b, targetName: "Safari", isBusy: true),
    ]
    let nestedNames = [
        TaskRouteTarget(slot: .a, targetName: "Mail", isBusy: true),
        TaskRouteTarget(slot: .b, targetName: "Mail Archive", isBusy: true),
    ]
    let spacedNames = [
        TaskRouteTarget(slot: .a, targetName: "Google Chrome", isBusy: true),
        TaskRouteTarget(slot: .b, targetName: "Visual Studio Code", isBusy: true),
    ]
    let unicodeNames = [
        TaskRouteTarget(slot: .a, targetName: "カレンダー", isBusy: true),
        TaskRouteTarget(slot: .b, targetName: "Café Notes", isBusy: true),
    ]

    // Empty / whitespace.
    check(TaskMessageRouter.route(text: "", workers: bothBusy) == .focused(text: ""), "empty text")
    check(TaskMessageRouter.route(text: "   \n ", workers: bothBusy) == .focused(text: ""), "whitespace text")

    // Explicit names (both cases).
    check(TaskMessageRouter.route(text: "task A: search for milk", workers: bothBusy)
        == .task(slot: .a, text: "search for milk", hadExplicitName: true), "task A complete stripped")
    check(TaskMessageRouter.route(text: "task a: search for milk", workers: bothBusy)
        == .task(slot: .a, text: "search for milk", hadExplicitName: true), "task a lowercase stripped")
    check(TaskMessageRouter.route(text: "TASK B, open inbox", workers: bothBusy)
        == .task(slot: .b, text: "open inbox", hadExplicitName: true), "TASK B uppercase stripped")
    check(TaskMessageRouter.route(text: "task b, open inbox", workers: bothBusy)
        == .task(slot: .b, text: "open inbox", hadExplicitName: true), "task b lowercase stripped")
    check(TaskMessageRouter.route(text: "A: open inbox", workers: bothBusy)
        == .task(slot: .a, text: "open inbox", hadExplicitName: true), "A: prefix")
    check(TaskMessageRouter.route(text: "b: open inbox", workers: bothBusy)
        == .task(slot: .b, text: "open inbox", hadExplicitName: true), "b: prefix")
    check(TaskMessageRouter.route(text: "the second one, search for flights", workers: bothBusy)
        == .task(slot: .b, text: "search for flights", hadExplicitName: true), "the second one")
    check(TaskMessageRouter.route(text: "the first one: read the summary", workers: bothBusy)
        == .task(slot: .a, text: "read the summary", hadExplicitName: true), "the first one")

    // "change B to …": strip only if rest is a complete request.
    check(TaskMessageRouter.route(text: "change B to search for cats", workers: bothBusy)
        == .task(slot: .b, text: "search for cats", hadExplicitName: true), "change B complete request stripped")
    check(TaskMessageRouter.route(text: "change B to blue", workers: bothBusy)
        == .task(slot: .b, text: "change B to blue", hadExplicitName: true), "change B incomplete keeps all words")
    check(TaskMessageRouter.route(text: "change b to the other file", workers: bothBusy)
        == .task(slot: .b, text: "change b to the other file", hadExplicitName: true), "change b incomplete keeps all words")
    check(TaskMessageRouter.route(text: "change A to blue", workers: bothBusy)
        == .task(slot: .a, text: "change A to blue", hadExplicitName: true), "change A to blue routes to A")
    check(TaskMessageRouter.route(text: "change a to blue", workers: bothBusy)
        == .task(slot: .a, text: "change a to blue", hadExplicitName: true), "change a to blue routes to A")
    /// Both tasks are busy and nothing says which one: the words are held.
    func asks(_ text: String, _ workers: [TaskRouteTarget]? = nil) -> Bool {
        if case .ask(let slots, let held, _) = TaskMessageRouter.route(text: text, workers: workers ?? bothBusy) {
            return slots == [.a, .b] && held == text
        }
        return false
    }
    check(asks("change a setting"), "indefinite article in 'change a setting' is not task A")
    check(TaskMessageRouter.route(text: "tell a joke", workers: bothBusy)
        == .focused(text: "tell a joke"), "indefinite article in 'tell a joke' is not task A")
    check(asks("for a friend"), "indefinite article in 'for a friend' is not task A")

    // Letters inside other phrases and quoted text go the ordinary way.
    for phrase in ["press B", "type \"stop B\"", "write 'task A is done'", "write a task a friend can do"] {
        check(TaskMessageRouter.route(text: phrase, workers: bothBusy) == .focused(text: phrase),
              "new request not misrouted: \(phrase)")
    }
    for phrase in ["a", "A", "plan B", "vitamin B", "option A", "say “change B to red”", "in B minor", "for B vitamins",
                   "change B flat", "make it blue", "delete that", "change the title", "blue, not red", "stop typing"] {
        check(asks(phrase), "unclear with two busy tasks asks: \(phrase)")
        check(TaskMessageRouter.route(text: phrase, workers: onlyABusy)
            == .task(slot: .a, text: phrase, hadExplicitName: false), "one busy task gets it: \(phrase)")
    }
    // Named elsewhere, both named, and a stop that puts the name first.
    check(TaskMessageRouter.route(text: "make the text bigger in task B", workers: bothBusy)
        == .task(slot: .b, text: "make the text bigger in task B", hadExplicitName: true), "task named at the end")
    check(TaskMessageRouter.route(text: "create task B in the list", workers: onlyABusy)
        == .focused(text: "create task B in the list"), "an idle task named in passing is not addressed")
    check(asks("task A and task B should use blue"), "both named asks")
    for phrase in ["task B stop", "B, stop", "tell B to stop", "stop task B please"] {
        check(TaskMessageRouter.route(text: phrase, workers: bothBusy) == .stopTask(slot: .b), "stops only B: \(phrase)")
    }
    for phrase in ["stop everything", "stop both tasks", "stop it", "cancel all"] {
        check(TaskMessageRouter.route(text: phrase, workers: bothBusy) == .stopAll, "stops all: \(phrase)")
    }
    check(TaskMessageRouter.route(text: "tell B the file is wrong", workers: bothBusy)
        == .task(slot: .b, text: "tell B the file is wrong", hadExplicitName: true), "tell B …")
    // Apostrophe inside contraction must not mask task name after it.
    check(asks("don't change B to red"), "leading don't not directing verb")
    check(TaskMessageRouter.route(text: "task B, don't close the tab", workers: bothBusy)
        == .task(slot: .b, text: "task B, don't close the tab", hadExplicitName: true),
          "contraction inside task B phrase handled cleanly")

    // Other scripts.
    check(TaskMessageRouter.route(text: "change B to 日本語", workers: bothBusy)
        == .task(slot: .b, text: "change B to 日本語", hadExplicitName: true), "non-ASCII target payload")
    check(TaskMessageRouter.route(text: "stop カレンダー", workers: unicodeNames)
        == .stopTask(slot: .a), "stop Japanese app name")
    check(TaskMessageRouter.route(text: "in Café Notes, search for espresso", workers: unicodeNames)
        == .task(slot: .b, text: "search for espresso", hadExplicitName: true), "accented app name")
    check(asks("改 B 為藍色"), "other script without English verb asks")

    // Target names with spaces.
    check(TaskMessageRouter.route(text: "in Visual Studio Code, open README", workers: spacedNames)
        == .task(slot: .b, text: "open README", hadExplicitName: true), "spaced app name routed")
    check(TaskMessageRouter.route(text: "stop Google Chrome", workers: spacedNames)
        == .stopTask(slot: .a), "stop spaced app name")

    // App name containing another: longest whole-word match wins.
    check(TaskMessageRouter.route(text: "stop Mail Archive", workers: nestedNames)
        == .stopTask(slot: .b), "longest target name wins (Mail Archive vs Mail)")
    check(TaskMessageRouter.route(text: "stop Mail", workers: nestedNames)
        == .stopTask(slot: .a), "shorter target name matches alone")
    check(TaskMessageRouter.route(text: "in Mail Archive, check drafts", workers: nestedNames)
        == .task(slot: .b, text: "check drafts", hadExplicitName: true), "longest target name in correction")

    // Stop commands (bare stops all, named stops only that worker).
    check(TaskMessageRouter.route(text: "stop", workers: bothBusy) == .stopAll, "stop -> stopAll")
    check(TaskMessageRouter.route(text: "cancel", workers: bothBusy) == .stopAll, "cancel -> stopAll")
    check(TaskMessageRouter.route(text: "wait stop", workers: bothBusy) == .stopAll, "wait stop -> stopAll")
    check(TaskMessageRouter.route(text: "wait, stop!", workers: bothBusy) == .stopAll, "wait, stop! -> stopAll")
    check(TaskMessageRouter.route(text: "stop B", workers: bothBusy) == .stopTask(slot: .b), "stop B")
    check(TaskMessageRouter.route(text: "stop b", workers: bothBusy) == .stopTask(slot: .b), "stop b")
    check(TaskMessageRouter.route(text: "stop task A", workers: bothBusy) == .stopTask(slot: .a), "stop task A")
    check(TaskMessageRouter.route(text: "cancel task b", workers: bothBusy) == .stopTask(slot: .b), "cancel task b")
    check(TaskMessageRouter.route(text: "stop the second one", workers: bothBusy) == .stopTask(slot: .b), "stop the second one")
    check(asks("stop a timer"), "stop a timer is not stop task A")
    check(asks("stop \"B\""), "quoted stop target does not stop all")

    // Partial speech never routes or stops more than today.
    check(TaskMessageRouter.route(text: "stop B", workers: bothBusy, isPartial: true)
        == .focused(text: "stop B"), "partial stop B does not stop")
    check(TaskMessageRouter.route(text: "change B to blue", workers: bothBusy, isPartial: true)
        == .focused(text: "change B to blue"), "partial correction does not route")

    // Ambiguous corrections ask and hold unsent.
    if case .ask(let cands, let held, let reason) = TaskMessageRouter.route(text: "no, the other file", workers: sharedTarget) {
        check(cands == [.a, .b], "shared target asks both slots")
        check(held == "no, the other file", "held text preserved")
        check(reason.contains("Safari"), "shared target reason mentions Safari")
    } else {
        check(false, "expected .ask for ambiguous correction with shared target")
    }
    if case .ask(let cands, _, _) = TaskMessageRouter.route(text: "stop Safari", workers: sharedTarget) {
        check(cands == [.a, .b], "stop shared target asks instead of guessing")
    } else {
        check(false, "expected .ask for stop shared target")
    }
    if case .ask(let cands, _, _) = TaskMessageRouter.route(text: "yes", workers: bothBusy) {
        check(cands == [.a, .b], "ambiguous 'yes' asks instead of confirming")
    } else {
        check(false, "expected .ask for bare yes with two busy workers")
    }

    // One worker busy + no name: that worker gets the text, as today.
    check(TaskMessageRouter.route(text: "no, the other file", workers: onlyABusy)
        == .task(slot: .a, text: "no, the other file", hadExplicitName: false),
          "one busy worker receives unnamed follow-up")
    // A clearly new request takes the ordinary path, also beside one busy task.
    check(TaskMessageRouter.route(text: "open Calculator", workers: onlyABusy)
        == .focused(text: "open Calculator"), "new request beside one busy task")
    check(TaskMessageRouter.route(text: "open Calculator", workers: bothBusy)
        == .focused(text: "open Calculator"), "clearly new request goes ordinary way")
    check(TaskMessageRouter.route(text: "what time is it in Tokyo", workers: bothBusy)
        == .focused(text: "what time is it in Tokyo"), "new question goes ordinary way")
}

private func runQuestionStateTests() {
    var now: TimeInterval = 100.0
    let state = TaskRouteQuestionState(timeout: 30.0, clock: { now })

    let q1 = state.ask(candidates: [.b, .a], text: "no, the other file", reason: "Which task?")
    check(q1.candidates == [.a, .b], "candidates sorted A then B")
    check(state.answer(questionID: "wrong-id", slot: .a) == .ignored, "wrong question id ignored")
    now += 5.0
    check(state.answer(questionID: q1.id, slot: .b) == .sent(slot: .b, text: "no, the other file", pendingSpeechInterrupt: false),
          "answering B delivers held text")
    check(state.current == nil, "question cleared after answer")

    let q2 = state.ask(candidates: [.a, .b], text: "change it", reason: "Which task?")
    check(state.cancelForEscape() == .droppedEscape(notice: TaskRouteQuestionState.droppedEscapeNotice),
          "Escape drops unsent message with notice")
    check(state.answer(questionID: q2.id, slot: .a) == .ignored, "answered after Escape ignored")

    let q3 = state.ask(candidates: [.a, .b], text: "actually red", reason: "Which task?")
    now += 29.9
    check(state.expireIfNeeded() == .ignored, "not expired before 30s")
    now += 0.2
    check(state.answer(questionID: q3.id, slot: .a) == .droppedExpired(notice: TaskRouteQuestionState.droppedExpiredNotice),
          "expired at 30s drops unsent message")
    check(state.current == nil, "expired question cleared")
}

private func runApprovalQueueTests() {
    var now: TimeInterval = 10.0
    var validWorkers: Set<String> = ["wA", "wB", "guarded-session"]
    var validWindows: Set<Int> = [101, 201, 0]
    var cancelled: [(String, ApprovalRefusalReason)] = []
    var expiredIDs: [String] = []
    var shownIDs: [String] = []
    var logs: [(String, String?)] = []

    let queue = TaskApprovalQueue(clock: { now })
    queue.isBindingValid = { card in
        validWorkers.contains(card.binding.workerID) && validWindows.contains(card.binding.windowID)
    }
    queue.onCardShown = { shownIDs.append($0.id) }
    queue.onCardCancelled = { cancelled.append(($0.id, $1)) }
    queue.onCardExpired = { expiredIDs.append($0.id) }
    queue.onLog = { logs.append(($0, $1)) }

    let cardA = ApprovalCard(
        id: "card-a",
        kind: .foregroundOnce,
        slot: .a,
        target: "Notes",
        recipient: nil,
        preview: "Notes needs to come to the front.",
        confirmTitle: "Bring forward once",
        declineTitle: "Stay paused",
        lifetime: 30.0,
        binding: ApprovalCardBinding(workerID: "wA", runID: 1, pid: 100, processStartNs: 10, windowID: 101, argumentsDigest: "aaa")
    )
    let cardB = ApprovalCard(
        id: "card-b",
        kind: .guardedSession,
        slot: nil,
        target: "Mail",
        recipient: "sam@example.com",
        preview: "click on Send",
        confirmTitle: "Approve Exactly This",
        declineTitle: "Deny & Stop",
        lifetime: 30.0,
        binding: ApprovalCardBinding(workerID: "guarded-session", runID: 0, pid: 0, processStartNs: 0, windowID: 0, argumentsDigest: nil)
    )

    check(cardA.recipient == ApprovalCard.unknownRecipient, "missing recipient says None known")
    check(cardB.recipient == "sam@example.com", "provided recipient preserved")

    check(queue.enqueue(cardA), "enqueue A")
    check(queue.enqueue(cardB), "enqueue B behind A")
    check(queue.activeCard?.id == "card-a", "only A shown first")
    check(queue.queuedCount == 1, "B waits in queue")
    check(queue.activeCard?.expiresAt == 40.0, "A expires 30s from when shown")

    // Click before 0.5s refused; card remains open.
    now = 10.4
    check(queue.confirm(cardID: "card-a", source: .buttonClick(pointerDownAt: 10.2)) == .refused(reason: .tooSoon),
          "click before 0.5s refused")
    check(queue.activeCard?.id == "card-a", "card stays active after too-soon click")

    // Pressed before 0.5 s and released after it: still refused.
    now = 10.8
    check(queue.confirm(cardID: "card-a", source: .buttonClick(pointerDownAt: 10.3)) == .refused(reason: .tooSoon),
          "click that began before 0.5s refused")

    // Click started before card appeared refused.
    now = 11.0
    check(queue.confirm(cardID: "card-a", source: .buttonClick(pointerDownAt: 9.9)) == .refused(reason: .clickStartedBeforeShown),
          "click started before shown refused")

    // Wrong / queued id refused.
    check(queue.confirm(cardID: "card-b", source: .buttonClick(pointerDownAt: 10.8)) == .refused(reason: .wrongID),
          "queued card id refused")

    // Valid click on A after 0.5s approves A and promotes B with a fresh 30s lifetime!
    if case .approved(let approved) = queue.confirm(cardID: "card-a", source: .buttonClick(pointerDownAt: 10.8)) {
        check(approved.id == "card-a", "A approved")
    } else {
        check(false, "expected A approved")
    }
    // Double click with A's id refused.
    check(queue.confirm(cardID: "card-a", source: .buttonClick(pointerDownAt: 11.0)) == .refused(reason: .alreadyUsed),
          "double click refused")
    check(queue.activeCard?.id == "card-b", "B promoted after A answered")
    check(queue.activeCard?.shownAt == 11.0 && queue.activeCard?.expiresAt == 41.0,
          "B lifetime runs from when visible")

    // Key press directly on B's button before 0.5s refused, after 0.5s approved.
    now = 11.3
    check(queue.confirm(cardID: "card-b", source: .buttonKeyPress(at: 11.3)) == .refused(reason: .tooSoon),
          "key press before 0.5s refused")
    now = 11.6
    if case .approved(let approvedB) = queue.confirm(cardID: "card-b", source: .buttonKeyPress(at: 11.6)) {
        check(approvedB.id == "card-b", "B approved by button key press after 0.5s")
    } else {
        check(false, "expected B approved by button key press")
    }

    // Expiry never approves and promotes next valid card.
    let cardC = ApprovalCard(
        id: "card-c", kind: .foregroundOnce, slot: .a, target: "Notes", recipient: nil,
        preview: "preview C", confirmTitle: "Bring forward once", declineTitle: "Stay paused",
        lifetime: 10.0,
        binding: ApprovalCardBinding(workerID: "wA", runID: 2, pid: 100, processStartNs: 10, windowID: 101, argumentsDigest: "ccc")
    )
    let cardGone = ApprovalCard(
        id: "card-gone", kind: .foregroundOnce, slot: .b, target: "Safari", recipient: nil,
        preview: "preview gone", confirmTitle: "Bring forward once", declineTitle: "Stay paused",
        lifetime: 10.0,
        binding: ApprovalCardBinding(workerID: "wB", runID: 2, pid: 200, processStartNs: 20, windowID: 201, argumentsDigest: "ddd")
    )
    let cardD = ApprovalCard(
        id: "card-d", kind: .foregroundOnce, slot: .b, target: "Safari", recipient: nil,
        preview: "preview D", confirmTitle: "Bring forward once", declineTitle: "Stay paused",
        lifetime: 10.0,
        binding: ApprovalCardBinding(workerID: "wB", runID: 3, pid: 200, processStartNs: 20, windowID: 101, argumentsDigest: "eee")
    )
    check(queue.enqueue(cardC), "enqueue C")
    check(queue.enqueue(cardGone), "enqueue gone")
    validWindows.remove(201) // Window disappears while queued.
    now += 10.1
    check(queue.confirm(cardID: "card-c", source: .buttonClick(pointerDownAt: now - 0.5)) == .refused(reason: .expired),
          "expired card never approves")
    check(expiredIDs == ["card-c"], "C recorded as expired")
    check(cancelled.contains(where: { $0.0 == "card-gone" && $0.1 == .invalidBinding }),
          "queued card with gone window skipped as invalidBinding")
    check(queue.activeCard == nil, "queue empty after skipping invalid card")

    // Worker stopped / paused / redirected cancels its card.
    validWindows.insert(201)
    check(queue.enqueue(cardD), "enqueue D")
    queue.cancelWorker(workerID: "wB", reason: .pausedByOwner)
    check(queue.activeCard == nil, "owner pause cancels active card")
    check(cancelled.contains(where: { $0.0 == "card-d" && $0.1 == .pausedByOwner }), "cancelled with pausedByOwner")

    // Stop All empties both active card and queued cards.
    let cardE = ApprovalCard(
        id: "card-e", kind: .foregroundOnce, slot: .a, target: "Notes", recipient: nil,
        preview: "E", confirmTitle: "Bring forward once", declineTitle: "Stay paused",
        lifetime: 30.0,
        binding: ApprovalCardBinding(workerID: "wA", runID: 4, pid: 100, processStartNs: 10, windowID: 101, argumentsDigest: "e")
    )
    let cardF = ApprovalCard(
        id: "card-f", kind: .foregroundOnce, slot: .b, target: "Safari", recipient: nil,
        preview: "F", confirmTitle: "Bring forward once", declineTitle: "Stay paused",
        lifetime: 30.0,
        binding: ApprovalCardBinding(workerID: "wB", runID: 4, pid: 200, processStartNs: 20, windowID: 201, argumentsDigest: "f")
    )
    check(queue.enqueue(cardE) && queue.enqueue(cardF), "enqueue E and F")
    queue.stopAll()
    check(queue.activeCard == nil && queue.queuedCount == 0, "stopAll empties queue")
    check(cancelled.contains(where: { $0.0 == "card-e" && $0.1 == .stopped }), "E cancelled on stopAll")
    check(cancelled.contains(where: { $0.0 == "card-f" && $0.1 == .stopped }), "F cancelled on stopAll")

    // Redirect cancels only targeted worker's card, leaving sibling card active.
    let cardG = ApprovalCard(
        id: "card-g", kind: .foregroundOnce, slot: .a, target: "Notes", recipient: nil,
        preview: "G", confirmTitle: "Bring forward once", declineTitle: "Stay paused",
        lifetime: 30.0,
        binding: ApprovalCardBinding(workerID: "wA", runID: 5, pid: 100, processStartNs: 10, windowID: 101, argumentsDigest: "g")
    )
    let cardH = ApprovalCard(
        id: "card-h", kind: .foregroundOnce, slot: .b, target: "Safari", recipient: nil,
        preview: "H", confirmTitle: "Bring forward once", declineTitle: "Stay paused",
        lifetime: 30.0,
        binding: ApprovalCardBinding(workerID: "wB", runID: 5, pid: 200, processStartNs: 20, windowID: 201, argumentsDigest: "h")
    )
    check(queue.enqueue(cardG) && queue.enqueue(cardH), "enqueue G and H")
    queue.cancelWorker(workerID: "wB", reason: .redirected)
    check(queue.activeCard?.id == "card-g", "redirecting B leaves A's card open")
    check(queue.queuedCount == 0, "B's queued card removed")
    check(shownIDs.contains("card-a") && shownIDs.contains("card-b") && shownIDs.contains("card-g"), "shown callbacks fired")
    check(logs.contains(where: { $0.0 == "card_shown" }) && logs.contains(where: { $0.0 == "card_refused" }), "log codes emitted")
}

@main
struct TaskControlsHarnessMain {
    static func main() {
        runRowModelTests()
        runRouterTests()
        runQuestionStateTests()
        runApprovalQueueTests()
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

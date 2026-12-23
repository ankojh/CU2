#if DESKAGENT_DEV_HARNESS
import AppKit
import AVFoundation
import Foundation

/// Explicitly invoked diagnostics in a throwaway dev copy. Never requests access.
enum SpeechLiveCheck {
    static func ready() -> Bool {
        let session = CGSessionCopyCurrentDictionary() as? [String: Any]
        return AVCaptureDevice.authorizationStatus(for: .audio) == .authorized
            && session?["CGSSessionScreenIsLocked"] as? Bool != true
    }
    static func run() {
        guard #available(macOS 26, *), ready() else {
            print("{\"error\":\"microphone_not_authorized_no_prompt_requested\"}")
            exit(3)
        }
        print(canonicalDiagnosticJSON(["diagnostic_pid": Int(getpid())])); fflush(stdout)
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let check = SpeechCheckDelegate()
        app.delegate = check
        withExtendedLifetime(check) { app.run() }
    }
}

@available(macOS 26, *)
private final class SpeechCheckDelegate: NSObject, NSApplicationDelegate {
    private let source = OnDeviceSpeechInput()
    private lazy var panel = PromptBar(agent: PromptAgent(), speech: source)
    private var lastReason: SpeechEndReason?
    private var monitor: Timer?
    private var lastInputAge = 0.0
    private let front = NSWorkspace.shared.frontmostApplication
    private var report: [String: Any] = [:]
    private var failed = false
    private var panelVoice: PanelVoice { panel.voice }

    func applicationDidFinishLaunching(_ notification: Notification) {
        // PanelVoice must be the sole source callback owner.
        panelVoice.addEventListener { [weak self] event in
            if case .ended(let reason) = event { self?.lastReason = reason }
        }
        lastInputAge = inputAge()
        monitor = Timer.scheduledTimer(withTimeInterval: 0.1, repeats: true) { [weak self] _ in
            guard let self else { return }
            let age = self.inputAge()
            if age + 0.05 < self.lastInputAge { self.abort("owner_input_detected") }
            self.lastInputAge = age
        }
        Task { @MainActor in await self.perform() }
    }
    private func inputAge() -> Double {
        [CGEventType.keyDown, .leftMouseDown, .rightMouseDown, .mouseMoved]
            .map { CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: $0) }.min() ?? 0
    }
    @MainActor private func perform() async {
        report["measurement"] = "AVAudioEngine.isRunning and input AudioUnit state when available; not the menu-bar indicator"
        report["off_at_launch"] = !panelVoice.isListening && source.captureCheckState()["engine_running"] as? Bool == false
        panel.showForSpeechCheck()
        try? await Task.sleep(for: .milliseconds(500))
        report["typing_with_mic_off"] = panel.typeForSpeechCheck("speech check") && !panelVoice.isListening
        for reason in [SpeechEndReason.stopped, .locked] {
            lastReason = nil
            panelVoice.startListening()
            let deadline = ProcessInfo.processInfo.systemUptime + 15
            while !source.isListening && lastReason == nil && ProcessInfo.processInfo.systemUptime < deadline {
                try? await Task.sleep(for: .milliseconds(20))
            }
            guard source.isListening else { abort("capture_did_not_start"); return }
            let before = source.captureCheckState()
            report[reason.rawValue + "_before"] = before
            guard before["engine_running"] as? Bool == true, before["tap_installed"] as? Bool == true else {
                abort("capture_state_not_running"); return
            }
            try? await Task.sleep(for: .milliseconds(250))
            let started = ProcessInfo.processInfo.systemUptime
            if reason == .locked {
                // Local center only: never posts a distributed lock or locks the Mac.
                NSWorkspace.shared.notificationCenter.post(name: NSWorkspace.sessionDidResignActiveNotification, object: nil)
            } else { panelVoice.stopListening() }
            var state = source.captureCheckState()
            while state["engine_running"] as? Bool == true && ProcessInfo.processInfo.systemUptime - started < 0.5 {
                try? await Task.sleep(for: .milliseconds(10))
                state = source.captureCheckState()
            }
            let milliseconds = (ProcessInfo.processInfo.systemUptime - started) * 1000
            report[reason.rawValue + "_after"] = state
            report[reason.rawValue + "_stop_ms"] = milliseconds
            let passed = state["engine_running"] as? Bool == false && state["tap_installed"] as? Bool == false
                && state["audio_unit_running"] as? Bool != true && lastReason == reason && !panelVoice.isListening && milliseconds < 500
            report[reason.rawValue + "_passed"] = passed
            if !passed { failed = true }
        }
        if report["typing_with_mic_off"] as? Bool != true || report["off_at_launch"] as? Bool != true { failed = true }
        finish()
    }
    private func abort(_ reason: String) { report["error"] = reason; failed = true; finish() }
    private func finish() {
        monitor?.invalidate()
        panelVoice.stopListening()
        panel.hide()
        front?.activate(options: [])
        report["passed"] = !failed
        print(canonicalDiagnosticJSON(report)); fflush(stdout)
        exit(failed ? 1 : 0)
    }
}
#endif

#if DESKAGENT_DEV_HARNESS
import AppKit
import ApplicationServices
import AVFoundation
import Foundation

/// Dev builds only. No call to OnDeviceSpeechInput.start or AVAudioEngine:
/// the recognizer receives paced file buffers through its existing file path.
final class DevSpeechFile: SpeechSource {
    var onEvent: ((SpeechEvent) -> Void)?
    private(set) var isListening = false
    private var audio: URL
    private var recognition: Task<Void, Never>?
    private var stopRecognition: (() -> Void)?
    private var controlTimer: Timer?
    private let control: URL?
    private let events: URL
    private var identifier = "initial"
    private var lastPhase = ""
    private var generation = 0
    private var pendingStart: DispatchWorkItem?

    static func option(_ name: String) -> String? {
        let args = CommandLine.arguments
        guard let index = args.firstIndex(of: name), args.indices.contains(index + 1) else { return nil }
        return args[index + 1]
    }
    static func requested() -> DevSpeechFile? {
        guard CommandLine.arguments.contains("--speak-file") else { return nil }
        // Invalid input fails inside this source, never falls back to the mic.
        return DevSpeechFile(audio: URL(fileURLWithPath: option("--speak-file") ?? "/"),
            control: option("--speech-control").map { URL(fileURLWithPath: $0) },
            events: URL(fileURLWithPath: option("--speech-events") ?? NSTemporaryDirectory() + "desk-speech-\(getpid()).jsonl"))
    }
    init(audio: URL, control: URL?, events: URL) {
        self.audio = audio; self.control = control; self.events = events
    }
    deinit { controlTimer?.invalidate(); pendingStart?.cancel(); recognition?.cancel() }
    func record(_ data: [String: Any]) {
        var row = data; row["id"] = identifier; row["clock"] = "system_uptime"
        if row["at"] == nil { row["at"] = ProcessInfo.processInfo.systemUptime }
        guard let encoded = try? JSONSerialization.data(withJSONObject: row, options: [.sortedKeys]) else { return }
        if !FileManager.default.fileExists(atPath: events.path) { FileManager.default.createFile(atPath: events.path, contents: nil) }
        guard let handle = try? FileHandle(forWritingTo: events) else { return }
        defer { try? handle.close() }
        do { try handle.seekToEnd(); try handle.write(contentsOf: encoded + Data([10])) } catch { }
    }
    /// Voiced sample bounds, not recognition-result timestamps. Silent files fail.
    static func voicedBounds(_ url: URL) throws -> (first: Double, last: Double, duration: Double) {
        let file = try AVAudioFile(forReading: url)
        guard let buffer = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: 4096),
              file.processingFormat.commonFormat == .pcmFormatFloat32 else { throw CocoaError(.fileReadCorruptFile) }
        var first: Int64?, last: Int64?
        while file.framePosition < file.length {
            let offset = file.framePosition
            try file.read(into: buffer)
            guard let channels = buffer.floatChannelData else { throw CocoaError(.fileReadCorruptFile) }
            for frame in 0..<Int(buffer.frameLength) {
                let voiced = (0..<Int(buffer.format.channelCount)).contains { abs(channels[$0][frame * buffer.stride]) >= 0.008 }
                if voiced { if first == nil { first = offset + Int64(frame) }; last = offset + Int64(frame) }
            }
        }
        guard let first, let last else { throw CocoaError(.fileReadCorruptFile) }
        let rate = file.processingFormat.sampleRate
        return (Double(first) / rate, Double(last + 1) / rate, Double(file.length) / rate)
    }
    func start() {
        guard !isListening else { return }
        guard #available(macOS 26, *) else { onEvent?(.ended(reason: .unavailable)); return }
        isListening = true; generation += 1
        let current = generation, file = audio
        recognition = Task { @MainActor [weak self] in
            guard let self else { return }
            do {
                let bounds = try Self.voicedBounds(file)
                let source = OnDeviceSpeechInput()
                self.stopRecognition = { source.stop() }
                source.onEvent = { [weak self] event in
                    guard let self, self.generation == current else { return }
                    switch event {
                    case .partial(let text, let start, let end), .final(let text, let start, let end):
                        self.record(["event": "transcript", "chars": text.count, "audio_start": start, "audio_end": end])
                    case .ended(let reason): self.isListening = false; self.record(["event": "ended", "reason": reason.rawValue])
                    default: break
                    }
                    self.onEvent?(event)
                }
                source.onFileClock = { [weak self] clock in
                    guard let self, self.generation == current else { return }
                    self.record(["event": "audio", "feed_start": clock,
                        "speech_start": clock + bounds.first, "speech_end": clock + bounds.last, "duration": bounds.duration])
                }
                try await source.transcribe(file: file, locale: SpeechInput.localeIdentifier, context: SpeechInput.contextWords())
                self.stopRecognition = nil
            } catch {
                guard self.generation == current else { return }
                self.isListening = false; self.record(["event": "failed", "reason": "transcription_failed"])
                self.onEvent?(.ended(reason: .failed))
            }
        }
    }
    func stop() {
        generation += 1; pendingStart?.cancel(); pendingStart = nil
        recognition?.cancel(); recognition = nil
        stopRecognition?(); stopRecognition = nil
        let active = isListening; isListening = false
        if active { onEvent?(.ended(reason: .stopped)) }
    }
    /// Atomic control file: {"id":"02", "audio":"/absolute/02.aiff"}.
    /// Owner/test runner resets its own fixture before writing the next command.
    func install(agent: PromptAgent, voice: PanelVoice) {
        if let owned = Self.option("--speech-owned-windows") {
            let allow = Set(owned.split(separator: ",").compactMap { Int($0) })
            let extraApps = (Self.option("--speech-owned-apps") ?? "")
                .split(separator: ",")
                .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
                .filter { !$0.isEmpty }
            let safety = DevOwnedWindowGate(allowed: allow, extraAllowedApps: extraApps)
            agent.gates.insert(safety, at: min(1, agent.gates.count))
            record(["event": "owned_windows", "allowed": Array(allow),
                    "allowed_apps": safety.allowedAppsSummary])
        }
        agent.onDevToolEvent = { [weak self] row in self?.record(row) }
        let launch = { [weak self, weak agent, weak voice] in
            guard let self, let agent, let voice else { return }
            agent.newConversation()
            agent.prepare {
                let item = DispatchWorkItem { [weak voice] in voice?.startListening() }
                self.pendingStart = item
                DispatchQueue.main.asyncAfter(deadline: .now() + 1, execute: item)
            }
        }
        controlTimer = Timer.scheduledTimer(withTimeInterval: 0.25, repeats: true) { [weak self, weak agent, weak voice] _ in
            guard let self, let agent, let voice else { return }
            let phase = String(describing: agent.phase)
            if phase != self.lastPhase {
                self.lastPhase = phase; self.record(["event": "phase", "phase": phase])
            }
            guard let control = self.control, let data = try? Data(contentsOf: control),
                  let row = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
                  let id = row["id"] as? String, id != self.identifier else { return }
            if row["stop"] as? Bool == true {
                voice.stopListening(); agent.stop(); self.stop(); self.identifier = id
                self.record(["event": "stopped"])
                if row["quit"] as? Bool == true { NSApplication.shared.terminate(nil) }
                return
            }
            guard let audio = row["audio"] as? String, audio.hasPrefix("/") else { return }
            voice.stopListening(); agent.stop(); self.identifier = id; self.audio = URL(fileURLWithPath: audio)
            self.record(["event": "reset"]); launch()
        }
        record(["event": "ready", "events": events.path, "ax_self_trusted": AXIsProcessTrusted(),
                "pid": Int(getpid()), "bundle_id": Bundle.main.bundleIdentifier ?? "", "executable": Bundle.main.executablePath ?? ""])
        launch()
    }
}
/// Benchmark guard: only windows explicitly made by the runner (and apps
/// owning them, plus any --speech-owned-apps) may be launched, raised, read,
/// or edited. launch_app URLs are restricted to local test pages
/// (localhost/127.0.0.1/::1 or owned temp/traycer files). Whole-desktop
/// captures and foreign-window reads are refused. Every denial names allowed
/// window_id(s).
final class DevOwnedWindowGate: ActionGate {
    static var appIdentityLookup: (pid_t) -> (name: String?, bundleID: String?) = { pid in
        let app = NSRunningApplication(processIdentifier: pid)
        return (app?.localizedName, app?.bundleIdentifier)
    }
    static var bundleLookupForAppName: (String) -> String? = { name in
        if let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: name) {
            return Bundle(url: url)?.bundleIdentifier ?? name
        }
        if let path = NSWorkspace.shared.fullPath(forApplication: name) {
            return Bundle(path: path)?.bundleIdentifier
        }
        return nil
    }
    static var nameLookupForBundleID: (String) -> String? = { bundleID in
        if let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: bundleID) {
            let bundle = Bundle(url: url)
            return (bundle?.object(forInfoDictionaryKey: "CFBundleDisplayName") as? String)
                ?? (bundle?.object(forInfoDictionaryKey: "CFBundleName") as? String)
                ?? url.deletingPathExtension().lastPathComponent
        }
        return nil
    }

    let allowed: Set<Int>
    private let preexisting: Set<Int>
    private let ownedPIDs: Set<Int>
    private let preexistingPIDs: Set<Int>
    private let allowedBundleIDs: Set<String>
    private let allowedAppNames: Set<String>
    private let extraAllowedBundleIDs: Set<String>
    private let extraAllowedAppNames: Set<String>

    var allowedAppsSummary: [String] {
        Array(allowedBundleIDs.union(allowedAppNames)).sorted()
    }

    private static let globalReadTools: Set<String> = ["list_windows", "list_apps"]
    private static let deniedDesktopOrGlobalTools: Set<String> = [
        "get_desktop_state", "screenshot", "capture_screen", "take_screenshot",
        "get_screenshot", "screen_capture", "desktop_screenshot",
        "get_accessibility_tree", "parse_visual_regions", "clipboard_read",
        "clipboard_write", "run_script", "open",
    ]
    private static let windowScopedReadTools: Set<String> = [
        "get_window_state", "get_browser_state", "zoom", "verify_state", "page",
        "get_page_text", "get_page_content", "get_text", "read_page", "read_window",
    ]
    private static let allowedLocalFilePrefixes: [String] = {
        var prefixes = ["/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/"]
        let temp = URL(fileURLWithPath: NSTemporaryDirectory()).standardizedFileURL.resolvingSymlinksInPath().path
        let normalizedTemp = temp.hasSuffix("/") ? temp : temp + "/"
        if !prefixes.contains(normalizedTemp) { prefixes.append(normalizedTemp) }
        let traycer = URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent(".traycer").standardizedFileURL.resolvingSymlinksInPath().path
        prefixes.append(traycer.hasSuffix("/") ? traycer : traycer + "/")
        return prefixes
    }()

    init(allowed: Set<Int>, extraAllowedApps: [String] = []) {
        self.allowed = allowed
        let windows = FrontWindowInfo.list(optionOnScreenOnly: false)
        preexisting = Set(windows.map(\.windowID))
        let ownedWindows = windows.filter { allowed.contains($0.windowID) }
        ownedPIDs = Set(ownedWindows.map { Int($0.pid) })
        preexistingPIDs = Set(windows.filter { !allowed.contains($0.windowID) }.map { Int($0.pid) })

        var bundleIDs = Set<String>()
        var appNames = Set<String>()
        for window in ownedWindows {
            if let owner = window.ownerName?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
               !owner.isEmpty {
                appNames.insert(owner)
            }
            let identity = Self.appIdentityLookup(window.pid)
            if let name = identity.name?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
               !name.isEmpty {
                appNames.insert(name)
            }
            if let bundle = identity.bundleID?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
               !bundle.isEmpty {
                bundleIDs.insert(bundle)
            }
        }

        var extraBundles = Set<String>()
        var extraNames = Set<String>()
        for raw in extraAllowedApps {
            let clean = raw.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !clean.isEmpty else { continue }
            let lower = clean.lowercased()
            if lower.contains(".") {
                extraBundles.insert(lower)
                if let resolvedName = Self.nameLookupForBundleID(clean)?
                    .trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
                   !resolvedName.isEmpty {
                    extraNames.insert(resolvedName)
                }
            } else {
                extraNames.insert(lower)
                if let resolvedBundle = Self.bundleLookupForAppName(clean)?
                    .trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
                   !resolvedBundle.isEmpty {
                    extraBundles.insert(resolvedBundle)
                }
            }
        }
        extraAllowedBundleIDs = extraBundles
        extraAllowedAppNames = extraNames
        allowedBundleIDs = bundleIDs.union(extraBundles)
        allowedAppNames = appNames.union(extraNames)
    }

    private var allowedList: String { "\(allowed.sorted())" }
    private func deny(_ detail: String) -> GateDecision {
        .deny("\(detail) Allowed owned fixture window_id(s): \(allowedList).")
    }

    private static func isAllowedLocalURL(_ raw: String) -> Bool {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return false }
        if trimmed.hasPrefix("/") {
            let resolved = URL(fileURLWithPath: trimmed).standardizedFileURL.resolvingSymlinksInPath().path
            return allowedLocalFilePrefixes.contains { resolved.hasPrefix($0) }
        }
        guard let components = URLComponents(string: trimmed),
              let scheme = components.scheme?.lowercased() else { return false }
        if scheme == "http" || scheme == "https" {
            guard components.user == nil, components.password == nil,
                  let host = components.host?.lowercased() else { return false }
            return host == "localhost" || host == "127.0.0.1" || host == "::1" || host == "[::1]"
        }
        if scheme == "file" {
            guard let url = components.url, url.isFileURL else { return false }
            let resolved = url.standardizedFileURL.resolvingSymlinksInPath().path
            return allowedLocalFilePrefixes.contains { resolved.hasPrefix($0) }
        }
        return false
    }

    private func normalizedString(_ value: Any?) -> String? {
        guard let text = (value as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
              !text.isEmpty else { return nil }
        return text.lowercased()
    }

    private func matchesAllowedBundle(_ bundle: String, bundles: Set<String>) -> Bool {
        bundles.contains(bundle)
    }

    private func matchesAllowedName(_ name: String, names: Set<String>, bundles: Set<String>) -> Bool {
        if names.contains(name) { return true }
        if let resolvedBundle = Self.bundleLookupForAppName(name)?.lowercased(),
           bundles.contains(resolvedBundle) {
            return true
        }
        return false
    }

    private func appIdentityAllowed(_ arguments: [String: Any], requireIdentifier: Bool, includeNameAndPath: Bool = false) -> Bool {
        var sawIdentifier = false
        if let pidNum = arguments["pid"] as? NSNumber {
            sawIdentifier = true
            let pid = pidNum.intValue
            if !ownedPIDs.contains(pid) {
                let identity = Self.appIdentityLookup(pid_t(pid))
                let bundleOK = identity.bundleID.map { extraAllowedBundleIDs.contains($0.lowercased()) } ?? false
                let nameOK = identity.name.map { extraAllowedAppNames.contains($0.lowercased()) } ?? false
                if !(bundleOK || nameOK) { return false }
            }
        }
        for key in ["bundle_id", "bundle_identifier"] {
            if arguments[key] != nil {
                sawIdentifier = true
                guard let bundle = normalizedString(arguments[key]),
                      matchesAllowedBundle(bundle, bundles: allowedBundleIDs) else { return false }
            }
        }
        let nameKeys = includeNameAndPath
            ? ["name", "app", "app_name", "application"]
            : ["app", "app_name", "application"]
        for key in nameKeys {
            if arguments[key] != nil {
                sawIdentifier = true
                guard let name = normalizedString(arguments[key]),
                      matchesAllowedName(name, names: allowedAppNames, bundles: allowedBundleIDs) else { return false }
            }
        }
        let pathKeys = includeNameAndPath
            ? ["path", "application_path", "app_path"]
            : ["application_path", "app_path"]
        for key in pathKeys {
            if arguments[key] != nil {
                sawIdentifier = true
                guard let rawPath = (arguments[key] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
                      !rawPath.isEmpty else { return false }
                let appURL = URL(fileURLWithPath: rawPath)
                let appName = appURL.deletingPathExtension().lastPathComponent.lowercased()
                let bundleID = Bundle(url: appURL)?.bundleIdentifier?.lowercased()
                let okBundle = bundleID.map { allowedBundleIDs.contains($0) } ?? false
                let okName = allowedAppNames.contains(appName)
                if !(okBundle || okName) { return false }
            }
        }
        return requireIdentifier ? sawIdentifier : true
    }

    private func launchArgsDenial(_ arguments: [String: Any]) -> GateDecision? {
        if let extra = arguments["additional_arguments"] {
            if let list = extra as? [Any], !list.isEmpty {
                return deny("This benchmark blocks launch_app additional_arguments so it cannot open external tabs or owner windows.")
            }
            if !(extra is [Any]) {
                return deny("This benchmark blocks launch_app additional_arguments so it cannot open external tabs or owner windows.")
            }
        }
        if let rawURL = arguments["url"] {
            guard let url = rawURL as? String, Self.isAllowedLocalURL(url) else {
                return deny("This benchmark only allows launch_app with local test page URLs (localhost, 127.0.0.1, ::1, or benchmark files).")
            }
        }
        if let rawURLs = arguments["urls"] {
            guard let list = rawURLs as? [Any] else {
                return deny("This benchmark only allows launch_app with local test page URLs (localhost, 127.0.0.1, ::1, or benchmark files).")
            }
            for item in list {
                guard let url = item as? String, Self.isAllowedLocalURL(url) else {
                    return deny("This benchmark only allows launch_app with local test page URLs (localhost, 127.0.0.1, ::1, or benchmark files).")
                }
            }
        }
        return nil
    }

    private func checkLaunchApp(_ arguments: [String: Any]) -> GateDecision {
        if !appIdentityAllowed(arguments, requireIdentifier: true, includeNameAndPath: true) {
            return deny("This benchmark only allows launching apps in the run's allowed-apps list.")
        }
        if let denial = launchArgsDenial(arguments) { return denial }
        return .allow
    }

    private func checkBringToFront(_ arguments: [String: Any]) -> GateDecision {
        if !appIdentityAllowed(arguments, requireIdentifier: false, includeNameAndPath: true) {
            return deny("This benchmark only allows raising apps in the run's allowed-apps list.")
        }
        if let window = (arguments["window_id"] as? NSNumber)?.intValue {
            guard owns(window) else {
                return deny("This benchmark only allows raising owned fixture windows.")
            }
            return .allow
        }
        if let pid = (arguments["pid"] as? NSNumber)?.intValue {
            if ownedPIDs.contains(pid), !preexistingPIDs.contains(pid) {
                return .allow
            }
            let identity = Self.appIdentityLookup(pid_t(pid))
            let extraOK = (identity.bundleID.map { extraAllowedBundleIDs.contains($0.lowercased()) } ?? false)
                || (identity.name.map { extraAllowedAppNames.contains($0.lowercased()) } ?? false)
            if extraOK, !preexistingPIDs.contains(pid) {
                return .allow
            }
            return deny("Specify an owned window_id with bring_to_front so other windows of that app cannot be raised.")
        }
        return deny("Specify an owned window_id with bring_to_front so other apps or windows cannot be raised.")
    }

    private func owns(_ window: Int) -> Bool {
        if allowed.contains(window) { return true }
        // The runner stops on physical owner input. Only newly created windows
        // of an explicitly owned app may join the fixture, never old windows.
        guard !preexisting.contains(window),
              let info = FrontWindowInfo.list(optionOnScreenOnly: false).first(where: { $0.windowID == window }) else {
            return false
        }
        if ownedPIDs.contains(Int(info.pid)) { return true }
        if !extraAllowedAppNames.isEmpty || !extraAllowedBundleIDs.isEmpty {
            if let owner = info.ownerName?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
               extraAllowedAppNames.contains(owner) {
                return true
            }
            let identity = Self.appIdentityLookup(info.pid)
            if let bundle = identity.bundleID?.lowercased(), extraAllowedBundleIDs.contains(bundle) {
                return true
            }
            if let name = identity.name?.lowercased(), extraAllowedAppNames.contains(name) {
                return true
            }
        }
        return false
    }

    private func decision(forTool tool: String, arguments: [String: Any], allowRunSteps: Bool) -> GateDecision {
        if Self.deniedDesktopOrGlobalTools.contains(tool) {
            return deny("Tool '\(tool)' is blocked in this benchmark so other apps and desktop content cannot be read or modified.")
        }
        if tool == "launch_app" {
            return checkLaunchApp(arguments)
        }
        if tool == "bring_to_front" {
            return checkBringToFront(arguments)
        }
        if Self.globalReadTools.contains(tool) {
            if !appIdentityAllowed(arguments, requireIdentifier: false) {
                return deny("Tool '\(tool)' may not filter to apps outside this run's allowed-apps list.")
            }
            if let window = (arguments["window_id"] as? NSNumber)?.intValue, !owns(window) {
                return deny("Tool '\(tool)' may not target a window outside the owned fixture.")
            }
            return .allow
        }
        if tool == "browser_dialog", (arguments["action"] as? String) == "inspect" {
            guard let window = (arguments["window_id"] as? NSNumber)?.intValue, owns(window) else {
                return deny("Reads must target an owned fixture window_id.")
            }
            return .allow
        }
        if Self.windowScopedReadTools.contains(tool) || PromptAgent.readOnlyTools.contains(tool) {
            if !Self.windowScopedReadTools.contains(tool) {
                return deny("Read tool '\(tool)' is blocked in this benchmark so other apps and desktop content cannot be read.")
            }
            if !appIdentityAllowed(arguments, requireIdentifier: false) {
                return deny("Reads may not target apps outside this run's allowed-apps list.")
            }
            guard let window = (arguments["window_id"] as? NSNumber)?.intValue, owns(window) else {
                return deny("Reads must target an owned fixture window_id.")
            }
            return .allow
        }
        if tool == "run_steps" {
            guard allowRunSteps else {
                return deny("Nested run_steps is blocked in this benchmark.")
            }
            guard let steps = arguments["steps"] as? [[String: Any]], !steps.isEmpty else {
                return deny("The benchmark could not resolve this batch's owned window.")
            }
            for step in steps {
                if step.keys.allSatisfy({ ["wait_for", "expect", "timeout_ms"].contains($0) }) { continue }
                var effective = arguments; effective.removeValue(forKey: "steps")
                var stepTool = ((step["tool"] ?? step["action"]) as? String)?.components(separatedBy: "__").last
                if let nested = (step["args"] ?? step["arguments"]) as? [String: Any] {
                    effective.merge(nested) { _, new in new }
                } else if step["tool"] != nil || step["action"] != nil {
                    effective.merge(step) { _, new in new }
                } else {
                    let nested = step.filter { !["wait_for", "expect", "timeout_ms"].contains($0.key) }
                    guard nested.count == 1, let entry = nested.first, let args = entry.value as? [String: Any] else {
                        return deny("The benchmark could not resolve this batch's owned window.")
                    }
                    stepTool = entry.key.components(separatedBy: "__").last
                    effective.merge(args) { _, new in new }
                }
                guard let resolvedTool = stepTool else {
                    return deny("The benchmark could not resolve this batch's step tool.")
                }
                let stepDecision = decision(forTool: resolvedTool, arguments: effective, allowRunSteps: false)
                if case .allow = stepDecision { continue }
                return stepDecision
            }
            return .allow
        }
        if !appIdentityAllowed(arguments, requireIdentifier: false) {
            return deny("Actions may not target apps outside this run's allowed-apps list.")
        }
        guard let window = (arguments["window_id"] as? NSNumber)?.intValue, owns(window) else {
            return deny("Read that window and include its window_id; do not edit any other window.")
        }
        return .allow
    }

    func check(tool: String, arguments: [String: Any], state: ActionState,
               completion: @escaping (GateDecision) -> Void) {
        let tool = tool.components(separatedBy: "__").last ?? tool
        completion(decision(forTool: tool, arguments: arguments, allowRunSteps: true))
    }
}
#endif

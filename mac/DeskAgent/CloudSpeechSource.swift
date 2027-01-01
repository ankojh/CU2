import AVFoundation
import CoreGraphics
import Foundation

// Cloud-only SpeechSource backed by a fakeable WebSocket transport,
// fakeable microphone, fakeable clock, bounded in-memory audio buffer,
// per-provider consent, Keychain credentials, and the shared CloudSpendLedger.
//
// Deliberately does NOT import `Speech` — nothing from Apple's Speech
// framework is created, asked for, or downloaded in cloud mode.

// MARK: - Transport & Microphone Protocols (real in production, fake in tests)

protocol CloudSpeechSocket: AnyObject {
    var onOpen: (() -> Void)? { get set }
    var onMessage: ((Data) -> Void)? { get set }
    var onClose: ((Int?, Bool) -> Void)? { get set }
    var onError: ((String) -> Void)? { get set }
    func open()
    func send(data: Data)
    func close(code: Int)
}

protocol CloudSpeechSocketFactory: AnyObject {
    func makeSocket(request: URLRequest, allowedHost: String) -> CloudSpeechSocket?
}

protocol CloudSpeechMic: AnyObject {
    var onPCM: ((Data, Float) -> Void)? { get set }
    var onDeviceLost: (() -> Void)? { get set }
    var onDenied: (() -> Void)? { get set }
    var onFailed: (() -> Void)? { get set }
    func start(sampleRateHz: Int)
    func stop()
}

// MARK: - Ephemeral URLSession WebSocket Transport (fixed host, no redirects)

private final class WeakWebSocketDelegate: NSObject, URLSessionWebSocketDelegate, URLSessionTaskDelegate {
    weak var owner: URLSessionCloudSpeechSocket?

    init(owner: URLSessionCloudSpeechSocket) {
        self.owner = owner
    }

    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) {
        // Never follow redirects: API key headers must never leave the pinned host.
        _ = session
        _ = task
        _ = response
        _ = request
        completionHandler(nil)
    }

    func urlSession(
        _ session: URLSession,
        webSocketTask: URLSessionWebSocketTask,
        didOpenWithProtocol protocol: String?
    ) {
        _ = session
        _ = webSocketTask
        _ = `protocol`
        owner?.handleOpen()
    }

    func urlSession(
        _ session: URLSession,
        webSocketTask: URLSessionWebSocketTask,
        didCloseWith closeCode: URLSessionWebSocketTask.CloseCode,
        reason: Data?
    ) {
        _ = session
        _ = webSocketTask
        _ = reason
        owner?.handleClose(code: closeCode.rawValue, clean: closeCode == .normalClosure)
    }

    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        didCompleteWithError error: Error?
    ) {
        _ = session
        if error != nil {
            owner?.handleError(URLSessionCloudSpeechSocket.failureCode(task, fallback: "socket_error"))
        }
    }
}

final class URLSessionCloudSpeechSocket: CloudSpeechSocket {
    var onOpen: (() -> Void)?
    var onMessage: ((Data) -> Void)?
    var onClose: ((Int?, Bool) -> Void)?
    var onError: ((String) -> Void)?

    private let request: URLRequest
    private var session: URLSession?
    private var task: URLSessionWebSocketTask?
    private var delegateProxy: WeakWebSocketDelegate?
    private var closed = false

    init(request: URLRequest) {
        self.request = request
    }

    deinit {
        close(code: 1000)
    }

    func open() {
        guard task == nil, !closed else { return }
        let config = URLSessionConfiguration.ephemeral
        config.httpCookieAcceptPolicy = .never
        config.httpShouldSetCookies = false
        config.httpCookieStorage = nil
        config.urlCache = nil
        config.urlCredentialStorage = nil
        config.requestCachePolicy = .reloadIgnoringLocalAndRemoteCacheData
        let proxy = WeakWebSocketDelegate(owner: self)
        let created = URLSession(configuration: config, delegate: proxy, delegateQueue: .main)
        let ws = created.webSocketTask(with: request)
        self.delegateProxy = proxy
        self.session = created
        self.task = ws
        ws.resume()
        receiveNext()
    }

    func send(data: Data) {
        guard !closed, let task, let text = String(data: data, encoding: .utf8) else { return }
        task.send(.string(text)) { [weak self] error in
            if error != nil {
                DispatchQueue.main.async { self?.handleError("send_failed") }
            }
        }
    }

    func close(code: Int) {
        guard !closed else { return }
        closed = true
        let ws = task
        let oldSession = session
        task = nil
        session = nil
        delegateProxy = nil
        let closeCode = URLSessionWebSocketTask.CloseCode(rawValue: code) ?? .normalClosure
        ws?.cancel(with: closeCode, reason: nil)
        oldSession?.invalidateAndCancel()
    }

    /// A refused upgrade (wrong or revoked key) answers with an HTTP status.
    fileprivate static func failureCode(_ task: URLSessionTask?, fallback: String) -> String {
        switch (task?.response as? HTTPURLResponse)?.statusCode {
        case 401, 403: return "key_rejected"
        case 429: return "rate_limited"
        default: return fallback
        }
    }

    private func receiveNext() {
        guard !closed, let task else { return }
        task.receive { [weak self] result in
            DispatchQueue.main.async {
                guard let self, !self.closed else { return }
                switch result {
                case .success(let message):
                    switch message {
                    case .data(let data):
                        self.onMessage?(data)
                    case .string(let text):
                        if let data = text.data(using: .utf8) {
                            self.onMessage?(data)
                        }
                    @unknown default:
                        break
                    }
                    self.receiveNext()
                case .failure:
                    self.handleError(Self.failureCode(self.task, fallback: "receive_failed"))
                }
            }
        }
    }

    fileprivate func handleOpen() {
        guard !closed else { return }
        onOpen?()
    }

    fileprivate func handleClose(code: Int, clean: Bool) {
        guard !closed else { return }
        closed = true
        session?.invalidateAndCancel()
        session = nil
        task = nil
        delegateProxy = nil
        onClose?(code, clean)
    }

    fileprivate func handleError(_ code: String) {
        guard !closed else { return }
        closed = true
        session?.invalidateAndCancel()
        session = nil
        task = nil
        delegateProxy = nil
        onError?(code)
    }
}

final class URLSessionCloudSpeechSocketFactory: CloudSpeechSocketFactory {
    func makeSocket(request: URLRequest, allowedHost: String) -> CloudSpeechSocket? {
        guard let url = request.url,
              url.scheme == "wss",
              url.host == allowedHost else {
            return nil
        }
        let queryOK: Bool
        if allowedHost == CloudSpeechProvider.openai.allowedHost {
            queryOK = (url.query == "intent=transcription")
        } else {
            queryOK = (url.query == nil)
        }
        guard queryOK else { return nil }
        return URLSessionCloudSpeechSocket(request: request)
    }
}

// MARK: - AVAudioEngine Microphone Capture (copies buffer on audio thread)

final class AVAudioEngineCloudMic: CloudSpeechMic, @unchecked Sendable {
    var onPCM: ((Data, Float) -> Void)?
    var onDeviceLost: (() -> Void)?
    var onDenied: (() -> Void)?
    var onFailed: (() -> Void)?

    private var engine: AVAudioEngine?
    private var tapInstalled = false
    private var deviceObserver: NSObjectProtocol?
    private var activeID = UUID()

    deinit {
        stop()
    }

    func start(sampleRateHz: Int) {
        stop()
        let id = UUID()
        activeID = id
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized:
            startEngine(sampleRateHz: sampleRateHz, id: id)
        case .notDetermined:
            Task { @MainActor [weak self] in
                let granted = await AVCaptureDevice.requestAccess(for: .audio)
                guard let self, self.activeID == id else { return }
                if granted {
                    self.startEngine(sampleRateHz: sampleRateHz, id: id)
                } else {
                    self.onDenied?()
                }
            }
        default:
            onDenied?()
        }
    }

    func stop() {
        activeID = UUID()
        if let observer = deviceObserver {
            NotificationCenter.default.removeObserver(observer)
            deviceObserver = nil
        }
        if let engine {
            engine.stop()
            if tapInstalled {
                engine.inputNode.removeTap(onBus: 0)
                tapInstalled = false
            }
        }
        engine = nil
    }

    private func startEngine(sampleRateHz: Int, id: UUID) {
        let engine = AVAudioEngine()
        let input = engine.inputNode
        let hardware = input.outputFormat(forBus: 0)
        guard hardware.sampleRate > 0, hardware.channelCount > 0,
              let target = AVAudioFormat(
                  commonFormat: .pcmFormatInt16,
                  sampleRate: Double(sampleRateHz),
                  channels: 1,
                  interleaved: true
              ),
              let converter = AVAudioConverter(from: hardware, to: target) else {
            onFailed?()
            return
        }
        let tapSize = AVAudioFrameCount(max(256, hardware.sampleRate * 0.05))
        input.installTap(onBus: 0, bufferSize: tapSize, format: hardware) { [weak self] buffer, _ in
            // Audio callback thread: copy and convert to PCM16 LE mono, then hop to main queue.
            let ratio = target.sampleRate / buffer.format.sampleRate
            let capacity = AVAudioFrameCount(ceil(Double(buffer.frameLength) * ratio) + 32)
            guard capacity > 0,
                  let output = AVAudioPCMBuffer(pcmFormat: target, frameCapacity: capacity) else { return }
            var energy: Float = 0
            if let ch = buffer.floatChannelData?[0], buffer.frameLength > 0 {
                let count = Int(buffer.frameLength)
                var sum: Float = 0
                for i in 0..<count { sum += ch[i] * ch[i] }
                energy = sqrt(sum / Float(count))
            }
            var supplied = false
            var error: NSError?
            converter.convert(to: output, error: &error) { _, status in
                if supplied { status.pointee = .noDataNow; return nil }
                supplied = true
                status.pointee = .haveData
                return buffer
            }
            guard error == nil, output.frameLength > 0,
                  let int16Ptr = output.int16ChannelData?[0] else { return }
            let byteCount = Int(output.frameLength) * MemoryLayout<Int16>.size
            let copy = Data(bytes: int16Ptr, count: byteCount)
            DispatchQueue.main.async {
                guard let self, self.activeID == id else { return }
                self.onPCM?(copy, energy)
            }
        }
        tapInstalled = true
        self.engine = engine
        deviceObserver = NotificationCenter.default.addObserver(
            forName: .AVAudioEngineConfigurationChange,
            object: engine,
            queue: .main
        ) { [weak self] _ in
            guard let self, self.activeID == id else { return }
            self.stop()
            self.onDeviceLost?()
        }
        do {
            engine.prepare()
            try engine.start()
        } catch {
            stop()
            onFailed?()
        }
    }
}

// MARK: - CloudSpeechSource

/// Cloud-only `SpeechSource`. Never falls back to Apple on-device Speech.
/// All calls and callbacks run on the main thread.
final class CloudSpeechSource: SpeechSource, SpeechStatusSource, SpeechStateSource {
    let provider: CloudSpeechProvider
    var providerDisplayName: String? { provider.displayName }

    private(set) var isListening = false
    private(set) var state: SpeechSourceState = .idle {
        didSet {
            if state != oldValue {
                onState?(state)
            }
        }
    }
    var onEvent: ((SpeechEvent) -> Void)?
    var onStatus: ((String?) -> Void)?
    var onState: ((SpeechSourceState) -> Void)?
    var onLog: ((CloudSpeechLogEvent) -> Void)?

    private let adapter: CloudSpeechAdapter
    private let socketFactory: CloudSpeechSocketFactory
    private let mic: CloudSpeechMic
    private let credentialProvider: () -> String?
    private let consentChecker: () -> Bool
    private let isScreenLocked: () -> Bool
    private let ledger: CloudSpendLedger
    private let fixedRunID: String?
    private var runID = ""
    private let clock: () -> TimeInterval

    private var socket: CloudSpeechSocket?
    private var buffer: CloudSpeechAudioBuffer
    private var mapper = CloudSpeechEventMapper()
    private var activityGate = SpeechActivityGate()
    private var sessionGeneration: Int = 0
    private var activeReservationID: String?
    private var activeReservationBoundMicroUSD: Int = 0
    private var activeReservationSentAudio = false
    private var reservedSecondsCovered: Double = 0
    private var activeSecretForScrubbing: String?
    private var sessionStartedAt: TimeInterval = 0
    private var connectStartedAt: TimeInterval = 0
    private var lastActivityAt: TimeInterval = 0
    private var lastVoiceAt: TimeInterval = 0
    private var awaitingFinalSince: TimeInterval?
    private var speechEndedAtClock: TimeInterval?
    /// Commits whose final has not arrived yet.
    private var pendingFinals = 0
    /// Words were shown that no final has confirmed yet.
    private var partialOutstanding = false
    private var lastTextAt: TimeInterval = 0
    private var loudestWhileConnecting: Float = 0
    private var totalAudioBytesSent: Int = 0
    private var totalAudioSecondsSent: Double = 0
    private var audioChunkCommitted = false
    // Usage reported and audio sent under the open reservation.
    private var sliceReportedMicroUSD = 0
    private var sliceReportCount = 0
    private var sliceUsageUnknown = false
    private var sliceSecondsSent: Double = 0
    private var sliceSecondsAtLastReport: Double = 0
    private var failureCount = 0
    private var backoffUntil: TimeInterval = 0
    private var timer: Timer?

    init(
        provider: CloudSpeechProvider,
        adapter: CloudSpeechAdapter? = nil,
        socketFactory: CloudSpeechSocketFactory = URLSessionCloudSpeechSocketFactory(),
        mic: CloudSpeechMic = AVAudioEngineCloudMic(),
        credentialProvider: @escaping () -> String?,
        consentChecker: @escaping () -> Bool,
        ledger: CloudSpendLedger,
        runID: String? = nil,
        isScreenLocked: @escaping () -> Bool = {
            let session = CGSessionCopyCurrentDictionary() as? [String: Any]
            return session?["CGSSessionScreenIsLocked"] as? Bool == true
        },
        clock: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }
    ) {
        self.provider = provider
        self.adapter = adapter ?? CloudSpeechAdapterFactory.make(for: provider)
        self.socketFactory = socketFactory
        self.mic = mic
        self.credentialProvider = credentialProvider
        self.consentChecker = consentChecker
        self.ledger = ledger
        self.fixedRunID = runID
        self.isScreenLocked = isScreenLocked
        self.clock = clock
        self.buffer = CloudSpeechAudioBuffer(provider: provider)
    }

    deinit {
        timer?.invalidate()
        socket?.close(code: 1000)
        mic.stop()
        buffer.clear()
    }

    var currentSessionGeneration: Int { sessionGeneration }
    var currentUtteranceGeneration: Int { mapper.utteranceGeneration }
    var currentBufferedBytes: Int { buffer.byteCount }
    var currentFailureCount: Int { failureCount }

    func start() {
        guard state != .connecting, state != .listening, state != .sending else { return }

        sessionStartedAt = 0
        totalAudioBytesSent = 0

        // 1. Pre-flight guards: zero sockets and zero mic starts on any failure.
        guard !isScreenLocked() else {
            emitFailure(state: .stopped, reason: .locked, status: "Screen is locked.", errorCode: "screen_locked", countBackoff: false)
            return
        }
        let now = clock()
        guard now >= backoffUntil else {
            let wait = Int(ceil(backoffUntil - now))
            emitFailure(state: .lost, reason: .failed, status: "Waiting \(wait)s after a speech error. Tap the mic again shortly.", errorCode: "backoff_active", countBackoff: false)
            return
        }
        guard consentChecker() else {
            emitFailure(state: .stopped, reason: .unavailable, status: "Consent is required for \(provider.displayName). Typing still works.", errorCode: "consent_required", countBackoff: false)
            return
        }
        guard let apiKey = credentialProvider()?.trimmingCharacters(in: .whitespacesAndNewlines),
              !apiKey.isEmpty else {
            emitFailure(state: .stopped, reason: .unavailable, status: "No API key stored for \(provider.displayName). Typing still works.", errorCode: "missing_credential", countBackoff: false)
            return
        }
        guard let request = adapter.makeConnectRequest(apiKey: apiKey),
              let url = request.url,
              url.scheme == "wss",
              url.host == provider.allowedHost else {
            emitFailure(state: .lost, reason: .unavailable, status: "Invalid endpoint for \(provider.displayName). Typing still works.", errorCode: "invalid_endpoint", countBackoff: false)
            return
        }

        // 2. Reserve first bounded spend slice (60 s worst-case) BEFORE opening socket or mic.
        // Each listening session is its own run: a run's limits never reset, so a
        // shared one would refuse speech for good after a few minutes of use.
        runID = fixedRunID ?? "speech-\(UUID().uuidString.lowercased())"
        ledger.ensureRun(runID: runID)
        guard let firstResID = reserveNextSlice() else {
            return
        }

        // 3. Begin new session generation.
        sessionGeneration += 1
        let gen = sessionGeneration
        activeSecretForScrubbing = apiKey
        adapter.reset()
        mapper.startNewSession()
        buffer.clear()
        activityGate = SpeechActivityGate()
        sessionStartedAt = now
        connectStartedAt = now
        lastActivityAt = now
        lastVoiceAt = 0
        awaitingFinalSince = nil
        speechEndedAtClock = nil
        totalAudioSecondsSent = 0
        audioChunkCommitted = false
        pendingFinals = 0
        partialOutstanding = false
        lastTextAt = now
        loudestWhileConnecting = 0
        reservedSecondsCovered = Double(provider.reservationChunkSeconds)
        activeReservationID = firstResID
        activeReservationSentAudio = false
        isListening = false
        state = .connecting
        onStatus?("Connecting to \(provider.displayName)…")
        emitLog(state: .connecting)

        // 4. Open socket and wire handlers scoped to this generation.
        guard let createdSocket = socketFactory.makeSocket(request: request, allowedHost: provider.allowedHost) else {
            releaseOrSettleReservation()
            emitFailure(state: .lost, reason: .unavailable, status: "Could not open connection to \(provider.displayName). Typing still works.", errorCode: "socket_unavailable", countBackoff: true)
            return
        }
        socket = createdSocket
        createdSocket.onOpen = { [weak self] in
            guard let self, self.sessionGeneration == gen else { return }
            for msg in self.adapter.initialClientMessages() {
                self.socket?.send(data: msg)
            }
        }
        createdSocket.onMessage = { [weak self] data in
            guard let self, self.sessionGeneration == gen else { return }
            self.handleServerMessage(data, generation: gen)
        }
        createdSocket.onClose = { [weak self] code, clean in
            guard let self, self.sessionGeneration == gen else { return }
            if clean && self.state == .stopped { return }
            self.handleLoss(errorCode: "closed_\(code ?? -1)")
        }
        createdSocket.onError = { [weak self] code in
            guard let self, self.sessionGeneration == gen else { return }
            self.handleLoss(errorCode: code)
        }

        // 5. Wire mic handlers scoped to this generation.
        mic.onPCM = { [weak self] pcm, energy in
            guard let self, self.sessionGeneration == gen else { return }
            self.handleMicPCM(pcm, energy: energy, generation: gen)
        }
        mic.onDeviceLost = { [weak self] in
            guard let self, self.sessionGeneration == gen else { return }
            self.teardown(finalState: .lost, reason: .deviceLost, status: "Microphone changed. Tap the mic to resume.", errorCode: "device_lost", countBackoff: false)
        }
        mic.onDenied = { [weak self] in
            guard let self, self.sessionGeneration == gen else { return }
            self.teardown(finalState: .stopped, reason: .denied, status: "Microphone access is off.", errorCode: "mic_denied", countBackoff: false)
        }
        mic.onFailed = { [weak self] in
            guard let self, self.sessionGeneration == gen else { return }
            self.teardown(finalState: .lost, reason: .failed, status: "Microphone failed to start. Typing still works.", errorCode: "mic_failed", countBackoff: true)
        }

        createdSocket.open()
        guard sessionGeneration == gen else { return }
        mic.start(sampleRateHz: provider.sampleRateHz)
        guard sessionGeneration == gen else { return }
        startTimer(generation: gen)
    }

    func stop() {
        guard state == .connecting || state == .listening || state == .sending else { return }
        if let clear = adapter.encodeClearAudio() {
            socket?.send(data: clear)
        }
        teardown(finalState: .stopped, reason: .stopped, status: nil, errorCode: nil, countBackoff: false)
    }

    /// Periodic check driven by `Timer` (and directly callable in fake-clock tests).
    func checkTimeouts() {
        guard state == .connecting || state == .listening || state == .sending else { return }
        let now = clock()
        if isScreenLocked() {
            teardown(finalState: .stopped, reason: .locked, status: "Screen is locked.", errorCode: "screen_locked", countBackoff: false)
            return
        }
        if state == .connecting, now - connectStartedAt >= provider.connectTimeoutSeconds {
            handleLoss(errorCode: "connect_timeout", status: "\(provider.displayName) took too long to connect. Typing still works.")
            return
        }
        if now - sessionStartedAt >= provider.maxSessionSeconds {
            teardown(finalState: .stopped, reason: .stopped, status: "Stopped after maximum session duration (\(Int(provider.maxSessionSeconds))s).", errorCode: "session_timeout", countBackoff: false)
            return
        }
        if let waitingSince = awaitingFinalSince, now - waitingSince >= provider.finalTimeoutSeconds,
           !partialOutstanding {
            // A cough or a click: nothing was recognized, so nothing is missing.
            pendingFinals = 0
            awaitingFinalSince = nil
            speechEndedAtClock = nil
            if state == .sending { state = .listening }
        }
        if let waitingSince = awaitingFinalSince, now - waitingSince >= provider.finalTimeoutSeconds {
            handleLoss(errorCode: "final_timeout", status: "\(provider.displayName) did not finish transcribing in time. Typing still works.")
            return
        }
        if now - lastActivityAt >= provider.silenceTimeoutSeconds {
            teardown(finalState: .stopped, reason: .silence, status: "Stopped after \(Int(provider.silenceTimeoutSeconds))s without speech.", errorCode: "silence_timeout", countBackoff: false)
            return
        }
    }

    // MARK: - Internal Event Handling

    private func handleServerMessage(_ data: Data, generation: Int) {
        let events = adapter.parseServerMessage(data)
        for event in events {
            guard sessionGeneration == generation else { return }
            switch event {
            case .sessionReady:
                guard state == .connecting else { continue }
                state = .listening
                isListening = true
                onStatus?(nil)
                emitLog(state: .listening, durationMs: Int((clock() - connectStartedAt) * 1_000))
                for ev in mapper.map(event, nowAudioSeconds: totalAudioSecondsSent) {
                    onEvent?(ev)
                }
                flushBufferedAudio()

            case .usage(let usage):
                if usage.known, let cost = usage.costMicroUSD {
                    let (sum, overflow) = sliceReportedMicroUSD.addingReportingOverflow(cost)
                    sliceReportedMicroUSD = overflow ? Int.max : sum
                    sliceReportCount += 1
                    sliceSecondsAtLastReport = sliceSecondsSent
                } else {
                    sliceUsageUnknown = true
                }

            case .error(let code, _):
                let scrubbed = CloudSpeechKeySanitizer.scrub(code, secret: activeSecretForScrubbing)
                let msg = scrubbed == "unexpected_tool_call"
                    ? "\(provider.displayName) tried to run a tool and was stopped. Typing still works."
                    : "Lost connection to \(provider.displayName) (\(scrubbed)). Typing still works."
                handleLoss(errorCode: scrubbed, status: scrubbed == "invalid_api_key" ? nil : msg)
                return

            case .closed(let code, let clean):
                if !clean {
                    handleLoss(errorCode: "closed_\(code ?? -1)")
                }
                return

            case .partial(let text, _, _, _):
                let mapped = mapper.map(event, nowAudioSeconds: totalAudioSecondsSent)
                if !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty, !mapped.isEmpty {
                    lastActivityAt = clock()
                    lastTextAt = lastActivityAt
                    partialOutstanding = true
                }
                mapped.forEach { onEvent?($0) }

            case .final(let text, _, _, _):
                if !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                    lastActivityAt = clock()
                }
                let mapped = mapper.map(event, nowAudioSeconds: totalAudioSecondsSent)
                let delayMs: Int?
                if let endedAt = speechEndedAtClock {
                    delayMs = max(0, Int((clock() - endedAt) * 1_000))
                } else {
                    delayMs = nil
                }
                pendingFinals = max(0, pendingFinals - 1)
                partialOutstanding = mapper.hasOpenItems
                if pendingFinals == 0 {
                    awaitingFinalSince = nil
                    speechEndedAtClock = nil
                    if state == .sending { state = .listening }
                } else {
                    awaitingFinalSince = clock()
                }
                emitLog(state: .listening, endpointDelayMs: delayMs)
                mapped.forEach { onEvent?($0) }

            case .speechStarted, .speechEnded:
                // Only informative: this app decides when an utterance ends.
                break
            }
        }
    }

    private func handleMicPCM(_ pcm: Data, energy: Float, generation: Int) {
        guard sessionGeneration == generation,
              state == .connecting || state == .listening || state == .sending else { return }
        let now = clock()
        onEvent?(.level(energy))

        if state == .connecting {
            // Consent, key, and initial reservation were already verified in start().
            if activityGate.isVoice(energy, at: now) { lastVoiceAt = now }
            loudestWhileConnecting = max(loudestWhileConnecting, energy)
            // A slow connection while nobody has spoken loses nothing.
            if loudestWhileConnecting < 0.02 { buffer.dropOldest(toFit: pcm.count) }
            if !buffer.append(pcm) {
                teardown(
                    finalState: .lost,
                    reason: .failed,
                    status: "Audio buffer overflowed while connecting to \(provider.displayName). Tap the mic to try again.",
                    errorCode: "buffer_overflow",
                    countBackoff: true
                )
            }
            return
        }

        // Send audio live once session is ready.
        sendPCMChunk(pcm)
        guard sessionGeneration == generation else { return }
        if activityGate.isVoice(energy, at: now) {
            lastVoiceAt = now
            audioChunkCommitted = false
        }
        // End the utterance after a pause, or when sound goes on without new words.
        // Each utterance is committed once: only new speech allows another commit.
        let paused = lastVoiceAt > 0 && now - lastVoiceAt >= 0.6
        let onlyNoise = partialOutstanding && now - lastTextAt >= 3
        if !audioChunkCommitted, paused || onlyNoise {
            if let commit = adapter.encodeCommitAudio() {
                audioChunkCommitted = true
                pendingFinals += 1
                lastTextAt = now
                awaitingFinalSince = now
                speechEndedAtClock = now
                state = .sending
                socket?.send(data: commit)
                emitLog(state: .sending)
            }
        }
    }

    private func flushBufferedAudio() {
        let pending = buffer.drainAll()
        for chunk in pending {
            sendPCMChunk(chunk)
            guard state == .listening || state == .sending else { return }
        }
    }

    private func sendPCMChunk(_ pcm: Data) {
        guard !pcm.isEmpty, let socket else { return }
        let chunkSeconds = Double(pcm.count) / Double(provider.bytesPerSecond)
        // Ensure spend reservation covers the upcoming audio before sending a byte.
        if totalAudioSecondsSent + chunkSeconds > reservedSecondsCovered {
            settleCurrentReservation()
            guard let nextResID = reserveNextSlice() else {
                return
            }
            activeReservationID = nextResID
            activeReservationSentAudio = false
            reservedSecondsCovered += Double(provider.reservationChunkSeconds)
        }
        guard let encoded = adapter.encodeAudioChunk(pcm) else { return }
        activeReservationSentAudio = true
        totalAudioBytesSent += pcm.count
        totalAudioSecondsSent += chunkSeconds
        sliceSecondsSent += chunkSeconds
        socket.send(data: encoded)
    }

    // MARK: - Spend Ledger Accounting

    private func reserveNextSlice() -> String? {
        guard let bound = CloudSpeechPricing.worstCaseReservationMicroUSD(
            provider: provider,
            durationSeconds: provider.reservationChunkSeconds
        ) else {
            teardown(finalState: .lost, reason: .failed, status: "Pricing is unavailable for \(provider.displayName). Typing still works.", errorCode: "unknown_price", countBackoff: false)
            return nil
        }
        let reqID = "sp-\(UUID().uuidString.lowercased())"
        // Another provider's rate limit does not concern speech, and an open mic
        // must not take one of the planner's simultaneous call slots.
        switch ledger.reserve(requestID: reqID, runID: runID, upperBoundMicroUSD: bound, enforceRetryAfter: false) {
        case .success:
            ledger.releaseCallSlot(requestID: reqID)
            activeReservationBoundMicroUSD = bound
            return reqID
        case .failure(let refusal):
            teardown(finalState: .stopped, reason: .failed, status: refusal.userMessage, errorCode: refusal.rawValue, countBackoff: false)
            return nil
        }
    }

    private func releaseOrSettleReservation() {
        guard let reqID = activeReservationID else { return }
        activeReservationID = nil
        if !activeReservationSentAudio {
            ledger.releaseUnused(requestID: reqID)
        } else if let cost = settledSliceMicroUSD() {
            ledger.settle(requestID: reqID, usage: CloudPlannerUsage.known(
                freshInputTokens: 0,
                cacheWrite5mTokens: 0,
                cacheReadTokens: 0,
                outputTokens: 0,
                costBasis: .meteredAPI,
                model: provider.modelID,
                costMicroUSD: cost,
                isFinal: true
            ))
        } else {
            // Unknown usage is ALWAYS charged at its reserved upper bound.
            ledger.markUnknown(requestID: reqID)
        }
        activeReservationSentAudio = false
        activeReservationBoundMicroUSD = 0
        sliceReportedMicroUSD = 0
        sliceReportCount = 0
        sliceUsageUnknown = false
        sliceSecondsSent = 0
        sliceSecondsAtLastReport = 0
    }

    /// Cost of the open reservation, or nil when it must stay at its upper bound.
    /// Reports cover one utterance each, so they are added up. Audio sent after
    /// the last report is priced at the worst case, and the total is never below
    /// the plain price of the audio that left this Mac.
    private func settledSliceMicroUSD() -> Int? {
        guard sliceReportCount > 0, !sliceUsageUnknown, pendingFinals == 0, !partialOutstanding,
              let floor = CloudSpeechPricing.computeCostMicroUSD(
                  provider: provider,
                  audioInputSeconds: sliceSecondsSent,
                  inputAudioTokens: Int((sliceSecondsSent * Double(CloudSpeechPricing.geminiAudioTokensPerSecond)).rounded(.up))
              ) else { return nil }
        let tailSeconds = max(0, sliceSecondsSent - sliceSecondsAtLastReport)
        let tail = Int((Double(activeReservationBoundMicroUSD) * tailSeconds
            / Double(provider.reservationChunkSeconds)).rounded(.up))
        let (sum, overflow) = sliceReportedMicroUSD.addingReportingOverflow(tail)
        let cost = max(floor, sum)
        // Google does not say whether its counts are per turn or for the session so
        // far. A sum above the worst case means they overlap: keep the worst case.
        if overflow || (provider == .gemini && cost > activeReservationBoundMicroUSD) { return nil }
        return cost
    }

    private func settleCurrentReservation() {
        releaseOrSettleReservation()
    }

    // MARK: - Loss, Teardown & Backoff

    private func handleLoss(errorCode: String, status: String? = nil) {
        let scrubbedCode = CloudSpeechKeySanitizer.scrub(errorCode, secret: activeSecretForScrubbing)
        let message = CloudSpeechKeySanitizer.scrub(
            status ?? (["key_rejected", "invalid_api_key"].contains(errorCode)
                ? "\(provider.displayName) did not accept the API key. Typing still works."
                : "Lost connection to \(provider.displayName). Typing still works."),
            secret: activeSecretForScrubbing
        )
        teardown(finalState: .lost, reason: .failed, status: message, errorCode: scrubbedCode, countBackoff: true)
    }

    private func teardown(
        finalState: SpeechSourceState,
        reason: SpeechEndReason,
        status: String?,
        errorCode: String?,
        countBackoff: Bool
    ) {
        // Advance generation first so any late async callback is dropped.
        sessionGeneration += 1
        mapper.markStopped()
        timer?.invalidate()
        timer = nil
        mic.stop()
        socket?.close(code: 1000)
        socket = nil
        buffer.clear()
        releaseOrSettleReservation()
        if countBackoff {
            failureCount += 1
            let delay = min(30.0, pow(2.0, Double(min(failureCount - 1, 5))))
            backoffUntil = clock() + delay
        } else if reason == .stopped {
            failureCount = 0
        }
        let durationMs = sessionStartedAt > 0 ? Int((clock() - sessionStartedAt) * 1_000) : nil
        let scrubbedStatus = status.map { CloudSpeechKeySanitizer.scrub($0, secret: activeSecretForScrubbing) }
        activeSecretForScrubbing = nil
        isListening = false
        state = finalState
        emitLog(state: finalState, durationMs: durationMs, errorCode: errorCode)
        onStatus?(scrubbedStatus)
        onEvent?(.ended(reason: reason))
    }

    private func emitFailure(
        state: SpeechSourceState,
        reason: SpeechEndReason,
        status: String,
        errorCode: String,
        countBackoff: Bool
    ) {
        if countBackoff {
            failureCount += 1
            let delay = min(30.0, pow(2.0, Double(min(failureCount - 1, 5))))
            backoffUntil = clock() + delay
        }
        self.state = state
        emitLog(state: state, errorCode: errorCode)
        onStatus?(status)
        onEvent?(.ended(reason: reason))
    }

    private func emitLog(
        state: SpeechSourceState,
        durationMs: Int? = nil,
        errorCode: String? = nil,
        endpointDelayMs: Int? = nil
    ) {
        onLog?(CloudSpeechLogEvent(
            provider: provider,
            state: state,
            sessionGeneration: sessionGeneration,
            utteranceGeneration: mapper.utteranceGeneration,
            durationMs: durationMs,
            byteCount: totalAudioBytesSent,
            errorCode: errorCode,
            endpointDelayMs: endpointDelayMs
        ))
    }

    private func startTimer(generation: Int) {
        timer?.invalidate()
        let created = Timer(timeInterval: 0.25, repeats: true) { [weak self] _ in
            guard let self, self.sessionGeneration == generation else { return }
            self.checkTimeouts()
        }
        RunLoop.main.add(created, forMode: .common)
        timer = created
    }
}

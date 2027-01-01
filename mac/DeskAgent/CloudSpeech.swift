import CoreFoundation
import Foundation

// Cloud speech core types, pricing, bounded in-memory audio buffer,
// consent/mode settings, key sanitization, and event mapping.
// Deliberately imports NO Speech, AVFoundation, or AppKit frameworks so
// cloud and typed-only modes never touch Apple's on-device Speech framework.

// MARK: - Mode & Provider

enum SpeechInputMode: String, Equatable, CaseIterable {
    case onDevice = "on_device"
    case cloud
    case typedOnly = "typed_only"

    var displayName: String {
        switch self {
        case .onDevice: return "On-Device (Mac only)"
        case .cloud: return "Cloud"
        case .typedOnly: return "Typed Only (Mic Off)"
        }
    }
}

enum CloudSpeechProvider: String, Equatable, CaseIterable {
    case openai
    case gemini

    var displayName: String {
        switch self {
        case .openai: return "OpenAI Realtime"
        case .gemini: return "Gemini Live"
        }
    }

    /// Separate Keychain account IDs from `SessionController.apiKeyID`.
    var keyID: String {
        switch self {
        case .openai: return "deskagent.openai.realtime.api_key.v1"
        case .gemini: return "deskagent.gemini.live.api_key.v1"
        }
    }

    var modelID: String {
        switch self {
        case .openai: return CloudSpeechPricing.openAIModel
        case .gemini: return CloudSpeechPricing.geminiModel
        }
    }

    var allowedHost: String {
        switch self {
        case .openai: return "api.openai.com"
        case .gemini: return "generativelanguage.googleapis.com"
        }
    }

    /// Pinned WSS endpoints from official documentation (queried 2026-12-31).
    /// Credentials are NEVER placed in the URL.
    var endpointURL: URL {
        switch self {
        case .openai:
            return URL(string: "wss://api.openai.com/v1/realtime?intent=transcription")!
        case .gemini:
            return URL(string: "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent")!
        }
    }

    /// PCM16 LE mono input sample rate required by the provider.
    var sampleRateHz: Int {
        switch self {
        case .openai: return 24_000
        case .gemini: return 16_000
        }
    }

    /// Bounded in-memory audio buffer while connecting: 2,000 ms.
    /// Captures opening words during a typical TLS + WebSocket handshake
    /// (300-1,200 ms) while strictly bounding memory:
    ///   - OpenAI (24 kHz mono PCM16): 96,000 bytes
    ///   - Gemini (16 kHz mono PCM16): 64,000 bytes
    var maxBufferMs: Int { 2_000 }

    /// Duration of each audio chunk reserved/sent.
    var chunkDurationMs: Int { 100 }

    /// Connect handshake timeout before failing closed.
    var connectTimeoutSeconds: TimeInterval { 10.0 }

    /// Wait limit for a final transcript after speech ends.
    var finalTimeoutSeconds: TimeInterval { 5.0 }

    /// Quiet period before stopping the paid stream (shorter than on-device 120 s
    /// because cloud audio streams accrue cost during silence).
    var silenceTimeoutSeconds: TimeInterval { 30.0 }

    /// Maximum duration of a single listening session (prevents runaway streams).
    var maxSessionSeconds: TimeInterval { 120.0 }

    /// Audio reservation slice duration in seconds.
    var reservationChunkSeconds: Int { 60 }

    var bytesPerSecond: Int { sampleRateHz * 2 }

    var maxBufferBytes: Int { (bytesPerSecond * maxBufferMs) / 1_000 }
}

// MARK: - Unified Internal Event Format

struct CloudSpeechUsage: Equatable {
    let provider: CloudSpeechProvider
    let model: String
    let audioInputSeconds: Double
    let inputAudioTokens: Int
    let inputTextTokens: Int
    let outputAudioTokens: Int
    let outputTextTokens: Int
    let thinkingTokens: Int
    let known: Bool
    let costMicroUSD: Int?

    static func unknown(
        provider: CloudSpeechProvider,
        audioInputSeconds: Double = 0
    ) -> CloudSpeechUsage {
        CloudSpeechUsage(
            provider: provider,
            model: provider.modelID,
            audioInputSeconds: max(0, audioInputSeconds),
            inputAudioTokens: 0,
            inputTextTokens: 0,
            outputAudioTokens: 0,
            outputTextTokens: 0,
            thinkingTokens: 0,
            known: false,
            costMicroUSD: nil
        )
    }
}

enum CloudSpeechEvent: Equatable {
    case sessionReady
    case speechStarted(audioMs: Double)
    case partial(text: String, itemID: String, startMs: Double, endMs: Double)
    case final(text: String, itemID: String, startMs: Double, endMs: Double)
    case speechEnded(audioMs: Double)
    case usage(CloudSpeechUsage)
    case error(code: String, retryable: Bool)
    case closed(code: Int?, clean: Bool)
}

enum CloudSpeechError: Error, Equatable {
    case consentRequired
    case missingCredential
    case invalidEndpoint
    case spendRefused(CloudSpendRefusal)
    case unknownPrice
    case bufferOverflow
    case protocolViolation(String)
    case connectTimeout
    case finalTimeout
    case sessionTimeout
    case backoffActive
    case connectionLost(String)
    case screenLocked
    case micDenied
    case micUnavailable
    case deviceLost
}

// MARK: - Pricing (kept equal to bench/pricing.py, queried 2026-12-31)

/// Pinned cloud speech rates matching `bench/pricing.py`.
/// Sources (queried 2026-12-31):
///   - OpenAI Realtime transcription (`gpt-live-transcribe`):
///     https://developers.openai.com/api/docs/pricing ($0.017 / minute audio input)
///   - Gemini Live API transcription (`gemini-transcribe-live-1`):
///     https://aistudio.google.com/docs/pricing
///     ($2.50 / 1M audio input tokens, $15.00 / 1M text output tokens, paid tier;
///      25 audio tokens per second per the model page)
enum CloudSpeechPricing {
    static let pricingDate = "2026-12-31"
    static let openAIModel = "gpt-live-transcribe"
    static let geminiModel = "models/gemini-transcribe-live-1"
    static let openAISourceURL = "https://developers.openai.com/api/docs/pricing"
    static let geminiSourceURL = "https://aistudio.google.com/docs/pricing"

    private static let posix = Locale(identifier: "en_US_POSIX")

    /// OpenAI `gpt-live-transcribe`: $0.017 per minute = 17,000 micro-USD per minute.
    static let openAIUSDPerMinute = Decimal(string: "0.017", locale: posix)!

    /// Gemini USD per million tokens (= micro-USD per token).
    static let geminiInputUSDPerMillion = Decimal(string: "2.50", locale: posix)!
    static let geminiOutputUSDPerMillion = Decimal(string: "15.00", locale: posix)!
    static let geminiAudioTokensPerSecond = 25

    /// Exact settled cost in micro-USD using single ROUND_HALF_UP rounding
    /// matching `bench/pricing.py:compute_speech_cost_micro_usd`.
    static func computeCostMicroUSD(
        provider: CloudSpeechProvider,
        audioInputSeconds: Double = 0,
        inputAudioTokens: Int = 0,
        inputTextTokens: Int = 0,
        outputAudioTokens: Int = 0,
        outputTextTokens: Int = 0,
        thinkingTokens: Int = 0
    ) -> Int? {
        guard audioInputSeconds.isFinite, audioInputSeconds >= 0,
              inputAudioTokens >= 0, inputTextTokens >= 0,
              outputAudioTokens >= 0, outputTextTokens >= 0,
              thinkingTokens >= 0 else {
            return nil
        }
        switch provider {
        case .openai:
            let minutes = Decimal(string: String(format: "%.6f", locale: posix, audioInputSeconds), locale: posix)! / Decimal(60)
            let exact = minutes * openAIUSDPerMinute * Decimal(1_000_000)
            return roundToInt(exact, mode: .plain)
        case .gemini:
            // The model takes audio and returns text; anything else it might report
            // is charged at the same two rates rather than ignored.
            let exact =
                (Decimal(inputAudioTokens) + Decimal(inputTextTokens)) * geminiInputUSDPerMillion
                + (Decimal(outputAudioTokens) + Decimal(outputTextTokens) + Decimal(thinkingTokens))
                * geminiOutputUSDPerMillion
            return roundToInt(exact, mode: .plain)
        }
    }

    /// Conservative worst-case reservation bound before sending audio, using
    /// ceiling rounding matching `bench/pricing.py:speech_worst_case_reservation_micro_usd`.
    /// For Gemini, reserves twice the documented audio tokens (the docs name both
    /// 25 and 32 per second and do not rule out re-billed context) and 400 text
    /// tokens per minute (the docs estimate 175).
    static func worstCaseReservationMicroUSD(
        provider: CloudSpeechProvider,
        durationSeconds: Int = 60
    ) -> Int? {
        guard durationSeconds > 0 else { return nil }
        switch provider {
        case .openai:
            let minutes = Decimal(durationSeconds) / Decimal(60)
            let exact = minutes * openAIUSDPerMinute * Decimal(1_000_000)
            return roundToInt(exact, mode: .up)
        case .gemini:
            let audioTokens = durationSeconds * geminiAudioTokensPerSecond * 2
            let outputTokens = (durationSeconds * 400 + 59) / 60
            let exact = Decimal(audioTokens) * geminiInputUSDPerMillion
                + Decimal(outputTokens) * geminiOutputUSDPerMillion
            return roundToInt(exact, mode: .up)
        }
    }

    private static func roundToInt(_ value: Decimal, mode: NSDecimalNumber.RoundingMode) -> Int {
        var input = value
        var output = Decimal()
        NSDecimalRound(&output, &input, 0, mode)
        return NSDecimalNumber(decimal: output).intValue
    }
}

// MARK: - Settings & Per-Provider Consent (fail closed, default on-device)

enum CloudSpeechSettings {
    static let modeKey = "speechInputMode"
    static let providerKey = "cloudSpeechProvider"
    static let consentProviderKey = "cloudSpeechConsentProvider"

    /// Default is `.onDevice` (today's behaviour unchanged).
    /// Malformed values fail closed to `.typedOnly` so a typo in a stored
    /// privacy setting never silently starts another speech engine.
    static func mode(in defaults: UserDefaults = .standard) -> SpeechInputMode {
        guard let raw = defaults.object(forKey: modeKey) else { return .onDevice }
        guard let str = raw as? String, let parsed = SpeechInputMode(rawValue: str) else {
            return .typedOnly
        }
        return parsed
    }

    static func setMode(_ mode: SpeechInputMode, in defaults: UserDefaults = .standard) {
        if mode == .onDevice {
            defaults.removeObject(forKey: modeKey)
            revokeConsent(in: defaults)
        } else {
            defaults.set(mode.rawValue, forKey: modeKey)
            if mode == .typedOnly {
                revokeConsent(in: defaults)
            }
        }
    }

    static func provider(in defaults: UserDefaults = .standard) -> CloudSpeechProvider? {
        guard let str = defaults.object(forKey: providerKey) as? String else { return nil }
        return CloudSpeechProvider(rawValue: str)
    }

    /// Changing provider ALWAYS clears prior consent so the owner must consent
    /// again for the newly selected provider.
    static func setProvider(_ provider: CloudSpeechProvider?, in defaults: UserDefaults = .standard) {
        let existing = Self.provider(in: defaults)
        if existing != provider {
            revokeConsent(in: defaults)
        }
        if let provider {
            defaults.set(provider.rawValue, forKey: providerKey)
        } else {
            defaults.removeObject(forKey: providerKey)
        }
    }

    static func consentedProvider(in defaults: UserDefaults = .standard) -> CloudSpeechProvider? {
        guard let str = defaults.object(forKey: consentProviderKey) as? String else { return nil }
        return CloudSpeechProvider(rawValue: str)
    }

    static func hasConsent(for provider: CloudSpeechProvider, in defaults: UserDefaults = .standard) -> Bool {
        consentedProvider(in: defaults) == provider
    }

    static func grantConsent(for provider: CloudSpeechProvider, in defaults: UserDefaults = .standard) {
        defaults.set(provider.rawValue, forKey: providerKey)
        defaults.set(provider.rawValue, forKey: consentProviderKey)
    }

    static func revokeConsent(in defaults: UserDefaults = .standard) {
        defaults.removeObject(forKey: consentProviderKey)
    }

    /// Exact consent dialog copy naming the provider, audio egress, and daily cap.
    static func consentDialogTitle(for provider: CloudSpeechProvider) -> String {
        "Turn on cloud speech with \(provider.displayName)?"
    }

    static func consentDialogMessage(
        for provider: CloudSpeechProvider,
        dailyCapMicroUSD: Int = CloudSpendLimits.defaultDailyCapMicroUSD
    ) -> String {
        "While the microphone is on, your microphone audio is sent to \(provider.displayName) (\(provider.allowedHost)) for transcription using your Keychain API key. " +
        "Audio is never saved to disk and never falls back to Apple on-device speech. " +
        "Shared daily spend limit: \(CloudSpendLimits.formatUSD(dailyCapMicroUSD))." + dataUseNote(for: provider)
    }

    /// https://aistudio.google.com/docs/terms (read 2026-12-31): content sent with an
    /// unpaid key may be used to improve Google products and read by reviewers.
    private static func dataUseNote(for provider: CloudSpeechProvider) -> String {
        guard provider == .gemini else { return "" }
        return " With a free Google API key, Google may use this audio to improve its products and people may review it. With a key from a billed project it does not."
    }
}

// MARK: - Parallel mode cloud voice forwarding (no second storage key)

extension ParallelModeSettings {
    /// Reuses `CloudSpeechSettings.mode` directly so there is only one speech setting.
    static func speechMode(in defaults: UserDefaults = .standard) -> SpeechInputMode {
        CloudSpeechSettings.mode(in: defaults)
    }

    static func isCloudVoiceEnabled(in defaults: UserDefaults = .standard) -> Bool {
        CloudSpeechSettings.mode(in: defaults) == .cloud
    }
}

// MARK: - Typed-Only Source & Mode Factory (never imports Speech)

final class TypedOnlySpeechSource: SpeechSource, SpeechStatusSource, SpeechStateSource {
    private(set) var isListening = false
    var onEvent: ((SpeechEvent) -> Void)?
    var onStatus: ((String?) -> Void)?
    var onState: ((SpeechSourceState) -> Void)?
    let providerDisplayName: String? = nil

    func start() {
        onStatus?("Typed-only mode: microphone is off.")
        onState?(.stopped)
        onEvent?(.ended(reason: .unavailable))
    }

    func stop() {
        isListening = false
        onState?(.stopped)
    }
}

enum SpeechModeFactory {
    /// Creates the active `SpeechSource` for the selected mode.
    /// In `.cloud` and `.typedOnly` modes, `onDeviceFactory` is NEVER invoked.
    static func make(
        mode: SpeechInputMode,
        onDeviceFactory: () -> SpeechSource,
        cloudFactory: () -> SpeechSource
    ) -> SpeechSource {
        switch mode {
        case .onDevice:
            return onDeviceFactory()
        case .cloud:
            return cloudFactory()
        case .typedOnly:
            return TypedOnlySpeechSource()
        }
    }
}

// MARK: - Key Sanitizer (canary defense for logs, errors, and status)

enum CloudSpeechKeySanitizer {
    static func scrub(_ text: String, secret: String?) -> String {
        var result = text
        if let secret, !secret.isEmpty {
            result = result.replacingOccurrences(of: secret, with: "[redacted]")
        }
        // Also strip common key-like bearer tokens/prefixes as defense in depth.
        result = result.replacingOccurrences(
            of: #"(?i)(authorization:\s*bearer\s+|bearer\s+|x-goog-api-key:\s*)[A-Za-z0-9._\-]+"#,
            with: "$1[redacted]",
            options: .regularExpression
        )
        return result
    }
}

// MARK: - Content-Free Log Entry (no words, no audio, no keys)

struct CloudSpeechLogEvent: Equatable {
    let provider: CloudSpeechProvider
    let state: SpeechSourceState
    let sessionGeneration: Int
    let utteranceGeneration: Int
    let durationMs: Int?
    let byteCount: Int
    let errorCode: String?
    let endpointDelayMs: Int?

    func dictionary() -> [String: Any] {
        var dict: [String: Any] = [
            "event": "cloud_speech",
            "provider": provider.rawValue,
            "state": state.rawValue,
            "session_generation": sessionGeneration,
            "utterance_generation": utteranceGeneration,
            "byte_count": byteCount,
        ]
        if let durationMs { dict["duration_ms"] = durationMs }
        if let errorCode { dict["error_code"] = errorCode }
        if let endpointDelayMs { dict["endpoint_delay_ms"] = endpointDelayMs }
        return dict
    }
}

// MARK: - Bounded In-Memory Audio Buffer (never touches disk)

final class CloudSpeechAudioBuffer {
    let maxBytes: Int
    private var chunks: [Data] = []
    private(set) var byteCount: Int = 0
    private(set) var overflowed: Bool = false

    init(maxBytes: Int) {
        self.maxBytes = max(0, maxBytes)
    }

    convenience init(provider: CloudSpeechProvider) {
        self.init(maxBytes: provider.maxBufferBytes)
    }

    /// Appends raw PCM bytes. Returns `false` and marks `overflowed` if the
    /// bounded buffer would exceed `maxBytes` (caller must fail loudly as lost;
    /// never silently drop half a sentence and act on it).
    @discardableResult
    func append(_ data: Data) -> Bool {
        guard !overflowed else { return false }
        guard !data.isEmpty else { return true }
        let (next, overflow) = byteCount.addingReportingOverflow(data.count)
        guard !overflow, next <= maxBytes else {
            overflowed = true
            clear(resetOverflow: false)
            return false
        }
        chunks.append(data)
        byteCount = next
        return true
    }

    /// Makes room for `incoming` bytes by forgetting the oldest audio. Only for
    /// audio that is known to be silence; speech must overflow visibly instead.
    func dropOldest(toFit incoming: Int) {
        while !chunks.isEmpty, byteCount + incoming > maxBytes {
            byteCount -= chunks.removeFirst().count
        }
    }

    /// Removes and returns all buffered chunks in FIFO order.
    func drainAll() -> [Data] {
        let out = chunks
        chunks.removeAll(keepingCapacity: false)
        byteCount = 0
        return out
    }

    /// Zeros and drops all buffered audio immediately.
    func clear(resetOverflow: Bool = true) {
        for index in chunks.indices {
            let count = chunks[index].count
            if count > 0 {
                chunks[index].resetBytes(in: 0..<count)
            }
        }
        chunks.removeAll(keepingCapacity: false)
        byteCount = 0
        if resetOverflow { overflowed = false }
    }
}

// MARK: - Internal-to-SpeechEvent Mapper (generations, dedup, audio times)

/// Maps unified `CloudSpeechEvent` values into `SpeechEvent` values with
/// monotonic audio times in seconds, utterance-generation scoping, duplicate
/// final suppression, and out-of-order rejection. Items that are open at the
/// same time get adjacent, non-overlapping ranges in the order they began, so
/// a late final never replaces the words that followed it.
struct CloudSpeechEventMapper {
    private var openItems: [(id: String, start: Double)] = []
    private var nextStartSeconds: Double = 0
    private var lastEndSeconds: Double = 0
    private var acceptedFinals: Set<String> = []
    private(set) var utteranceGeneration: Int = 0
    private var stopped = false
    var hasOpenItems: Bool { !openItems.isEmpty }

    mutating func markStopped() {
        stopped = true
        openItems = []
        utteranceGeneration += 1
    }

    mutating func startNewSession() {
        openItems = []
        nextStartSeconds = 0
        lastEndSeconds = 0
        acceptedFinals = []
        stopped = false
        utteranceGeneration += 1
    }

    private mutating func range(
        id: String, startMs: Double, endMs: Double, now: Double
    ) -> (start: Double, end: Double) {
        let index: Int
        if let known = openItems.firstIndex(where: { $0.id == id }) {
            index = known
        } else {
            let earliest = openItems.isEmpty ? nextStartSeconds : lastEndSeconds
            openItems.append((id, max(earliest, startMs / 1_000.0)))
            index = openItems.count - 1
            utteranceGeneration += 1
        }
        let start = openItems[index].start
        var end = max(start, endMs > 0 ? endMs / 1_000.0 : now)
        if index + 1 < openItems.count { end = max(start, min(end, openItems[index + 1].start)) }
        lastEndSeconds = max(lastEndSeconds, end)
        return (start, end)
    }

    mutating func map(_ event: CloudSpeechEvent, nowAudioSeconds: Double) -> [SpeechEvent] {
        guard !stopped else { return [] }
        switch event {
        case .sessionReady:
            return [.started]

        case .partial(let text, let itemID, let startMs, let endMs):
            let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !trimmed.isEmpty, !acceptedFinals.contains(itemID) else { return [] }
            let (start, end) = range(id: itemID, startMs: startMs, endMs: endMs, now: nowAudioSeconds)
            return [.partial(text: trimmed, start: start, end: end)]

        case .final(let text, let itemID, let startMs, let endMs):
            guard !acceptedFinals.contains(itemID) else { return [] }
            if !itemID.isEmpty { acceptedFinals.insert(itemID) }
            let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
            let known = openItems.contains { $0.id == itemID }
            guard known || !trimmed.isEmpty else { return [] }
            let (start, end) = range(id: itemID, startMs: startMs, endMs: endMs, now: nowAudioSeconds)
            openItems.removeAll { $0.id == itemID }
            nextStartSeconds = max(nextStartSeconds, end)
            // An empty final withdraws the partial it ends.
            return [.final(text: trimmed, start: start, end: end)]

        case .speechStarted, .speechEnded, .usage, .error, .closed:
            return []
        }
    }
}

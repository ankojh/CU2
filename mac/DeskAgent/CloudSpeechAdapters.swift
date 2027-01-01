import CoreFoundation
import Foundation

// Pure protocol adapters for OpenAI Realtime transcription sessions and
// Gemini Live BidiGenerateContent WebSocket sessions.
//
// Zero network, zero socket, zero AVFoundation, zero Speech imports:
// bytes in -> unified CloudSpeechEvent values out.
//
// Official docs queried 2026-12-31:
//   - OpenAI Realtime transcription: https://developers.openai.com/api/docs/guides/realtime-transcription
//     wss://api.openai.com/v1/realtime?intent=transcription
//     model: gpt-live-transcribe, PCM16 LE mono 24 kHz, turn_detection: null
//     auth header: Authorization: Bearer <key>
//   - Gemini Live API transcription: https://aistudio.google.com/docs/live-api/live-transcribe
//     and https://aistudio.google.com/api-reference/live
//     wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent
//     model: models/gemini-transcribe-live-1 (transcribes, never converses), PCM16 LE mono 16 kHz
//     auth header: x-goog-api-key: <key>. The guide shows the key in the URL; Google's
//     Python SDK sends this header on the same endpoint. Never put the key in a URL.

protocol CloudSpeechAdapter: AnyObject {
    var provider: CloudSpeechProvider { get }
    /// Builds the WebSocket upgrade request with fixed host and header-only auth.
    func makeConnectRequest(apiKey: String) -> URLRequest?
    /// Initial JSON messages sent immediately after the socket opens.
    func initialClientMessages() -> [Data]
    /// Encodes a chunk of PCM16 LE mono audio at `provider.sampleRateHz`.
    func encodeAudioChunk(_ pcm16: Data) -> Data?
    /// Flushes/commits buffered input audio at end of utterance.
    func encodeCommitAudio() -> Data?
    /// Clears any uncommitted audio on the server side.
    func encodeClearAudio() -> Data?
    /// Pure server-message parser: JSON bytes in, unified events out.
    func parseServerMessage(_ data: Data) -> [CloudSpeechEvent]
    /// Clears per-session accumulation state.
    func reset()
    /// Total output events dropped (e.g. Gemini modelTurn / outputTranscription).
    var droppedOutputCount: Int { get }
}

private func sanitizedErrorCode(_ raw: Any?) -> String {
    guard let s = raw as? String else { return "provider_error" }
    let allowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "._-"))
    let cleaned = String(s.unicodeScalars.filter { allowed.contains($0) }.prefix(64))
    return cleaned.isEmpty ? "provider_error" : cleaned
}

private func finiteDouble(_ raw: Any?) -> Double? {
    guard let num = raw as? NSNumber else { return nil }
    if CFGetTypeID(num) == CFBooleanGetTypeID() { return nil }
    let value = num.doubleValue
    return value.isFinite ? value : nil
}

private func nonNegativeInt(_ raw: Any?) -> Int? {
    guard let num = raw as? NSNumber else { return nil }
    if CFGetTypeID(num) == CFBooleanGetTypeID() { return nil }
    let value = num.int64Value
    guard value >= 0, value <= Int64(Int.max) else { return nil }
    return Int(value)
}

// MARK: - OpenAI Realtime Transcription Adapter

final class OpenAIRealtimeSpeechAdapter: CloudSpeechAdapter {
    let provider: CloudSpeechProvider = .openai
    private var accumulatedByItem: [String: String] = [:]
    private var itemStartMs: [String: Double] = [:]
    private var latestAudioMs: Double = 0
    private var sessionUpdatedSeen = false
    private(set) var droppedOutputCount: Int = 0

    func makeConnectRequest(apiKey: String) -> URLRequest? {
        let trimmed = apiKey.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              !trimmed.contains("\r"), !trimmed.contains("\n") else { return nil }
        let url = provider.endpointURL
        guard url.scheme == "wss", url.host == provider.allowedHost else { return nil }
        var req = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalAndRemoteCacheData, timeoutInterval: provider.connectTimeoutSeconds)
        req.setValue("Bearer \(trimmed)", forHTTPHeaderField: "Authorization")
        return req
    }

    func initialClientMessages() -> [Data] {
        // Transcription-only session: no instructions, no tools, no response generation.
        // gpt-live-transcribe requires turn_detection: null per official docs (2026-12-31).
        let inputDict: [String: Any] = [
            "format": ["type": "audio/pcm", "rate": provider.sampleRateHz] as [String: Any],
            "transcription": ["model": provider.modelID] as [String: Any],
            "turn_detection": NSNull(),
        ]
        let payload: [String: Any] = [
            "type": "session.update",
            "session": [
                "type": "transcription",
                "audio": ["input": inputDict] as [String: Any],
            ] as [String: Any],
        ]
        guard let data = try? JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys]) else {
            return []
        }
        return [data]
    }

    func encodeAudioChunk(_ pcm16: Data) -> Data? {
        guard !pcm16.isEmpty else { return nil }
        let payload: [String: Any] = [
            "type": "input_audio_buffer.append",
            "audio": pcm16.base64EncodedString(),
        ]
        return try? JSONSerialization.data(withJSONObject: payload)
    }

    func encodeCommitAudio() -> Data? {
        let payload: [String: Any] = ["type": "input_audio_buffer.commit"]
        return try? JSONSerialization.data(withJSONObject: payload)
    }

    func encodeClearAudio() -> Data? {
        let payload: [String: Any] = ["type": "input_audio_buffer.clear"]
        return try? JSONSerialization.data(withJSONObject: payload)
    }

    func reset() {
        accumulatedByItem.removeAll()
        itemStartMs.removeAll()
        latestAudioMs = 0
        sessionUpdatedSeen = false
        droppedOutputCount = 0
    }

    func parseServerMessage(_ data: Data) -> [CloudSpeechEvent] {
        guard !data.isEmpty,
              let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let type = obj["type"] as? String else {
            return [.error(code: "malformed_json", retryable: false)]
        }

        switch type {
        case "session.created":
            // Socket accepted; wait for session.updated confirming transcription-only config.
            return []

        case "session.updated":
            guard !sessionUpdatedSeen else { return [] }
            sessionUpdatedSeen = true
            return [.sessionReady]

        case "input_audio_buffer.speech_started":
            let ms = finiteDouble(obj["audio_start_ms"]) ?? latestAudioMs
            latestAudioMs = max(latestAudioMs, ms)
            if let itemID = obj["item_id"] as? String, !itemID.isEmpty {
                itemStartMs[itemID] = ms
            }
            return [.speechStarted(audioMs: ms)]

        case "input_audio_buffer.speech_stopped":
            let ms = finiteDouble(obj["audio_end_ms"]) ?? latestAudioMs
            latestAudioMs = max(latestAudioMs, ms)
            return [.speechEnded(audioMs: ms)]

        case "input_audio_buffer.committed":
            return []

        case "conversation.item.input_audio_transcription.delta":
            let itemID = (obj["item_id"] as? String) ?? ""
            let delta = (obj["delta"] as? String) ?? ""
            guard !delta.isEmpty else { return [] }
            let combined = (accumulatedByItem[itemID] ?? "") + delta
            if !itemID.isEmpty { accumulatedByItem[itemID] = combined }
            let startMs = itemStartMs[itemID] ?? finiteDouble(obj["audio_start_ms"]) ?? latestAudioMs
            let endMs = finiteDouble(obj["audio_end_ms"]) ?? max(startMs, latestAudioMs)
            latestAudioMs = max(latestAudioMs, endMs)
            return [.partial(text: combined, itemID: itemID, startMs: startMs, endMs: endMs)]

        case "conversation.item.input_audio_transcription.completed":
            let itemID = (obj["item_id"] as? String) ?? ""
            let transcript = (obj["transcript"] as? String) ?? (accumulatedByItem[itemID] ?? "")
            let startMs = itemStartMs.removeValue(forKey: itemID) ?? finiteDouble(obj["audio_start_ms"]) ?? latestAudioMs
            let endMs = finiteDouble(obj["audio_end_ms"]) ?? max(startMs, latestAudioMs)
            accumulatedByItem.removeValue(forKey: itemID)
            latestAudioMs = max(latestAudioMs, endMs)
            var out: [CloudSpeechEvent] = [
                .final(text: transcript, itemID: itemID, startMs: startMs, endMs: endMs),
            ]
            if let usageObj = obj["usage"] as? [String: Any],
               let parsed = parseUsage(usageObj) {
                out.append(.usage(parsed))
            }
            return out

        case "conversation.item.input_audio_transcription.failed":
            let errObj = obj["error"] as? [String: Any]
            let code = sanitizedErrorCode(errObj?["code"] ?? errObj?["type"] ?? "transcription_failed")
            return [.error(code: code, retryable: false)]

        case "error":
            let errObj = obj["error"] as? [String: Any]
            let code = sanitizedErrorCode(errObj?["code"] ?? errObj?["type"] ?? "provider_error")
            return [.error(code: code, retryable: false)]

        case "response.function_call_arguments.delta",
             "response.function_call_arguments.done":
            return [.error(code: "unexpected_tool_call", retryable: false)]

        default:
            // Drop any unexpected model response/audio output silently; ignore unknown events.
            if type.hasPrefix("response.") {
                droppedOutputCount += 1
            }
            return []
        }
    }

    private func parseUsage(_ obj: [String: Any]) -> CloudSpeechUsage? {
        if let seconds = finiteDouble(obj["seconds"]), seconds >= 0 {
            let cost = CloudSpeechPricing.computeCostMicroUSD(
                provider: .openai,
                audioInputSeconds: seconds
            )
            return CloudSpeechUsage(
                provider: .openai,
                model: provider.modelID,
                audioInputSeconds: seconds,
                inputAudioTokens: 0,
                inputTextTokens: 0,
                outputAudioTokens: 0,
                outputTextTokens: 0,
                thinkingTokens: 0,
                known: cost != nil,
                costMicroUSD: cost
            )
        }
        return nil
    }
}

// MARK: - Gemini Live (BidiGenerateContent) Adapter

final class GeminiLiveSpeechAdapter: CloudSpeechAdapter {
    let provider: CloudSpeechProvider = .gemini
    private var segment = 1
    private var lastFinalText = ""
    private var setupCompleteSeen = false
    private(set) var droppedOutputCount: Int = 0

    func makeConnectRequest(apiKey: String) -> URLRequest? {
        let trimmed = apiKey.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              !trimmed.contains("\r"), !trimmed.contains("\n") else { return nil }
        let url = provider.endpointURL
        // Enforce header-only auth: NEVER put the key in the URL query string.
        guard url.scheme == "wss",
              url.host == provider.allowedHost,
              url.query == nil else { return nil }
        var req = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalAndRemoteCacheData, timeoutInterval: provider.connectTimeoutSeconds)
        req.setValue(trimmed, forHTTPHeaderField: "x-goog-api-key")
        return req
    }

    func initialClientMessages() -> [Data] {
        // A transcription model: no tools, no instructions, no conversation.
        // VERBATIM (the default) finalizes one speech segment at a time.
        let setupDict: [String: Any] = [
            "model": provider.modelID,
            "generationConfig": ["responseModalities": ["TEXT"]] as [String: Any],
            "inputAudioTranscription": ["mode": "VERBATIM"] as [String: Any],
        ]
        let payload: [String: Any] = ["setup": setupDict]
        guard let data = try? JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys]) else {
            return []
        }
        return [data]
    }

    func encodeAudioChunk(_ pcm16: Data) -> Data? {
        guard !pcm16.isEmpty else { return nil }
        let payload: [String: Any] = [
            "realtimeInput": [
                "audio": [
                    "mimeType": "audio/pcm;rate=\(provider.sampleRateHz)",
                    "data": pcm16.base64EncodedString(),
                ],
            ],
        ]
        return try? JSONSerialization.data(withJSONObject: payload)
    }

    func encodeCommitAudio() -> Data? {
        // Documented as "an immediate turn finalization prompt"; later audio reopens the stream.
        let payload: [String: Any] = [
            "realtimeInput": [
                "audioStreamEnd": true,
            ],
        ]
        return try? JSONSerialization.data(withJSONObject: payload)
    }

    func encodeClearAudio() -> Data? {
        // BidiGenerateContent has no separate clear-buffer client event;
        // ending the stream on stop prevents further processing.
        return nil
    }

    func reset() {
        segment = 1
        lastFinalText = ""
        setupCompleteSeen = false
        droppedOutputCount = 0
    }

    func parseServerMessage(_ data: Data) -> [CloudSpeechEvent] {
        guard !data.isEmpty,
              let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
            return [.error(code: "malformed_json", retryable: false)]
        }

        // Any tool call from Gemini is a fatal protocol violation: end session immediately.
        if obj["toolCall"] != nil || obj["toolCallCancellation"] != nil {
            return [.error(code: "unexpected_tool_call", retryable: false)]
        }

        var out: [CloudSpeechEvent] = []

        if obj["error"] != nil {
            let errObj = obj["error"] as? [String: Any]
            let code = sanitizedErrorCode(errObj?["status"] ?? errObj?["code"] ?? "provider_error")
            out.append(.error(code: code, retryable: false))
            return out
        }

        if obj["goAway"] != nil {
            out.append(.error(code: "provider_go_away", retryable: false))
            return out
        }

        if obj["setupComplete"] != nil, !setupCompleteSeen {
            setupCompleteSeen = true
            out.append(.sessionReady)
        }

        if let content = obj["serverContent"] as? [String: Any] {
            // Explicitly drop all model output (audio, text, outputTranscription).
            if content["modelTurn"] != nil { droppedOutputCount += 1 }
            if content["outputTranscription"] != nil { droppedOutputCount += 1 }

            // Interim text is a hypothesis for the whole segment and replaces the last one.
            // One that only repeats the segment just finished arrived late.
            if let interim = content["interimInputTranscription"] as? [String: Any],
               let text = interim["text"] as? String, !text.isEmpty,
               !lastFinalText.hasPrefix(text.trimmingCharacters(in: .whitespacesAndNewlines)) {
                out.append(.partial(text: text, itemID: "gemini-\(segment)", startMs: 0, endMs: 0))
            }
            // Each inputTranscription is the finished text of one segment. turnComplete
            // has no guaranteed order relative to it, so it never ends a segment here.
            if let input = content["inputTranscription"] as? [String: Any] {
                let text = input["text"] as? String ?? ""
                out.append(.final(text: text, itemID: "gemini-\(segment)", startMs: 0, endMs: 0))
                lastFinalText = text.trimmingCharacters(in: .whitespacesAndNewlines)
                segment += 1
            }
        }

        if let meta = obj["usageMetadata"] as? [String: Any],
           let usage = parseUsageMetadata(meta) {
            out.append(.usage(usage))
        }

        return out
    }

    private func parseUsageMetadata(_ meta: [String: Any]) -> CloudSpeechUsage? {
        let promptTotal = nonNegativeInt(meta["promptTokenCount"]) ?? 0
        let responseTotal = nonNegativeInt(meta["responseTokenCount"]) ?? 0
        let thinking = nonNegativeInt(meta["thoughtsTokenCount"]) ?? 0

        var inAudio = 0
        var inText = 0
        if let details = meta["promptTokensDetails"] as? [[String: Any]] {
            for item in details {
                let count = nonNegativeInt(item["tokenCount"]) ?? 0
                let modality = (item["modality"] as? String ?? "").uppercased()
                if modality == "AUDIO" { inAudio += count }
                else if modality == "TEXT" { inText += count }
            }
        } else {
            // Without modality breakdown, charge prompt tokens at the higher audio rate.
            inAudio = promptTotal
        }

        var outAudio = 0
        var outText = 0
        if let details = meta["responseTokensDetails"] as? [[String: Any]] {
            for item in details {
                let count = nonNegativeInt(item["tokenCount"]) ?? 0
                let modality = (item["modality"] as? String ?? "").uppercased()
                if modality == "AUDIO" { outAudio += count }
                else if modality == "TEXT" { outText += count }
            }
        } else {
            // Without modality breakdown, charge response tokens at the higher audio rate.
            outAudio = responseTotal
        }

        // Guard against missing details leaving totals uncounted.
        if inAudio + inText < promptTotal {
            inAudio += (promptTotal - (inAudio + inText))
        }
        if outAudio + outText < responseTotal {
            outAudio += (responseTotal - (outAudio + outText))
        }

        guard promptTotal > 0 || responseTotal > 0 || thinking > 0 || inAudio > 0 || outAudio > 0 else {
            return nil
        }
        let cost = CloudSpeechPricing.computeCostMicroUSD(
            provider: .gemini,
            inputAudioTokens: inAudio,
            inputTextTokens: inText,
            outputAudioTokens: outAudio,
            outputTextTokens: outText,
            thinkingTokens: thinking
        )
        return CloudSpeechUsage(
            provider: .gemini,
            model: provider.modelID,
            audioInputSeconds: 0,
            inputAudioTokens: inAudio,
            inputTextTokens: inText,
            outputAudioTokens: outAudio,
            outputTextTokens: outText,
            thinkingTokens: thinking,
            known: cost != nil,
            costMicroUSD: cost
        )
    }
}

enum CloudSpeechAdapterFactory {
    static func make(for provider: CloudSpeechProvider) -> CloudSpeechAdapter {
        switch provider {
        case .openai: return OpenAIRealtimeSpeechAdapter()
        case .gemini: return GeminiLiveSpeechAdapter()
        }
    }
}

import CoreML
import FluidAudio
import Foundation

/// Parakeet Ultra running on this Mac. The model (about 610 MB) is downloaded
/// once from Hugging Face; after that nothing here uses the network, and audio
/// never does.
public actor ParakeetTranscriber {
    public static let sampleRate = 16_000
    private static let version = AsrModelVersion.ultra
    private var manager: AsrManager?
    private var reuse = BatchWindowReuseContext()

    public init() {}

    public static var isDownloaded: Bool {
        AsrModels.modelsExist(at: AsrModels.defaultCacheDirectory(for: version), version: version)
    }

    /// Downloads the model if needed, loads it and runs it once, so the first
    /// spoken words do not wait for the GPU to warm up.
    public func load(progress: @escaping @Sendable (Double) -> Void) async throws {
        guard manager == nil else { return }
        // The GPU loads in about a second. The Neural Engine recompiles the model
        // after every app update, and another app's compile can block that for minutes.
        let configuration = MLModelConfiguration()
        configuration.computeUnits = .cpuAndGPU
        let models = try await AsrModels.downloadAndLoad(
            configuration: configuration, version: Self.version, encoderComputeUnits: .cpuAndGPU,
            progressHandler: { progress($0.fractionCompleted) })
        let loaded = AsrManager(config: .default)
        try await loaded.loadModels(models)
        manager = loaded
        _ = try await transcribe([Float](repeating: 0, count: Self.sampleRate))
    }

    /// Forgets audio kept to speed up repeated passes over one growing utterance.
    public func beginUtterance() { reuse = BatchWindowReuseContext() }

    /// 16 kHz mono samples in, punctuated text out.
    public func transcribe(_ samples: [Float]) async throws -> String {
        guard let manager else { throw CocoaError(.featureUnsupported) }
        // The model needs a little audio to work with; quiet padding adds no words.
        var audio = samples
        if audio.count < Self.sampleRate {
            audio += [Float](repeating: 0, count: Self.sampleRate - audio.count)
        }
        var state = TdtDecoderState.make(decoderLayers: await manager.decoderLayerCount)
        let result = try await manager.transcribe(audio, decoderState: &state, language: .english, reuse: reuse)
        return result.text.trimmingCharacters(in: .whitespacesAndNewlines)
    }
}

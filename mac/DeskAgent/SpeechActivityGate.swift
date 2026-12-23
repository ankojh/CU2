import Foundation

/// A rolling quiet floor separates steady room noise from speech energy.
/// Keep the absolute floor for quiet rooms; require a clear rise above room noise.
struct SpeechActivityGate {
    private var history: [(time: Double, level: Float)] = []
    mutating func isVoice(_ level: Float, at time: Double) -> Bool {
        history.append((time, max(0, level)))
        history.removeAll { time - $0.time > 3 }
        let floor = history.map(\.level).min() ?? 0
        return level > max(0.008, floor * 1.8 + 0.002)
    }
}


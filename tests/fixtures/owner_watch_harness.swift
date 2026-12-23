// Standalone host for the pure OwnerInputPolicy classifier in scripts/owner_watch.swift.
// Compiled with -D OWNER_WATCH_LIBRARY so the event-tap CLI is excluded.
import Foundation

private func emit(_ object: [String: Any]) {
    let data = try! JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data([0x0a]))
}

@main
struct OwnerWatchHarness {
    static func main() {
        while let line = readLine() {
            let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
            if trimmed.isEmpty { continue }
            guard let data = trimmed.data(using: .utf8),
                  let raw = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                emit(["error": "bad input"])
                continue
            }
            let trusted = Set((raw["trusted"] as? [Any] ?? []).compactMap {
                ($0 as? NSNumber)?.int32Value
            })
            let policy = OwnerInputPolicy(trustedPIDs: trusted)
            var results: [[String: Any]] = []
            for item in raw["cases"] as? [[String: Any]] ?? [] {
                let pid = (item["pid"] as? NSNumber)?.int32Value ?? 0
                let userData = (item["userData"] as? NSNumber)?.int64Value ?? 0
                results.append([
                    "pid": Int(pid),
                    "userData": userData,
                    "accept": policy.accept(sourcePID: pid, userData: userData),
                ])
            }
            emit(["results": results])
        }
    }
}

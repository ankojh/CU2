import AppKit
import CoreGraphics
import Foundation
let session = CGSessionCopyCurrentDictionary() as? [String: Any]
let result: [String: Any] = [
    "locked": (session?["CGSSessionScreenIsLocked"] as? Bool) == true,
    "idle": CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: CGEventType(rawValue: UInt32.max)!),
    "front": NSWorkspace.shared.frontmostApplication?.bundleIdentifier ?? ""
]
print(String(decoding: try JSONSerialization.data(withJSONObject: result), as: UTF8.self))

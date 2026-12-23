import AppKit
import ApplicationServices
import Darwin
import Foundation

/// Metadata-only policy, shared by the file/draw/microphone test watchers.
/// Unknown or physical origins stop; no time-based suppression window.
struct OwnerInputPolicy {
    var trustedPIDs: Set<Int32> = []
    func accept(sourcePID: Int32, userData: Int64) -> Bool {
        userData != 0x44524157 && !trustedPIDs.contains(sourcePID)
    }
}

#if !OWNER_WATCH_LIBRARY
@main enum OwnerWatchCLI {
    static var allowedPaths: Set<String> = []
    static var explicitPIDs: Set<Int32> = []
    static var tap: CFMachPort?
    static func emit(_ row: [String: Any]) {
        var row = row; row["at"] = ProcessInfo.processInfo.systemUptime
        if let data = try? JSONSerialization.data(withJSONObject: row, options: [.sortedKeys]) {
            FileHandle.standardOutput.write(data + Data([10]))
        }
    }
    static func path(_ pid: Int32) -> String? {
        var bytes = [CChar](repeating: 0, count: 4096)
        let count = proc_pidpath(pid, &bytes, UInt32(bytes.count))
        return count > 0 ? String(cString: bytes) : nil
    }
    static func handle(_ proxy: CGEventTapProxy, _ type: CGEventType, _ event: CGEvent, _ refcon: UnsafeMutableRawPointer?) -> Unmanaged<CGEvent>? {
            if type == .tapDisabledByTimeout || type == .tapDisabledByUserInput {
                emit(["event": "fault", "reason": "event_tap_disabled"])
                CFRunLoopStop(CFRunLoopGetMain())
                return Unmanaged.passUnretained(event)
            }
            let pid = Int32(event.getIntegerValueField(.eventSourceUnixProcessID))
            let tag = event.getIntegerValueField(.eventSourceUserData)
            let trusted = explicitPIDs.contains(pid) || path(pid).map { allowedPaths.contains(URL(fileURLWithPath: $0).resolvingSymlinksInPath().path) } == true
            let policy = OwnerInputPolicy(trustedPIDs: trusted ? [pid] : [])
            emit(["event": "input", "type": type.rawValue, "source_pid": pid,
                  "user_data": tag, "owner_or_unknown": policy.accept(sourcePID: pid, userData: tag)])
            return Unmanaged.passUnretained(event)
        }
    static func main() {
        let args = CommandLine.arguments
        if args.contains("--self-test") {
            let policy = OwnerInputPolicy(trustedPIDs: [11, 22])
            emit(["event": "self_test", "driver": policy.accept(sourcePID: 11, userData: 0),
                  "deskagent": policy.accept(sourcePID: 22, userData: 0),
                  "draw": policy.accept(sourcePID: 0, userData: 0x44524157),
                  "physical": policy.accept(sourcePID: 0, userData: 0),
                  "unknown": policy.accept(sourcePID: 99, userData: 0)])
            return
        }
        for index in args.indices where index + 1 < args.count {
            if args[index] == "--trusted-executable" { allowedPaths.insert(URL(fileURLWithPath: args[index + 1]).resolvingSymlinksInPath().path) }
            if args[index] == "--trusted-pid", let pid = Int32(args[index + 1]) { explicitPIDs.insert(pid) }
        }
        guard CGPreflightListenEventAccess() else { emit(["event": "fault", "reason": "input_monitoring_not_authorized_no_prompt_requested"]); exit(3) }
        let types: [CGEventType] = [.keyDown, .keyUp, .flagsChanged, .leftMouseDown, .leftMouseUp,
            .rightMouseDown, .rightMouseUp, .otherMouseDown, .otherMouseUp, .mouseMoved,
            .leftMouseDragged, .rightMouseDragged, .scrollWheel]
        let mask = types.reduce(CGEventMask(0)) { $0 | (1 << $1.rawValue) }

        tap = CGEvent.tapCreate(tap: .cgSessionEventTap, place: .headInsertEventTap, options: .listenOnly,
            eventsOfInterest: mask, callback: { proxy, type, event, ref in OwnerWatchCLI.handle(proxy, type, event, ref) }, userInfo: nil)
        guard let tap, let source = CFMachPortCreateRunLoopSource(kCFAllocatorDefault, tap, 0) else {
            emit(["event": "fault", "reason": "event_tap_unavailable"]); exit(3)
        }
        CFRunLoopAddSource(CFRunLoopGetMain(), source, .commonModes)
        CGEvent.tapEnable(tap: tap, enable: true)
        emit(["event": "ready"])
        CFRunLoopRun()
        exit(4)
    }
}
#endif

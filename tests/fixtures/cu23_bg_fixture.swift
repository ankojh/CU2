import AppKit
import Foundation

// Standalone AppKit fixture for the opt-in CU-23 live background-press check.
// Launches ONE window per process so A, B, and C have distinct PIDs and real
// independent activation state. Touches no other app.
//
// Usage: cu23_bg_fixture <windowName> <logPath> <x> <y>

final class FixtureDelegate: NSObject, NSApplicationDelegate {
    private let windowName: String
    private let logPath: String
    private let originX: CGFloat
    private let originY: CGFloat
    private var window: NSWindow?
    private var pressCount = 0

    init(windowName: String, logPath: String, x: CGFloat, y: CGFloat) {
        self.windowName = windowName
        self.logPath = logPath
        self.originX = x
        self.originY = y
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let win = NSWindow(
            contentRect: NSRect(x: originX, y: originY, width: 300, height: 220),
            styleMask: [.titled, .closable, .miniaturizable],
            backing: .buffered,
            defer: false
        )
        win.title = windowName
        win.isReleasedWhenClosed = false
        let button = NSButton(title: "Expand", target: self, action: #selector(buttonPressed(_:)))
        button.identifier = NSUserInterfaceItemIdentifier(windowName)
        button.frame = NSRect(x: 90, y: 90, width: 120, height: 34)
        win.contentView?.addSubview(button)
        win.makeKeyAndOrderFront(nil)
        self.window = win
        NSApp.activate(ignoringOtherApps: true)
        appendLog([
            "event": "window",
            "name": windowName,
            "pid": Int(ProcessInfo.processInfo.processIdentifier),
            "window_id": win.windowNumber,
        ])
    }

    @objc private func buttonPressed(_ sender: NSButton) {
        pressCount += 1
        appendLog([
            "event": "press",
            "name": windowName,
            "pid": Int(ProcessInfo.processInfo.processIdentifier),
            "count": pressCount,
            "front_pid": Int(NSWorkspace.shared.frontmostApplication?.processIdentifier ?? -1),
        ])
    }

    private func appendLog(_ object: [String: Any]) {
        guard var data = try? JSONSerialization.data(withJSONObject: object) else { return }
        data.append(0x0A)
        let url = URL(fileURLWithPath: logPath)
        if let handle = try? FileHandle(forWritingTo: url) {
            handle.seekToEndOfFile()
            try? handle.write(contentsOf: data)
            try? handle.close()
        } else {
            try? data.write(to: url)
        }
    }
}

let args = CommandLine.arguments
let windowName = args.count > 1 ? args[1] : "CU23-A"
let logPath = args.count > 2 ? args[2] : NSTemporaryDirectory() + "/cu23_fixture.jsonl"
let originX = args.count > 3 ? (Double(args[3]).map { CGFloat($0) } ?? 80) : 80
let originY = args.count > 4 ? (Double(args[4]).map { CGFloat($0) } ?? 420) : 420
let app = NSApplication.shared
app.setActivationPolicy(.regular)
let delegate = FixtureDelegate(windowName: windowName, logPath: logPath, x: originX, y: originY)
app.delegate = delegate
app.run()

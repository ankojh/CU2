import AppKit
import ApplicationServices
import CoreGraphics
import Darwin
import Foundation

struct WindowRecord {
    let windowID: Int
    let pid: pid_t
    let launchTimeNs: Int
    let title: String
    let bounds: CGRect
    let bundleID: String
    let bundlePath: String
    let appName: String
    let axRole: String
    let subrole: String
    let modal: Bool
    let active: Bool
    let windowType: String
    let isOnScreen: Bool
    let displayID: Int
    let secureInput: Bool
    let zIndex: Int
    let cuaWindowID: Int
}

final class WindowProbe {
    private let lock = NSLock()
    private var screenSaverActive = false
    private var sessionActive = true
    private var observerTokens: [NSObjectProtocol] = []

    static let protectedBundleIDs: Set<String> = [
        "com.apple.SecurityAgent",
        "com.apple.loginwindow",
        "com.apple.keychainaccess",
        "com.apple.SecurityAgentHelper",
        "com.apple.AuthorizationHost",
        DeskAgentHostConstants.bundleID,
    ]

    static let protectedPathMarkers: [String] = [
        "/System/Library/CoreServices/SecurityAgent.app/",
        "/System/Library/CoreServices/loginwindow.app/",
        "/System/Library/CoreServices/AuthorizationHost.app/",
        "/System/Library/CoreServices/Keychain Circle Notification.app/",
        "/Applications/Utilities/Keychain Access.app/",
        "/System/Applications/Utilities/Keychain Access.app/",
        "/Applications/DeskAgent.app/",
    ]

    init() {
        let distributed = DistributedNotificationCenter.default()
        let tokenStart = distributed.addObserver(forName: Notification.Name("com.apple.screensaver.didstart"),
                                                 object: nil, queue: .main) { [weak self] _ in
            self?.screenSaverActive = true
        }
        let tokenStop = distributed.addObserver(forName: Notification.Name("com.apple.screensaver.didstop"),
                                                object: nil, queue: .main) { [weak self] _ in
            self?.screenSaverActive = false
        }
        let workspaceCenter = NSWorkspace.shared.notificationCenter
        let resign = workspaceCenter.addObserver(forName: NSWorkspace.sessionDidResignActiveNotification,
                                                 object: nil, queue: .main) { [weak self] _ in
            self?.sessionActive = false
        }
        let become = workspaceCenter.addObserver(forName: NSWorkspace.sessionDidBecomeActiveNotification,
                                                 object: nil, queue: .main) { [weak self] _ in
            self?.sessionActive = true
        }
        observerTokens = [tokenStart, tokenStop, resign, become]
    }

    deinit {
        for token in observerTokens {
            DistributedNotificationCenter.default().removeObserver(token)
            NSWorkspace.shared.notificationCenter.removeObserver(token)
            NotificationCenter.default.removeObserver(token)
        }
    }

    // MARK: - Protected surfaces and exclusions

    static func protectedReason(bundleID: String, bundlePath: String) -> String? {
        for protected in protectedBundleIDs {
            if bundleID == protected || bundleID.hasPrefix(protected + ".") {
                return "protected_bundle"
            }
        }
        for marker in protectedPathMarkers where bundlePath.contains(marker) || bundlePath.hasSuffix(marker) {
            return "protected_path"
        }
        return nil
    }

    private static func axAttribute(_ element: AXUIElement, _ attribute: String) -> CFTypeRef? {
        var value: CFTypeRef?
        let result = AXUIElementCopyAttributeValue(element, attribute as CFString, &value)
        guard result == .success else { return nil }
        return value
    }

    private static func axString(_ element: AXUIElement, _ attribute: String) -> String? {
        guard let value = axAttribute(element, attribute) else { return nil }
        return value as? String
    }

    private static func axBool(_ element: AXUIElement, _ attribute: String) -> Bool? {
        guard let value = axAttribute(element, attribute) else { return nil }
        if let number = value as? NSNumber { return number.boolValue }
        return value as? Bool
    }

    private static func axPoint(_ element: AXUIElement, _ attribute: String) -> CGPoint? {
        guard let raw = axAttribute(element, attribute), CFGetTypeID(raw) == AXValueGetTypeID() else { return nil }
        let axValue = unsafeBitCast(raw, to: AXValue.self)
        var point = CGPoint.zero
        guard AXValueGetValue(axValue, .cgPoint, &point) else { return nil }
        return point
    }

    private static func axSize(_ element: AXUIElement, _ attribute: String) -> CGSize? {
        guard let raw = axAttribute(element, attribute), CFGetTypeID(raw) == AXValueGetTypeID() else { return nil }
        let axValue = unsafeBitCast(raw, to: AXValue.self)
        var size = CGSize.zero
        guard AXValueGetValue(axValue, .cgSize, &size) else { return nil }
        return size
    }

    private static func axRect(_ element: AXUIElement) -> CGRect? {
        guard let point = axPoint(element, kAXPositionAttribute as String),
              let size = axSize(element, kAXSizeAttribute as String),
              size.width > 0, size.height > 0 else { return nil }
        return CGRect(origin: point, size: size)
    }

    private static func axPid(_ element: AXUIElement) -> pid_t? {
        var pid: pid_t = 0
        guard AXUIElementGetPid(element, &pid) == .success, pid > 0 else { return nil }
        return pid
    }

    private static func axWindows(_ app: AXUIElement) -> [AXUIElement] {
        guard let value = axAttribute(app, kAXWindowsAttribute as String) else { return [] }
        return (value as? [AXUIElement]) ?? []
    }

    private static func isSecureElement(_ element: AXUIElement) -> Bool {
        let role = (axString(element, kAXRoleAttribute as String) ?? "").lowercased()
        let subrole = (axString(element, kAXSubroleAttribute as String) ?? "").lowercased()
        return role.contains("securetextfield") || subrole.contains("securetextfield")
    }

    static func isModalWindow(_ element: AXUIElement, subrole: String) -> Bool {
        if axBool(element, "AXModal") == true { return true }
        if let sheets = axAttribute(element, "AXSheets") as? [AXUIElement], !sheets.isEmpty { return true }
        let lowered = subrole.lowercased()
        return lowered == "axdialog" || lowered == "axsystemdialog"
    }

    static func processLaunchTimeNs(pid: pid_t) -> Int {
        var mib: [Int32] = [CTL_KERN, KERN_PROC, KERN_PROC_PID, pid]
        var info = kinfo_proc()
        var size = MemoryLayout<kinfo_proc>.stride
        let result = sysctl(&mib, UInt32(mib.count), &info, &size, nil, 0)
        if result == 0 && size > 0 {
            let tv = info.kp_proc.p_starttime
            return Int(tv.tv_sec) * 1_000_000_000 + Int(tv.tv_usec) * 1000
        }
        if let date = NSRunningApplication(processIdentifier: pid)?.launchDate {
            return Int(date.timeIntervalSince1970 * 1_000_000_000)
        }
        return 0
    }

    static func bootTime() -> (id: String, ns: Int) {
        var boottime = timeval()
        var mib: [Int32] = [CTL_KERN, KERN_BOOTTIME]
        var size = MemoryLayout<timeval>.stride
        if sysctl(&mib, UInt32(mib.count), &boottime, &size, nil, 0) == 0 {
            let ns = Int(boottime.tv_sec) * 1_000_000_000 + Int(boottime.tv_usec) * 1000
            return ("boot-\(boottime.tv_sec)-\(boottime.tv_usec)", ns)
        }
        return ("boot-unknown", 0)
    }

    private static func cgWindows(for pid: pid_t) -> [[String: Any]] {
        let options: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
        guard let raw = CGWindowListCopyWindowInfo(options, kCGNullWindowID) as? [[String: Any]] else { return [] }
        return raw.filter { entry in
            guard let owner = entry[kCGWindowOwnerPID as String] as? NSNumber else { return false }
            guard owner.int32Value == pid else { return false }
            let layer = (entry[kCGWindowLayer as String] as? NSNumber)?.intValue ?? -1
            return layer == 0
        }
    }

    private static func cgBounds(_ entry: [String: Any]) -> CGRect? {
        guard let dict = entry[kCGWindowBounds as String] as? NSDictionary else { return nil }
        return CGRect(dictionaryRepresentation: dict)
    }

    private static func displayID(containing bounds: CGRect) -> Int? {
        var count: UInt32 = 0
        guard CGGetOnlineDisplayList(0, nil, &count) == .success, count > 0 else { return nil }
        var displays = [CGDirectDisplayID](repeating: 0, count: Int(count))
        guard CGGetOnlineDisplayList(count, &displays, &count) == .success else { return nil }
        let containing = displays.filter { display in
            CGDisplayBounds(display).contains(bounds)
        }
        return containing.count == 1 ? Int(containing[0]) : nil
    }

    // MARK: - Displays and session state

    func displaysPayload() -> [String: Any] {
        var count: UInt32 = 0
        guard CGGetOnlineDisplayList(0, nil, &count) == .success, count > 0 else {
            return ["ok": true, "displays": []]
        }
        var displayIDs = [CGDirectDisplayID](repeating: 0, count: Int(count))
        guard CGGetOnlineDisplayList(count, &displayIDs, &count) == .success else {
            return ["ok": true, "displays": []]
        }
        var screensByID: [CGDirectDisplayID: NSScreen] = [:]
        for screen in NSScreen.screens {
            if let number = screen.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber {
                screensByID[CGDirectDisplayID(number.uint32Value)] = screen
            }
        }
        var entries: [[String: Any]] = []
        for display in displayIDs {
            let bounds = CGDisplayBounds(display)
            let screen = screensByID[display]
            let scale = screen?.backingScaleFactor ?? 1.0
            let mm = CGDisplayScreenSize(display)
            let rotation = Int((CGDisplayRotation(display).rounded()).truncatingRemainder(dividingBy: 360))
            let normalizedRotation = rotation < 0 ? rotation + 360 : rotation
            var entry: [String: Any] = [
                "id": Int(display),
                "name": screen?.localizedName ?? "Display \(display)",
                "x": Int(bounds.origin.x.rounded()),
                "y": Int(bounds.origin.y.rounded()),
                "width": Int(bounds.size.width.rounded()),
                "height": Int(bounds.size.height.rounded()),
                "scale": Double(scale),
                "primary": CGDisplayIsMain(display) != 0,
                "rotation": normalizedRotation,
                "pixel_width": CGDisplayPixelsWide(display),
                "pixel_height": CGDisplayPixelsHigh(display),
                "mm_width": Int(mm.width.rounded()),
                "mm_height": Int(mm.height.rounded()),
            ]
            if bounds.size.width <= 0 || bounds.size.height <= 0 {
                entry["invalid"] = true
            }
            entries.append(entry)
        }
        return ["ok": true, "displays": entries]
    }

    private static func boolValue(_ value: Any?) -> Bool {
        if let number = value as? NSNumber { return number.boolValue }
        if let value = value as? Bool { return value }
        if let value = value as? String { return value == "1" || value.lowercased() == "true" }
        return false
    }

    func sessionPayload() -> [String: Any] {
        let dictionary = (CGSessionCopyCurrentDictionary() as? [String: Any]) ?? [:]
        let onConsole = Self.boolValue(dictionary["kCGSSessionOnConsoleKey"] ?? dictionary["kCGSessionOnConsoleKey"])
        let loginDone = Self.boolValue(dictionary["kCGSessionLoginDoneKey"] ?? dictionary["kCGSSessionLoginDoneKey"])
        let screenLocked = Self.boolValue(dictionary["CGSSessionScreenIsLocked"])
        let safeLogin = Self.boolValue(dictionary["kCGSSessionLoginwindowSafeLogin"])
        let uid = (dictionary["kCGSSessionUIDKey"] as? NSNumber)?.intValue
            ?? (dictionary["kCGSessionUIDKey"] as? NSNumber)?.intValue ?? -1
        let user = (dictionary["kCGSSessionUserNameKey"] as? String)
            ?? (dictionary["kCGSessionUserNameKey"] as? String) ?? ""
        let audit = dictionary["kCGSSessionAuditSessionID"]
        let sessionID = audit.map { "\($0)" } ?? "console-\(uid)"
        let loginwindowFront = NSWorkspace.shared.frontmostApplication?.bundleIdentifier == "com.apple.loginwindow"
        let fastUserSwitching = !self.sessionActive || !onConsole
        lock.lock()
        let saver = screenSaverActive
        let activeSession = sessionActive
        lock.unlock()
        let locked = !onConsole || !loginDone || screenLocked || safeLogin || saver || !activeSession ||
            loginwindowFront
        let boot = Self.bootTime()
        return [
            "ok": true,
            "session": [
                "console_uid": uid,
                "console_user": user.isEmpty ? "unknown" : user,
                "session_id": sessionID,
                "boot_id": boot.id,
                "boot_time_ns": boot.ns,
                "on_console": onConsole,
                "login_done": loginDone,
                "unlocked": !locked,
                "locked": locked,
                "loginwindow_active": loginwindowFront || safeLogin,
                "fast_user_switching": fastUserSwitching,
                "screensaver": saver,
                "console_session_active": activeSession && onConsole,
            ],
        ]
    }

    func locked() -> Bool {
        let session = sessionPayload()["session"] as? [String: Any] ?? [:]
        return !(session["unlocked"] as? Bool ?? false)
    }

    // MARK: - Window identity and foreground matching

    private func windowEntry(
        windowID: Int,
        pid: pid_t,
        launchTimeNs: Int,
        title: String,
        bounds: CGRect,
        bundleID: String,
        bundlePath: String,
        appName: String,
        subrole: String,
        modal: Bool,
        zIndex: Int,
        secureInput: Bool,
        displayID: Int
    ) -> [String: Any] {
        [
            "window_id": windowID,
            "cua_window_id": windowID,
            "pid": Int(pid),
            "cua_pid": Int(pid),
            "pid_start_ticks": launchTimeNs,
            "launch_time_ns": launchTimeNs,
            "title": title,
            "bounds": [
                "x": Int(bounds.origin.x.rounded()),
                "y": Int(bounds.origin.y.rounded()),
                "width": Int(bounds.size.width.rounded()),
                "height": Int(bounds.size.height.rounded()),
            ],
            "bundle_id": bundleID,
            "bundle_path": bundlePath,
            "app_name": appName,
            "ax_role": "AXWindow",
            "subrole": subrole,
            "modal": modal,
            "active": true,
            "window_type": subrole.lowercased() == "axdialog" ? "dialog" : "normal",
            "is_on_screen": true,
            "display_id": displayID,
            "secure_input": secureInput,
            "z_index": zIndex,
        ]
    }

    private func resolvedWindow(
        pid: pid_t,
        launchTimeNs: Int,
        bundleID: String,
        bundlePath: String,
        appName: String,
        focusedWindow: AXUIElement,
        secureInput: Bool
    ) -> [String: Any]? {
        let role = Self.axString(focusedWindow, kAXRoleAttribute as String) ?? ""
        guard role == "AXWindow" else { return nil }
        let subrole = Self.axString(focusedWindow, kAXSubroleAttribute as String) ?? ""
        let title = Self.axString(focusedWindow, kAXTitleAttribute as String) ?? ""
        guard !title.isEmpty, let bounds = Self.axRect(focusedWindow) else { return nil }
        let cg = Self.cgWindows(for: pid)
        // Require one unique CG window for the focused AX window with exact
        // PID + title + bounds.  Never choose among same-title same-bounds
        // duplicates by array order or index alone.
        let candidates = cg.filter { entry in
            let number = (entry[kCGWindowNumber as String] as? NSNumber)?.intValue ?? 0
            guard number > 0, let cgBounds = Self.cgBounds(entry) else { return false }
            let cgTitle = (entry[kCGWindowName as String] as? String) ?? ""
            return cgTitle == title &&
                Int(cgBounds.origin.x.rounded()) == Int(bounds.origin.x.rounded()) &&
                Int(cgBounds.origin.y.rounded()) == Int(bounds.origin.y.rounded()) &&
                Int(cgBounds.size.width.rounded()) == Int(bounds.size.width.rounded()) &&
                Int(cgBounds.size.height.rounded()) == Int(bounds.size.height.rounded())
        }
        guard candidates.count == 1 else { return nil }
        let entry = candidates[0]
        let number = (entry[kCGWindowNumber as String] as? NSNumber)?.intValue ?? 0
        guard number > 0 else { return nil }
        let zIndex = cg.firstIndex { candidate in
            ((candidate[kCGWindowNumber as String] as? NSNumber)?.intValue ?? 0) == number
        } ?? 0
        guard let displayID = Self.displayID(containing: bounds) else { return nil }
        let modal = Self.isModalWindow(focusedWindow, subrole: subrole)
        return windowEntry(
            windowID: number,
            pid: pid,
            launchTimeNs: launchTimeNs,
            title: title,
            bounds: bounds,
            bundleID: bundleID,
            bundlePath: bundlePath,
            appName: appName,
            subrole: subrole,
            modal: modal,
            zIndex: zIndex,
            secureInput: secureInput,
            displayID: displayID
        )
    }

    func frontWindowPayload() -> [String: Any] {
        let displays = displaysPayload()
        guard let app = NSWorkspace.shared.frontmostApplication else {
            return ["ok": true, "displays": displays["displays"] ?? [],
                    "frontmost": ["pid": 0, "bundle_id": "", "bundle_path": "", "app_name": "",
                                  "launch_time_ns": 0, "is_host": false],
                    "ax_focused": ["window_id": 0, "role": "", "subrole": "", "title": "",
                                   "bounds": ["x": 0, "y": 0, "width": 0, "height": 0], "secure_input": false, "modal": false],
                    "matches": []]
        }
        let pid = app.processIdentifier
        let bundleID = app.bundleIdentifier ?? ""
        let bundlePath = app.bundleURL?.path ?? ""
        let appName = app.localizedName ?? ""
        let launch = Self.processLaunchTimeNs(pid: pid)
        let frontmost: [String: Any] = [
            "pid": Int(pid),
            "bundle_id": bundleID,
            "bundle_path": bundlePath,
            "app_name": appName,
            "launch_time_ns": launch,
            "is_host": bundleID == DeskAgentHostConstants.bundleID || pid == getpid(),
        ]
        var emptyFocus: [String: Any] = [
            "window_id": 0, "role": "", "subrole": "", "title": "",
            "bounds": ["x": 0, "y": 0, "width": 0, "height": 0],
            "secure_input": false, "modal": false,
        ]
        if let reason = Self.protectedReason(bundleID: bundleID, bundlePath: bundlePath) {
            return ["ok": true, "displays": displays["displays"] ?? [], "frontmost": frontmost,
                    "ax_focused": emptyFocus, "matches": [], "protected_surface": true,
                    "protected_reason": reason]
        }
        let appElement = AXUIElementCreateApplication(pid)
        let systemWide = AXUIElementCreateSystemWide()
        var focusedElement: AXUIElement? = nil
        if let value = Self.axAttribute(appElement, kAXFocusedUIElementAttribute as String),
           CFGetTypeID(value) == AXUIElementGetTypeID() {
            focusedElement = unsafeBitCast(value, to: AXUIElement.self)
        }
        let focusedWindow: AXUIElement?
        if let value = Self.axAttribute(appElement, kAXFocusedWindowAttribute as String),
           CFGetTypeID(value) == AXUIElementGetTypeID() {
            focusedWindow = unsafeBitCast(value, to: AXUIElement.self)
        } else if let value = Self.axAttribute(systemWide, kAXFocusedUIElementAttribute as String),
                  CFGetTypeID(value) == AXUIElementGetTypeID() {
            let element = unsafeBitCast(value, to: AXUIElement.self)
            if let elementPid = Self.axPid(element), elementPid == pid,
               Self.axString(element, kAXRoleAttribute as String) == "AXWindow" {
                focusedWindow = element
            } else {
                focusedWindow = nil
            }
        } else {
            focusedWindow = nil
        }
        guard let focused = focusedWindow else {
            return ["ok": true, "displays": displays["displays"] ?? [], "frontmost": frontmost,
                    "ax_focused": emptyFocus, "matches": []]
        }
        let secureFocus = (focusedElement.map { Self.isSecureElement($0) } ?? false) || Self.isSecureElement(focused)
        let focusRole = Self.axString(focused, kAXRoleAttribute as String) ?? ""
        let focusSubrole = Self.axString(focused, kAXSubroleAttribute as String) ?? ""
        let focusTitle = Self.axString(focused, kAXTitleAttribute as String) ?? ""
        let focusBounds = Self.axRect(focused) ?? .zero
        emptyFocus = [
            "window_id": 0,
            "pid": Int(pid),
            "role": focusRole,
            "subrole": focusSubrole,
            "title": focusTitle,
            "bounds": [
                "x": Int(focusBounds.origin.x.rounded()),
                "y": Int(focusBounds.origin.y.rounded()),
                "width": Int(focusBounds.size.width.rounded()),
                "height": Int(focusBounds.size.height.rounded()),
            ],
            "secure_input": secureFocus,
            "modal": Self.isModalWindow(focused, subrole: focusSubrole),
        ]
        if secureFocus {
            return ["ok": true, "displays": displays["displays"] ?? [], "frontmost": frontmost,
                    "ax_focused": emptyFocus, "matches": [], "secure_input_focus": true]
        }
        guard let match = resolvedWindow(
                pid: pid,
                launchTimeNs: launch,
                bundleID: bundleID,
                bundlePath: bundlePath,
                appName: appName,
                focusedWindow: focused,
                secureInput: secureFocus
              ) else {
            return ["ok": true, "displays": displays["displays"] ?? [], "frontmost": frontmost,
                    "ax_focused": emptyFocus, "matches": []]
        }
        var matches: [[String: Any]] = []
        // Emit only the uniquely matched focused window; duplicate same-title
        // fixture windows have distinct CG window numbers.
        if let number = match["window_id"] as? Int, number > 0 {
            matches.append(match)
        }
        return ["ok": true, "displays": displays["displays"] ?? [], "frontmost": frontmost,
                "ax_focused": emptyFocus, "matches": matches,
                "protected_surface": false, "secure_input_focus": false]
    }

    func listWindowsPayload() -> [String: Any] {
        let displays = displaysPayload()
        let options: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
        guard let raw = CGWindowListCopyWindowInfo(options, kCGNullWindowID) as? [[String: Any]] else {
            return ["ok": true, "displays": displays["displays"] ?? [], "windows": []]
        }
        var entries: [[String: Any]] = []
        for (index, entry) in raw.enumerated() {
            let layer = (entry[kCGWindowLayer as String] as? NSNumber)?.intValue ?? -1
            guard layer == 0 else { continue }
            let pid = (entry[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value ?? 0
            guard pid > 0 else { continue }
            let bundleID = NSRunningApplication(processIdentifier: pid)?.bundleIdentifier ?? ""
            let bundlePath = NSRunningApplication(processIdentifier: pid)?.bundleURL?.path ?? ""
            if Self.protectedReason(bundleID: bundleID, bundlePath: bundlePath) != nil { continue }
            let number = (entry[kCGWindowNumber as String] as? NSNumber)?.intValue ?? 0
            guard number > 0, let bounds = Self.cgBounds(entry),
                  let displayID = Self.displayID(containing: bounds) else { continue }
            let title = (entry[kCGWindowName as String] as? String) ?? ""
            let owner = (entry[kCGWindowOwnerName as String] as? String) ?? ""
            let launch = Self.processLaunchTimeNs(pid: pid)
            let axApp = AXUIElementCreateApplication(pid)
            var modal = false
            for axWindow in Self.axWindows(axApp) {
                guard let axBounds = Self.axRect(axWindow),
                      Int(axBounds.origin.x.rounded()) == Int(bounds.origin.x.rounded()),
                      Int(axBounds.origin.y.rounded()) == Int(bounds.origin.y.rounded()),
                      Int(axBounds.size.width.rounded()) == Int(bounds.size.width.rounded()),
                      Int(axBounds.size.height.rounded()) == Int(bounds.size.height.rounded()) else { continue }
                let subrole = Self.axString(axWindow, kAXSubroleAttribute as String) ?? ""
                if Self.isModalWindow(axWindow, subrole: subrole) { modal = true }
            }
            entries.append(windowEntry(
                windowID: number, pid: pid, launchTimeNs: launch, title: title, bounds: bounds,
                bundleID: bundleID, bundlePath: bundlePath, appName: owner, subrole: "",
                modal: modal, zIndex: index, secureInput: false, displayID: displayID
            ))
        }
        return ["ok": true, "displays": displays["displays"] ?? [], "windows": entries]
    }

    // MARK: - Focused control evidence for fill actions

    private static func cuaRole(_ axRole: String) -> String {
        switch axRole {
        case "AXTextField", "AXTextArea", "AXComboBox", "AXSearchField": return "text"
        case "AXButton": return "button"
        case "AXCheckBox": return "checkbox"
        case "AXRadioButton": return "radio"
        default: return axRole.lowercased()
        }
    }

    func focusedControlPayload(pid: pid_t, bounds: CGRect?) -> [String: Any] {
        guard pid > 0 else { return ["ok": true, "controls": []] }
        let app = AXUIElementCreateApplication(pid)
        guard let raw = Self.axAttribute(app, kAXFocusedUIElementAttribute as String),
              CFGetTypeID(raw) == AXUIElementGetTypeID() else {
            return ["ok": true, "controls": []]
        }
        let element = unsafeBitCast(raw, to: AXUIElement.self)
        if let elementPid = Self.axPid(element), elementPid != pid {
            return ["ok": true, "controls": []]
        }
        if Self.isSecureElement(element) {
            return ["ok": true, "controls": [], "secure_input": true]
        }
        let role = Self.axString(element, kAXRoleAttribute as String) ?? ""
        let name = Self.axString(element, kAXTitleAttribute as String)
            ?? Self.axString(element, kAXDescriptionAttribute as String) ?? ""
        guard let frame = Self.axRect(element) else { return ["ok": true, "controls": []] }
        let enabled = Self.axBool(element, kAXEnabledAttribute as String) ?? true
        let hidden = Self.axBool(element, "AXHidden") ?? false
        let showing = !hidden && (bounds == nil || bounds!.intersects(frame))
        let editableRoles: Set<String> = ["AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"]
        let controls: [[String: Any]] = [
            [
                "role": Self.cuaRole(role),
                "ax_role": role,
                "name": name,
                "bounds": [
                    "x": Int(frame.origin.x.rounded()),
                    "y": Int(frame.origin.y.rounded()),
                    "width": Int(frame.size.width.rounded()),
                    "height": Int(frame.size.height.rounded()),
                ],
                "focused": true,
                "editable": editableRoles.contains(role),
                "enabled": enabled,
                "showing": showing,
            ],
        ]
        return ["ok": true, "controls": controls]
    }

    // MARK: - AppKit boundary conversion helpers

    static func appKitToQuartz(_ point: CGPoint, primaryHeight: CGFloat) -> CGPoint {
        CGPoint(x: point.x, y: primaryHeight - point.y)
    }

    static func quartzToAppKit(_ point: CGPoint, primaryHeight: CGFloat) -> CGPoint {
        CGPoint(x: point.x, y: primaryHeight - point.y)
    }
}

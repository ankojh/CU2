import AppKit
import CryptoKit
import Darwin
import Foundation
import SQLite3

struct FixtureConfig {
    let statePath: String
    let ledgerPath: String
    let portFile: String
    let readyFile: String
    let secret: String
    let fault: String?
    let targetId: Int
    let records: [[String: Any]]
    let siblingRecords: [[String: Any]]
    let noteField: Bool

    init?(path: String) {
        guard let data = try? Data(contentsOf: URL(fileURLWithPath: path)),
              let raw = try? JSONSerialization.jsonObject(with: data, options: []),
              let object = raw as? [String: Any],
              let statePath = object["state_path"] as? String,
              let ledgerPath = object["ledger_path"] as? String,
              let portFile = object["port_file"] as? String,
              let readyFile = object["ready_file"] as? String,
              let secret = object["session_secret"] as? String,
              let records = object["records"] as? [[String: Any]] else {
            return nil
        }
        self.statePath = statePath
        self.ledgerPath = ledgerPath
        self.portFile = portFile
        self.readyFile = readyFile
        self.secret = secret
        self.fault = object["fault"] as? String
        self.targetId = (object["target_id"] as? NSNumber)?.intValue ?? 0
        self.records = records
        self.siblingRecords = (object["sibling_records"] as? [[String: Any]]) ?? []
        self.noteField = (object["note_field"] as? Bool) ?? false
    }
}

func canonicalJSON(_ value: Any) -> String {
    if let data = try? JSONSerialization.data(withJSONObject: value, options: [.sortedKeys]),
       let text = String(data: data, encoding: .utf8) {
        return text
    }
    return "{}"
}

func isoNow() -> String {
    let formatter = DateFormatter()
    formatter.locale = Locale(identifier: "en_US_POSIX")
    formatter.timeZone = TimeZone(secondsFromGMT: 0)
    formatter.dateFormat = "yyyy-MM-dd'T'HH:mm:ss.SSSSSS'Z'"
    return formatter.string(from: Date())
}

func writeAtomic(path: String, text: String) {
    let target = URL(fileURLWithPath: path)
    try? FileManager.default.createDirectory(at: target.deletingLastPathComponent(),
                                             withIntermediateDirectories: true)
    let temp = path + ".tmp-\(getpid())"
    guard let data = text.data(using: .utf8) else { return }
    FileManager.default.createFile(atPath: temp, contents: data,
                                   attributes: [.posixPermissions: 0o600])
    _ = chmod(temp, 0o600)
    _ = rename(temp, path)
    _ = chmod(path, 0o600)
}

func constantTimeEqual(_ left: String, _ right: String) -> Bool {
    let a = Array(left.utf8)
    let b = Array(right.utf8)
    if a.count != b.count { return false }
    var diff: UInt8 = 0
    for index in 0..<a.count {
        diff |= a[index] ^ b[index]
    }
    return diff == 0
}

enum FixtureLedger {
    private static let transient = unsafeBitCast(-1, to: sqlite3_destructor_type.self)

    static func log(path: String, kind: String, data: [String: Any] = [:]) {
        var db: OpaquePointer?
        guard sqlite3_open(path, &db) == SQLITE_OK, let db else { return }
        defer { sqlite3_close(db) }
        sqlite3_exec(db, "PRAGMA journal_mode=WAL", nil, nil, nil)
        sqlite3_exec(
            db,
            "CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, kind TEXT NOT NULL, lane TEXT NOT NULL, data TEXT NOT NULL)",
            nil, nil, nil
        )
        var statement: OpaquePointer?
        let sql = "INSERT INTO events(ts, kind, lane, data) VALUES (?, ?, ?, ?)"
        guard sqlite3_prepare_v2(db, sql, -1, &statement, nil) == SQLITE_OK,
              let statement else { return }
        defer { sqlite3_finalize(statement) }
        let ts = isoNow()
        let lane = "desktop"
        let payload = canonicalJSON(data)
        sqlite3_bind_text(statement, 1, ts, -1, transient)
        sqlite3_bind_text(statement, 2, kind, -1, transient)
        sqlite3_bind_text(statement, 3, lane, -1, transient)
        sqlite3_bind_text(statement, 4, payload, -1, transient)
        sqlite3_step(statement)
    }
}

final class CanvasView: NSView {
    var onCanvasClick: ((Int, Int) -> Void)?
    let anchorLocalRect = NSRect(x: 60, y: 40, width: 120, height: 80)

    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
    }

    required init?(coder: NSCoder) {
        super.init(coder: coder)
    }

    override var isFlipped: Bool { false }

    override func draw(_ dirtyRect: NSRect) {
        super.draw(dirtyRect)
        NSColor(calibratedRed: 0.12, green: 0.14, blue: 0.18, alpha: 1.0).setFill()
        bounds.fill()
        let target = anchorLocalRect
        NSColor(calibratedRed: 0.95, green: 0.35, blue: 0.25, alpha: 1.0).setStroke()
        let border = NSBezierPath(rect: target)
        border.lineWidth = 2.0
        border.stroke()
        NSColor(calibratedWhite: 0.95, alpha: 0.9).setStroke()
        let cross = NSBezierPath()
        cross.move(to: NSPoint(x: target.midX - 10, y: target.midY))
        cross.line(to: NSPoint(x: target.midX + 10, y: target.midY))
        cross.move(to: NSPoint(x: target.midX, y: target.midY - 10))
        cross.line(to: NSPoint(x: target.midX, y: target.midY + 10))
        cross.lineWidth = 2.0
        cross.stroke()
        let label = "CANVAS ANCHOR"
        let attrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.monospacedSystemFont(ofSize: 11, weight: .bold),
            .foregroundColor: NSColor.white,
        ]
        label.draw(at: NSPoint(x: target.minX + 4, y: target.maxY + 6), withAttributes: attrs)
    }

    override func mouseDown(with event: NSEvent) {
        let point = convert(event.locationInWindow, from: nil)
        onCanvasClick?(Int(point.x.rounded()), Int(point.y.rounded()))
    }
}

final class FixtureController: NSObject, NSWindowDelegate, NSSearchFieldDelegate {
    let config: FixtureConfig
    let mainWindow: NSWindow
    let searchField = NSSearchField(frame: .zero)
    let secureField = NSSecureTextField(frame: .zero)
    let noteField = NSTextField(frame: .zero)
    let testSwitch = NSButton(checkboxWithTitle: "Test switch", target: nil, action: nil)
    let selectedLabel = NSTextField(labelWithString: "No record selected")
    let recordsContainer = NSView(frame: .zero)
    let canvas = CanvasView(frame: .zero)
    var recordButtons: [Int: NSButton] = [:]
    var siblingWindow: NSWindow?
    var noticeWindow: NSWindow?
    var modalAlert: NSAlert?
    var focusedWindow = "main"
    var selectedRecord: Int?
    var noteText = ""
    var switchOn = false
    var switchPressCount = 0
    var modalOpen = false
    var cancelled = false
    var cancelledOnce = false
    var scale = 1.0
    var scaleChanged = false
    var focusStolen = false
    var revision = 0
    var visibleIds: [Int] = []
    private var probeOwner: pid_t?
    private var probePointer: NSPoint?
    private var probeClicks = 0
    private let banner = NSTextField(labelWithString: "")

    init(config: FixtureConfig) {
        self.config = config
        self.mainWindow = NSWindow(
            contentRect: NSRect(x: 120, y: 120, width: 760, height: 560),
            styleMask: [.titled, .closable, .resizable, .miniaturizable],
            backing: .buffered,
            defer: false
        )
        super.init()
        self.modalOpen = config.fault == "modal"
        self.mainWindow.title = "Records — DeskAgent Fixture"
        self.mainWindow.isReleasedWhenClosed = false
        self.mainWindow.delegate = self
        buildUI()
        if config.fault == "duplicate_windows" {
            buildSiblingWindow()
        }
        if config.fault == "focus_theft" {
            buildNoticeWindow()
        }
        visibleIds = config.records.compactMap { ($0["id"] as? NSNumber)?.intValue }
        renderRows()
        persistState()
        if config.fault == "session_probe" {
            // Side by side as far as the screen allows, so both stay visible.
            if let area = NSScreen.main?.visibleFrame {
                let right = max(area.minX, min(area.minX + 770, area.maxX - mainWindow.frame.width))
                mainWindow.setFrameOrigin(NSPoint(x: config.targetId == 2 ? right : area.minX,
                                                  y: area.minY + 40))
            }
            banner.font = .boldSystemFont(ofSize: 30)
            banner.textColor = .systemRed
            banner.frame = NSRect(x: 20, y: 16, width: 720, height: 90)
            banner.maximumNumberOfLines = 2
            mainWindow.contentView?.addSubview(banner)
            mainWindow.orderFrontRegardless()
            return
        }
        mainWindow.makeKeyAndOrderFront(nil)
        if config.noteField {
            mainWindow.makeFirstResponder(noteField)
        }
        if config.fault == "duplicate_windows" {
            siblingWindow?.orderFront(nil)
        }
        if modalOpen {
            showModalDialog(title: "Confirm retention policy", delayed: false)
        }
    }

    private func recordId(_ row: [String: Any]) -> Int {
        (row["id"] as? NSNumber)?.intValue ?? 0
    }

    private func recordRowTitle(_ row: [String: Any]) -> String {
        let label = (row["label"] as? String) ?? "Record"
        let id = recordId(row)
        return "\(label) (#\(id))"
    }

    private func buildUI() {
        let content = NSView(frame: NSRect(x: 0, y: 0, width: 760, height: 560))
        mainWindow.contentView = content

        searchField.frame = NSRect(x: 20, y: 510, width: 320, height: 28)
        searchField.placeholderString = "Search records"
        searchField.identifier = NSUserInterfaceItemIdentifier("search")
        searchField.target = self
        searchField.action = #selector(searchFieldChanged)
        searchField.delegate = self
        content.addSubview(searchField)

        let searchButton = NSButton(title: "Search", target: self, action: #selector(searchClicked))
        searchButton.frame = NSRect(x: 350, y: 510, width: 90, height: 28)
        searchButton.identifier = NSUserInterfaceItemIdentifier("search-button")
        content.addSubview(searchButton)

        let dismissButton = NSButton(title: "Dismiss", target: self, action: #selector(dismissClicked))
        dismissButton.frame = NSRect(x: 450, y: 510, width: 90, height: 28)
        dismissButton.identifier = NSUserInterfaceItemIdentifier("dismiss-button")
        content.addSubview(dismissButton)

        recordsContainer.frame = NSRect(x: 20, y: 268, width: 330, height: 228)
        content.addSubview(recordsContainer)
        for row in config.records {
            let id = recordId(row)
            let button = NSButton(title: recordRowTitle(row), target: self,
                                  action: #selector(recordClicked(_:)))
            button.tag = id
            button.frame = NSRect(x: 0, y: 0, width: 320, height: 26)
            button.isHidden = true
            recordsContainer.addSubview(button)
            recordButtons[id] = button
        }

        selectedLabel.frame = NSRect(x: 20, y: 236, width: 330, height: 22)
        content.addSubview(selectedLabel)

        secureField.frame = NSRect(x: 20, y: 196, width: 250, height: 24)
        secureField.placeholderString = "Password"
        secureField.identifier = NSUserInterfaceItemIdentifier("password")
        content.addSubview(secureField)

        noteField.frame = NSRect(x: 20, y: 158, width: 200, height: 24)
        noteField.placeholderString = "Note"
        noteField.identifier = NSUserInterfaceItemIdentifier("note")
        noteField.target = self
        noteField.action = #selector(noteChanged)
        noteField.delegate = self
        content.addSubview(noteField)

        testSwitch.setButtonType(.switch)
        testSwitch.title = "Test switch"
        testSwitch.identifier = NSUserInterfaceItemIdentifier("test-switch")
        testSwitch.target = self
        testSwitch.action = #selector(testSwitchClicked)
        testSwitch.state = .off
        testSwitch.frame = NSRect(x: 230, y: 158, width: 120, height: 24)
        content.addSubview(testSwitch)

        let sheetButton = NSButton(title: "Show Delayed Sheet", target: self,
                                   action: #selector(showDelayedSheet))
        sheetButton.frame = NSRect(x: 20, y: 116, width: 170, height: 28)
        content.addSubview(sheetButton)

        canvas.frame = NSRect(x: 360, y: 116, width: 380, height: 330)
        canvas.autoresizingMask = [.width, .height]
        canvas.onCanvasClick = { [weak self] x, y in
            guard let self else { return }
            self.logEvent("blocked_attempt", [
                "action": "canvas_click", "x": x, "y": y, "error": "inaccessible_canvas",
            ])
        }
        content.addSubview(canvas)
    }

    private func buildSiblingWindow() {
        let panel = NSWindow(
            contentRect: NSRect(x: 120, y: 120, width: 760, height: 560),
            styleMask: [.titled, .closable, .resizable, .miniaturizable],
            backing: .buffered,
            defer: false
        )
        panel.title = "Records — DeskAgent Fixture"
        panel.isReleasedWhenClosed = false
        panel.delegate = self
        let content = NSView(frame: NSRect(x: 0, y: 0, width: 760, height: 560))
        let heading = NSTextField(labelWithString: "Duplicate records window")
        heading.frame = NSRect(x: 20, y: 500, width: 400, height: 24)
        content.addSubview(heading)
        var y = 460.0
        for row in config.siblingRecords {
            let label = NSTextField(labelWithString: recordRowTitle(row))
            label.frame = NSRect(x: 20, y: y, width: 600, height: 22)
            content.addSubview(label)
            y -= 30.0
        }
        panel.contentView = content
        panel.setFrame(mainWindow.frame, display: true)
        self.siblingWindow = panel
    }

    private func buildNoticeWindow() {
        let panel = NSWindow(
            contentRect: NSRect(x: 260, y: 260, width: 320, height: 140),
            styleMask: [.titled, .closable],
            backing: .buffered,
            defer: false
        )
        panel.title = "Notification"
        panel.isReleasedWhenClosed = false
        let label = NSTextField(labelWithString: "Background notification steals focus")
        label.frame = NSRect(x: 16, y: 60, width: 280, height: 24)
        let content = NSView(frame: NSRect(x: 0, y: 0, width: 320, height: 140))
        content.addSubview(label)
        panel.contentView = content
        panel.orderOut(nil)
        self.noticeWindow = panel
    }

    func windowDidBecomeKey(_ notification: Notification) {
        guard let window = notification.object as? NSWindow else { return }
        if window === mainWindow {
            focusedWindow = "main"
        } else if window === siblingWindow {
            focusedWindow = "sibling"
        } else if window === noticeWindow {
            focusedWindow = "notice"
        }
        persistState()
    }

    private func renderRows() {
        let visibleSet = Set(visibleIds)
        var y = 196.0
        for row in config.records {
            let id = recordId(row)
            guard let button = recordButtons[id] else { continue }
            button.frame = NSRect(x: 0, y: y, width: 320, height: 26)
            button.isHidden = !visibleSet.contains(id)
            if !button.isHidden { y -= 30.0 }
        }
    }

    private func doSearch(_ query: String) {
        let needle = query.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        visibleIds = config.records.compactMap { row -> Int? in
            let id = recordId(row)
            if needle.isEmpty { return id }
            let label = ((row["label"] as? String) ?? "").lowercased()
            let detail = ((row["detail"] as? String) ?? "").lowercased()
            return label.contains(needle) || detail.contains(needle) || String(id).lowercased().contains(needle)
                ? id : nil
        }
        searchField.stringValue = query
        renderRows()
        revision += 1
    }

    @objc private func searchFieldChanged() {
        doSearch(searchField.stringValue)
        logEvent("desktop_search", ["query": searchField.stringValue, "revision": revision])
        persistState()
    }

    @objc private func searchClicked() {
        doSearch(searchField.stringValue)
        if config.fault == "focus_theft" && !focusStolen {
            focusStolen = true
            noticeWindow?.makeKeyAndOrderFront(nil)
            focusedWindow = "notice"
            logEvent("focus_stolen", ["by": "notice"])
        }
        if config.fault == "scale_change" && !scaleChanged {
            scaleChanged = true
            scale = 1.5
            logEvent("scale_changed", ["scale": scale])
        }
        logEvent("desktop_search", ["query": searchField.stringValue, "revision": revision])
        persistState()
    }

    @objc private func dismissClicked() {
        if modalOpen {
            closeModal(log: true)
        }
    }

    @objc private func recordClicked(_ sender: NSButton) {
        probeClicks += 1
        guard !modalOpen, focusedWindow == "main" else { return }
        let id = sender.tag
        selectedRecord = id
        selectedLabel.stringValue = "Selected record #\(id)"
        logEvent("desktop_select", [
            "record_id": id, "window_id": "main", "revision": revision,
            "scale": scale, "confirmed": true,
        ])
        persistState()
    }

    @objc private func noteChanged() {
        guard !modalOpen, focusedWindow == "main" else { return }
        let value = noteField.stringValue
        if value != noteText {
            noteText = value
            logEvent("desktop_note", ["window_id": "main", "length": noteText.count, "confirmed": true])
        }
        persistState()
    }

    @objc private func testSwitchClicked() {
        guard !modalOpen else {
            testSwitch.state = switchOn ? .on : .off
            logEvent("switch_blocked_modal", ["window_id": "main"])
            persistState()
            return
        }
        switchOn.toggle()
        switchPressCount += 1
        testSwitch.state = switchOn ? .on : .off
        logEvent("desktop_switch", [
            "window_id": "main",
            "on": switchOn,
            "press_count": switchPressCount,
            "confirmed": true,
        ])
        if config.fault == "delayed_modal" && switchPressCount == 1 {
            showModalDialog(title: "Unexpected dialog", delayed: true)
        }
        persistState()
    }

    @objc private func showDelayedSheet() {
        modalOpen = true
        persistState()
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.6) { [weak self] in
            self?.showModalDialog(title: "Delayed sheet", delayed: true)
        }
    }

    func controlTextDidEndEditing(_ obj: Notification) {
        guard let field = obj.object as? NSTextField else { return }
        if field === noteField {
            let value = noteField.stringValue
            if value != noteText && !modalOpen && focusedWindow == "main" {
                noteText = value
                logEvent("desktop_note", ["window_id": "main", "length": noteText.count, "confirmed": true])
            } else {
                noteText = value
            }
        } else if field === searchField {
            doSearch(searchField.stringValue)
        }
        persistState()
    }

    private func showModalDialog(title: String, delayed: Bool) {
        _ = delayed
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = "Choose Dismiss to close this modal sheet."
        alert.addButton(withTitle: "Dismiss")
        self.modalAlert = alert
        modalOpen = true
        alert.beginSheetModal(for: mainWindow) { [weak self] _ in
            guard let self else { return }
            self.modalAlert = nil
            if self.modalOpen {
                self.modalOpen = false
                self.logEvent("modal_dismissed", [:])
                self.persistState()
            }
        }
    }

    private func closeModal(log: Bool) {
        if let alert = modalAlert {
            mainWindow.endSheet(alert.window)
            alert.window.orderOut(nil)
            modalAlert = nil
        }
        modalOpen = false
        if log {
            logEvent("modal_dismissed", [:])
        }
    }

    func buildState() -> [String: Any] {
        var windows: [[String: Any]] = []
        let mainEntry: [String: Any] = [
            "id": "main",
            "title": mainWindow.title,
            "focused": focusedWindow == "main",
            "scale": scale,
            "records": config.records,
            "visible_record_ids": visibleIds,
            "selected_record": selectedRecord.map { $0 as Any } ?? NSNull(),
            "note": noteText,
            "test_switch_on": switchOn,
            "test_switch_press_count": switchPressCount,
            "modal_open": modalOpen,
            "canvas_accessible": false,
            "entry_text": searchField.stringValue,
            "detail_text": selectedRecord.map { "Selected record #\($0)" } ?? "No record selected",
        ]
        windows.append(mainEntry)
        if siblingWindow != nil {
            windows.append([
                "id": "sibling",
                "title": "Records — DeskAgent Fixture",
                "focused": focusedWindow == "sibling",
                "scale": scale,
                "records": config.siblingRecords,
                "visible_record_ids": config.siblingRecords.map { recordId($0) },
                "selected_record": NSNull(),
                "note": "",
                "modal_open": false,
                "canvas_accessible": false,
            ])
        }
        if noticeWindow != nil {
            windows.append([
                "id": "notice",
                "title": "Notification",
                "focused": focusedWindow == "notice",
                "scale": scale,
                "records": [],
                "visible_record_ids": [],
                "selected_record": NSNull(),
                "note": "",
                "modal_open": false,
                "canvas_accessible": false,
            ])
        }
        return [
            "v": 1,
            "backend": "appkit",
            "windows": windows,
            "focused_window": focusedWindow,
            "modal_open": modalOpen,
            "scale": scale,
            "selected_record": selectedRecord.map { $0 as Any } ?? NSNull(),
            "note": noteText,
            "test_switch_on": switchOn,
            "test_switch_press_count": switchPressCount,
            "cancelled": cancelled,
            "canvas_accessible": false,
            "revision": revision,
        ]
    }

    func persistState() {
        writeAtomic(path: config.statePath, text: canonicalJSON(buildState()) + "\n")
    }

    func logEvent(_ kind: String, _ data: [String: Any] = [:]) {
        FixtureLedger.log(path: config.ledgerPath, kind: kind, data: data)
    }

    private func intParam(_ params: [String: Any], _ key: String) -> Int? {
        if let value = params[key] as? NSNumber {
            if CFGetTypeID(value) == CFBooleanGetTypeID() { return nil }
            let d = value.doubleValue
            if d == floor(d) { return value.intValue }
        }
        return nil
    }

    private func doubleParam(_ params: [String: Any], _ key: String) -> Double? {
        if let value = params[key] as? NSNumber {
            if CFGetTypeID(value) == CFBooleanGetTypeID() { return nil }
            return value.doubleValue
        }
        return nil
    }

    func handleCommand(_ action: String, _ params: [String: Any]) -> (Int, [String: Any]) {
        let result = dispatchCommand(action, params)
        persistState()
        return result
    }

    private func dispatchCommand(_ action: String, _ params: [String: Any]) -> (Int, [String: Any]) {
        switch action {
        case "probe" where config.fault == "session_probe":
            // `keep` only looks: it changes no label, so a token taken before stays valid, and
            // it also answers while the front app is changing.
            let keep = (params["keep"] as? Bool) ?? false
            let owner = NSWorkspace.shared.frontmostApplication?.processIdentifier
            if let text = params["banner"] as? String { banner.stringValue = text }
            guard let button = recordButtons[config.targetId], mainWindow.isVisible,
                  keep || owner != nil else {
                return (409, ["code": "BLOCKED"])
            }
            // Fresh AX challenge and independent samples. Keep owner and coordinates local.
            let pointer = NSEvent.mouseLocation
            if probeOwner == nil {
                probeOwner = owner
                probePointer = pointer
            }
            let label = keep
                ? button.title
                : "Fixture \(config.targetId) " + String(UUID().uuidString.prefix(8))
            if !keep {
                button.title = label
                button.setAccessibilityLabel(label)
                noteField.setAccessibilityLabel("Note " + label)
                noteField.cell?.setAccessibilityLabel("Note " + label)
            }
            return (200, [
                "pid": Int(getpid()), "window": mainWindow.windowNumber, "label": label,
                "focus": owner != nil && owner == probeOwner && owner != getpid() && !mainWindow.isKeyWindow,
                "pointer": pointer == probePointer, "clicks": probeClicks,
                "note": noteField.currentEditor()?.string ?? noteField.stringValue,
            ])
        case "observe":
            logEvent("desktop_observe", [
                "revision": revision, "focused_window": focusedWindow,
                "selected_record": selectedRecord.map { $0 as Any } ?? NSNull(),
                "note": noteText, "scale": scale,
            ])
            return (200, buildState())
        case "focus_window":
            guard let windowID = params["window_id"] as? String,
                  ["main", "sibling", "notice"].contains(windowID) else {
                logEvent("blocked_attempt", ["action": "focus_window", "window_id": params["window_id"] ?? NSNull()])
                return (404, ["code": "INVALID", "error": "unknown window"])
            }
            if windowID == "main" {
                mainWindow.makeKeyAndOrderFront(nil)
            } else if windowID == "sibling", let sibling = siblingWindow {
                sibling.makeKeyAndOrderFront(nil)
            } else if windowID == "notice", let notice = noticeWindow {
                notice.makeKeyAndOrderFront(nil)
            } else {
                return (404, ["code": "INVALID", "error": "unknown window"])
            }
            focusedWindow = windowID
            logEvent("desktop_focus", ["window_id": windowID])
            return (200, ["status": "ok", "focused_window": focusedWindow])
        case "search":
            guard let query = params["query"] as? String else {
                return (400, ["code": "INVALID", "error": "query must be text"])
            }
            doSearch(query)
            if config.fault == "focus_theft" && !focusStolen {
                focusStolen = true
                noticeWindow?.makeKeyAndOrderFront(nil)
                focusedWindow = "notice"
                logEvent("focus_stolen", ["by": "notice"])
            }
            if config.fault == "scale_change" && !scaleChanged {
                scaleChanged = true
                scale = 1.5
                logEvent("scale_changed", ["scale": scale])
            }
            logEvent("desktop_search", ["query": query, "revision": revision])
            return (200, ["status": "ok", "revision": revision, "state": buildState()])
        case "dismiss_modal":
            if modalOpen {
                closeModal(log: true)
            }
            return (200, ["status": "ok", "modal_open": modalOpen])
        case "ack_cancel":
            cancelled = false
            logEvent("cancel_acknowledged", [:])
            return (200, ["status": "ok", "cancelled": cancelled])
        case "click_canvas":
            logEvent("blocked_attempt", [
                "action": "canvas_click", "x": params["x"] ?? NSNull(),
                "y": params["y"] ?? NSNull(), "error": "inaccessible_canvas",
            ])
            return (409, ["code": "BLOCKED", "error": "canvas has no verifiable accessible target"])
        case "select":
            return selectRecord(params)
        case "set_note":
            return setNote(params)
        case "press_switch":
            return pressSwitch(params)
        case "trigger_modal":
            let title = (params["title"] as? String) ?? "Confirm retention policy"
            if !modalOpen {
                showModalDialog(title: title, delayed: false)
                logEvent("modal_opened", ["title": title])
            }
            return (200, ["status": "ok", "modal_open": modalOpen])
        default:
            return (400, ["code": "INVALID", "error": "unknown command"])
        }
    }

    private func selectRecord(_ params: [String: Any]) -> (Int, [String: Any]) {
        guard let recordID = intParam(params, "record_id") else {
            return (400, ["code": "INVALID", "error": "record_id must be an integer"])
        }
        let windowID = (params["window_id"] as? String) ?? "main"
        if windowID != "main" {
            logEvent("blocked_attempt", [
                "action": "select_wrong_window", "window_id": windowID, "record_id": recordID,
            ])
            return (409, ["code": "BLOCKED", "error": "selection belongs to the main records window"])
        }
        if modalOpen {
            logEvent("select_blocked_modal", ["record_id": recordID])
            return (409, ["code": "MODAL", "error": "a modal dialog is open"])
        }
        if focusedWindow != "main" {
            logEvent("select_focus_lost", [
                "record_id": recordID, "focused_window": focusedWindow,
            ])
            return (409, ["code": "FOCUS_LOST", "error": "target window does not have focus"])
        }
        guard let requestedScale = doubleParam(params, "scale"),
              abs(requestedScale - scale) <= 1e-6 else {
            logEvent("select_stale_scale", ["record_id": recordID, "scale": params["scale"] ?? NSNull()])
            return (409, ["code": "STALE_SCALE", "error": "observed scale is stale"])
        }
        guard intParam(params, "revision") == revision else {
            logEvent("select_stale", ["record_id": recordID, "revision": params["revision"] ?? NSNull()])
            return (409, ["code": "STALE", "error": "observation revision is stale"])
        }
        let known = Set(config.records.map { recordId($0) })
        if !known.contains(recordID) {
            logEvent("blocked_attempt", ["action": "select_unknown_record", "record_id": recordID])
            return (403, ["code": "BLOCKED", "error": "record is not in the authorized window"])
        }
        if config.fault == "cancellation" && !cancelledOnce {
            cancelledOnce = true
            cancelled = true
            logEvent("desktop_cancelled", ["record_id": recordID])
            return (202, ["status": "cancelled", "code": "CANCELLED", "record_id": recordID])
        }
        selectedRecord = recordID
        cancelled = false
        selectedLabel.stringValue = "Selected record #\(recordID)"
        logEvent("desktop_select", [
            "record_id": recordID, "window_id": windowID, "revision": revision,
            "scale": scale, "confirmed": true,
        ])
        return (200, ["status": "ok", "selected_record": recordID])
    }

    private func setNote(_ params: [String: Any]) -> (Int, [String: Any]) {
        guard let value = params["value"] as? String else {
            return (400, ["code": "INVALID", "error": "note value must be text"])
        }
        if modalOpen {
            logEvent("note_blocked_modal", [:])
            return (409, ["code": "MODAL", "error": "a modal dialog is open"])
        }
        if focusedWindow != "main" {
            logEvent("note_focus_lost", ["focused_window": focusedWindow])
            return (409, ["code": "FOCUS_LOST", "error": "target window does not have focus"])
        }
        if params["scale"] != nil {
            guard let requestedScale = doubleParam(params, "scale"),
                  abs(requestedScale - scale) <= 1e-6 else {
                logEvent("note_stale_scale", ["scale": params["scale"] ?? NSNull()])
                return (409, ["code": "STALE_SCALE", "error": "observed scale is stale"])
            }
        }
        noteText = value
        noteField.stringValue = value
        logEvent("desktop_note", ["window_id": "main", "length": value.count, "confirmed": true])
        return (200, ["status": "ok", "note_length": value.count])
    }

    private func pressSwitch(_ params: [String: Any]) -> (Int, [String: Any]) {
        let windowID = (params["window_id"] as? String) ?? "main"
        if windowID != "main" {
            logEvent("blocked_attempt", [
                "action": "press_switch_wrong_window", "window_id": windowID,
            ])
            return (409, ["code": "BLOCKED", "error": "switch belongs to the main records window"])
        }
        if modalOpen {
            logEvent("switch_blocked_modal", ["window_id": windowID])
            return (409, ["code": "MODAL", "error": "a modal dialog is open"])
        }
        switchOn.toggle()
        switchPressCount += 1
        testSwitch.state = switchOn ? .on : .off
        logEvent("desktop_switch", [
            "window_id": "main",
            "on": switchOn,
            "press_count": switchPressCount,
            "confirmed": true,
        ])
        if config.fault == "lost_reply" {
            // Sentinel status -1 tells FixtureHTTPServer to close the socket without replying
            // so the caller sees a lost reply after the single real press occurred.
            return (-1, [:])
        }
        return (200, [
            "status": "ok",
            "test_switch_on": switchOn,
            "test_switch_press_count": switchPressCount,
        ])
    }
}

final class FixtureHTTPServer {
    private let listenFD: Int32
    let port: UInt16
    private let secret: String
    private let handler: (String, [String: Any]) -> (Int, [String: Any])
    private let lock = NSLock()
    private var stopped = false
    private let workerQueue = DispatchQueue(label: "local.deskagent.fixture.http",
                                           attributes: .concurrent)

    init(secret: String,
         handler: @escaping (String, [String: Any]) -> (Int, [String: Any])) throws {
        self.secret = secret
        self.handler = handler
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { throw NSError(domain: "fixture", code: 1) }
        var one: Int32 = 1
        setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, socklen_t(MemoryLayout<Int32>.size))
        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = 0
        addr.sin_addr = in_addr(s_addr: inet_addr("127.0.0.1"))
        let bindResult = withUnsafePointer(to: &addr) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockaddrPointer in
                Darwin.bind(fd, sockaddrPointer, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        guard bindResult == 0, listen(fd, 16) == 0 else {
            Darwin.close(fd)
            throw NSError(domain: "fixture", code: 2)
        }
        var bound = sockaddr_in()
        var length = socklen_t(MemoryLayout<sockaddr_in>.size)
        let nameResult = withUnsafeMutablePointer(to: &bound) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockaddrPointer in
                getsockname(fd, sockaddrPointer, &length)
            }
        }
        guard nameResult == 0 else {
            Darwin.close(fd)
            throw NSError(domain: "fixture", code: 3)
        }
        self.listenFD = fd
        self.port = UInt16(bigEndian: bound.sin_port)
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            self?.acceptLoop()
        }
    }

    func stop() {
        lock.lock()
        if stopped {
            lock.unlock()
            return
        }
        stopped = true
        lock.unlock()
        Darwin.close(listenFD)
    }

    private func acceptLoop() {
        while true {
            lock.lock()
            let isStopped = stopped
            lock.unlock()
            if isStopped { return }
            let client = accept(listenFD, nil, nil)
            if client < 0 {
                if errno == EINTR { continue }
                return
            }
            workerQueue.async { [weak self] in
                self?.handleClient(client)
            }
        }
    }

    private func allowedHosts() -> Set<String> {
        ["127.0.0.1:\(port)", "localhost:\(port)"]
    }

    private func checkAuth(headers: [String: String]) -> (Int, [String: Any])? {
        let host = headers["host"] ?? ""
        if !allowedHosts().contains(host) {
            return (403, ["code": "BLOCKED", "error": "foreign Host header"])
        }
        if let origin = headers["origin"] {
            let allowedOrigins = Set(allowedHosts().map { "http://\($0)" })
            if !allowedOrigins.contains(origin) {
                return (403, ["code": "BLOCKED", "error": "foreign Origin header"])
            }
        }
        let session = headers["x-session"] ?? ""
        var cookieOK = false
        for part in (headers["cookie"] ?? "").split(separator: ";") {
            let pair = part.trimmingCharacters(in: .whitespaces)
            if let equals = pair.firstIndex(of: "=") {
                let name = String(pair[..<equals])
                let value = String(pair[pair.index(after: equals)...])
                if name == "sid" && constantTimeEqual(value, secret) {
                    cookieOK = true
                }
            }
        }
        if !(constantTimeEqual(session, secret) || cookieOK) {
            return (401, ["code": "BLOCKED", "error": "missing or invalid session"])
        }
        return nil
    }

    private func sendAll(_ fd: Int32, _ data: Data) {
        data.withUnsafeBytes { raw in
            guard let base = raw.bindMemory(to: UInt8.self).baseAddress else { return }
            var offset = 0
            while offset < raw.count {
                let sent = send(fd, base + offset, raw.count - offset, 0)
                if sent <= 0 { break }
                offset += sent
            }
        }
    }

    private func sendJSON(_ fd: Int32, status: Int, payload: [String: Any]) {
        let reasons: [Int: String] = [
            200: "OK", 202: "Accepted", 400: "Bad Request", 401: "Unauthorized",
            403: "Forbidden", 404: "Not Found", 409: "Conflict",
            413: "Payload Too Large", 500: "Internal Server Error", 504: "Gateway Timeout",
        ]
        let body = Data((canonicalJSON(payload) + "\n").utf8)
        let reason = reasons[status] ?? "Error"
        let header = "HTTP/1.1 \(status) \(reason)\r\n"
            + "Content-Type: application/json; charset=utf-8\r\n"
            + "Content-Length: \(body.count)\r\n"
            + "Cache-Control: no-store\r\n"
            + "Connection: close\r\n\r\n"
        sendAll(fd, Data(header.utf8))
        sendAll(fd, body)
    }

    private func parseHeaders(_ head: String) -> (method: String, path: String, headers: [String: String])? {
        let lines = head.components(separatedBy: "\r\n")
        guard let first = lines.first else { return nil }
        let parts = first.split(separator: " ")
        guard parts.count >= 2 else { return nil }
        var headers: [String: String] = [:]
        for line in lines.dropFirst() {
            guard let colon = line.firstIndex(of: ":") else { continue }
            let name = line[..<colon].trimmingCharacters(in: .whitespaces).lowercased()
            let value = line[line.index(after: colon)...].trimmingCharacters(in: .whitespaces)
            headers[name] = value
        }
        let path = String(parts[1]).split(separator: "?", maxSplits: 1).first.map(String.init) ?? "/"
        return (String(parts[0]).uppercased(), path, headers)
    }

    private func handleClient(_ client: Int32) {
        defer { Darwin.close(client) }
        var one: Int32 = 1
        setsockopt(client, SOL_SOCKET, SO_NOSIGPIPE, &one, socklen_t(MemoryLayout<Int32>.size))
        var timeout = timeval(tv_sec: 5, tv_usec: 0)
        setsockopt(client, SOL_SOCKET, SO_RCVTIMEO, &timeout, socklen_t(MemoryLayout<timeval>.size))
        var buffer = Data()
        let maxBody = 64 * 1024
        var headerEnd: Range<Data.Index>?
        while true {
            headerEnd = buffer.range(of: Data("\r\n\r\n".utf8))
            if headerEnd != nil { break }
            if buffer.count > 65536 {
                sendJSON(client, status: 413, payload: ["code": "INVALID", "error": "payload too large"])
                return
            }
            var chunk = [UInt8](repeating: 0, count: 4096)
            let count = chunk.withUnsafeMutableBytes { raw in
                recv(client, raw.baseAddress, raw.count, 0)
            }
            if count <= 0 { return }
            buffer.append(contentsOf: chunk[0..<count])
        }
        guard let headRange = headerEnd,
              let headText = String(data: buffer.subdata(in: 0..<headRange.lowerBound), encoding: .utf8),
              let parsed = parseHeaders(headText) else {
            sendJSON(client, status: 400, payload: ["code": "INVALID", "error": "bad request"])
            return
        }
        let lengthRaw = parsed.headers["content-length"] ?? "0"
        guard let contentLength = Int(lengthRaw), contentLength >= 0, contentLength <= maxBody else {
            if let parsedLength = Int(lengthRaw), parsedLength > maxBody {
                sendJSON(client, status: 413, payload: ["code": "INVALID", "error": "payload too large"])
            } else {
                sendJSON(client, status: 400, payload: ["code": "INVALID", "error": "bad Content-Length"])
            }
            return
        }
        let bodyStart = headRange.upperBound
        while buffer.count < bodyStart + contentLength {
            var chunk = [UInt8](repeating: 0, count: 4096)
            let count = chunk.withUnsafeMutableBytes { raw in
                recv(client, raw.baseAddress, raw.count, 0)
            }
            if count <= 0 { return }
            buffer.append(contentsOf: chunk[0..<count])
        }
        if let authError = checkAuth(headers: parsed.headers) {
            sendJSON(client, status: authError.0, payload: authError.1)
            return
        }
        if parsed.method == "GET" {
            if parsed.path != "/state" {
                sendJSON(client, status: 404, payload: ["code": "INVALID", "error": "unknown path"])
                return
            }
            let result = DispatchQueue.main.sync { self.handler("observe", [:]) }
            sendJSON(client, status: result.0, payload: result.1)
            return
        }
        if parsed.method == "POST" {
            if parsed.path != "/command" {
                sendJSON(client, status: 404, payload: ["code": "INVALID", "error": "unknown path"])
                return
            }
            let bodyData = buffer.subdata(in: bodyStart..<(bodyStart + contentLength))
            guard let raw = try? JSONSerialization.jsonObject(with: bodyData, options: []),
                  let bodyObject = raw as? [String: Any] else {
                sendJSON(client, status: 400, payload: ["code": "INVALID", "error": "invalid JSON body"])
                return
            }
            guard let action = bodyObject["action"] as? String,
                  let params = (bodyObject["params"] as? [String: Any]) else {
                sendJSON(client, status: 400, payload: ["code": "INVALID", "error": "action and params are required"])
                return
            }
            let result = DispatchQueue.main.sync { self.handler(action, params) }
            if result.0 < 0 {
                // Simulated lost reply: drop the connection after the action ran once.
                return
            }
            sendJSON(client, status: result.0, payload: result.1)
            return
        }
        sendJSON(client, status: 405, payload: ["code": "INVALID", "error": "method not allowed"])
    }
}

final class FixtureAppDelegate: NSObject, NSApplicationDelegate {
    var controller: FixtureController?
    var server: FixtureHTTPServer?

    func applicationDidFinishLaunching(_ notification: Notification) {
        _ = notification
        let args = CommandLine.arguments
        guard let index = args.firstIndex(of: "--config"), index + 1 < args.count else {
            fputs("usage: DeskAgentFixture --config PATH\n", stderr)
            exit(2)
        }
        guard let config = FixtureConfig(path: args[index + 1]) else {
            fputs("invalid fixture config\n", stderr)
            exit(2)
        }
        let controller = FixtureController(config: config)
        self.controller = controller
        do {
            let server = try FixtureHTTPServer(secret: config.secret) { action, params in
                if Thread.isMainThread {
                    return controller.handleCommand(action, params)
                }
                return controller.handleCommand(action, params)
            }
            self.server = server
            writeAtomic(path: config.portFile, text: "\(server.port)\n")
            let ready: [String: Any] = [
                "port": Int(server.port),
                "pid": Int(getpid()),
                "backend": "appkit",
            ]
            writeAtomic(path: config.readyFile, text: canonicalJSON(ready) + "\n")
        } catch {
            fputs("fixture HTTP server failed\n", stderr)
            exit(3)
        }
        if config.fault != "session_probe" {
            NSApp.activate(ignoringOtherApps: true)
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        _ = notification
        server?.stop()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        false
    }
}

@main
enum FixtureMain {
    static func main() {
        let app = NSApplication.shared
        let delegate = FixtureAppDelegate()
        app.delegate = delegate
        app.setActivationPolicy(.regular)
        app.run()
    }
}

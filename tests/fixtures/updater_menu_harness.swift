// Standalone test host for mac/DeskAgent/UpdaterMenu.swift. Opens no window and
// only touches a throwaway directory.
import Darwin
import Foundation

@main
private struct UpdaterMenuHarness {
    static func main() throws {
        let files = FileManager.default
        let root = files.temporaryDirectory.appendingPathComponent("updater-menu-\(UUID().uuidString)", isDirectory: true)
        try files.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? files.removeItem(at: root) }

        let dir = UpdaterMenu.defaultDirectory(supportDirectory: root)
        precondition(dir.path == root.appendingPathComponent("updater").path, dir.path)
        let statusURL = dir.appendingPathComponent(UpdaterMenu.statusFilename)
        let requestURL = dir.appendingPathComponent(UpdaterMenu.requestFilename)

        func view() -> UpdaterMenuPresentation {
            UpdaterMenu.presentation(status: UpdaterMenu.loadStatus(from: dir), bundleRevision: nil)
        }
        func write(_ text: String) {
            try! Data(text.utf8).write(to: statusURL, options: .atomic)
        }
        func status(_ state: String, _ extra: String = "") -> UpdaterMenuPresentation {
            write("{\"v\": 1, \"state\": \"\(state)\", \"installed\": \"abcdef012345\"\(extra)}")
            return view()
        }

        // Updater not installed: no folder, no file; nothing is created.
        precondition(view() == .hidden, "missing folder")
        precondition(!UpdaterMenu.requestInstallNow(in: dir, revision: "abcdef012345"), "request without folder")
        precondition(!files.fileExists(atPath: dir.path), "folder was created")
        try files.createDirectory(at: dir, withIntermediateDirectories: true)
        precondition(view() == .hidden, "missing status")

        // Corrupt, oversized, wrong version, unknown state.
        for text in ["", "{", "[]", "null",
                     "{\"state\": \"ready\"}",
                     "{\"v\": 2, \"state\": \"ready\"}",
                     "{\"v\": \"1\", \"state\": \"ready\"}",
                     "{\"v\": true, \"state\": \"ready\"}",
                     "{\"v\": 1}",
                     "{\"v\": 1, \"state\": \"rm -rf\"}"] {
            write(text)
            precondition(view() == .hidden, text)
        }
        let big = String(repeating: "x", count: UpdaterMenu.maxStatusBytes)
        write("{\"v\": 1, \"state\": \"ready\", \"pad\": \"\(big)\"}")
        precondition(view() == .hidden, "oversized")

        // Symlinked and non-regular status files, and a symlinked folder.
        let real = root.appendingPathComponent("real.json")
        try Data("{\"v\": 1, \"state\": \"ready\"}".utf8).write(to: real)
        try files.removeItem(at: statusURL)
        try files.createSymbolicLink(at: statusURL, withDestinationURL: real)
        precondition(view() == .hidden, "symlink status")
        try files.removeItem(at: statusURL)
        try files.createDirectory(at: statusURL, withIntermediateDirectories: false)
        precondition(view() == .hidden, "directory status")
        try files.removeItem(at: statusURL)
        precondition(mkfifo(statusURL.path, 0o600) == 0, "mkfifo failed")
        precondition(view() == .hidden, "fifo status must not block")
        try files.removeItem(at: statusURL)
        _ = status("ready")
        let linked = root.appendingPathComponent("linked", isDirectory: false)
        try files.createSymbolicLink(at: linked, withDestinationURL: dir)
        precondition(UpdaterMenu.loadStatus(from: linked) == nil, "symlink folder")
        precondition(!UpdaterMenu.requestInstallNow(in: linked, revision: "abcdef012345"), "request through symlink folder")
        precondition(!files.fileExists(atPath: requestURL.path))

        // States.
        for state in ["up_to_date", "checking"] {
            let shown = status(state)
            precondition(shown.isVisible && shown.actionTitle == nil && !shown.actionEnabled, state)
            precondition(shown.buildTitle == "Build: abcdef012345", state)
        }
        let building = status("building")
        precondition(building.actionTitle == "Building update…" && !building.actionEnabled)
        let installing = status("installing")
        precondition(installing.actionTitle == "Installing update…" && !installing.actionEnabled)
        let readyNoAvail = status("ready")
        precondition(readyNoAvail.isVisible && !readyNoAvail.actionEnabled && readyNoAvail.readyRevision == nil)
        let ready = status("ready", ", \"available\": \"abcdef012345\"")
        precondition(ready.isVisible && ready.actionEnabled && ready.readyRevision == "abcdef012345")
        precondition(ready.actionTitle == "Update ready: Install Now")

        let blocked = status("blocked", ", \"last_error\": \"local_speech_lost\"")
        precondition(blocked.actionTitle == "Update blocked: Xcode needed for local speech")
        precondition(!blocked.actionEnabled)
        let offline = status("failed", ", \"last_error\": \"fetch_failed\"")
        precondition(offline.isVisible && offline.actionTitle == nil && !offline.actionEnabled)
        precondition(offline.buildTitle == "Build: abcdef012345")
        let offlineWithAvail = status("failed", ", \"available\": \"abcdef012345\", \"last_error\": \"fetch_failed\"")
        precondition(offlineWithAvail.isVisible && offlineWithAvail.actionTitle == nil && !offlineWithAvail.actionEnabled)
        let failed = status("failed", ", \"last_error\": \"build_failed\"")
        precondition(failed.actionTitle == "Update failed: build failed" && !failed.actionEnabled)
        let installFailed = status("failed", ", \"last_error\": \"install_failed\"")
        precondition(installFailed.actionTitle == "Update failed: install failed; previous app kept" && !installFailed.actionEnabled)
        for state in ["blocked", "failed"] {
            let shown = status(state, ", \"last_error\": \"<script>evil\", \"reason\": \"secret reason\"")
            let prefix = state == "blocked" ? "Update blocked" : "Update failed"
            precondition(shown.actionTitle == "\(prefix): check updater log", shown.actionTitle ?? "nil")
            precondition(status(state).actionTitle == "\(prefix): check updater log")
        }

        // Revision validation.
        precondition(UpdaterMenu.validatedRevision("  ABCDEF0123456789  ") == "abcdef012345")
        precondition(UpdaterMenu.validatedRevision("abcdef0") == "abcdef0")
        for bad in [nil, "", "abc123", "xyzxyzx", "abcdef0; rm", String(repeating: "a", count: 41)] {
            precondition(UpdaterMenu.validatedRevision(bad) == nil, bad ?? "nil")
        }
        write("{\"v\": 1, \"state\": \"up_to_date\", \"installed\": \"<evil>\"}")
        precondition(view().buildTitle == "Build: unknown")
        let fallback = UpdaterMenu.presentation(status: UpdaterMenu.loadStatus(from: dir), bundleRevision: "1234567")
        precondition(fallback.buildTitle == "Build: 1234567")

        // Attempts are read as a non-negative number only.
        for (raw, expected) in [("2", 2), ("-4", 0), ("true", 0), ("\"3\"", 0)] {
            _ = status("failed", ", \"attempts\": \(raw)")
            precondition(UpdaterMenu.loadStatus(from: dir)?.attempts == expected, raw)
        }

        // Install Now writes a private trigger file and refuses symlinks.
        func mode() -> mode_t {
            var info = stat()
            precondition(lstat(requestURL.path, &info) == 0)
            return info.st_mode & 0o7777
        }
        for badRev in ["", "1\n", "abc123", "not-hex"] {
            precondition(!UpdaterMenu.requestInstallNow(in: dir, revision: badRev), badRev)
        }
        precondition(UpdaterMenu.requestInstallNow(in: dir, revision: "ABCDEF012345"))
        precondition((try? String(contentsOf: requestURL, encoding: .utf8)) == "abcdef012345\n")
        precondition(mode() == 0o600, "\(mode())")
        precondition(chmod(requestURL.path, 0o644) == 0)
        precondition(UpdaterMenu.requestInstallNow(in: dir, revision: "abcdef012345"), "repeat click")
        precondition(mode() == 0o600, "\(mode())")

        let victim = root.appendingPathComponent("victim")
        try Data("keep".utf8).write(to: victim)
        for target in [victim, root.appendingPathComponent("absent")] {
            try files.removeItem(at: requestURL)
            try files.createSymbolicLink(at: requestURL, withDestinationURL: target)
            precondition(!UpdaterMenu.requestInstallNow(in: dir, revision: "abcdef012345"), "symlink request")
        }
        let kept = try String(contentsOf: victim, encoding: .utf8)
        precondition(kept == "keep")
        precondition(!files.fileExists(atPath: root.appendingPathComponent("absent").path))
        print("ok")
    }
}

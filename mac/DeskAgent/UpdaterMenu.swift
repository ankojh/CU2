import AppKit
import Darwin
import Foundation

/// Parsed contents of ``~/Library/Application Support/DeskAgent/updater/status.json``.
struct UpdaterStatus: Equatable {
    let state: String
    let installed: String?
    let available: String?
    let buildKind: String?
    let lastError: String?
    let attempts: Int
}

/// Pure display state for the optional update items in the DA menu.
struct UpdaterMenuPresentation: Equatable {
    let isVisible: Bool
    let actionTitle: String?
    let actionEnabled: Bool
    let buildTitle: String?
    let readyRevision: String?

    static let hidden = UpdaterMenuPresentation(
        isVisible: false,
        actionTitle: nil,
        actionEnabled: false,
        buildTitle: nil,
        readyRevision: nil
    )
}

/// Menu-bar helper for the standalone DeskAgent updater.
///
/// Reads ``status.json`` only when the menu opens and writes the displayed
/// revision into ``install-now`` when the owner clicks
/// ``Update ready: Install Now``.
/// Never runs Git, build scripts, or installer commands itself.
enum UpdaterMenu {
    static let statusFilename = "status.json"
    static let requestFilename = "install-now"
    static let maxStatusBytes = 65_536
    static let knownStates: Set<String> = [
        "up_to_date",
        "checking",
        "building",
        "ready",
        "installing",
        "blocked",
        "failed",
    ]

    static func defaultDirectory(supportDirectory: URL? = nil) -> URL {
        let base = supportDirectory
            ?? URL(fileURLWithPath: NSHomeDirectory())
                .appendingPathComponent("Library/Application Support/DeskAgent", isDirectory: true)
        return base.appendingPathComponent("updater", isDirectory: true)
    }

    static func validatedRevision(_ raw: String?) -> String? {
        guard let raw else { return nil }
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard (7...40).contains(trimmed.count),
              trimmed.unicodeScalars.allSatisfy({
                  (48...57).contains($0.value) || (97...102).contains($0.value)
              })
        else { return nil }
        return String(trimmed.prefix(12))
    }

    /// Map updater error codes to short fixed labels so arbitrary file text
    /// never appears in the menu.
    static func shortErrorText(for code: String?) -> String {
        switch code {
        case "missing_python_input": return "Python runtime missing"
        case "missing_browser_input": return "browser files missing"
        case "unrelated_history": return "release has unrelated history"
        case "installed_revision_missing_in_repo": return "installed build not on release"
        case "release_not_on_main": return "release not on main"
        case "local_speech_lost": return "Xcode needed for local speech"
        case "missing_source_revision": return "build revision missing"
        case "source_revision_mismatch": return "build revision mismatch"
        case "dev_harness_build": return "dev-harness build refused"
        case "signature_invalid": return "signature check failed"
        case "signature_cdhash": return "signing identity required"
        case "requirement_mismatch": return "signing requirement changed"
        case "incomplete_bundle": return "incomplete app bundle"
        case "retry_limit_reached": return "stopped after 3 tries"
        case "build_failed": return "build failed"
        case "build_blocked": return "build prerequisites missing"
        case "install_failed": return "install failed; previous app kept"
        case "install_interrupted": return "install interrupted; check app"
        case "fetch_failed": return "could not fetch release"
        case "unexpected_remote_url", "invalid_repo_url": return "unexpected repository URL"
        case "prompt_running": return "waiting for current task"
        case "missing_build_script": return "build script missing"
        case "missing_install_script": return "install script missing"
        case "build_missing_app": return "build produced no app"
        case "unsafe_path": return "unsafe updater folder"
        default: return "check updater log"
        }
    }

    /// Read ``status.json`` from ``directory`` without following symlinks or
    /// blocking on non-regular files.
    /// Returns ``nil`` when the updater is not installed or the file is invalid.
    static func loadStatus(from directory: URL) -> UpdaterStatus? {
        var dirInfo = stat()
        guard lstat(directory.path, &dirInfo) == 0,
              (dirInfo.st_mode & S_IFMT) == S_IFDIR,
              dirInfo.st_uid == getuid()
        else { return nil }

        let statusURL = directory.appendingPathComponent(statusFilename)
        var preInfo = stat()
        guard lstat(statusURL.path, &preInfo) == 0,
              (preInfo.st_mode & S_IFMT) == S_IFREG,
              preInfo.st_uid == getuid(),
              preInfo.st_size >= 0,
              preInfo.st_size <= maxStatusBytes
        else { return nil }

        let fd = Darwin.open(statusURL.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
        guard fd >= 0 else { return nil }
        defer { _ = Darwin.close(fd) }

        var fileInfo = stat()
        guard fstat(fd, &fileInfo) == 0,
              (fileInfo.st_mode & S_IFMT) == S_IFREG,
              fileInfo.st_uid == getuid(),
              fileInfo.st_size >= 0,
              fileInfo.st_size <= maxStatusBytes
        else { return nil }

        var data = Data()
        var buffer = [UInt8](repeating: 0, count: 4096)
        while data.count <= maxStatusBytes {
            let count = Darwin.read(fd, &buffer, buffer.count)
            if count < 0 {
                if errno == EINTR { continue }
                return nil
            }
            if count == 0 { break }
            data.append(buffer, count: count)
        }
        guard data.count <= maxStatusBytes else { return nil }

        guard let object = try? JSONSerialization.jsonObject(with: data),
              let dict = object as? [String: Any],
              let version = dict["v"] as? NSNumber,
              !(CFGetTypeID(version) == CFBooleanGetTypeID()),
              version.intValue == 1,
              let state = dict["state"] as? String,
              knownStates.contains(state)
        else { return nil }

        let attemptsNumber = dict["attempts"] as? NSNumber
        let attempts = (attemptsNumber != nil && CFGetTypeID(attemptsNumber!) != CFBooleanGetTypeID())
            ? max(0, attemptsNumber!.intValue)
            : 0

        return UpdaterStatus(
            state: state,
            installed: dict["installed"] as? String,
            available: dict["available"] as? String,
            buildKind: dict["build_kind"] as? String,
            lastError: dict["last_error"] as? String,
            attempts: attempts
        )
    }

    static func presentation(
        status: UpdaterStatus?,
        bundleRevision: String? = Bundle.main.object(forInfoDictionaryKey: "DeskAgentSourceRevision") as? String
    ) -> UpdaterMenuPresentation {
        guard let status else { return .hidden }
        let rev = validatedRevision(status.installed) ?? validatedRevision(bundleRevision) ?? "unknown"
        let buildTitle = "Build: \(rev)"

        switch status.state {
        case "ready":
            guard let readyRev = validatedRevision(status.available) else {
                return UpdaterMenuPresentation(
                    isVisible: true,
                    actionTitle: "Update ready",
                    actionEnabled: false,
                    buildTitle: buildTitle,
                    readyRevision: nil
                )
            }
            return UpdaterMenuPresentation(
                isVisible: true,
                actionTitle: "Update ready: Install Now",
                actionEnabled: true,
                buildTitle: buildTitle,
                readyRevision: readyRev
            )
        case "installing":
            return UpdaterMenuPresentation(
                isVisible: true,
                actionTitle: "Installing update…",
                actionEnabled: false,
                buildTitle: buildTitle,
                readyRevision: nil
            )
        case "building":
            return UpdaterMenuPresentation(
                isVisible: true,
                actionTitle: "Building update…",
                actionEnabled: false,
                buildTitle: buildTitle,
                readyRevision: nil
            )
        case "blocked":
            return UpdaterMenuPresentation(
                isVisible: true,
                actionTitle: "Update blocked: \(shortErrorText(for: status.lastError))",
                actionEnabled: false,
                buildTitle: buildTitle,
                readyRevision: nil
            )
        case "failed":
            if status.lastError == "fetch_failed" {
                return UpdaterMenuPresentation(
                    isVisible: true,
                    actionTitle: nil,
                    actionEnabled: false,
                    buildTitle: buildTitle,
                    readyRevision: nil
                )
            }
            return UpdaterMenuPresentation(
                isVisible: true,
                actionTitle: "Update failed: \(shortErrorText(for: status.lastError))",
                actionEnabled: false,
                buildTitle: buildTitle,
                readyRevision: nil
            )
        default:
            return UpdaterMenuPresentation(
                isVisible: true,
                actionTitle: nil,
                actionEnabled: false,
                buildTitle: buildTitle,
                readyRevision: nil
            )
        }
    }

    /// Atomically write the revision shown in the menu into the trigger file
    /// watched by the updater LaunchAgent via a temp file + rename in the same
    /// directory. Refuses invalid revisions, symlinks, and does not create the
    /// updater folder if absent.
    @discardableResult
    static func requestInstallNow(in directory: URL, revision: String) -> Bool {
        guard let validated = validatedRevision(revision) else { return false }

        var dirInfo = stat()
        guard lstat(directory.path, &dirInfo) == 0,
              (dirInfo.st_mode & S_IFMT) == S_IFDIR,
              dirInfo.st_uid == getuid()
        else { return false }

        let requestURL = directory.appendingPathComponent(requestFilename)
        var existingInfo = stat()
        if lstat(requestURL.path, &existingInfo) == 0 {
            guard (existingInfo.st_mode & S_IFMT) == S_IFREG,
                  existingInfo.st_uid == getuid()
            else { return false }
        }

        let template = directory.appendingPathComponent(".\(requestFilename).XXXXXX").path
        var templateBytes = Array(template.utf8CString)
        let fd = templateBytes.withUnsafeMutableBufferPointer { buffer -> Int32 in
            guard let base = buffer.baseAddress else { return -1 }
            return Darwin.mkstemp(base)
        }
        guard fd >= 0 else { return false }
        let tmpPath = templateBytes.withUnsafeBufferPointer { buffer -> String in
            guard let base = buffer.baseAddress else { return "" }
            return String(cString: base)
        }
        var renamed = false
        var fdClosed = false
        defer {
            if !fdClosed {
                _ = Darwin.close(fd)
            }
            if !renamed, !tmpPath.isEmpty {
                _ = Darwin.unlink(tmpPath)
            }
        }

        var tmpInfo = stat()
        guard fstat(fd, &tmpInfo) == 0,
              (tmpInfo.st_mode & S_IFMT) == S_IFREG,
              tmpInfo.st_uid == getuid(),
              fchmod(fd, 0o600) == 0
        else { return false }

        let bytes = Array("\(validated)\n".utf8)
        let wroteAll = bytes.withUnsafeBufferPointer { buffer -> Bool in
            guard let base = buffer.baseAddress else { return false }
            var offset = 0
            while offset < buffer.count {
                let wrote = Darwin.write(fd, base.advanced(by: offset), buffer.count - offset)
                if wrote <= 0 {
                    if errno == EINTR { continue }
                    return false
                }
                offset += wrote
            }
            return true
        }
        guard wroteAll, Darwin.fsync(fd) == 0 else { return false }
        fdClosed = true
        guard Darwin.close(fd) == 0 else { return false }

        var destInfo = stat()
        if lstat(requestURL.path, &destInfo) == 0 {
            guard (destInfo.st_mode & S_IFMT) == S_IFREG,
                  destInfo.st_uid == getuid()
            else { return false }
        }
        guard Darwin.rename(tmpPath, requestURL.path) == 0 else { return false }
        renamed = true
        return true
    }
}

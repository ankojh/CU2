import AppKit
import ApplicationServices
import CryptoKit
import Foundation
import Security

struct CuaVerification {
    let appPath: String
    let cliPath: String
    let bundleID: String
    let version: String
    let teamID: String
    let signingIdentifier: String
    let appExecutableSHA256: String
    let appExecutableSize: Int
    let cliSHA256: String
    let cliSize: Int
    let signatureValid: Bool
    let releaseIdentity: Bool
    let detail: String

    var cliIntegrity: Bool {
        (cliSHA256 == CuaPin.appExecutableSHA256 && cliSize == CuaPin.appExecutableSize) ||
            (cliSHA256 == CuaPin.standaloneCLISHA256 && cliSize == CuaPin.standaloneCLISize)
    }

    var dictionary: [String: Any] {
        [
            "app_path": appPath,
            "cli_path": cliPath,
            "bundle_id": bundleID,
            "version": version,
            "team_id": teamID,
            "signing_identifier": signingIdentifier,
            "app_executable_sha256": appExecutableSHA256,
            "app_executable_size": appExecutableSize,
            "cli_sha256": cliSHA256,
            "cli_size": cliSize,
            "signature_valid": signatureValid,
            "release_identity": releaseIdentity,
            "cli_integrity": cliIntegrity,
            "detail": detail,
        ]
    }
}

enum CuaPin {
    static let version = "0.55.0"
    static let appPath = "/Applications/CuaDriver.app"
    static let appBundleID = "com.trycua.driver"
    static let appExecutableName = "cua-driver"
    static let signingIdentifier = "com.trycua.driver"
    static let teamID = "YCK386LBJ7"
    static let appExecutableSHA256 = "cfcbf081f6aece19c723eb9b83b20ef94fcbf477ba5df33a9b35ff9f7fb6e250"
    static let appExecutableSize = 53103856
    static let standaloneCLISHA256 = "eebc22cb1251d9546ee6417eaa74dcf77899810c9dfe8f6dac60617bfa0ca451"
    static let standaloneCLISize = 53103536
    static let releaseTag = "cua-driver-rs-v0.55.0"
    static let asset = "cua-driver-rs-0.55.0-darwin-arm64.tar.gz"
    static let assetSHA256 = "2749dfbc95d5735fd848926725bb8dae137a3526c239e1ef2cd7ae0767956878"
    static let protocolVersion = "2024-11-05"
    static let permissions: [String: String] = [
        "accessibility": "Accessibility",
        "screen_recording": "Screen & System Audio Recording",
        "input_monitoring": "Input Monitoring",
    ]
}

enum PermissionError: Error {
    case setupRequired
    case commandFailed(String)
}

final class PermissionsController {
    private let lock = NSLock()
    private var explicitSetupActive = false
    private(set) var lastCuaVerification: CuaVerification?
    private(set) var lastCuaCheckHost: String = "unchecked"
    private(set) var lastCuaCheckTime: Date?

    var isExplicitSetupActive: Bool {
        lock.lock(); defer { lock.unlock() }
        return explicitSetupActive
    }

    func beginExplicitSetup() {
        lock.lock(); explicitSetupActive = true; lock.unlock()
    }

    func endExplicitSetup() {
        lock.lock(); explicitSetupActive = false; lock.unlock()
    }

    /// Normal runs call this with prompt=false and never trigger a TCC prompt.
    func accessibilityTrusted(prompt: Bool = false) -> Bool {
        if prompt && !isExplicitSetupActive { return false }
        let optionKey = kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String
        let options: [String: Any] = [optionKey: prompt]
        return AXIsProcessTrustedWithOptions(options as CFDictionary)
    }

    func screenRecordingGranted() -> Bool {
        CGPreflightScreenCaptureAccess()
    }

    func listenAccessGranted() -> Bool {
        CGPreflightListenEventAccess()
    }

    /// Request Input Monitoring only from explicit operator setup when required.
    func requestInputMonitoringDuringSetup() throws -> Bool {
        guard isExplicitSetupActive else { throw PermissionError.setupRequired }
        if CGPreflightListenEventAccess() { return true }
        return CGRequestListenEventAccess()
    }

    /// Request screen recording only during explicit setup; normal runs preflight only.
    func requestScreenRecordingDuringSetup() throws -> Bool {
        guard isExplicitSetupActive else { throw PermissionError.setupRequired }
        if CGPreflightScreenCaptureAccess() { return true }
        return CGRequestScreenCaptureAccess()
    }

    func explanation(for permission: String) -> String {
        switch permission {
        case "accessibility":
            return "Enable Accessibility for DeskAgent and separately for CuaDriver in System Settings > Privacy & Security > Accessibility. The Swift host checks its own trust without prompting during normal runs."
        case "screen_recording":
            return "Enable Screen & System Audio Recording for CuaDriver in System Settings > Privacy & Security > Screen & System Audio Recording so the signed driver can capture the authorized window."
        case "input_monitoring":
            return "Enable Input Monitoring in System Settings > Privacy & Security > Input Monitoring only if your setup requires the listen-only event tap. DeskAgent never edits TCC or infers one process's grants from another."
        default:
            return "Enable the required permission in System Settings > Privacy & Security."
        }
    }

    func setupExplanations() -> [String] {
        ["accessibility", "screen_recording", "input_monitoring"].map { explanation(for: $0) }
    }

    // MARK: - Cua Driver identity and signed release verification

    private static func sha256File(_ url: URL) -> (String, Int)? {
        guard let handle = try? FileHandle(forReadingFrom: url) else { return nil }
        defer { try? handle.close() }
        var hasher = SHA256()
        var total = 0
        while true {
            let data: Data
            do {
                guard let chunk = try handle.read(upToCount: 1024 * 1024), !chunk.isEmpty else { break }
                data = chunk
            } catch {
                return nil
            }
            total += data.count
            hasher.update(data: data)
        }
        return (hasher.finalize().map { String(format: "%02x", $0) }.joined(), total)
    }

    private static func run(_ executable: String, _ arguments: [String]) -> (Int32, String) {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: executable)
        process.arguments = arguments
        let pipe = Pipe()
        let errPipe = Pipe()
        process.standardOutput = pipe
        process.standardError = errPipe
        var env: [String: String] = [:]
        for key in ["PATH", "HOME", "TMPDIR", "LANG", "LC_ALL"] {
            if let value = ProcessInfo.processInfo.environment[key] { env[key] = value }
        }
        process.environment = env
        do {
            try process.run()
        } catch {
            return (127, "")
        }
        process.waitUntilExit()
        let outData = pipe.fileHandleForReading.readDataToEndOfFile()
        let errData = errPipe.fileHandleForReading.readDataToEndOfFile()
        let out = String(data: outData, encoding: .utf8) ?? ""
        let err = String(data: errData, encoding: .utf8) ?? ""
        return (process.terminationStatus, out + "\n" + err)
    }

    /// Verify the installed signed CuaDriver.app and pinned arm64 CLI digest.
    static func verifyCuaInstallation(cliPath explicitCLI: String? = nil) -> CuaVerification {
        let appURL = URL(fileURLWithPath: CuaPin.appPath, isDirectory: true)
        guard FileManager.default.fileExists(atPath: appURL.path) else {
            return CuaVerification(appPath: CuaPin.appPath, cliPath: explicitCLI ?? "", bundleID: "",
                                   version: "", teamID: "", signingIdentifier: "", appExecutableSHA256: "",
                                   appExecutableSize: 0, cliSHA256: "", cliSize: 0,
                                   signatureValid: false, releaseIdentity: false, detail: "app_missing")
        }
        let infoURL = appURL.appendingPathComponent("Contents/Info.plist")
        guard let infoData = try? Data(contentsOf: infoURL),
              let plist = try? PropertyListSerialization.propertyList(from: infoData, options: [], format: nil),
              let info = plist as? [String: Any] else {
            return CuaVerification(appPath: CuaPin.appPath, cliPath: explicitCLI ?? "", bundleID: "",
                                   version: "", teamID: "", signingIdentifier: "", appExecutableSHA256: "",
                                   appExecutableSize: 0, cliSHA256: "", cliSize: 0,
                                   signatureValid: false, releaseIdentity: false, detail: "plist_unreadable")
        }
        let bundleID = info["CFBundleIdentifier"] as? String ?? ""
        let version = info["CFBundleShortVersionString"] as? String ?? ""
        let executableName = info["CFBundleExecutable"] as? String ?? ""
        let appExecutableURL = appURL.appendingPathComponent("Contents/MacOS/\(executableName)")
        var signedAppHash = ("", 0)
        if let resolved = sha256File(appExecutableURL) {
            signedAppHash = resolved
        }
        guard bundleID == CuaPin.appBundleID, version == CuaPin.version,
              executableName == CuaPin.appExecutableName,
              signedAppHash.0 == CuaPin.appExecutableSHA256,
              signedAppHash.1 == CuaPin.appExecutableSize else {
            return CuaVerification(appPath: CuaPin.appPath, cliPath: explicitCLI ?? appExecutableURL.path,
                                   bundleID: bundleID, version: version, teamID: "", signingIdentifier: "",
                                   appExecutableSHA256: signedAppHash.0, appExecutableSize: signedAppHash.1,
                                   cliSHA256: "", cliSize: 0, signatureValid: false, releaseIdentity: false,
                                   detail: "app_identity_mismatch")
        }
        let appHash = signedAppHash
        let cliURL = explicitCLI.map { URL(fileURLWithPath: $0) } ?? appExecutableURL
        guard !isSymlink(cliURL), let cliHash = sha256File(cliURL) else {
            return CuaVerification(appPath: CuaPin.appPath, cliPath: cliURL.path, bundleID: bundleID,
                                   version: version, teamID: "", signingIdentifier: "",
                                   appExecutableSHA256: appHash.0, appExecutableSize: appHash.1,
                                   cliSHA256: "", cliSize: 0, signatureValid: false, releaseIdentity: false,
                                   detail: "cli_unreadable")
        }
        let matchesApp = cliHash.0 == CuaPin.appExecutableSHA256 && cliHash.1 == CuaPin.appExecutableSize
        let matchesStandalone = cliHash.0 == CuaPin.standaloneCLISHA256 && cliHash.1 == CuaPin.standaloneCLISize
        guard matchesApp || matchesStandalone else {
            return CuaVerification(appPath: CuaPin.appPath, cliPath: cliURL.path, bundleID: bundleID,
                                   version: version, teamID: "", signingIdentifier: "",
                                   appExecutableSHA256: appHash.0, appExecutableSize: appHash.1,
                                   cliSHA256: cliHash.0, cliSize: cliHash.1, signatureValid: false,
                                   releaseIdentity: false, detail: "cli_digest_mismatch")
        }
        let verify = run("/usr/bin/codesign", ["--verify", "--deep", "--strict", "--verbose=2", appURL.path])
        let identity = run("/usr/bin/codesign", ["-dv", "--verbose=4", appURL.path])
        let combined = identity.1
        let signingValid = verify.0 == 0 && identity.0 == 0 &&
            combined.contains("Identifier=\(CuaPin.signingIdentifier)") &&
            combined.contains("TeamIdentifier=\(CuaPin.teamID)") &&
            combined.contains("Authority=Developer ID Application")
        let spctl = run("/usr/sbin/spctl", ["--assess", "--type", "execute", "--verbose=4", appURL.path])
        let appSignature = cliURL.path == appExecutableURL.path
            ? (run("/usr/bin/codesign", ["--verify", "--strict", "--verbose=2", appExecutableURL.path]).0 == 0)
            : true
        let releaseOK = signingValid && spctl.0 == 0 && appSignature
        return CuaVerification(
            appPath: CuaPin.appPath,
            cliPath: cliURL.path,
            bundleID: bundleID,
            version: version,
            teamID: CuaPin.teamID,
            signingIdentifier: CuaPin.signingIdentifier,
            appExecutableSHA256: appHash.0,
            appExecutableSize: appHash.1,
            cliSHA256: cliHash.0,
            cliSize: cliHash.1,
            signatureValid: signingValid,
            releaseIdentity: releaseOK,
            detail: releaseOK ? "verified" : "signature_or_gatekeeper_failed"
        )
    }

    private static func isSymlink(_ url: URL) -> Bool {
        guard let attrs = try? FileManager.default.attributesOfItem(atPath: url.path) else { return false }
        return (attrs[.type] as? FileAttributeType) == .typeSymbolicLink
    }

    @discardableResult
    func recheckCuaIdentity() -> CuaVerification {
        let verification = Self.verifyCuaInstallation()
        lock.lock()
        lastCuaVerification = verification
        lastCuaCheckHost = "installed_app"
        lastCuaCheckTime = Date()
        lock.unlock()
        return verification
    }

    /// Bind agent input only to live code-signature-verified Cua processes.
    /// Bundle IDs and executable paths alone are never trusted.
    func verifiedCuaProcessIdentities() -> Set<pid_t> {
        lock.lock()
        let cached = lastCuaVerification
        let cachedAt = lastCuaCheckTime
        lock.unlock()
        var verification = cached
        if verification == nil || cachedAt == nil || Date().timeIntervalSince(cachedAt!) > 2.0 {
            verification = recheckCuaIdentity()
        }
        guard let checked = verification, checked.signatureValid, checked.releaseIdentity else {
            return []
        }
        let appPrefix = CuaPin.appPath + "/"
        var verified = Set<pid_t>()
        for app in NSWorkspace.shared.runningApplications {
            let pid = app.processIdentifier
            guard pid > 0 else { continue }
            var code: SecCode?
            let attributes = [kSecGuestAttributePid as String: NSNumber(value: pid)] as CFDictionary
            guard SecCodeCopyGuestWithAttributes(nil, attributes, SecCSFlags(rawValue: 0), &code) == errSecSuccess,
                  let guest = code else { continue }
            guard SecCodeCheckValidity(guest, SecCSFlags(rawValue: 0), nil) == errSecSuccess else { continue }
            var staticCode: SecStaticCode?
            guard SecCodeCopyStaticCode(guest, SecCSFlags(rawValue: 0), &staticCode) == errSecSuccess,
                  let staticCode else { continue }
            var pathURLRef: CFURL?
            guard SecCodeCopyPath(staticCode, SecCSFlags(rawValue: 0), &pathURLRef) == errSecSuccess,
                  let pathRef = pathURLRef else { continue }
            let pathText = (pathRef as URL).path
            guard pathText.hasPrefix(appPrefix) else { continue }
            var signingInfoRef: CFDictionary?
            guard SecCodeCopySigningInformation(staticCode, SecCSFlags(rawValue: kSecCSSigningInformation), &signingInfoRef) == errSecSuccess,
                  let signingInfo = signingInfoRef as? [String: Any] else { continue }
            let identifier = signingInfo[kSecCodeInfoIdentifier as String] as? String
            let team = signingInfo[kSecCodeInfoTeamIdentifier as String] as? String
            guard identifier == CuaPin.signingIdentifier, team == CuaPin.teamID else { continue }
            verified.insert(pid)
        }
        return verified
    }

    /// Explicit setup only: run the pinned ``cua-driver doctor``.
    func runCuaDoctorDuringSetup(configuration: CuaVerification) throws -> (Int32, String) {
        guard isExplicitSetupActive else { throw PermissionError.setupRequired }
        let result = Self.run(configuration.cliPath, ["doctor"])
        if result.0 != 0 { throw PermissionError.commandFailed("cua_driver_doctor_failed") }
        return result
    }

    /// Explicit setup only: offer ``cua-driver permissions grant`` and explain
    /// that the user must enable Accessibility and Screen & System Audio
    /// Recording for CuaDriver themselves in System Settings.
    func offerCuaPermissionsGrantDuringSetup(configuration: CuaVerification) throws -> (Int32, String) {
        guard isExplicitSetupActive else { throw PermissionError.setupRequired }
        let result = Self.run(configuration.cliPath, ["permissions", "grant"])
        if result.0 != 0 { throw PermissionError.commandFailed("cua_permissions_grant_failed") }
        return result
    }

    func permissionReportSnapshot() -> [String: Any] {
        [
            "accessibility_trusted": accessibilityTrusted(prompt: false),
            "screen_recording": screenRecordingGranted(),
            "listen_access": listenAccessGranted(),
            "input_monitoring": CGPreflightListenEventAccess(),
            "explicit_setup": isExplicitSetupActive,
        ]
    }
}

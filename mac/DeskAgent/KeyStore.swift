import Darwin
import Foundation
import Security

enum KeyStoreError: Error {
    case keychainFailure(OSStatus)
    case missingCredential
    case invalidApplicationSupport(String)
    case descriptorUnavailable
}

enum ApplicationSupportDirectory {
    /// ~/Library/Application Support/DeskAgent with owner-only 0700 and no symlink.
    static func ensure() throws -> URL {
        let home = FileManager.default.homeDirectoryForCurrentUser
        let base = home.appendingPathComponent("Library/Application Support")
        let root = base.appendingPathComponent("DeskAgent", isDirectory: true)
        var isDirectory: ObjCBool = false
        if FileManager.default.fileExists(atPath: root.path, isDirectory: &isDirectory) {
            let attrs = try FileManager.default.attributesOfItem(atPath: root.path)
            if (attrs[.type] as? FileAttributeType) == .typeSymbolicLink {
                throw KeyStoreError.invalidApplicationSupport("application support directory must not be a symlink")
            }
            guard isDirectory.boolValue else {
                throw KeyStoreError.invalidApplicationSupport("application support path is not a directory")
            }
            let owner = (attrs[.ownerAccountID] as? NSNumber)?.uint32Value ?? UInt32.max
            let permissions = (attrs[.posixPermissions] as? NSNumber)?.uint16Value ?? 0
            guard owner == getuid(), (permissions & 0o777) == 0o700 else {
                throw KeyStoreError.invalidApplicationSupport("application support directory must be owner-owned 0700")
            }
        } else {
            try FileManager.default.createDirectory(
                at: root,
                withIntermediateDirectories: false,
                attributes: [.posixPermissions: 0o700]
            )
            try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: root.path)
            let attrs = try FileManager.default.attributesOfItem(atPath: root.path)
            let permissions = (attrs[.posixPermissions] as? NSNumber)?.uint16Value ?? 0
            guard (permissions & 0o777) == 0o700 else {
                throw KeyStoreError.invalidApplicationSupport("application support directory has unsafe permissions")
            }
        }
        var info = stat()
        guard lstat(root.path, &info) == 0, (info.st_mode & S_IFMT) == S_IFDIR, info.st_uid == getuid(),
              (info.st_mode & 0o777) == 0o700 else {
            throw KeyStoreError.invalidApplicationSupport("application support directory verification failed")
        }
        return root
    }

    static func sessionDirectory(under root: URL) throws -> URL {
        let sessions = root.appendingPathComponent("sessions", isDirectory: true)
        if !FileManager.default.fileExists(atPath: sessions.path) {
            try FileManager.default.createDirectory(at: sessions, withIntermediateDirectories: false,
                                                    attributes: [.posixPermissions: 0o700])
            try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: sessions.path)
        }
        let directory = sessions.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false,
                                                attributes: [.posixPermissions: 0o700])
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: directory.path)
        return directory
    }
}

/// Keychain storage for provider credentials. Secrets never enter logs, argv,
/// environment variables, Cua, the browser or any child tool. They are written
/// once to the worker's private inherited credential descriptor on request.
final class KeyStore {
    static let service = "local.deskagent.host"

    private let lock = NSLock()

    private func baseQuery(keyId: String) -> [String: Any] {
        [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: Self.service,
            kSecAttrAccount as String: keyId,
        ]
    }

    func store(keyId: String, secret: String) throws {
        guard !keyId.isEmpty, keyId.utf8.count <= 128, !secret.isEmpty,
              let data = secret.data(using: .utf8), data.count <= 8192 else {
            throw KeyStoreError.keychainFailure(errSecParam)
        }
        lock.lock()
        defer { lock.unlock() }
        let query = baseQuery(keyId: keyId)
        let status = SecItemCopyMatching(query as CFDictionary, nil)
        if status == errSecSuccess {
            let update: [String: Any] = [kSecValueData as String: data]
            let updateStatus = SecItemUpdate(query as CFDictionary, update as CFDictionary)
            guard updateStatus == errSecSuccess else {
                throw KeyStoreError.keychainFailure(updateStatus)
            }
            return
        }
        guard status == errSecItemNotFound else {
            throw KeyStoreError.keychainFailure(status)
        }
        var add = query
        add[kSecValueData as String] = data
        add[kSecAttrAccessible as String] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
        let addStatus = SecItemAdd(add as CFDictionary, nil)
        guard addStatus == errSecSuccess else {
            throw KeyStoreError.keychainFailure(addStatus)
        }
    }

    func retrieve(keyId: String) throws -> String? {
        guard !keyId.isEmpty, keyId.utf8.count <= 128 else {
            throw KeyStoreError.keychainFailure(errSecParam)
        }
        lock.lock()
        defer { lock.unlock() }
        var query = baseQuery(keyId: keyId)
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var result: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &result)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess, let data = result as? Data,
              let text = String(data: data, encoding: .utf8) else {
            throw KeyStoreError.keychainFailure(status == errSecSuccess ? errSecDecode : status)
        }
        return text
    }

    func delete(keyId: String) throws {
        lock.lock()
        defer { lock.unlock() }
        let status = SecItemDelete(baseQuery(keyId: keyId) as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else {
            throw KeyStoreError.keychainFailure(status)
        }
    }

    /// Release a credential only through the private inherited descriptor; the
    /// bridge writes JSON bytes and closes the descriptor. Never returns secret.
    func releaseCredential(keyId: String, bridge: StrictBridge) throws {
        guard let secret = try retrieve(keyId: keyId) else {
            throw KeyStoreError.missingCredential
        }
        try bridge.releaseCredential(keyId: keyId, secret: secret)
    }
}

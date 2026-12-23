import CoreGraphics
import Darwin
import Foundation
import Security

/// Private local channel helpers shared by the app's draw service and the
/// `--mcp-tools` stdio server.
enum DrawWire {
    /// SOL_LOCAL is 0 on macOS; LOCAL_PEERPID is 0x002 (not exposed in Swift).
    static let solLocal: Int32 = 0
    static let localPeerPid: Int32 = 0x002

    static func makeToken() -> String {
        var bytes = [UInt8](repeating: 0, count: 32)
        let result = SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes)
        if result != errSecSuccess {
            for i in bytes.indices { bytes[i] = UInt8.random(in: 0...255) }
        }
        return bytes.map { String(format: "%02x", $0) }.joined()
    }

    static func ownExecutablePath() -> String {
        let raw = Bundle.main.executablePath ?? CommandLine.arguments.first ?? ""
        return URL(fileURLWithPath: raw).resolvingSymlinksInPath().path
    }

    static func codeIdentity(pid: pid_t?) -> (identifier: String, cdhash: Data)? {
        var found: SecCode?
        if let pid {
            let attributes = [kSecGuestAttributePid as String: NSNumber(value: pid)] as CFDictionary
            guard SecCodeCopyGuestWithAttributes(nil, attributes, SecCSFlags(rawValue: 0), &found) == errSecSuccess
            else { return nil }
        } else {
            guard SecCodeCopySelf(SecCSFlags(rawValue: 0), &found) == errSecSuccess else { return nil }
        }
        guard let code = found else { return nil }
        var staticCode: SecStaticCode?
        guard SecCodeCopyStaticCode(code, SecCSFlags(rawValue: 0), &staticCode) == errSecSuccess,
              let staticCode else { return nil }
        var information: CFDictionary?
        guard SecCodeCopySigningInformation(staticCode, SecCSFlags(rawValue: kSecCSSigningInformation),
                                            &information) == errSecSuccess,
              let dict = information as? [String: Any] else { return nil }
        let identifier = dict[kSecCodeInfoIdentifier as String] as? String ?? ""
        let unique = dict[kSecCodeInfoUnique as String] as? Data ?? Data()
        guard !unique.isEmpty else { return nil }
        return (identifier, unique)
    }

    /// True only for another process running our exact executable: same user,
    /// same resolved executable path and same code signature (identifier + cdhash).
    static func peerIsSameExecutable(fd: Int32) -> Bool {
        var uid: uid_t = 0
        var gid: gid_t = 0
        guard getpeereid(fd, &uid, &gid) == 0, uid == getuid() else { return false }
        var peerPid: pid_t = 0
        var length = socklen_t(MemoryLayout<pid_t>.size)
        guard getsockopt(fd, solLocal, localPeerPid, &peerPid, &length) == 0, peerPid > 0 else {
            return false
        }
        var buffer = [CChar](repeating: 0, count: 4096)
        let count = proc_pidpath(peerPid, &buffer, UInt32(buffer.count))
        guard count > 0 else { return false }
        let path = URL(fileURLWithPath: String(cString: buffer)).resolvingSymlinksInPath().path
        guard path == ownExecutablePath() else { return false }
        guard let mine = codeIdentity(pid: nil), let theirs = codeIdentity(pid: peerPid) else { return false }
        return mine.identifier == theirs.identifier && mine.cdhash == theirs.cdhash
    }

    static func constantTimeEquals(_ lhs: String, _ rhs: String) -> Bool {
        let a = Array(lhs.utf8)
        let b = Array(rhs.utf8)
        guard a.count == b.count, !a.isEmpty else { return false }
        var difference: UInt8 = 0
        for i in a.indices { difference |= a[i] ^ b[i] }
        return difference == 0
    }

    static func setNoSigPipe(_ fd: Int32) {
        var one: Int32 = 1
        _ = setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, socklen_t(MemoryLayout<Int32>.size))
    }

    static func setCloseOnExec(_ fd: Int32) {
        _ = fcntl(fd, F_SETFD, FD_CLOEXEC)
    }

    static func writeAll(fd: Int32, data: Data) -> Bool {
        data.withUnsafeBytes { raw -> Bool in
            guard let base = raw.bindMemory(to: UInt8.self).baseAddress else { return false }
            var offset = 0
            while offset < raw.count {
                let written = Darwin.write(fd, base + offset, raw.count - offset)
                if written > 0 {
                    offset += written
                } else if written < 0 && errno == EINTR {
                    continue
                } else {
                    return false
                }
            }
            return true
        }
    }

    static func writeLine(fd: Int32, text: String) -> Bool {
        var data = Data(text.utf8)
        data.append(0x0A)
        return writeAll(fd: fd, data: data)
    }

    static func writeJSONLine(fd: Int32, object: [String: Any]) -> Bool {
        guard let data = try? JSONSerialization.data(withJSONObject: object, options: [.sortedKeys]) else {
            return false
        }
        var line = data
        line.append(0x0A)
        return writeAll(fd: fd, data: line)
    }

    static func compactJSON(_ object: [String: Any]) -> String {
        guard let data = try? JSONSerialization.data(withJSONObject: object, options: [.sortedKeys]),
              let text = String(data: data, encoding: .utf8) else {
            return "{}"
        }
        return text
    }

    /// Reads one newline-terminated UTF-8 line. `timeout` nil blocks until data
    /// or EOF; otherwise returns nil on timeout. Returns nil on EOF/error.
    static func readLine(fd: Int32, buffer: inout Data, timeout: TimeInterval? = nil) -> String? {
        let deadline = timeout.map { Date().addingTimeInterval($0) }
        while true {
            if let newline = buffer.firstIndex(of: 0x0A) {
                let line = buffer.subdata(in: buffer.startIndex..<newline)
                buffer.removeSubrange(buffer.startIndex...newline)
                return String(decoding: line, as: UTF8.self)
            }
            if let deadline {
                let remaining = deadline.timeIntervalSinceNow
                if remaining <= 0 { return nil }
                var descriptor = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
                let ready = poll(&descriptor, 1, Int32(max(1, min(500, remaining * 1000))))
                if ready < 0 {
                    if errno == EINTR { continue }
                    return nil
                }
                if ready == 0 { continue }
                if descriptor.revents & Int16(POLLIN) == 0 {
                    // POLLHUP or error with no data means the peer is gone.
                    var probe: UInt8 = 0
                    let n = recv(fd, &probe, 1, Int32(MSG_PEEK))
                    if n <= 0 { return nil }
                }
            }
            var chunk = [UInt8](repeating: 0, count: 4096)
            let count = Darwin.read(fd, &chunk, chunk.count)
            if count > 0 {
                buffer.append(contentsOf: chunk[0..<count])
            } else if count == 0 {
                return nil
            } else if errno == EINTR {
                continue
            } else if errno == EAGAIN || errno == EWOULDBLOCK {
                if timeout == nil { continue }
            } else {
                return nil
            }
        }
    }

    /// Connects a Unix-domain stream socket. Returns the fd or -1.
    static func connect(path: String) -> Int32 {
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { return -1 }
        setCloseOnExec(fd)
        setNoSigPipe(fd)
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let capacity = MemoryLayout.size(ofValue: address.sun_path)
        let ok = path.withCString { pointer -> Bool in
            guard strlen(pointer) < capacity else { return false }
            _ = strlcpy(&address.sun_path.0, pointer, capacity)
            return true
        }
        guard ok else {
            Darwin.close(fd)
            return -1
        }
        let length = socklen_t(MemoryLayout<sockaddr_un>.size)
        let result = withUnsafePointer(to: &address) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { bindPointer in
                Darwin.connect(fd, bindPointer, length)
            }
        }
        if result != 0 {
            Darwin.close(fd)
            return -1
        }
        return fd
    }

    /// Binds and listens on a Unix-domain stream socket at `path`.
    static func listen(path: String, backlog: Int32 = 8) -> Int32 {
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { return -1 }
        setCloseOnExec(fd)
        setNoSigPipe(fd)
        _ = unlink(path)
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let capacity = MemoryLayout.size(ofValue: address.sun_path)
        let ok = path.withCString { pointer -> Bool in
            guard strlen(pointer) < capacity else { return false }
            _ = strlcpy(&address.sun_path.0, pointer, capacity)
            return true
        }
        guard ok else {
            Darwin.close(fd)
            return -1
        }
        let length = socklen_t(MemoryLayout<sockaddr_un>.size)
        let bound = withUnsafePointer(to: &address) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { bindPointer in
                Darwin.bind(fd, bindPointer, length)
            }
        }
        guard bound == 0 else {
            Darwin.close(fd)
            return -1
        }
        _ = chmod(path, 0o600)
        guard Darwin.listen(fd, backlog) == 0 else {
            _ = unlink(path)
            Darwin.close(fd)
            return -1
        }
        return fd
    }
}

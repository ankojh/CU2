import CoreFoundation
import Darwin
import Foundation

/// `DeskAgent --mcp-tools`: a small stdio MCP server added to the Claude CLI's
/// MCP config as `desk`. Its one tool, `draw`, forwards the call over the app's
/// private authenticated Unix socket. No CGEvent is posted from this process.
enum DrawMCP {
    static func run() -> Never {
        signal(SIGPIPE, SIG_IGN)
        let server = DrawMCPServer()
        while let line = readLine(strippingNewline: true) {
            let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !trimmed.isEmpty, let data = trimmed.data(using: .utf8),
                  let message = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
                continue
            }
            server.handle(message)
        }
        server.cancelAll()
        exit(0)
    }
}

final class DrawMCPJob {
    let idKey: String
    private let lock = NSLock()
    private var cancelledFlag = false
    private var fd: Int32 = -1

    init(idKey: String) {
        self.idKey = idKey
    }

    var isCancelled: Bool {
        lock.lock()
        defer { lock.unlock() }
        return cancelledFlag
    }

    func setFD(_ descriptor: Int32) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        if cancelledFlag {
            return false
        }
        fd = descriptor
        return true
    }

    func takeFD() -> Int32 {
        lock.lock()
        defer { lock.unlock() }
        let current = fd
        fd = -1
        return current
    }

    func cancel() {
        lock.lock()
        cancelledFlag = true
        let current = fd
        lock.unlock()
        if current >= 0 {
            _ = Darwin.shutdown(current, SHUT_RDWR)
        }
    }
}

final class DrawMCPServer {
    private let lock = NSLock()
    private var pending: [String: DrawMCPJob] = [:]
    private let outputLock = NSLock()

    func handle(_ message: [String: Any]) {
        let method = message["method"] as? String ?? ""
        let id = message["id"]
        let params = message["params"] as? [String: Any] ?? [:]

        if method == "notifications/cancelled" {
            if let requestId = params["requestId"], let key = Self.idKey(requestId) {
                lock.lock()
                let job = pending[key]
                lock.unlock()
                job?.cancel()
            }
            return
        }
        if method.hasPrefix("notifications/") { return }
        guard let id else { return }

        switch method {
        case "initialize":
            let requested = params["protocolVersion"] as? String
            let result: [String: Any] = [
                "protocolVersion": requested ?? "2024-11-05",
                "capabilities": ["tools": [String: Any]()],
                "serverInfo": ["name": "desk", "version": "1.0.0"],
            ]
            respond(id: id, result: result)
        case "ping":
            respond(id: id, result: [:])
        case "tools/list":
            respond(id: id, result: ["tools": [Self.drawToolDefinition]])
        case "tools/call":
            guard let name = params["name"] as? String else {
                respondError(id: id, code: -32602, message: "Missing tool name.")
                return
            }
            guard name == "draw" else {
                respondError(id: id, code: -32602, message: "Unknown tool: \(name)")
                return
            }
            let arguments: [String: Any]
            if let dict = params["arguments"] as? [String: Any] {
                arguments = dict
            } else if let text = params["arguments"] as? String,
                      let data = text.data(using: .utf8),
                      let dict = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] {
                arguments = dict
            } else {
                arguments = [:]
            }
            guard let key = Self.idKey(id) else {
                respondError(id: id, code: -32600, message: "Invalid request id.")
                return
            }
            let job = DrawMCPJob(idKey: key)
            lock.lock()
            pending[key] = job
            lock.unlock()
            DispatchQueue.global(qos: .userInitiated).async { [weak self] in
                self?.runDraw(job: job, id: id, arguments: arguments)
            }
        default:
            respondError(id: id, code: -32601, message: "Method not found: \(method)")
        }
    }

    func cancelAll() {
        lock.lock()
        let jobs = Array(pending.values)
        pending.removeAll()
        lock.unlock()
        for job in jobs { job.cancel() }
    }

    private func runDraw(job: DrawMCPJob, id: Any, arguments: [String: Any]) {
        let env = ProcessInfo.processInfo.environment
        let socketPath = env["DESKAGENT_DRAW_SOCKET"]?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let token = env["DESKAGENT_DRAW_TOKEN"]?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        var response: [String: Any]
        if socketPath.isEmpty || token.isEmpty {
            response = DrawTool.errorDictionary(code: "draw_unavailable",
                                                message: "Drawing is only available when DeskAgent starts the session.")
        } else if job.isCancelled {
            finish(job: job, id: id, response: nil, cancelled: true)
            return
        } else if let fd = Self.sendRequest(socketPath: socketPath, token: token, arguments: arguments, job: job) {
            var buffer = Data()
            let line = DrawWire.readLine(fd: fd, buffer: &buffer, timeout: nil)
            let closed = job.takeFD()
            if closed >= 0 { _ = Darwin.close(closed) }
            if job.isCancelled {
                finish(job: job, id: id, response: nil, cancelled: true)
                return
            }
            if let line, let data = line.data(using: .utf8),
               let object = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] {
                response = object
            } else {
                response = DrawTool.errorDictionary(code: "deskagent_stopped",
                                                    message: "DeskAgent stopped while drawing; the mouse button was released.")
            }
        } else if job.isCancelled {
            finish(job: job, id: id, response: nil, cancelled: true)
            return
        } else {
            response = DrawTool.errorDictionary(code: "draw_unavailable",
                                                message: "DeskAgent isn't available to draw right now. Ask the owner to open DeskAgent, then try again.")
        }
        finish(job: job, id: id, response: response, cancelled: job.isCancelled)
    }

    private static func sendRequest(socketPath: String, token: String, arguments: [String: Any],
                                    job: DrawMCPJob) -> Int32? {
        let fd = DrawWire.connect(path: socketPath)
        guard fd >= 0 else { return nil }
        guard job.setFD(fd) else {
            _ = Darwin.close(fd)
            return nil
        }
        guard DrawWire.writeLine(fd: fd, text: token),
              let data = try? JSONSerialization.data(withJSONObject: arguments),
              DrawWire.writeAll(fd: fd, data: data + Data([0x0A])) else {
            let current = job.takeFD()
            if current >= 0 { _ = Darwin.close(current) }
            return nil
        }
        return fd
    }

    private func finish(job: DrawMCPJob, id: Any, response: [String: Any]?, cancelled: Bool) {
        lock.lock()
        let current = pending[job.idKey]
        if current === job { pending.removeValue(forKey: job.idKey) }
        lock.unlock()
        if cancelled || job.isCancelled { return }
        let final = response ?? DrawTool.errorDictionary(code: "cancelled", message: DrawEngineText.cancelledMessage)
        let ok = (final["ok"] as? Bool) == true && (final["status"] as? String) == "completed"
        let result: [String: Any] = [
            "content": [["type": "text", "text": Self.toolText(final, ok: ok)]],
            "isError": !ok,
        ]
        respond(id: id, result: result)
    }

    /// Completed calls carry their structured JSON result. Failed calls keep
    /// only a short fixed code and one corrective sentence (under 150 chars),
    /// never a plan dump, coordinates or a duplicated message.
    static func toolText(_ final: [String: Any], ok: Bool) -> String {
        if ok { return DrawWire.compactJSON(final) }
        let code = (final["code"] as? String) ?? (final["status"] as? String) ?? "draw_failed"
        let message = (final["error"] as? String) ?? (final["message"] as? String) ?? "Drawing failed."
        var text = "\(code): \(message)"
        if text.count > 145 { text = String(text.prefix(142)) + "..." }
        return text
    }

    private func respond(id: Any, result: [String: Any]) {
        let message: [String: Any] = ["jsonrpc": "2.0", "id": id, "result": result]
        write(message)
    }

    private func respondError(id: Any, code: Int, message text: String) {
        let message: [String: Any] = [
            "jsonrpc": "2.0", "id": id,
            "error": ["code": code, "message": text],
        ]
        write(message)
    }

    private func write(_ object: [String: Any]) {
        guard let data = try? JSONSerialization.data(withJSONObject: object, options: [.sortedKeys]) else { return }
        outputLock.lock()
        defer { outputLock.unlock() }
        _ = DrawWire.writeAll(fd: STDOUT_FILENO, data: data + Data([0x0A]))
    }

    static func idKey(_ id: Any?) -> String? {
        guard let id else { return nil }
        if let text = id as? String { return "s:" + text }
        if let number = id as? NSNumber {
            if CFGetTypeID(number) == CFBooleanGetTypeID() { return nil }
            if number.doubleValue == number.doubleValue.rounded() {
                return "i:\(number.int64Value)"
            }
            return "n:\(number.doubleValue)"
        }
        if let int = id as? Int { return "i:\(int)" }
        return nil
    }

    static let drawToolDefinition: [String: Any] = [
        "name": "draw",
        "description": """
        Draw smooth strokes in a target window with the real pointer (one press, moved samples, one release per continuous stroke). \
        Use this to draw pictures and write cursive; do not approximate curves with drag or many clicks. \
        Coordinates in path, points and ellipse are in a 0 to 1000 box; the box is fitted and centred in the canvas, keeping aspect ratio. \
        canvas {x,y,w,h} and image_size [w,h] are in the pixels of the screenshot you measured from get_window_state with include_screenshot: true. \
        path takes SVG path data (M L H V C S Q T A Z, absolute and relative). points are smoothed with a centripetal Catmull-Rom curve unless smooth is false. \
        Limits: at most 400 strokes and 60 seconds per call. Returns strokes completed and the bounding box in screenshot pixels.
        """,
        "inputSchema": [
            "type": "object",
            "properties": [
                "pid": ["type": "integer", "description": "Target process id."],
                "window_id": ["type": "integer", "description": "Target window id."],
                "image_size": [
                    "type": "array", "minItems": 2, "maxItems": 2,
                    "items": ["type": "number"],
                    "description": "[width, height] in pixels of the screenshot you measured.",
                ],
                "canvas": [
                    "type": "object",
                    "properties": [
                        "x": ["type": "number"], "y": ["type": "number"],
                        "w": ["type": "number"], "h": ["type": "number"],
                    ],
                    "required": ["x", "y", "w", "h"],
                    "description": "Canvas rectangle in screenshot pixels: the area you may draw in.",
                ],
                "strokes": [
                    "type": "array",
                    "minItems": 1, "maxItems": 400,
                    "items": [
                        "type": "object",
                        "properties": [
                            "path": [
                                "type": "string",
                                "description": "SVG path data in the 0 to 1000 box. Supports M L H V C S Q T A Z, absolute and relative.",
                            ],
                            "points": [
                                "type": "array",
                                "items": ["type": "array", "items": ["type": "number"], "minItems": 2, "maxItems": 2],
                                "description": "Points [x, y] in the 0 to 1000 box, joined with a centripetal Catmull-Rom curve unless smooth is false.",
                            ],
                            "ellipse": [
                                "type": "object",
                                "properties": [
                                    "cx": ["type": "number"], "cy": ["type": "number"],
                                    "rx": ["type": "number"], "ry": ["type": "number"],
                                    "rotation": ["type": "number", "description": "Degrees clockwise. Optional."],
                                ],
                                "required": ["cx", "cy", "rx", "ry"],
                                "description": "Ellipse in the 0 to 1000 box.",
                            ],
                            "smooth": [
                                "type": "boolean",
                                "description": "For points: smooth with a centripetal Catmull-Rom curve. Default true.",
                            ],
                        ],
                        "additionalProperties": false,
                    ],
                ],
                "speed": [
                    "type": "string", "enum": ["slow", "normal", "fast"],
                    "description": "Drawing speed. Default normal (about 120 moves per second).",
                ],
            ],
            "required": ["pid", "window_id", "image_size", "canvas", "strokes"],
            "additionalProperties": false,
        ],
    ]
}

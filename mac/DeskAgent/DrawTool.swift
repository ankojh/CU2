import CoreGraphics
import CoreFoundation
import Foundation

/// Drawing speed: moves posted per second.
enum DrawSpeed: String, CaseIterable {
    case slow
    case normal
    case fast

    var movesPerSecond: Double {
        switch self {
        case .slow: return 70
        case .normal: return 120
        case .fast: return 180
        }
    }

    var interval: TimeInterval { 1.0 / movesPerSecond }
    /// Budgeted time for pressing and releasing one continuous stroke.
    var strokeOverhead: TimeInterval { 0.02 }
}

/// One stroke from the model, still in the 0...1000 box.
struct DrawStrokeSpec {
    enum Shape {
        case path(String)
        case points([CGPoint], smooth: Bool)
        case ellipse(cx: CGFloat, cy: CGFloat, rx: CGFloat, ry: CGFloat, rotation: CGFloat)
    }

    let shape: Shape
}

/// Validated arguments for one draw call, before the live window frame is known.
struct DrawRequest {
    let pid: pid_t
    let windowID: Int
    let imageSize: CGSize
    let canvas: CGRect
    let strokes: [DrawStrokeSpec]
    let speed: DrawSpeed
    let preserveAspect: Bool
}

/// Everything the executor needs: continuous strokes in screen points, in
/// order, with no sample more than four points from the next.
struct DrawPlan: Equatable {
    let pid: pid_t
    let windowID: Int
    let mapping: DrawMapping
    /// One array per continuous stroke (continuous subpath). Screen points.
    let subpaths: [[CGPoint]]
    let speed: DrawSpeed
    let estimatedDuration: TimeInterval
    /// Bounding box of every sample in screenshot pixels.
    let bboxPixels: CGRect
    let canvasScreenRect: CGRect
    let inputStrokeCount: Int

    var strokeCount: Int { subpaths.count }
    var sampleCount: Int { subpaths.reduce(0) { $0 + $1.count } }
}

enum DrawTool {
    static let maxStrokes = 400
    static let maxDuration: TimeInterval = 60.0
    static let maxPathCharacters = 200_000
    static let maxInputPoints = 50_000
    static let maxSamplesPerStroke = 20_000
    static let maxTotalSamples = 60_000
    /// Small tolerance for floating-point noise at the canvas edge.
    static let canvasTolerance: CGFloat = 0.1

    // MARK: - Parsing

    // MARK: - Target and geometry hints

    static func target(_ arguments: [String: Any]) throws -> (pid: pid_t, windowID: Int) {
        let target = arguments["target"] as? [String: Any]
        guard let rawPid = numberOf(arguments["pid"]) ?? target.flatMap({ numberOf($0["pid"]) }),
              let rawWindow = numberOf(arguments["window_id"])
                ?? target.flatMap({ numberOf($0["window_id"]) }) else {
            throw DrawError("bad_target", "Include the target pid and window_id from list_windows.")
        }
        let pidValue = Int(rawPid)
        let windowValue = Int(rawWindow)
        guard rawPid == CGFloat(pidValue), rawWindow == CGFloat(windowValue),
              pidValue > 0, windowValue > 0 else {
            throw DrawError("bad_target", "pid and window_id must be positive whole numbers.")
        }
        return (pid_t(pidValue), windowValue)
    }

    static func rawImageSize(_ arguments: [String: Any]) throws -> CGSize? {
        guard let value = arguments["image_size"], !(value is NSNull) else { return nil }
        if let array = value as? [Any] {
            guard array.count == 2,
                  let w = numberOf(array[0]), let h = numberOf(array[1]),
                  w > 0, h > 0 else {
                throw DrawError("bad_image_size", Self.imageSizeCorrection)
            }
            return CGSize(width: w, height: h)
        }
        if let object = value as? [String: Any],
           let w = numberOf(object["w"]) ?? numberOf(object["width"]),
           let h = numberOf(object["h"]) ?? numberOf(object["height"]),
           w > 0, h > 0 {
            return CGSize(width: w, height: h)
        }
        throw DrawError("bad_image_size", Self.imageSizeCorrection)
    }

    static func rawCanvas(_ arguments: [String: Any]) throws -> CGRect? {
        guard let value = arguments["canvas"], !(value is NSNull) else { return nil }
        if let object = value as? [String: Any],
           let x = numberOf(object["x"]) ?? numberOf(object["left"]),
           let y = numberOf(object["y"]) ?? numberOf(object["top"]),
           let w = numberOf(object["w"]) ?? numberOf(object["width"]),
           let h = numberOf(object["h"]) ?? numberOf(object["height"]),
           w > 0, h > 0, x.isFinite, y.isFinite, w.isFinite, h.isFinite {
            return CGRect(x: x, y: y, width: w, height: h)
        }
        if let array = value as? [Any], array.count == 4,
           let x = numberOf(array[0]), let y = numberOf(array[1]),
           let w = numberOf(array[2]), let h = numberOf(array[3]),
           w > 0, h > 0 {
            return CGRect(x: x, y: y, width: w, height: h)
        }
        throw DrawError("bad_canvas", Self.canvasCorrection)
    }

    static let canvasCorrection = "Use canvas {x,y,w,h} of the white drawing area from get_window_state with include_screenshot: true."
    static let imageShapeCorrection = "image_size doesn't match window shape. Use screenshot size from get_window_state with include_screenshot: true."
    static let imageSizeCorrection = "Use image_size [screenshot_width, screenshot_height] from get_window_state with include_screenshot: true."

    /// Fills a missing image_size only when the canvas gives a safe, uniform
    /// scale; clamps only small overshoots; and intersects with the page's web
    /// content area when known. A missing/unsafe canvas is never guessed: it
    /// must come from the screenshot's white drawing area so no press lands in
    /// a browser tab, address bar or page toolbar.
    static func resolveGeometry(rawImageSize: CGSize?, rawCanvas: CGRect?,
                                windowFrame: CGRect, webContentFrame: CGRect? = nil)
        throws -> (imageSize: CGSize, canvas: CGRect) {
        guard windowFrame.width > 0, windowFrame.height > 0,
              windowFrame.width.isFinite, windowFrame.height.isFinite else {
            throw DrawError("window_lost", "Target window has no drawable size.")
        }
        let aspect = windowFrame.width / windowFrame.height
        let imageSize: CGSize
        if let raw = rawImageSize {
            guard raw.width > 0, raw.height > 0,
                  raw.width.isFinite, raw.height.isFinite else {
                throw DrawError("bad_image_size", imageShapeCorrection)
            }
            let rawAspect = raw.width / raw.height
            let mismatch = abs(rawAspect - aspect) / max(rawAspect, aspect)
            guard mismatch <= 0.03 else {
                throw DrawError("bad_image_size", imageShapeCorrection)
            }
            imageSize = raw
        } else if let raw = rawCanvas {
            // A uniform scale fits the measured canvas inside the window.
            let scale = max(1.0, raw.maxX / windowFrame.width, raw.maxY / windowFrame.height)
            imageSize = CGSize(width: windowFrame.width * scale, height: windowFrame.height * scale)
        } else {
            imageSize = windowFrame.size
        }
        guard imageSize.width > 0, imageSize.height > 0,
              imageSize.width.isFinite, imageSize.height.isFinite else {
            throw DrawError("bad_image_size", imageShapeCorrection)
        }
        let imageRect = CGRect(origin: .zero, size: imageSize)
        guard let raw = rawCanvas else {
            throw DrawError("bad_canvas", canvasCorrection)
        }
        let tolX = imageSize.width * 0.05
        let tolY = imageSize.height * 0.05
        guard raw.minX >= -tolX, raw.minY >= -tolY,
              raw.maxX <= imageSize.width + tolX, raw.maxY <= imageSize.height + tolY else {
            throw DrawError("bad_canvas", canvasCorrection)
        }
        var canvas = raw.intersection(imageRect)
        guard !canvas.isNull, canvas.width >= 1, canvas.height >= 1 else {
            throw DrawError("bad_canvas", canvasCorrection)
        }
        if let web = webContentFrame, web.width > 0, web.height > 0,
           web.width.isFinite, web.height.isFinite {
            let scaleX = imageSize.width / windowFrame.width
            let scaleY = imageSize.height / windowFrame.height
            let webPixels = CGRect(x: web.minX * scaleX, y: web.minY * scaleY,
                                   width: web.width * scaleX, height: web.height * scaleY)
                .intersection(imageRect)
            if webPixels.width >= 1, webPixels.height >= 1 {
                let webTolX = imageSize.width * 0.02
                let webTolY = imageSize.height * 0.02
                guard raw.minX >= webPixels.minX - webTolX,
                      raw.maxX <= webPixels.maxX + webTolX,
                      raw.minY >= webPixels.minY - webTolY,
                      raw.maxY <= webPixels.maxY + webTolY else {
                    throw DrawError("bad_canvas", canvasCorrection)
                }
                canvas = canvas.intersection(webPixels)
                guard !canvas.isNull, canvas.width >= 1, canvas.height >= 1 else {
                    throw DrawError("bad_canvas", canvasCorrection)
                }
            }
        }
        return (imageSize, canvas)
    }

    static func parse(_ arguments: [String: Any], windowFrame: CGRect? = nil,
                      webContentFrame: CGRect? = nil) throws -> DrawRequest {
        let (pid, windowID) = try target(arguments)
        let rawSize = try rawImageSize(arguments)
        let rawCanvas = try rawCanvas(arguments)
        let imageSize: CGSize
        let canvas: CGRect
        if let frame = windowFrame {
            (imageSize, canvas) = try resolveGeometry(rawImageSize: rawSize, rawCanvas: rawCanvas,
                                                      windowFrame: frame, webContentFrame: webContentFrame)
        } else {
            guard let size = rawSize else {
                throw DrawError("bad_image_size", Self.imageSizeCorrection)
            }
            guard let rect = rawCanvas else {
                throw DrawError("bad_canvas", Self.canvasCorrection)
            }
            imageSize = size
            canvas = rect
        }

        let rawStrokes: [Any]
        if let list = arguments["strokes"] as? [Any] {
            rawStrokes = list
        } else if let single = arguments["strokes"] as? [String: Any] {
            rawStrokes = [single]
        } else {
            throw DrawError("bad_strokes", "Pass strokes: a non-empty list of path, points or ellipse objects.")
        }
        guard !rawStrokes.isEmpty else {
            throw DrawError("bad_strokes", "Pass at least one stroke.")
        }
        guard rawStrokes.count <= maxStrokes else {
            throw DrawError("too_many_strokes", "A draw call allows at most \(maxStrokes) strokes.")
        }
        var strokes: [DrawStrokeSpec] = []
        strokes.reserveCapacity(rawStrokes.count)
        for (index, raw) in rawStrokes.enumerated() {
            guard let dict = raw as? [String: Any] else {
                throw DrawError("bad_strokes", "Stroke \(index + 1) must be an object with path, points or ellipse.")
            }
            strokes.append(try parseStroke(dict, index: index))
        }

        var speed: DrawSpeed = .normal
        if let rawSpeed = arguments["speed"] {
            guard let text = rawSpeed as? String else {
                throw DrawError("bad_speed", "speed must be normal, fast or slow.")
            }
            switch text.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
            case "normal", "medium", "default": speed = .normal
            case "fast", "quick": speed = .fast
            case "slow": speed = .slow
            default: throw DrawError("bad_speed", "speed must be normal, fast or slow.")
            }
        }

        var preserveAspect = true
        if let raw = arguments["preserve_aspect"] ?? arguments["keep_aspect"] ?? arguments["preserveAspect"] {
            guard let value = raw as? Bool else {
                throw DrawError("bad_arguments", "preserve_aspect must be true or false.")
            }
            preserveAspect = value
        }

        return DrawRequest(pid: pid, windowID: windowID, imageSize: imageSize,
                           canvas: canvas, strokes: strokes, speed: speed,
                           preserveAspect: preserveAspect)
    }

    private static func parseStroke(_ dict: [String: Any], index: Int) throws -> DrawStrokeSpec {
        let label = "Stroke \(index + 1)"
        let hasPath = dict["path"] != nil
        let hasPoints = dict["points"] != nil
        let hasEllipse = dict["ellipse"] != nil
        let shapes = [hasPath, hasPoints, hasEllipse].filter { $0 }.count
        guard shapes == 1 else {
            throw DrawError("bad_strokes",
                            "\(label) must have exactly one of path, points or ellipse.")
        }
        if hasPath {
            let text: String
            if let value = dict["path"] as? String {
                text = value
            } else if let value = dict["path"] as? [String: Any], let d = value["d"] as? String {
                text = d
            } else {
                throw DrawError("bad_path", "\(label): path must be an SVG path string.")
            }
            let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !trimmed.isEmpty else {
                throw DrawError("bad_path", "\(label): path is empty.")
            }
            guard trimmed.count <= maxPathCharacters else {
                throw DrawError("bad_path", "\(label): path is too long to draw.")
            }
            return DrawStrokeSpec(shape: .path(trimmed))
        }
        if hasPoints {
            guard let rawPoints = dict["points"] as? [Any], !rawPoints.isEmpty else {
                throw DrawError("bad_points", "\(label): points must be a non-empty list of [x,y].")
            }
            guard rawPoints.count <= maxInputPoints else {
                throw DrawError("bad_points", "\(label): too many points.")
            }
            // Flat [x1,y1,x2,y2,...] is a harmless shorthand for [[x1,y1],...].
            var normalized = rawPoints
            if rawPoints.allSatisfy({ numberOf($0) != nil }), rawPoints.count % 2 == 0 {
                normalized = stride(from: 0, to: rawPoints.count, by: 2).map { [rawPoints[$0], rawPoints[$0 + 1]] }
            }
            var points: [CGPoint] = []
            points.reserveCapacity(normalized.count)
            for raw in normalized {
                if let pair = raw as? [Any], pair.count == 2,
                   let x = numberOf(pair[0]), let y = numberOf(pair[1]) {
                    points.append(CGPoint(x: x, y: y))
                } else if let object = raw as? [String: Any],
                          let x = numberOf(object["x"]), let y = numberOf(object["y"]) {
                    points.append(CGPoint(x: x, y: y))
                } else {
                    throw DrawError("bad_points",
                                    "\(label): each point must be [x,y] in the 0-1000 box.")
                }
            }
            var smooth = true
            if let raw = dict["smooth"] {
                guard let value = raw as? Bool else {
                    throw DrawError("bad_points", "\(label): smooth must be true or false.")
                }
                smooth = value
            }
            return DrawStrokeSpec(shape: .points(points, smooth: smooth))
        }
        guard let ellipse = dict["ellipse"] as? [String: Any],
              let cx = numberOf(ellipse["cx"]), let cy = numberOf(ellipse["cy"]),
              let rawRx = numberOf(ellipse["rx"]), let rawRy = numberOf(ellipse["ry"]) else {
            throw DrawError("bad_ellipse",
                            "\(label): use ellipse {cx,cy,rx,ry} in the 0-1000 box.")
        }
        let rx = abs(rawRx), ry = abs(rawRy)
        guard rx > 0, ry > 0 else {
            throw DrawError("bad_ellipse",
                            "\(label): use ellipse {cx,cy,rx,ry} with rx and ry above zero.")
        }
        var rotation: CGFloat = 0
        if let raw = ellipse["rotation"] ?? ellipse["angle"] {
            guard let value = numberOf(raw) else {
                throw DrawError("bad_ellipse", "\(label): ellipse rotation must be a number of degrees.")
            }
            rotation = value
        }
        return DrawStrokeSpec(shape: .ellipse(cx: cx, cy: cy, rx: rx, ry: ry, rotation: rotation))
    }

    // MARK: - Plan

    static func buildPlan(arguments: [String: Any], windowFrame: CGRect,
                          webContentFrame: CGRect? = nil) throws -> DrawPlan {
        try buildPlan(try parse(arguments, windowFrame: windowFrame,
                                webContentFrame: webContentFrame), windowFrame: windowFrame)
    }

    static func buildPlan(_ request: DrawRequest, windowFrame: CGRect) throws -> DrawPlan {
        let mapping = try DrawMapping(windowFrame: windowFrame, imageSize: request.imageSize,
                                      canvas: request.canvas, preserveAspect: request.preserveAspect)
        return try buildPlan(request, mapping: mapping)
    }

    private static func buildPlan(_ request: DrawRequest, mapping: DrawMapping) throws -> DrawPlan {
        let canvasScreen = mapping.screenRect(pixelRect: request.canvas)
        let allowed = canvasScreen.insetBy(dx: -canvasTolerance, dy: -canvasTolerance)
        var subpaths: [[CGPoint]] = []
        var totalSamples = 0
        for spec in request.strokes {
            let flattened: [FlatStroke]
            switch spec.shape {
            case .path(let d):
                flattened = try DrawGeometry.flattenPath(d, mapping: mapping)
            case .points(let points, let smooth):
                flattened = [try DrawGeometry.flattenPoints(points, smooth: smooth, mapping: mapping)]
            case .ellipse(let cx, let cy, let rx, let ry, let rotation):
                flattened = [try DrawGeometry.flattenEllipse(cx: cx, cy: cy, rx: rx, ry: ry,
                                                             rotation: rotation, mapping: mapping)]
            }
            for stroke in flattened where !stroke.points.isEmpty {
                // Reject anything outside the canvas before the button is pressed:
                // check every flattened point, then the resampled brush path.
                for point in stroke.points {
                    guard point.x.isFinite, point.y.isFinite else {
                        throw DrawError("bad_strokes", "A stroke produced an invalid point.")
                    }
                    guard allowed.contains(point) else {
                        throw DrawError("outside_canvas",
                                        "A stroke goes outside the canvas rectangle. Keep every stroke inside the canvas you measured.")
                    }
                }
                let points = DrawGeometry.resample(stroke.points, closed: stroke.closed)
                guard points.count <= maxSamplesPerStroke else {
                    throw DrawError("too_long", "A stroke has too many points to draw. Use fewer or simpler strokes.")
                }
                for point in points where !allowed.contains(point) {
                    throw DrawError("outside_canvas",
                                    "A stroke goes outside the canvas rectangle. Keep every stroke inside the canvas you measured.")
                }
                subpaths.append(points)
                totalSamples += points.count
            }
        }
        guard !subpaths.isEmpty else {
            throw DrawError("bad_strokes", "No drawable strokes were given.")
        }
        guard subpaths.count <= maxStrokes else {
            throw DrawError("too_many_strokes", "A draw call allows at most \(maxStrokes) strokes.")
        }
        guard totalSamples <= maxTotalSamples else {
            throw DrawError("too_long", "This drawing has too many points. Use fewer or simpler strokes.")
        }
        let speed = request.speed
        var estimated = 0.0
        for points in subpaths {
            estimated += Double(max(0, points.count - 1)) / speed.movesPerSecond
            estimated += speed.strokeOverhead
        }
        guard estimated <= maxDuration else {
            throw DrawError("too_long",
                            "This drawing exceeds 60 s; use fewer strokes or speed fast.")
        }
        var minX = CGFloat.greatestFiniteMagnitude
        var minY = CGFloat.greatestFiniteMagnitude
        var maxX = -CGFloat.greatestFiniteMagnitude
        var maxY = -CGFloat.greatestFiniteMagnitude
        for points in subpaths {
            for point in points {
                let pixel = mapping.pixel(screen: point)
                minX = min(minX, pixel.x)
                minY = min(minY, pixel.y)
                maxX = max(maxX, pixel.x)
                maxY = max(maxY, pixel.y)
            }
        }
        let bbox = CGRect(x: minX, y: minY, width: maxX - minX, height: maxY - minY)
        return DrawPlan(pid: request.pid, windowID: request.windowID, mapping: mapping,
                        subpaths: subpaths, speed: speed, estimatedDuration: estimated,
                        bboxPixels: bbox, canvasScreenRect: canvasScreen,
                        inputStrokeCount: request.strokes.count)
    }

    // MARK: - Results

    static func rounded(_ value: CGFloat) -> Double {
        (Double(value) * 100).rounded() / 100
    }

    static func resultDictionary(status: String, plan: DrawPlan?, strokesCompleted: Int,
                                 events: Int, duration: TimeInterval,
                                 message: String? = nil, code: String? = nil) -> [String: Any] {
        var out: [String: Any] = [
            "ok": status == "completed",
            "status": status,
            "strokes_completed": strokesCompleted,
            "strokes_total": plan?.strokeCount ?? 0,
            "events_sent": events,
            "duration_s": (duration * 1000).rounded() / 1000,
        ]
        if let plan {
            let b = plan.bboxPixels
            out["bbox"] = [rounded(b.minX), rounded(b.minY), rounded(b.width), rounded(b.height)]
            out["input_strokes"] = plan.inputStrokeCount
            out["speed"] = plan.speed.rawValue
            out["moves_per_second"] = plan.speed.movesPerSecond
        }
        if let message { out["message"] = message }
        if let code { out["code"] = code }
        return out
    }

    static func errorDictionary(code: String, message: String) -> [String: Any] {
        ["ok": false, "status": code, "code": code, "error": message, "message": message]
    }

    // MARK: - JSON numbers

    static func numberOf(_ value: Any?) -> CGFloat? {
        guard let value else { return nil }
        if let number = value as? NSNumber {
            if CFGetTypeID(number) == CFBooleanGetTypeID() { return nil }
            let double = number.doubleValue
            return double.isFinite ? CGFloat(double) : nil
        }
        if let double = value as? Double { return double.isFinite ? CGFloat(double) : nil }
        if let int = value as? Int { return CGFloat(int) }
        if let text = value as? String, let double = Double(text), double.isFinite {
            return CGFloat(double)
        }
        return nil
    }
}

/// One-use authorization for one draw call, issued only when the action gates
/// allowed a `draw` tool call in the live turn. The service accepts a request
/// only if it consumes a permit for the same target, canvas and image size.
struct DrawPermit: Equatable {
    let pid: pid_t
    let windowID: Int
    let canvas: CGRect?
    let imageSize: CGSize?
    let owner: String?
    let leaseEpoch: UInt64?
    let leaseOwner: String?
    let processStartNs: Int?

    init(
        pid: pid_t,
        windowID: Int,
        canvas: CGRect?,
        imageSize: CGSize?,
        owner: String? = nil,
        leaseEpoch: UInt64? = nil,
        leaseOwner: String? = nil,
        processStartNs: Int? = nil
    ) {
        self.pid = pid
        self.windowID = windowID
        self.canvas = canvas
        self.imageSize = imageSize
        self.owner = owner
        self.leaseEpoch = leaseEpoch
        self.leaseOwner = leaseOwner
        self.processStartNs = processStartNs
    }

    /// Extracts the fields the gates saw from a tool-call argument dictionary.
    /// Missing geometry is allowed and resolved against the live window by the
    /// service; malformed provided geometry does not issue a permit.
    static func from(
        arguments: [String: Any],
        owner: String? = nil,
        leaseEpoch: UInt64? = nil,
        leaseOwner: String? = nil,
        processStartNs: Int? = nil
    ) -> DrawPermit? {
        guard let target = try? DrawTool.target(arguments) else { return nil }
        guard let canvas = try? DrawTool.rawCanvas(arguments) else { return nil }
        let imageSize: CGSize?
        if arguments["image_size"] == nil || arguments["image_size"] is NSNull {
            imageSize = nil
        } else {
            guard let parsed = try? DrawTool.rawImageSize(arguments) else { return nil }
            imageSize = parsed
        }
        return DrawPermit(
            pid: target.pid,
            windowID: target.windowID,
            canvas: canvas,
            imageSize: imageSize,
            owner: owner,
            leaseEpoch: leaseEpoch,
            leaseOwner: leaseOwner,
            processStartNs: processStartNs
        )
    }

    func matches(_ request: DrawRequest, windowFrame: CGRect, webContentFrame: CGRect? = nil) -> Bool {
        guard pid == request.pid, windowID == request.windowID,
              let resolved = try? DrawTool.resolveGeometry(rawImageSize: imageSize, rawCanvas: canvas,
                                                           windowFrame: windowFrame,
                                                           webContentFrame: webContentFrame) else { return false }
        let tolerance: CGFloat = 1e-6
        return abs(resolved.canvas.minX - request.canvas.minX) <= tolerance
            && abs(resolved.canvas.minY - request.canvas.minY) <= tolerance
            && abs(resolved.canvas.width - request.canvas.width) <= tolerance
            && abs(resolved.canvas.height - request.canvas.height) <= tolerance
            && abs(resolved.imageSize.width - request.imageSize.width) <= tolerance
            && abs(resolved.imageSize.height - request.imageSize.height) <= tolerance
    }
}

/// Permits handed out by the action gates, consumed once by a matching request.
/// Stop, turn end, engine loss, a new run and shutdown remove them all.
final class DrawPermitStore {
    private let lock = NSLock()
    private var permits: [DrawPermit] = []
    private let capacity = 64

    func issue(_ permit: DrawPermit) {
        lock.lock()
        permits.append(permit)
        if permits.count > capacity { permits.removeFirst(permits.count - capacity) }
        lock.unlock()
    }

    func issue(_ permit: DrawPermit, owner: String) {
        issue(DrawPermit(
            pid: permit.pid, windowID: permit.windowID,
            canvas: permit.canvas, imageSize: permit.imageSize, owner: owner,
            leaseEpoch: permit.leaseEpoch, leaseOwner: permit.leaseOwner,
            processStartNs: permit.processStartNs
        ))
    }

    /// Uses up one permit matching this request. Returns the consumed permit when found.
    func consumeWithPermit(for request: DrawRequest, windowFrame: CGRect, webContentFrame: CGRect? = nil,
                           owner: String? = nil, allowAnyOwner: Bool = true) -> DrawPermit? {
        lock.lock()
        defer { lock.unlock() }
        guard let index = permits.firstIndex(where: { permit in
            let ownerOK: Bool
            if let owner {
                ownerOK = permit.owner == owner
            } else {
                ownerOK = allowAnyOwner || permit.owner == nil
            }
            return ownerOK && permit.matches(request, windowFrame: windowFrame,
                                             webContentFrame: webContentFrame)
        }) else { return nil }
        return permits.remove(at: index)
    }

    /// Uses up one permit matching this request. True only when one was waiting.
    func consume(for request: DrawRequest, windowFrame: CGRect, webContentFrame: CGRect? = nil,
                 owner: String? = nil, allowAnyOwner: Bool = true) -> Bool {
        consumeWithPermit(for: request, windowFrame: windowFrame, webContentFrame: webContentFrame,
                          owner: owner, allowAnyOwner: allowAnyOwner) != nil
    }

    func removeAll() {
        lock.lock()
        permits.removeAll()
        lock.unlock()
    }

    func removeAll(owner: String, includeUnowned: Bool = false) {
        lock.lock()
        permits.removeAll { $0.owner == owner || (includeUnowned && $0.owner == nil) }
        lock.unlock()
    }

    var count: Int {
        lock.lock()
        defer { lock.unlock() }
        return permits.count
    }

    func count(owner: String) -> Int {
        lock.lock()
        defer { lock.unlock() }
        return permits.filter { $0.owner == owner }.count
    }

    func snapshot() -> [DrawPermit] {
        lock.lock()
        defer { lock.unlock() }
        return permits
    }
}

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

    static func parse(_ arguments: [String: Any]) throws -> DrawRequest {
        let target = arguments["target"] as? [String: Any]
        guard let rawPid = numberOf(arguments["pid"]) ?? target.flatMap({ numberOf($0["pid"]) }),
              let rawWindow = numberOf(arguments["window_id"])
                ?? target.flatMap({ numberOf($0["window_id"]) }) else {
            throw DrawError("bad_target",
                            "draw needs the target window: include pid and window_id from list_windows.")
        }
        let pidValue = Int(rawPid)
        let windowValue = Int(rawWindow)
        guard rawPid == CGFloat(pidValue), rawWindow == CGFloat(windowValue),
              pidValue > 0, windowValue > 0 else {
            throw DrawError("bad_target", "pid and window_id must be whole positive numbers from list_windows.")
        }

        let imageSize: CGSize
        if let array = arguments["image_size"] as? [Any] {
            guard array.count == 2,
                  let w = numberOf(array[0]), let h = numberOf(array[1]),
                  w > 0, h > 0 else {
                throw DrawError("bad_image_size", "image_size must be [width, height] in screenshot pixels, both above zero.")
            }
            imageSize = CGSize(width: w, height: h)
        } else if let object = arguments["image_size"] as? [String: Any],
                  let w = numberOf(object["w"]) ?? numberOf(object["width"]),
                  let h = numberOf(object["h"]) ?? numberOf(object["height"]),
                  w > 0, h > 0 {
            imageSize = CGSize(width: w, height: h)
        } else {
            throw DrawError("bad_image_size",
                            "image_size must be [width, height] in screenshot pixels, from the screenshot you measured.")
        }

        guard let canvasObject = arguments["canvas"] as? [String: Any],
              let x = numberOf(canvasObject["x"]), let y = numberOf(canvasObject["y"]),
              let w = numberOf(canvasObject["w"]) ?? numberOf(canvasObject["width"]),
              let h = numberOf(canvasObject["h"]) ?? numberOf(canvasObject["height"]),
              w > 0, h > 0 else {
            throw DrawError("bad_canvas",
                            "canvas must be {x, y, w, h} in screenshot pixels: the drawing area inside the screenshot you measured.")
        }
        let canvas = CGRect(x: x, y: y, width: w, height: h)

        guard let rawStrokes = arguments["strokes"] as? [Any] else {
            throw DrawError("bad_strokes", "strokes must be a non-empty list of path, points or ellipse strokes.")
        }
        guard !rawStrokes.isEmpty else {
            throw DrawError("bad_strokes", "strokes must contain at least one stroke.")
        }
        guard rawStrokes.count <= maxStrokes else {
            throw DrawError("too_many_strokes", "A draw call can have at most \(maxStrokes) strokes.")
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
            guard let text = rawSpeed as? String,
                  let parsed = DrawSpeed(rawValue: text.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()) else {
                throw DrawError("bad_speed", "speed must be \"normal\", \"fast\" or \"slow\".")
            }
            speed = parsed
        }

        var preserveAspect = true
        if let raw = arguments["preserve_aspect"] ?? arguments["keep_aspect"] {
            guard let value = raw as? Bool else {
                throw DrawError("bad_arguments", "preserve_aspect must be true or false.")
            }
            preserveAspect = value
        }

        return DrawRequest(pid: pid_t(pidValue), windowID: windowValue, imageSize: imageSize,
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
            guard let text = dict["path"] as? String else {
                throw DrawError("bad_path", "\(label): path must be SVG path data (a string).")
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
                throw DrawError("bad_points", "\(label): points must be a non-empty list of [x, y] in the 0 to 1000 box.")
            }
            guard rawPoints.count <= maxInputPoints else {
                throw DrawError("bad_points", "\(label): too many points.")
            }
            var points: [CGPoint] = []
            points.reserveCapacity(rawPoints.count)
            for raw in rawPoints {
                if let pair = raw as? [Any], pair.count == 2,
                   let x = numberOf(pair[0]), let y = numberOf(pair[1]) {
                    points.append(CGPoint(x: x, y: y))
                } else if let object = raw as? [String: Any],
                          let x = numberOf(object["x"]), let y = numberOf(object["y"]) {
                    points.append(CGPoint(x: x, y: y))
                } else {
                    throw DrawError("bad_points",
                                    "\(label): every point must be [x, y] with two finite numbers in the 0 to 1000 box.")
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
              let rx = numberOf(ellipse["rx"]), let ry = numberOf(ellipse["ry"]),
              rx > 0, ry > 0 else {
            throw DrawError("bad_ellipse",
                            "\(label): ellipse must be {cx, cy, rx, ry} in the 0 to 1000 box, with rx and ry above zero.")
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

    static func buildPlan(arguments: [String: Any], windowFrame: CGRect) throws -> DrawPlan {
        try buildPlan(try parse(arguments), windowFrame: windowFrame)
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
            throw DrawError("too_many_strokes",
                            "This call has \(subpaths.count) continuous strokes; a draw call can have at most \(maxStrokes).")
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
                            "This drawing would take \(Int(estimated.rounded(.up))) seconds, over the 60 second limit. Use fewer or simpler strokes, or speed fast.")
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
    let canvas: CGRect
    let imageSize: CGSize?

    /// Extracts the fields the gates saw from a tool-call argument dictionary.
    static func from(arguments: [String: Any]) -> DrawPermit? {
        let target = arguments["target"] as? [String: Any]
        guard let rawPid = DrawTool.numberOf(arguments["pid"]) ?? target.flatMap({ DrawTool.numberOf($0["pid"]) }),
              let rawWindow = DrawTool.numberOf(arguments["window_id"])
                ?? target.flatMap({ DrawTool.numberOf($0["window_id"]) }),
              let canvasObject = arguments["canvas"] as? [String: Any],
              let x = DrawTool.numberOf(canvasObject["x"]), let y = DrawTool.numberOf(canvasObject["y"]),
              let w = DrawTool.numberOf(canvasObject["w"]) ?? DrawTool.numberOf(canvasObject["width"]),
              let h = DrawTool.numberOf(canvasObject["h"]) ?? DrawTool.numberOf(canvasObject["height"]),
              w > 0, h > 0 else { return nil }
        let pidValue = Int(rawPid), windowValue = Int(rawWindow)
        guard rawPid == CGFloat(pidValue), rawWindow == CGFloat(windowValue),
              pidValue > 0, windowValue > 0 else { return nil }
        var size: CGSize?
        if let array = arguments["image_size"] as? [Any], array.count == 2,
           let iw = DrawTool.numberOf(array[0]), let ih = DrawTool.numberOf(array[1]), iw > 0, ih > 0 {
            size = CGSize(width: iw, height: ih)
        } else if let object = arguments["image_size"] as? [String: Any],
                  let iw = DrawTool.numberOf(object["w"]) ?? DrawTool.numberOf(object["width"]),
                  let ih = DrawTool.numberOf(object["h"]) ?? DrawTool.numberOf(object["height"]),
                  iw > 0, ih > 0 {
            size = CGSize(width: iw, height: ih)
        }
        return DrawPermit(pid: pid_t(pidValue), windowID: windowValue,
                          canvas: CGRect(x: x, y: y, width: w, height: h), imageSize: size)
    }

    func matches(_ request: DrawRequest) -> Bool {
        guard pid == request.pid, windowID == request.windowID, let size = imageSize else { return false }
        let tolerance: CGFloat = 1e-6
        return abs(canvas.minX - request.canvas.minX) <= tolerance
            && abs(canvas.minY - request.canvas.minY) <= tolerance
            && abs(canvas.width - request.canvas.width) <= tolerance
            && abs(canvas.height - request.canvas.height) <= tolerance
            && abs(size.width - request.imageSize.width) <= tolerance
            && abs(size.height - request.imageSize.height) <= tolerance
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

    /// Uses up one permit matching this request. True only if one was waiting.
    func consume(for request: DrawRequest) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        guard let index = permits.firstIndex(where: { $0.matches(request) }) else { return false }
        permits.remove(at: index)
        return true
    }

    func removeAll() {
        lock.lock()
        permits.removeAll()
        lock.unlock()
    }

    var count: Int {
        lock.lock()
        defer { lock.unlock() }
        return permits.count
    }

    func snapshot() -> [DrawPermit] {
        lock.lock()
        defer { lock.unlock() }
        return permits
    }
}

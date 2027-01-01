import CoreGraphics
import Foundation

/// A plain, user-readable failure from the draw tool. `code` is a short fixed
/// identifier for tests and the tool result; `message` is what the model reads.
struct DrawError: Error, Equatable, CustomStringConvertible {
    let code: String
    let message: String

    init(_ code: String, _ message: String) {
        self.code = code
        self.message = message
    }

    var description: String { message }
}

/// Maps the 0...1000 drawing box to screen points (Quartz global, top-left
/// origin) through the canvas rectangle in the screenshot the model measured,
/// the screenshot pixel size (`image_size`) and the window's live frame.
///
/// Screenshot pixels -> screen points uses the live window frame, so Retina
/// (2x) and 1x screens, scaled displays and windows on any display (including
/// negative origins) are all handled without a stored scale.
struct DrawMapping: Equatable {
    /// Live window frame in screen points (top-left origin).
    let windowFrame: CGRect
    /// Screenshot pixel size the model measured.
    let imageSize: CGSize
    /// Canvas rectangle in screenshot pixels.
    let canvas: CGRect
    /// Keep the box's aspect ratio (default) and centre it in the canvas.
    let preserveAspect: Bool

    /// Screenshot pixels per screen point.
    let pixelScaleX: CGFloat
    let pixelScaleY: CGFloat
    /// Pixel position of box point (0, 0), and pixels per box unit.
    let boxOriginX: CGFloat
    let boxOriginY: CGFloat
    let boxScaleX: CGFloat
    let boxScaleY: CGFloat

    init(windowFrame: CGRect, imageSize: CGSize, canvas: CGRect, preserveAspect: Bool = true) throws {
        self.windowFrame = windowFrame
        self.imageSize = imageSize
        self.canvas = canvas
        self.preserveAspect = preserveAspect
        func finite(_ value: CGFloat) -> Bool { value.isFinite }
        guard finite(windowFrame.origin.x), finite(windowFrame.origin.y),
              finite(windowFrame.width), finite(windowFrame.height),
              windowFrame.width > 0, windowFrame.height > 0 else {
            throw DrawError("window_lost", "The target window is not there any more, so nothing was drawn.")
        }
        guard finite(imageSize.width), finite(imageSize.height),
              imageSize.width > 0, imageSize.height > 0 else {
            throw DrawError("bad_image_size", "Use image_size [screenshot_width, screenshot_height] from get_window_state with include_screenshot: true.")
        }
        guard finite(canvas.origin.x), finite(canvas.origin.y),
              finite(canvas.width), finite(canvas.height),
              canvas.width > 0, canvas.height > 0 else {
            throw DrawError("bad_canvas", "Use canvas {x,y,w,h} of the white drawing area from get_window_state with include_screenshot: true.")
        }
        let tolerance: CGFloat = 0.51
        guard canvas.minX >= -tolerance, canvas.minY >= -tolerance,
              canvas.maxX <= imageSize.width + tolerance,
              canvas.maxY <= imageSize.height + tolerance else {
            throw DrawError("canvas_outside_image",
                            "Canvas is outside the screenshot. Use the drawing area inside image_size.")
        }
        let sx = imageSize.width / windowFrame.width
        let sy = imageSize.height / windowFrame.height
        guard sx > 0, sy > 0, sx.isFinite, sy.isFinite else {
            throw DrawError("bad_image_size", "image_size doesn't match window shape. Use screenshot size from get_window_state with include_screenshot: true.")
        }
        let mismatch = abs(sx - sy) / max(sx, sy)
        guard mismatch <= 0.03 else {
            throw DrawError("image_size_mismatch",
                            "Use the screenshot's pixel size for image_size.")
        }
        pixelScaleX = sx
        pixelScaleY = sy
        let s: CGFloat
        if preserveAspect {
            s = min(canvas.width, canvas.height) / 1000.0
            boxScaleX = s
            boxScaleY = s
            boxOriginX = canvas.minX + (canvas.width - 1000.0 * s) / 2.0
            boxOriginY = canvas.minY + (canvas.height - 1000.0 * s) / 2.0
        } else {
            boxScaleX = canvas.width / 1000.0
            boxScaleY = canvas.height / 1000.0
            boxOriginX = canvas.minX
            boxOriginY = canvas.minY
        }
        guard boxScaleX > 0, boxScaleY > 0 else {
            throw DrawError("bad_canvas", "Canvas is too small. Use the white drawing area from get_window_state with include_screenshot: true.")
        }
    }

    /// Screen points per box unit on each axis.
    var screenScaleX: CGFloat { boxScaleX / pixelScaleX }
    var screenScaleY: CGFloat { boxScaleY / pixelScaleY }
    /// Largest screen distance one box unit can span (used for conservative arc steps).
    var maxScreenScale: CGFloat { max(abs(screenScaleX), abs(screenScaleY)) }

    /// Box coordinates (0...1000) -> screenshot pixels.
    func pixel(box: CGPoint) -> CGPoint {
        CGPoint(x: boxOriginX + box.x * boxScaleX, y: boxOriginY + box.y * boxScaleY)
    }

    /// Box coordinates (0...1000) -> global screen points (top-left origin).
    func screen(box: CGPoint) -> CGPoint {
        let p = pixel(box: box)
        return screen(pixel: p)
    }

    /// Screenshot pixels -> screen points from the live window frame.
    func screen(pixel: CGPoint) -> CGPoint {
        CGPoint(x: windowFrame.minX + pixel.x / pixelScaleX,
                y: windowFrame.minY + pixel.y / pixelScaleY)
    }

    /// Screen points -> screenshot pixels.
    func pixel(screen: CGPoint) -> CGPoint {
        CGPoint(x: (screen.x - windowFrame.minX) * pixelScaleX,
                y: (screen.y - windowFrame.minY) * pixelScaleY)
    }

    /// A rectangle in screenshot pixels -> screen points.
    func screenRect(pixelRect: CGRect) -> CGRect {
        let origin = screen(pixel: pixelRect.origin)
        return CGRect(x: origin.x, y: origin.y,
                      width: pixelRect.width / pixelScaleX,
                      height: pixelRect.height / pixelScaleY)
    }

    /// Screen points -> screenshot pixels.
    func pixelRect(screenRect rect: CGRect) -> CGRect {
        let origin = pixel(screen: rect.origin)
        return CGRect(x: origin.x, y: origin.y,
                      width: rect.width * pixelScaleX, height: rect.height * pixelScaleY)
    }
}

/// One continuous flattened piece of a stroke in screen points.
struct FlatStroke: Equatable {
    var points: [CGPoint]
    var closed: Bool
}

/// Geometry for the draw tool: SVG path parsing, smoothing, ellipse and arc
/// flattening, and even resampling along length. All output points are in
/// screen points (Quartz global, top-left origin).
enum DrawGeometry {
    static let boxSize: CGFloat = 1000
    /// Curve flattening tolerance in screen points. Below the 0.35-point ceiling.
    static let flattenTolerance: CGFloat = 0.2
    /// Largest gap between consecutive resampled points, in screen points.
    static let maxSpacing: CGFloat = 3.99
    /// Hard caps that keep a bad path from using unbounded memory or time.
    static let maxFlattenedPoints = 400_000
    static let maxSegmentsPerCurve = 8_192

    // MARK: - Public entry points

    /// Flatten an SVG path (`M L H V C S Q T A Z`, absolute and relative) into
    /// continuous subpaths in screen points.
    static func flattenPath(_ data: String, mapping: DrawMapping) throws -> [FlatStroke] {
        var parser = SVGPathParser(data: data, mapping: mapping)
        return try parser.parse()
    }

    /// Flatten a list of points in the 0...1000 box. Unless `smooth` is false
    /// they are joined with a centripetal Catmull-Rom spline through every point.
    static func flattenPoints(_ boxPoints: [CGPoint], smooth: Bool, mapping: DrawMapping) throws -> FlatStroke {
        for p in boxPoints {
            guard p.x.isFinite, p.y.isFinite else {
                throw DrawError("bad_points", "Every point must be [x, y] with finite numbers in the 0 to 1000 box.")
            }
        }
        guard !boxPoints.isEmpty else {
            throw DrawError("bad_points", "A points stroke needs at least one [x, y] point.")
        }
        if boxPoints.count == 1 {
            return FlatStroke(points: [mapping.screen(box: boxPoints[0])], closed: false)
        }
        if !smooth {
            var out: [CGPoint] = []
            for p in boxPoints {
                let s = mapping.screen(box: p)
                if out.last.map({ distance($0, s) > 1e-9 }) ?? true { out.append(s) }
            }
            return FlatStroke(points: out, closed: false)
        }
        // Drop consecutive duplicates so knots stay distinct.
        var pts: [CGPoint] = []
        for p in boxPoints where pts.last.map({ distance($0, p) > 1e-9 }) ?? true {
            pts.append(p)
        }
        if pts.count == 1 {
            return FlatStroke(points: [mapping.screen(box: pts[0])], closed: false)
        }
        var out: [CGPoint] = [mapping.screen(box: pts[0])]
        let n = pts.count
        for i in 0..<(n - 1) {
            let p1 = pts[i]
            let p2 = pts[i + 1]
            let p0 = i > 0 ? pts[i - 1] : CGPoint(x: 2 * p1.x - p2.x, y: 2 * p1.y - p2.y)
            let p3 = i + 2 < n ? pts[i + 2] : CGPoint(x: 2 * p2.x - p1.x, y: 2 * p2.y - p1.y)
            let (c1, c2) = centripetalControlPoints(p0, p1, p2, p3)
            var flat: [CGPoint] = []
            flattenCubic(mapping.screen(box: p1), mapping.screen(box: c1),
                         mapping.screen(box: c2), mapping.screen(box: p2),
                         tolerance: flattenTolerance, depth: 0, into: &flat)
            // flattenCubic leaves the start point out, and a straight segment is
            // only its end point: dropping one here would lose the segment.
            appendDeduplicated(flat[...], to: &out)
            if out.count > maxFlattenedPoints {
                throw DrawError("too_complex", "Those points need too many curve segments to draw. Use fewer points.")
            }
        }
        return FlatStroke(points: out, closed: false)
    }

    /// Flatten an ellipse in the 0...1000 box (rotation in degrees) into a
    /// closed subpath in screen points.
    static func flattenEllipse(cx: CGFloat, cy: CGFloat, rx: CGFloat, ry: CGFloat,
                               rotation: CGFloat = 0, mapping: DrawMapping) throws -> FlatStroke {
        guard [cx, cy, rx, ry, rotation].allSatisfy({ $0.isFinite }),
              rx > 0, ry > 0 else {
            throw DrawError("bad_ellipse", "An ellipse needs cx, cy, rx and ry with rx and ry above zero.")
        }
        let radius = max(rx, ry) * mapping.maxScreenScale
        guard radius > 0, radius.isFinite else {
            throw DrawError("bad_ellipse", "The ellipse is too small to draw.")
        }
        let step = angularStep(tolerance: flattenTolerance, radius: radius)
        let count = min(max(12, Int(ceil((2 * CGFloat.pi) / step))), maxSegmentsPerCurve)
        let radians = rotation * .pi / 180
        let cosR = cos(radians), sinR = sin(radians)
        var out: [CGPoint] = []
        out.reserveCapacity(count + 1)
        for i in 0...count {
            let theta = 2 * .pi * CGFloat(i) / CGFloat(count)
            let ex = rx * cos(theta), ey = ry * sin(theta)
            let box = CGPoint(x: cx + cosR * ex - sinR * ey, y: cy + sinR * ex + cosR * ey)
            out.append(mapping.screen(box: box))
        }
        out[out.count - 1] = out[0]
        return FlatStroke(points: out, closed: true)
    }

    /// Resample a polyline evenly along its arc length, with consecutive points
    /// no more than `maxSpacing` screen points apart. Closed subpaths continue
    /// a little past the start along the same contour; open subpaths keep their
    /// exact endpoints.
    static func resample(_ polyline: [CGPoint], closed: Bool,
                         maxSpacing: CGFloat = DrawGeometry.maxSpacing) -> [CGPoint] {
        guard let first = polyline.first else { return [] }
        var clean: [CGPoint] = [first]
        for p in polyline.dropFirst() {
            if distance(clean[clean.count - 1], p) > 1e-9 { clean.append(p) }
        }
        if closed, clean.count > 1, distance(clean[0], clean[clean.count - 1]) <= 1e-9 {
            clean.removeLast()
        }
        if clean.count == 1 { return [clean[0]] }
        var path = clean
        if closed { path.append(clean[0]) }
        var cumulative: [CGFloat] = [0]
        cumulative.reserveCapacity(path.count)
        for i in 1..<path.count {
            cumulative.append(cumulative[i - 1] + distance(path[i - 1], path[i]))
        }
        let total = cumulative[cumulative.count - 1]
        guard total > 1e-9, maxSpacing > 0 else { return [path[0]] }
        let segments = max(1, Int(ceil(total / maxSpacing)))
        var out: [CGPoint] = []
        out.reserveCapacity(segments + 2)
        var index = 0
        for k in 0...segments {
            if k == segments {
                out.append(path[path.count - 1])
                break
            }
            let target = total * CGFloat(k) / CGFloat(segments)
            while index + 2 < cumulative.count && cumulative[index + 1] < target { index += 1 }
            let span = cumulative[index + 1] - cumulative[index]
            let t = span > 0 ? min(max((target - cumulative[index]) / span, 0), 1) : 0
            let a = path[index], b = path[index + 1]
            out.append(CGPoint(x: a.x + (b.x - a.x) * t, y: a.y + (b.y - a.y) * t))
        }
        // Closed strokes continue one sample spacing past the start along the
        // same contour so a brush endpoint at mouse-up still visibly joins the
        // start. Open strokes keep their exact endpoints, and the original
        // loop samples (and bounding box) stay unchanged.
        if closed, segments > 1, clean.count > 1 {
            let step = total / CGFloat(segments)
            var remaining = step
            var last = clean[0]
            for next in clean.dropFirst() + [clean[0]] {
                let segment = distance(last, next)
                if segment <= 1e-9 { last = next; continue }
                if segment >= remaining {
                    let t = remaining / segment
                    out.append(CGPoint(x: last.x + (next.x - last.x) * t,
                                       y: last.y + (next.y - last.y) * t))
                    remaining = 0
                    break
                }
                remaining -= segment
                last = next
            }
        }
        return out
    }

    /// Flatten then resample an SVG path. Each returned array is one continuous
    /// stroke (press at first, move through every point, release at last).
    static func samplePath(_ data: String, mapping: DrawMapping) throws -> [[CGPoint]] {
        try flattenPath(data, mapping: mapping).map { resample($0.points, closed: $0.closed) }
    }

    static func samplePoints(_ boxPoints: [CGPoint], smooth: Bool, mapping: DrawMapping) throws -> [CGPoint] {
        let flat = try flattenPoints(boxPoints, smooth: smooth, mapping: mapping)
        return resample(flat.points, closed: flat.closed)
    }

    static func sampleEllipse(cx: CGFloat, cy: CGFloat, rx: CGFloat, ry: CGFloat,
                              rotation: CGFloat = 0, mapping: DrawMapping) throws -> [CGPoint] {
        let flat = try flattenEllipse(cx: cx, cy: cy, rx: rx, ry: ry, rotation: rotation, mapping: mapping)
        return resample(flat.points, closed: flat.closed)
    }

    // MARK: - Helpers

    static func distance(_ a: CGPoint, _ b: CGPoint) -> CGFloat {
        hypot(a.x - b.x, a.y - b.y)
    }

    private static func appendDeduplicated(_ points: ArraySlice<CGPoint>, to out: inout [CGPoint]) {
        for p in points {
            if let last = out.last, distance(last, p) <= 1e-9 { continue }
            out.append(p)
        }
    }

    /// Angle step whose circular sagitta stays under `tolerance` for `radius`.
    private static func angularStep(tolerance: CGFloat, radius: CGFloat) -> CGFloat {
        guard radius > 0 else { return .pi / 2 }
        let ratio = min(tolerance / radius, 1.999)
        let step = 2 * acos(1 - ratio)
        if !step.isFinite || step <= 0 { return .pi / 64 }
        return step
    }

    /// Centripetal Catmull-Rom (alpha = 0.5) segment P1->P2 as cubic Bezier controls.
    private static func centripetalControlPoints(_ p0: CGPoint, _ p1: CGPoint,
                                                 _ p2: CGPoint, _ p3: CGPoint) -> (CGPoint, CGPoint) {
        let t0: CGFloat = 0
        let t1 = t0 + pow(max(distance(p0, p1), 1e-6), 0.5)
        let t2 = t1 + pow(max(distance(p1, p2), 1e-6), 0.5)
        let t3 = t2 + pow(max(distance(p2, p3), 1e-6), 0.5)
        let dt1 = t1 - t0, dt2 = t2 - t1, dt3 = t3 - t2, dt = t2 - t0, dt23 = t3 - t1
        func term(_ a: CGPoint, _ b: CGPoint, _ c: CGPoint, _ d: CGPoint) -> CGPoint {
            let x = (b.x - a.x) / dt1 - (c.x - a.x) / dt + (c.x - b.x) / dt2
            let y = (b.y - a.y) / dt1 - (c.y - a.y) / dt + (c.y - b.y) / dt2
            return CGPoint(x: x, y: y)
        }
        let m1 = term(p0, p1, p2, p3)
        let x2 = (p2.x - p1.x) / dt2 - (p3.x - p1.x) / dt23 + (p3.x - p2.x) / dt3
        let y2 = (p2.y - p1.y) / dt2 - (p3.y - p1.y) / dt23 + (p3.y - p2.y) / dt3
        let c1 = CGPoint(x: p1.x + dt2 * m1.x / 3, y: p1.y + dt2 * m1.y / 3)
        let c2 = CGPoint(x: p2.x - dt2 * x2 / 3, y: p2.y - dt2 * y2 / 3)
        return (c1, c2)
    }

    /// Adaptive cubic Bezier flattening in screen points. Appends points after p0.
    fileprivate static func flattenCubic(_ p0: CGPoint, _ p1: CGPoint, _ p2: CGPoint, _ p3: CGPoint,
                                     tolerance: CGFloat, depth: Int, into out: inout [CGPoint]) {
        if depth >= 18 || cubicIsFlat(p0, p1, p2, p3, tolerance: tolerance) {
            out.append(p3)
            return
        }
        let p01 = midpoint(p0, p1)
        let p12 = midpoint(p1, p2)
        let p23 = midpoint(p2, p3)
        let p012 = midpoint(p01, p12)
        let p123 = midpoint(p12, p23)
        let p0123 = midpoint(p012, p123)
        flattenCubic(p0, p01, p012, p0123, tolerance: tolerance, depth: depth + 1, into: &out)
        flattenCubic(p0123, p123, p23, p3, tolerance: tolerance, depth: depth + 1, into: &out)
    }

    private static func midpoint(_ a: CGPoint, _ b: CGPoint) -> CGPoint {
        CGPoint(x: (a.x + b.x) / 2, y: (a.y + b.y) / 2)
    }

    private static func cubicIsFlat(_ p0: CGPoint, _ p1: CGPoint, _ p2: CGPoint, _ p3: CGPoint,
                                    tolerance: CGFloat) -> Bool {
        let dx = p3.x - p0.x, dy = p3.y - p0.y
        let len2 = dx * dx + dy * dy
        if len2 <= 1e-12 {
            return distance(p0, p1) <= tolerance && distance(p0, p2) <= tolerance
                && distance(p0, p3) <= tolerance
        }
        func offset(_ p: CGPoint) -> (perpendicular: CGFloat, projection: CGFloat) {
            let vx = p.x - p0.x, vy = p.y - p0.y
            let projection = (vx * dx + vy * dy) / len2
            let cross = abs(vx * dy - vy * dx) / sqrt(len2)
            return (cross, projection)
        }
        let a = offset(p1), b = offset(p2)
        let slack: CGFloat = 0.01
        if a.projection < -slack || a.projection > 1 + slack
            || b.projection < -slack || b.projection > 1 + slack {
            // Control points projecting outside the chord: measure distance to the
            // chord segment instead and be conservative.
            let d1 = min(distance(p1, p0), distance(p1, p3))
            let d2 = min(distance(p2, p0), distance(p2, p3))
            return max(d1, d2) <= tolerance
        }
        return max(a.perpendicular, b.perpendicular) <= tolerance
    }

    /// Flatten a quadratic Bezier by converting it exactly to a cubic.
    fileprivate static func flattenQuadratic(_ p0: CGPoint, _ q: CGPoint, _ p3: CGPoint,
                                         tolerance: CGFloat, into out: inout [CGPoint]) {
        let c1 = CGPoint(x: p0.x + 2.0 / 3.0 * (q.x - p0.x), y: p0.y + 2.0 / 3.0 * (q.y - p0.y))
        let c2 = CGPoint(x: p3.x + 2.0 / 3.0 * (q.x - p3.x), y: p3.y + 2.0 / 3.0 * (q.y - p3.y))
        flattenCubic(p0, c1, c2, p3, tolerance: tolerance, depth: 0, into: &out)
    }
}

// MARK: - SVG path parser

private struct SVGPathParser {
    let chars: [Character]
    let mapping: DrawMapping
    var index = 0
    var current = CGPoint.zero
    var subpathStart = CGPoint.zero
    var active: [CGPoint]?
    var lastCommand: Character = " "
    var lastCubicControl: CGPoint?
    var lastQuadraticControl: CGPoint?
    var totalPoints = 0

    init(data: String, mapping: DrawMapping) {
        chars = Array(data)
        self.mapping = mapping
    }

    private var count: Int { chars.count }

    mutating func parse() throws -> [FlatStroke] {
        var result: [FlatStroke] = []
        skipSeparators()
        guard index < count else {
            throw DrawError("bad_path", "The path is empty.")
        }
        var command: Character = " "
        while index < count {
            skipSeparators()
            if index >= count { break }
            let c = chars[index]
            if c.isLetter {
                command = c
                index += 1
            } else if command == " " {
                throw DrawError("bad_path", "Path data must start with a command letter (such as M).")
            } else if command == "Z" || command == "z" {
                throw DrawError("bad_path", "Unexpected number after Z in path data.")
            } else if command == "M" {
                command = "L"
            } else if command == "m" {
                command = "l"
            }
            // A command letter may be followed by several argument groups.
            repeat {
                skipOptionalWhitespace()
                if !hasNumber() { break }
                switch command {
                case "M", "m":
                    let x = try readNumber(), y = try readNumber()
                    let p = command == "m" ? CGPoint(x: current.x + x, y: current.y + y)
                        : CGPoint(x: x, y: y)
                    try finishActive(closed: false, into: &result)
                    current = p
                    subpathStart = p
                    active = [mapping.screen(box: p)]
                    try countPoint()
                    lastCommand = command
                    lastCubicControl = nil
                    lastQuadraticControl = nil
                    // Further pairs after moveto are implicit lineto.
                    command = command == "m" ? "l" : "L"
                case "L", "l":
                    let x = try readNumber(), y = try readNumber()
                    let p = command == "l" ? CGPoint(x: current.x + x, y: current.y + y)
                        : CGPoint(x: x, y: y)
                    try addLine(to: p, into: &result)
                    current = p
                    lastCommand = command
                    lastCubicControl = nil
                    lastQuadraticControl = nil
                case "H", "h":
                    let x = try readNumber()
                    let p = CGPoint(x: command == "h" ? current.x + x : x, y: current.y)
                    try addLine(to: p, into: &result)
                    current = p
                    lastCommand = command
                    lastCubicControl = nil
                    lastQuadraticControl = nil
                case "V", "v":
                    let y = try readNumber()
                    let p = CGPoint(x: current.x, y: command == "v" ? current.y + y : y)
                    try addLine(to: p, into: &result)
                    current = p
                    lastCommand = command
                    lastCubicControl = nil
                    lastQuadraticControl = nil
                case "C", "c":
                    let x1 = try readNumber(), y1 = try readNumber()
                    let x2 = try readNumber(), y2 = try readNumber()
                    let x = try readNumber(), y = try readNumber()
                    let c1 = command == "c" ? CGPoint(x: current.x + x1, y: current.y + y1) : CGPoint(x: x1, y: y1)
                    let c2 = command == "c" ? CGPoint(x: current.x + x2, y: current.y + y2) : CGPoint(x: x2, y: y2)
                    let end = command == "c" ? CGPoint(x: current.x + x, y: current.y + y) : CGPoint(x: x, y: y)
                    try addCubic(c1: c1, c2: c2, to: end, into: &result)
                    current = end
                    lastCommand = command
                    lastCubicControl = c2
                    lastQuadraticControl = nil
                case "S", "s":
                    let x2 = try readNumber(), y2 = try readNumber()
                    let x = try readNumber(), y = try readNumber()
                    let reflected: CGPoint
                    if let prev = lastCubicControl, "CcSs".contains(lastCommand) {
                        reflected = CGPoint(x: 2 * current.x - prev.x, y: 2 * current.y - prev.y)
                    } else {
                        reflected = current
                    }
                    let c2 = command == "s" ? CGPoint(x: current.x + x2, y: current.y + y2) : CGPoint(x: x2, y: y2)
                    let end = command == "s" ? CGPoint(x: current.x + x, y: current.y + y) : CGPoint(x: x, y: y)
                    try addCubic(c1: reflected, c2: c2, to: end, into: &result)
                    current = end
                    lastCommand = command
                    lastCubicControl = c2
                    lastQuadraticControl = nil
                case "Q", "q":
                    let x1 = try readNumber(), y1 = try readNumber()
                    let x = try readNumber(), y = try readNumber()
                    let q = command == "q" ? CGPoint(x: current.x + x1, y: current.y + y1) : CGPoint(x: x1, y: y1)
                    let end = command == "q" ? CGPoint(x: current.x + x, y: current.y + y) : CGPoint(x: x, y: y)
                    try addQuadratic(control: q, to: end, into: &result)
                    current = end
                    lastCommand = command
                    lastQuadraticControl = q
                    lastCubicControl = nil
                case "T", "t":
                    let x = try readNumber(), y = try readNumber()
                    let q: CGPoint
                    if let prev = lastQuadraticControl, "QqTt".contains(lastCommand) {
                        q = CGPoint(x: 2 * current.x - prev.x, y: 2 * current.y - prev.y)
                    } else {
                        q = current
                    }
                    let end = command == "t" ? CGPoint(x: current.x + x, y: current.y + y) : CGPoint(x: x, y: y)
                    try addQuadratic(control: q, to: end, into: &result)
                    current = end
                    lastCommand = command
                    lastQuadraticControl = q
                    lastCubicControl = nil
                case "A", "a":
                    let rx = try readNumber(), ry = try readNumber()
                    let rotation = try readNumber()
                    let largeArc = try readFlag()
                    let sweep = try readFlag()
                    let x = try readNumber(), y = try readNumber()
                    let end = command == "a" ? CGPoint(x: current.x + x, y: current.y + y) : CGPoint(x: x, y: y)
                    try addArc(rx: rx, ry: ry, rotation: rotation, largeArc: largeArc,
                               sweep: sweep, to: end, into: &result)
                    current = end
                    lastCommand = command
                    lastCubicControl = nil
                    lastQuadraticControl = nil
                case "Z", "z":
                    // Z takes no arguments; the repeat loop breaks immediately below.
                    break
                default:
                    throw DrawError("bad_path", "Unknown path command '\(command)'.")
                }
                if command == "Z" || command == "z" { break }
                skipOptionalWhitespace()
            } while hasNumber()
            if command == "Z" || command == "z" {
                guard active != nil else {
                    throw DrawError("bad_path", "Z in the path closes nothing.")
                }
                active?.append(mapping.screen(box: subpathStart))
                if let last = active?.last, let prev = active?[active!.count - 2],
                   DrawGeometry.distance(prev, last) <= 1e-9, active!.count >= 2 {
                    // Keep the closing point exact; trimming a duplicate endpoint is fine.
                    active?.removeLast()
                }
                current = subpathStart
                try finishActive(closed: true, into: &result)
                lastCommand = command
                lastCubicControl = nil
                lastQuadraticControl = nil
            }
        }
        try finishActive(closed: false, into: &result)
        return result
    }

    // MARK: Path building

    private mutating func countPoint() throws {
        totalPoints += 1
        if totalPoints > DrawGeometry.maxFlattenedPoints {
            throw DrawError("too_complex", "That path is too detailed to draw. Simplify it or split it into smaller strokes.")
        }
    }

    private mutating func ensureActive(into result: inout [FlatStroke]) throws {
        if active == nil {
            active = [mapping.screen(box: current)]
            try countPoint()
        }
    }

    private mutating func addLine(to p: CGPoint, into result: inout [FlatStroke]) throws {
        try ensureActive(into: &result)
        let screen = mapping.screen(box: p)
        if let last = active?.last, DrawGeometry.distance(last, screen) <= 1e-9 { return }
        active?.append(screen)
        try countPoint()
    }

    private mutating func addCubic(c1: CGPoint, c2: CGPoint, to end: CGPoint, into result: inout [FlatStroke]) throws {
        try ensureActive(into: &result)
        let p0 = mapping.screen(box: current)
        let p1 = mapping.screen(box: c1)
        let p2 = mapping.screen(box: c2)
        let p3 = mapping.screen(box: end)
        var flat: [CGPoint] = []
        DrawGeometry.flattenCubic(p0, p1, p2, p3, tolerance: DrawGeometry.flattenTolerance, depth: 0, into: &flat)
        try appendFlattened(flat, into: &result)
    }

    private mutating func addQuadratic(control: CGPoint, to end: CGPoint, into result: inout [FlatStroke]) throws {
        try ensureActive(into: &result)
        let p0 = mapping.screen(box: current)
        let q = mapping.screen(box: control)
        let p3 = mapping.screen(box: end)
        var flat: [CGPoint] = []
        DrawGeometry.flattenQuadratic(p0, q, p3, tolerance: DrawGeometry.flattenTolerance, into: &flat)
        try appendFlattened(flat, into: &result)
    }

    private mutating func appendFlattened(_ flat: [CGPoint], into result: inout [FlatStroke]) throws {
        guard let last = active?.last else { return }
        var currentLast = last
        for p in flat {
            if DrawGeometry.distance(currentLast, p) <= 1e-9 { continue }
            active?.append(p)
            currentLast = p
            try countPoint()
        }
    }

    private mutating func addArc(rx rawRx: CGFloat, ry rawRy: CGFloat, rotation: CGFloat,
                                 largeArc: Bool, sweep: Bool, to end: CGPoint,
                                 into result: inout [FlatStroke]) throws {
        try ensureActive(into: &result)
        guard [rawRx, rawRy, rotation, end.x, end.y].allSatisfy({ $0.isFinite }) else {
            throw DrawError("bad_path", "Arc coordinates must be finite numbers.")
        }
        let start = current
        if DrawGeometry.distance(start, end) <= 1e-9 { return }
        var rx = abs(rawRx), ry = abs(rawRy)
        if rx <= 1e-9 || ry <= 1e-9 {
            try addLine(to: end, into: &result)
            return
        }
        let phi = rotation * .pi / 180
        let cosPhi = cos(phi), sinPhi = sin(phi)
        let dx = (start.x - end.x) / 2, dy = (start.y - end.y) / 2
        let x1p = cosPhi * dx + sinPhi * dy
        let y1p = -sinPhi * dx + cosPhi * dy
        let lambda = (x1p * x1p) / (rx * rx) + (y1p * y1p) / (ry * ry)
        if lambda > 1 {
            let scale = sqrt(lambda)
            rx *= scale
            ry *= scale
        }
        let rx2 = rx * rx, ry2 = ry * ry
        let numerator = rx2 * ry2 - rx2 * y1p * y1p - ry2 * x1p * x1p
        let denominator = rx2 * y1p * y1p + ry2 * x1p * x1p
        let sign: CGFloat = largeArc != sweep ? 1 : -1
        let ratio = denominator > 0 ? max(0, numerator / denominator) : 0
        let coefficient = sign * sqrt(ratio)
        let cxp = coefficient * (rx * y1p / ry)
        let cyp = coefficient * (-ry * x1p / rx)
        let cx = cosPhi * cxp - sinPhi * cyp + (start.x + end.x) / 2
        let cy = sinPhi * cxp + cosPhi * cyp + (start.y + end.y) / 2
        let ux = (x1p - cxp) / rx, uy = (y1p - cyp) / ry
        let vx = (-x1p - cxp) / rx, vy = (-y1p - cyp) / ry
        let theta1 = atan2(uy, ux)
        var delta = atan2(ux * vy - uy * vx, ux * vx + uy * vy)
        if !sweep && delta > 0 { delta -= 2 * .pi }
        if sweep && delta < 0 { delta += 2 * .pi }
        let radius = max(rx, ry) * mapping.maxScreenScale
        let step = radius > 0 ? angularStepForArc(radius: radius) : .pi / 2
        let segments = min(max(1, Int(ceil(abs(delta) / step))), DrawGeometry.maxSegmentsPerCurve)
        var flat: [CGPoint] = []
        flat.reserveCapacity(segments)
        for i in 1...segments {
            let theta = theta1 + delta * CGFloat(i) / CGFloat(segments)
            let ex = rx * cos(theta), ey = ry * sin(theta)
            let bx = cosPhi * ex - sinPhi * ey + cx
            let by = sinPhi * ex + cosPhi * ey + cy
            flat.append(mapping.screen(box: CGPoint(x: bx, y: by)))
        }
        if let lastIndex = flat.indices.last {
            flat[lastIndex] = mapping.screen(box: end)
        }
        try appendFlattened(flat, into: &result)
    }

    private func angularStepForArc(radius: CGFloat) -> CGFloat {
        let ratio = min(DrawGeometry.flattenTolerance / radius, 1.999)
        let step = 2 * acos(1 - ratio)
        return step.isFinite && step > 0 ? step : .pi / 64
    }

    private mutating func finishActive(closed: Bool, into result: inout [FlatStroke]) throws {
        guard let points = active, !points.isEmpty else {
            active = nil
            return
        }
        active = nil
        if closed, points.count > 1 {
            var pts = points
            if DrawGeometry.distance(pts[0], pts[pts.count - 1]) > 1e-9 {
                pts.append(pts[0])
            }
            result.append(FlatStroke(points: pts, closed: true))
        } else if points.count > 1 || closed {
            result.append(FlatStroke(points: points, closed: false))
        } else {
            // A lone moveto is a dot; drawing one press/release is harmless.
            result.append(FlatStroke(points: points, closed: false))
        }
    }

    // MARK: Scanning

    private mutating func skipSeparators() {
        while index < count, chars[index].isWhitespace || chars[index] == "," { index += 1 }
    }

    private mutating func skipOptionalWhitespace() {
        while index < count, chars[index].isWhitespace { index += 1 }
    }

    private func hasNumber() -> Bool {
        guard index < count else { return false }
        let c = chars[index]
        if c == "+" || c == "-" || c == "." { return true }
        return c.isNumber
    }

    private mutating func readNumber() throws -> CGFloat {
        skipSeparators()
        let start = index
        guard index < count else {
            throw DrawError("bad_path", "Path data ends where a number was expected.")
        }
        if chars[index] == "+" || chars[index] == "-" { index += 1 }
        var digits = 0
        while index < count, chars[index].isNumber { index += 1; digits += 1 }
        if index < count, chars[index] == "." {
            index += 1
            while index < count, chars[index].isNumber { index += 1; digits += 1 }
        }
        guard digits > 0 else {
            throw DrawError("bad_path", "Path data has a number in an unexpected form near position \(start).")
        }
        if index < count, chars[index] == "e" || chars[index] == "E" {
            let exponentStart = index
            index += 1
            if index < count, chars[index] == "+" || chars[index] == "-" { index += 1 }
            var exponentDigits = 0
            while index < count, chars[index].isNumber { index += 1; exponentDigits += 1 }
            if exponentDigits == 0 { index = exponentStart }
        }
        let text = String(chars[start..<index])
        guard let value = Double(text), value.isFinite else {
            let shown = text.count > 20 ? String(text.prefix(20)) + "…" : text
            throw DrawError("bad_path", "Invalid number “\(shown)” in path.")
        }
        return CGFloat(value)
    }

    /// Arc flags are one character, 0 or 1, and may be packed together like "01".
    private mutating func readFlag() throws -> Bool {
        skipSeparators()
        guard index < count else {
            throw DrawError("bad_path", "Arc data is missing a flag.")
        }
        let c = chars[index]
        guard c == "0" || c == "1" else {
            throw DrawError("bad_path", "Arc flags must be 0 or 1.")
        }
        index += 1
        return c == "1"
    }
}

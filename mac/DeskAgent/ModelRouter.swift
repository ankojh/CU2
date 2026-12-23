import Foundation

/// How the owner wants the model chosen. `auto` is the default and uses only
/// the local rules below; `fast` and `smart` stay as explicit overrides.
enum ModelPreference: String, CaseIterable {
    case auto
    case fast = "haiku"
    case smart = "sonnet"
}

struct ModelRoute: Equatable {
    let alias: String
    let involvesDrawing: Bool
}

/// Picks the model for one request with cheap local rules and no model call.
/// `haiku` is the everyday model; harder requests (drawing, layout, comparing
/// or summarising several sources, or more than three parts) start on Sonnet.
enum ModelRouter {
    static let auto = ModelPreference.auto.rawValue
    static let fast = ModelPreference.fast.rawValue
    static let smart = ModelPreference.smart.rawValue

    /// Returns a stored preference only when it is one we support; anything
    /// else falls back to Auto.
    static func normalizedPreference(_ raw: String?) -> String {
        guard let raw = raw?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
              !raw.isEmpty else { return auto }
        switch raw {
        case auto: return auto
        case fast, "fast": return fast
        case smart, "smart": return smart
        default: return auto
        }
    }

    /// Removes the speech state-machine markers before routing or counting
    /// parts. Marker words are transport, not part of the owner's request.
    static func withoutVoiceMarkers(_ text: String) -> String {
        let pattern = #"(?i)\[\s*(still speaking|finished speaking|correction|already done|no action)[^\]]*\]"#
        var result = text
        while true {
            let clean = result.replacingOccurrences(of: pattern, with: "", options: .regularExpression)
            if clean == result { break }
            result = clean
        }
        return result.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    static func route(_ request: String, preference: String? = nil) -> ModelRoute {
        let pref = normalizedPreference(preference)
        let alias: String
        if pref == auto {
            alias = needsSonnet(request) ? smart : fast
        } else {
            alias = pref
        }
        return ModelRoute(alias: alias, involvesDrawing: involvesDrawing(request))
    }

    /// True when the request asks for drawing, sketching, painting, cursive
    /// writing and the like. Ticket 05 uses this to decide whether to attach
    /// the drawing section to the message.
    static func involvesDrawing(_ request: String) -> Bool {
        !Set(tokens(withoutVoiceMarkers(request))).isDisjoint(with: drawingWords)
    }

    static func needsSonnet(_ request: String) -> Bool {
        let clean = withoutVoiceMarkers(request)
        let tokens = tokens(clean)
        let words = Set(tokens)
        return involvesDrawing(clean)
            || involvesLayout(words, tokens)
            || comparesOrSummarisesSeveralSources(words, tokens)
            || partCount(clean) > 3
    }

    // MARK: - Rules

    private static let drawingWords: Set<String> = [
        "draw", "draws", "drawing", "drawn", "drew",
        "sketch", "sketches", "sketching", "sketched",
        "paint", "paints", "painting", "painted",
        "illustrate", "illustrates", "illustration", "illustrations",
        "doodle", "doodles", "doodling", "cursive", "freehand", "canvas",
        "excalidraw", "jspaint", "cartoon", "cartoons",
        "logo", "logos", "poster", "posters", "flyer", "flyers",
        "banner", "banners", "portrait", "comic", "comics",
        "diagram", "diagrams", "chart", "charts", "graph", "graphs",
    ]

    private static let layoutWords: Set<String> = [
        "layout", "layouts", "rearrange", "arrange", "arranged", "arranging",
        "arrangement", "tile", "tiles", "tiled", "tiling",
        "columns", "column", "margins", "margin", "align", "aligned",
        "aligning", "alignment", "spacing", "template", "templates",
        "slide", "slides", "presentation", "wireframe", "wireframes",
        "design", "designs", "designed", "redesign", "redesigning",
    ]

    private static let compareWords: Set<String> = [
        "compare", "compares", "comparing", "compared", "comparison", "comparisons",
        "contrast", "contrasts", "contrasting", "versus", "vs",
    ]

    private static let differenceWords: Set<String> = [
        "difference", "differences", "differ", "differs", "different",
    ]

    private static let summarizeWords: Set<String> = [
        "summarize", "summarizes", "summarizing", "summarized",
        "summarise", "summarises", "summarising", "summarised",
        "summary", "summaries", "synopsis", "synthesize", "synthesise",
    ]

    private static let combineWords: Set<String> = [
        "combine", "combines", "combining", "merge", "merges", "merging",
        "consolidate", "consolidates", "aggregate", "aggregates",
    ]

    private static let severalWords: Set<String> = [
        "several", "multiple", "many", "various", "all", "both", "each", "every",
        "these", "those", "couple", "few", "two", "three", "four", "five",
        "six", "seven", "eight", "nine", "ten",
    ]

    private static let pluralSources: Set<String> = [
        "sources", "documents", "docs", "files", "pages", "tabs", "articles",
        "emails", "messages", "reviews", "options", "products", "listings",
        "results", "apps", "windows", "books", "papers", "reports", "notes",
    ]

    private static let windowWords: Set<String> = ["window", "windows", "screen", "screens"]

    private static let windowActions: Set<String> = [
        "resize", "rearrange", "arrange", "tile", "move", "position", "place", "split",
    ]

    private static func involvesLayout(_ words: Set<String>, _ tokens: [String]) -> Bool {
        if !words.isDisjoint(with: layoutWords) { return true }
        if contains(tokens, ["split", "screen"]) || contains(tokens, ["side", "by", "side"]) {
            return true
        }
        if !words.isDisjoint(with: windowWords) && !words.isDisjoint(with: windowActions) {
            return true
        }
        return false
    }

    private static func comparesOrSummarisesSeveralSources(
        _ words: Set<String>, _ tokens: [String]
    ) -> Bool {
        if !words.isDisjoint(with: compareWords) { return true }
        let hasSeveral = !words.isDisjoint(with: severalWords)
            || !words.isDisjoint(with: pluralSources)
            || contains(tokens, ["and"])
        if !words.isDisjoint(with: differenceWords),
           words.contains("between") || hasSeveral {
            return true
        }
        if !words.isDisjoint(with: summarizeWords) && hasSeveral {
            return true
        }
        if !words.isDisjoint(with: combineWords) && hasSeveral {
            return true
        }
        return false
    }

    /// Number of distinct parts in a request. Splits on sentence punctuation,
    /// line breaks, commas, semicolons, "then"/"next" and "and"; fragments
    /// without a letter (like the second 2 in "2 + 2") do not count.
    static func partCount(_ request: String) -> Int {
        let pattern = #"(?:[;!?\n]+|\.(?=\s|$)|\bthen\b|\bafter that\b|\bnext\b|,|\band\b)"#
        let split = withoutVoiceMarkers(request).replacingOccurrences(
            of: pattern, with: "|", options: [.regularExpression, .caseInsensitive])
        return split.split(separator: "|").filter { part in
            part.contains { $0.isLetter }
        }.count
    }

    private static func tokens(_ text: String) -> [String] {
        text.lowercased()
            .components(separatedBy: CharacterSet.alphanumerics.inverted)
            .filter { !$0.isEmpty }
    }

    private static func contains(_ tokens: [String], _ phrase: [String]) -> Bool {
        guard !phrase.isEmpty, tokens.count >= phrase.count else { return false }
        for start in 0...(tokens.count - phrase.count)
        where Array(tokens[start..<(start + phrase.count)]) == phrase {
            return true
        }
        return false
    }
}

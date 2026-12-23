import AppKit
import SwiftUI

/// Renders every panel state in light and dark to PNG files completely offscreen
/// (SwiftUI ImageRenderer, no window and no screen capture), for `--panel-snapshots <dir>`.
enum PanelSnapshots {
    private static let appearances: [(name: String, scheme: ColorScheme)] = [
        ("light", .light), ("dark", .dark),
    ]

    @MainActor
    static func run(directory: String) -> Int32 {
        let url = URL(fileURLWithPath: directory, isDirectory: true)
        do {
            try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        } catch {
            print("panel-snapshots: cannot create \(url.path): \(error.localizedDescription)")
            return 2
        }
        var written = 0
        for sample in PanelSamples.all {
            for appearance in appearances {
                guard let data = render(sample: sample, scheme: appearance.scheme) else {
                    print("panel-snapshots: failed to render \(sample.id) \(appearance.name)")
                    continue
                }
                let file = url.appendingPathComponent("\(sample.id)-\(appearance.name).png")
                do {
                    try data.write(to: file, options: .atomic)
                    written += 1
                } catch {
                    print("panel-snapshots: cannot write \(file.path): \(error.localizedDescription)")
                }
            }
        }
        print("Wrote \(written) panel snapshots to \(url.path)")
        return written == PanelSamples.all.count * appearances.count ? 0 : 1
    }

    @MainActor
    static func render(sample: PanelSample, scheme: ColorScheme) -> Data? {
        let content = PanelSnapshotTile(presentation: sample.presentation)
            .environment(\.colorScheme, scheme)
        let renderer = ImageRenderer(content: content)
        renderer.scale = 2
        guard let image = renderer.cgImage else { return nil }
        let rep = NSBitmapImageRep(cgImage: image)
        rep.size = NSSize(width: CGFloat(image.width) / 2.0, height: CGFloat(image.height) / 2.0)
        return rep.representation(using: .png, properties: [:])
    }
}

struct PanelSnapshotTile: View {
    let presentation: PanelPresentation
    @Environment(\.colorScheme) private var colorScheme

    var body: some View {
        PanelCardView(
            presentation: presentation,
            actions: .noop,
            draft: .constant(""),
            isFocused: false,
            focusBinding: nil,
            snapshot: true,
            onSubmit: {})
        .padding(44)
        .background(colorScheme == .dark ? Color(white: 0.118) : Color(white: 0.965))
    }
}

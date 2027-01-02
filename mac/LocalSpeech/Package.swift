// swift-tools-version: 6.2
import PackageDescription

// Keeps FluidAudio (the local speech model runtime) behind one small type.
// `traits: []` leaves out its text-to-speech and speaker-labelling parts.
let package = Package(
    name: "LocalSpeech",
    platforms: [.macOS(.v14)],
    products: [.library(name: "LocalSpeech", targets: ["LocalSpeech"])],
    dependencies: [
        .package(url: "https://github.com/FluidInference/FluidAudio.git", exact: "0.18.8", traits: []),
    ],
    targets: [
        .target(name: "LocalSpeech", dependencies: [.product(name: "FluidAudio", package: "FluidAudio")]),
    ]
)

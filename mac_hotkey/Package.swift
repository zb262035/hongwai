// swift-tools-version:5.7
import PackageDescription

let package = Package(
    name: "MacHotkey",
    platforms: [.macOS(.v12)],
    targets: [
        .executableTarget(
            name: "MacHotkey",
            path: "Sources/MacHotkey"
        )
    ]
)

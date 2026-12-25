// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "CurieCompanion",
    platforms: [
        .macOS(.v14),
    ],
    products: [
        .library(
            name: "CurieCompanionCore",
            targets: ["CurieCompanionCore"]
        ),
        .executable(
            name: "CurieCompanion",
            targets: ["CurieCompanion"]
        ),
    ],
    targets: [
        .target(
            name: "CurieCompanionCore",
            path: "Sources/CurieCompanionCore"
        ),
        .executableTarget(
            name: "CurieCompanion",
            dependencies: ["CurieCompanionCore"],
            path: "Sources/CurieCompanion"
        ),
        .testTarget(
            name: "CurieCompanionTests",
            dependencies: ["CurieCompanionCore"],
            path: "Tests/CurieCompanionTests"
        ),
    ]
)

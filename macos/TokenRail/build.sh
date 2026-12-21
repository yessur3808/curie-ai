#!/bin/bash
# Build and ad-hoc sign a native bundle on macOS. Set UNIVERSAL=1 for both CPUs.
set -euo pipefail
cd "$(dirname "$0")"
export MACOSX_DEPLOYMENT_TARGET=13.0
export CARGO_TARGET_DIR="$PWD/target"
app="dist/TokenRail.app"
bin="$app/Contents/MacOS/tokenrail"
mkdir -p "$app/Contents/"{MacOS,Resources}
cp Info.plist "$app/Contents/"
cp icons/TokenRail.icns "$app/Contents/Resources/"
cp icons/LICENSE "$app/Contents/Resources/LobeIcons-LICENSE.txt"
if [[ ${UNIVERSAL:-0} == 1 ]]; then
    cargo build --release --locked --target aarch64-apple-darwin --target x86_64-apple-darwin
    lipo -create target/{aarch64,x86_64}-apple-darwin/release/tokenrail -output "$bin"
else
    cargo build --release --locked
    cp target/release/tokenrail "$bin"
fi
codesign --force --sign - "$app"
codesign --verify --strict "$app"
ditto -c -k --keepParent "$app" dist/TokenRail-macOS.zip
echo "Built $PWD/$app"

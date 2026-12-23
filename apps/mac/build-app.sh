#!/usr/bin/env bash
# Build the aiw menu-bar app for macOS 13+ (universal arm64 + x86_64), ad-hoc signed (unsigned by Apple: the user opens
# it with right-click › 打开 the first time). Needs Xcode command line tools.
#   ./build-app.sh            -> apps/mac/build/aiw.app and apps/mac/AIW-mac.zip
set -euo pipefail
cd "$(dirname "$0")"
SDK=$(xcrun --sdk macosx --show-sdk-path)
OUT=build; APP=$OUT/aiw.app
rm -rf $OUT AIW-mac.zip && mkdir -p $APP/Contents/MacOS $APP/Contents/Resources
for arch in arm64 x86_64; do
  xcrun --sdk macosx swiftc -target $arch-apple-macos13.0 -sdk "$SDK" -O -parse-as-library -module-name AIWMac \
    Sources/*.swift -framework AppKit -framework SwiftUI -framework ScreenCaptureKit -framework ApplicationServices \
    -framework AVFoundation -o $OUT/AIWMac-$arch
done
lipo -create $OUT/AIWMac-arm64 $OUT/AIWMac-x86_64 -output $APP/Contents/MacOS/AIWMac
cp Info.plist $APP/Contents/Info.plist
printf 'APPL????' > $APP/Contents/PkgInfo
# icon: the iOS app's 1024 master -> AppIcon.icns (iconutil), when Pillow is there
ICON=../ios/Assets.xcassets/AppIcon.appiconset/AppIcon-1024.png
if [ -f "$ICON" ] && python3 -c "import PIL" 2>/dev/null; then
  mkdir -p $OUT/AppIcon.iconset
  python3 - "$ICON" $OUT/AppIcon.iconset <<'PY'
import sys; from PIL import Image
src = Image.open(sys.argv[1]).convert("RGBA"); out = sys.argv[2]
for s in (16, 32, 128, 256, 512):
    src.resize((s, s), Image.LANCZOS).save(f"{out}/icon_{s}x{s}.png")
    src.resize((s * 2, s * 2), Image.LANCZOS).save(f"{out}/icon_{s}x{s}@2x.png")
PY
  iconutil -c icns $OUT/AppIcon.iconset -o $APP/Contents/Resources/AppIcon.icns || echo "::warning::iconutil failed; no icon"
fi
# v4.0.64: an ad-hoc signature's designated requirement is its cdhash, which changes with every build, so macOS asked
# for 辅助功能 / 屏幕录制 again after each overwrite. An explicit requirement on the bundle id keeps the grants across
# updates (granted once with a build signed this way).
codesign --force --deep --sign - --entitlements entitlements.plist \
  -r='designated => identifier "com.hackjown.aiworkstation.mac"' $APP
codesign -d -r- $APP 2>&1 | grep -q 'identifier "com.hackjown.aiworkstation.mac"' || { echo "::error::designated requirement missing"; exit 1; }
codesign -dv $APP 2>&1 | head -5
( cd $OUT && ditto -c -k --keepParent aiw.app ../AIW-mac.zip )
ls -l AIW-mac.zip

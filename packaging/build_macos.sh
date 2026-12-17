#!/usr/bin/env bash
# =============================================================================
# APMLogViewer —— macOS .app / .dmg / .zip 构建脚本（在 macOS 上运行）
#
#   PY=~/apmlog-venv/bin/python bash packaging/build_macos.sh
#
# 产物：
#   release/APMLogViewer-<版本>-macos-<arch>.dmg (+ .sha256)
#   release/APMLogViewer-<版本>-macos-<arch>.zip (+ .sha256)
# =============================================================================
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PY="${PY:-$HOME/apmlog-venv/bin/python}"
[ -x "$PY" ] || PY=python3
ARCH="$(uname -m)"

VER="$("$PY" - <<'PYEOF'
import pathlib, re
src = pathlib.Path("apmlog/__init__.py").read_text(encoding="utf-8")
print(re.search(r'__version__\s*=\s*"([^"]+)"', src).group(1))
PYEOF
)"
echo "[macos] 版本 $VER · 架构 $ARCH"

# 1. 生成 .icns 图标（用 macOS 原生 sips + iconutil，零额外依赖）
PNG="$ROOT/packaging/apmlogviewer.png"
ICNS="$ROOT/packaging/icon.icns"
if [ -f "$PNG" ] && command -v sips >/dev/null 2>&1 && command -v iconutil >/dev/null 2>&1; then
    ICONSET="$(mktemp -d /tmp/apmlog.XXXXXX).iconset"
    mkdir -p "$ICONSET"
    for sz in 16 32 64 128 256 512; do
        sips -z "$sz" "$sz" "$PNG" --out "$ICONSET/icon_${sz}x${sz}.png" >/dev/null
    done
    sips -z 32 32   "$PNG" --out "$ICONSET/icon_16x16@2x.png" >/dev/null
    sips -z 64 64   "$PNG" --out "$ICONSET/icon_32x32@2x.png" >/dev/null
    sips -z 256 256 "$PNG" --out "$ICONSET/icon_128x128@2x.png" >/dev/null
    sips -z 512 512 "$PNG" --out "$ICONSET/icon_256x256@2x.png" >/dev/null
    sips -z 512 512 "$PNG" --out "$ICONSET/icon_512x512@2x.png" >/dev/null
    iconutil -c icns "$ICONSET" -o "$ICNS"
    rm -rf "$ICONSET"
    echo "[macos] 已生成图标: $ICNS"
fi

# 2. PyInstaller 构建 .app
if [ "${1:-}" != "--skip-build" ]; then
    echo "[macos] PyInstaller 构建（.app）…"
    "$PY" -m PyInstaller --noconfirm --clean \
        --distpath "$ROOT/dist-macos" \
        --workpath "$ROOT/build/pyi-macos" \
        "$ROOT/packaging/apmlogviewer-macos.spec"
fi

APP="$ROOT/dist-macos/APMLogViewer.app"
BIN="$APP/Contents/MacOS/APMLogViewer"
[ -x "$BIN" ] || { echo "[macos] 缺少构建产物: $BIN" >&2; exit 1; }

# 3. 打包前 CLI 冒烟校验
"$BIN" cli --help | head -n 12

# 4. 生成 .zip（用 ditto 保留 macOS .app 符号链接与元数据）
mkdir -p "$ROOT/release"
ZIP="$ROOT/release/APMLogViewer-${VER}-macos-${ARCH}.zip"
rm -f "$ZIP"
ditto -c -k --sequesterRsrc --keepParent "$APP" "$ZIP"
(cd "$ROOT/release" && shasum -a 256 "$(basename "$ZIP")" | tee "$(basename "$ZIP").sha256")

# 5. 生成 .dmg 安装镜像（含 /Applications 拖放快捷方式）
STAGE="$(mktemp -d /tmp/apmlog-dmg.XXXXXX)"
trap 'rm -rf "$STAGE"' EXIT
ditto "$APP" "$STAGE/APMLogViewer.app"
ln -s /Applications "$STAGE/Applications"

DMG="$ROOT/release/APMLogViewer-${VER}-macos-${ARCH}.dmg"
rm -f "$DMG"
hdiutil create -volname "APMLogViewer ${VER}" \
    -srcfolder "$STAGE" \
    -ov -format UDZO \
    "$DMG"
(cd "$ROOT/release" && shasum -a 256 "$(basename "$DMG")" | tee "$(basename "$DMG").sha256")

ls -lh "$ZIP" "$DMG"
echo "[macos] 打包完成"

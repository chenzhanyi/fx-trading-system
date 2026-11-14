#!/bin/bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd -P)"
APP="$ROOT/.cache/apps/外匯系統管理.app"
CONTENTS="$APP/Contents"
mkdir -p "$CONTENTS/MacOS"
swiftc -O "$ROOT/apps/SystemManager/Main.swift" "$ROOT/apps/SystemManager/SystemManagerCLI.swift" "$ROOT/apps/SystemManager/ServiceHost.swift" -o "$CONTENTS/MacOS/SystemManager" -framework AppKit -framework Foundation
python3 - "$ROOT" "$CONTENTS/Info.plist" <<'PY'
import plistlib, sys
root, path = sys.argv[1:]
info = {
    "CFBundleExecutable": "SystemManager",
    "CFBundleIdentifier": "local.fxmanager",
    "CFBundleName": "外匯系統管理",
    "CFBundlePackageType": "APPL",
    "CFBundleShortVersionString": "1.0",
    "CFBundleVersion": "1",
    "LSUIElement": True,
    "NSHighResolutionCapable": True,
    "NSLocalNetworkUsageDescription": "連接已登記的 Windows 工作站，接收行情並委派回測。",
    "FXProjectRoot": root,
}
with open(path, "wb") as f:
    plistlib.dump(info, f, fmt=plistlib.FMT_XML, sort_keys=False)
PY
codesign --force --deep --sign - "$APP"
echo "$APP"

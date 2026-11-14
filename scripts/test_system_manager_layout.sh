#!/bin/bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd -P)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
swiftc -DUI_LAYOUT_TEST "$ROOT/apps/SystemManager/Main.swift" "$ROOT/apps/SystemManager/SystemManagerCLI.swift" "$ROOT/apps/SystemManager/ServiceHost.swift" "$ROOT/apps/SystemManager/LayoutHarness.swift" -o "$TMP/layout-harness" -framework AppKit -framework Foundation
"$TMP/layout-harness"

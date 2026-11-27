#!/bin/bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd -P)"
TMP="$(mktemp -d)"
EVIDENCE="$ROOT/.cache/acceptance/manager-display"
mkdir -p "$EVIDENCE"
rm -f "$EVIDENCE/manager-minimum.png" "$EVIDENCE/manager-1440.png" "$EVIDENCE/native-menu.png"
trap 'rm -rf "$TMP"' EXIT
swiftc -module-cache-path "$TMP/module-cache" -DUI_LAYOUT_TEST "$ROOT/apps/SystemManager/Main.swift" "$ROOT/apps/SystemManager/SystemManagerCLI.swift" "$ROOT/apps/SystemManager/ServiceHost.swift" "$ROOT/apps/SystemManager/LayoutHarness.swift" -o "$TMP/layout-harness" -framework AppKit -framework Foundation
if [[ -f "$EVIDENCE/current-check.json" && -z ${FX_MANAGER_FIXTURE+x} && -z ${FX_MANAGER_PRODUCTION_FIXTURE+x} ]]; then
  export FX_MANAGER_PRODUCTION_FIXTURE="$EVIDENCE/current-check.json"
fi
FX_LAYOUT_SCREENSHOT="$EVIDENCE/manager-minimum.png" FX_MENU_SCREENSHOT="$EVIDENCE/native-menu.png" "$TMP/layout-harness" 740
FX_MANAGER_FIXTURE="$ROOT/apps/SystemManager/fixtures/external-overview.json" "$TMP/layout-harness" 740
FX_LAYOUT_SCREENSHOT="$EVIDENCE/manager-1440.png" "$TMP/layout-harness" 1440
if [[ -s "$EVIDENCE/manager-minimum.png" && -s "$EVIDENCE/manager-1440.png" && -s "$EVIDENCE/native-menu.png" ]]; then
  MIN_W="$(sips -g pixelWidth "$EVIDENCE/manager-minimum.png" | awk 'NR == 2 {print $2}')"
  WIDE_W="$(sips -g pixelWidth "$EVIDENCE/manager-1440.png" | awk 'NR == 2 {print $2}')"
  MENU_W="$(sips -g pixelWidth "$EVIDENCE/native-menu.png" | awk 'NR == 2 {print $2}')"
  (( MIN_W <= 1540 && WIDE_W <= 2940 && MENU_W <= 960 )) || { echo "Unexpected screenshot bounds: min=$MIN_W wide=$WIDE_W menu=$MENU_W" >&2; exit 1; }
else
  echo "Screen capture unavailable; native bounds and interaction checks passed."
fi
echo "Native screenshots: $EVIDENCE"

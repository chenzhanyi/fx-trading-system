#!/usr/bin/env bash
# 開發環境專用。所有頁面請求由測試攔截，無須啟動控制台。
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONPATH="$PWD/src"
uv sync --frozen --extra dev --inexact
py=.venv/bin/python
"$py" -c 'import fx, os; print(fx.__path__); assert os.path.samefile(fx.__path__[0], "src/fx")'
if [[ -z "${M5_CHROMIUM_EXECUTABLE:-}" ]]; then
    for chrome in "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
                  "/Applications/Chromium.app/Contents/MacOS/Chromium" \
                  "$(command -v chromium || command -v google-chrome || true)"; do
        if [[ -x "$chrome" && -f "$chrome" ]]; then
            export M5_CHROMIUM_EXECUTABLE="$chrome"
            break
        fi
    done
fi
if [[ -z "${M5_CHROMIUM_EXECUTABLE:-}" ]]; then
    unset M5_CHROMIUM_EXECUTABLE
    "$py" -m playwright install chromium
elif [[ ! -x "$M5_CHROMIUM_EXECUTABLE" || ! -f "$M5_CHROMIUM_EXECUTABLE" ]]; then
    echo "請把 M5_CHROMIUM_EXECUTABLE 指向可執行的瀏覽器檔案。" >&2
    exit 2
fi
report=$(mktemp "${TMPDIR:-/tmp}/fx-browser.XXXXXXXX")
trap 'rm -f -- "$report"' EXIT
"$py" -m pytest -q -rs -p no:cacheprovider --junitxml="$report" \
    tests/test_core_hud_interactions.py::test_optional_chromium_hud_overlay_geometry_and_navigation \
    tests/test_m5_ui_geometry.py::test_optional_playwright_matrix_and_keyboard \
    tests/test_genflow_service_ui.py tests/test_screen_lifecycle_ui.py tests/test_screen_diagnose_ui.py \
    tests/test_shadow_placement.py::test_real_shadow_page_shows_load_and_rank_in_two_sizes_without_writes \
    tests/test_shadow_browser.py tests/test_auto_real_preview_ui.py tests/test_selector_ui.py tests/test_data_health_ui.py
"$py" - "$report" <<'PY'
import sys
import xml.etree.ElementTree as ET

cases = ET.parse(sys.argv[1]).findall(".//testcase")
skips = [case.get("name") for case in cases if case.find("skipped") is not None]
if not cases or skips:
    raise SystemExit("瀏覽器驗收未完整，略過項目 " + ", ".join(skips))
PY

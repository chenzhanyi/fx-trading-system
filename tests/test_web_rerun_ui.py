"""Node-backed checks for the actual rerun preview confirmation component."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).parents[1] / "src" / "fx" / "web" / "static"
NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_rerun_preview_requires_confirmation_binds_fingerprint_and_token(tmp_path):
    from test_console import DOM_SHIM

    script = DOM_SHIM + r"""
const listeners = new Map();
El_.prototype.addEventListener = function (type, fn) {
  const m = listeners.get(this) || {}; m[type] = fn; listeners.set(this, m);
};
const oldCreate = document.createElement;
document.createElement = (tag) => {
  const el = oldCreate(tag), classes = new Set();
  el.disabled = false; el.checked = false;
  el.classList = { add(c) { classes.add(c); }, toggle() {}, contains(c) { return classes.has(c); } };
  return el;
};
Node_.prototype.querySelector = function (selector) {
  const matches = (n) => selector === "input" ? n.tagName === "input" : selector === "button" ? n.tagName === "button" :
    selector === ".confirm-differences input" ? n.tagName === "input" && n.parentNode?.classList.contains("confirm-differences") : false;
  const walk = (n) => { for (const c of n.childNodes || []) { if (matches(c)) return c; const found = walk(c); if (found) return found; } return null; };
  return walk(this);
};
document.querySelector = (selector) => selector === 'meta[name="fx-token"]' ? { getAttribute: () => "csrf-test-token" } : null;
const calls = [];
globalThis.fetch = async (path, opts) => { calls.push({ path, opts }); return { ok: true, status: 202, json: async () => ({ id: "abc12345" }) }; };
""" + (STATIC / "js" / "common.js").read_text(encoding="utf-8") + (STATIC / "js" / "run.js").read_text(encoding="utf-8") + r"""
(async () => {
  const box = FX.h("div");
  const submitted = [];
  const request = { base_run: "source-run", strategy: "s", tf: "H1" };
  const preview = FX.renderRerunPreview(box, { fingerprint: "bound-fingerprint", source: {}, rows: [
    { field: "warmup", label: "預熱", status: "unknown", known: false, original: null, proposed: 3 },
    { field: "spread_floor_enabled", label: "點差下限", status: "changed", known: true, original: true, proposed: false, policy: "平台政策會關閉" },
  ] }, request, async (body) => { submitted.push(body); await FX.post("/api/jobs", body); });
  const button = box.querySelector("button"), checkbox = box.querySelector(".confirm-differences input");
  if (!button || !checkbox) throw new Error("preview controls not rendered");
  if (!button.disabled) throw new Error("changed preview should start disabled");
  listeners.get(button).click();
  if (calls.length) throw new Error("job posted before confirmation");
  checkbox.checked = true;
  listeners.get(checkbox).change({ target: checkbox });
  if (button.disabled) throw new Error("confirmation did not enable submit");
  listeners.get(button).click();
  if (calls.length !== 1) throw new Error("confirmed preview did not submit exactly once");
  if (submitted[0].preview_fingerprint !== "bound-fingerprint" || submitted[0].base_run !== "source-run") throw new Error("preview binding missing");
  if (calls[0].opts.headers["X-FX-Token"] !== "csrf-test-token") throw new Error("POST omitted FX token");
  const staleBox = FX.h("div"), staleCalls = [];
  const stale = FX.renderRerunPreview(staleBox, { fingerprint: "stale", rows: [{ status: "changed" }] }, request, (body) => staleCalls.push(body));
  stale.invalidate();
  if (staleBox.childNodes.length) throw new Error("stale preview remained visible after invalidation");
  const audit = FX.rerunAuditView({ base_run: "source-run", source: {}, rows: [
    { field: "strategy_freeze", label: "策略實作版本", status: "changed", original: "old", proposed: "new" },
  ] });
  const auditText = (n) => n.nodeType === 3 ? n.data : (n.childNodes || []).map(auditText).join(" ");
  const recorded = auditText(audit);
  if (!recorded.includes("採用條件") || !recorded.includes("有差異") || !recorded.includes("查看來源回測")) throw new Error("persisted rerun audit is not inspectable");
  console.log(JSON.stringify({ posts: calls.length, fingerprint: submitted[0].preview_fingerprint, token: calls[0].opts.headers["X-FX-Token"], stalePosts: staleCalls.length, audit: recorded }));
})();
"""
    js = tmp_path / "rerun_preview.js"
    js.write_text(script, encoding="utf-8")
    result = subprocess.run([NODE, str(js)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout.strip().splitlines()[-1])
    assert output["posts"] == 1
    assert output["fingerprint"] == "bound-fingerprint"
    assert output["token"] == "csrf-test-token"
    assert output["stalePosts"] == 0
    assert "採用條件" in output["audit"] and "有差異" in output["audit"] and "查看來源回測" in output["audit"]

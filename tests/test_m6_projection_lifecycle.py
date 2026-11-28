"""Refresh regressions for shared status projections and ordinary shadow details."""

from m6_dom import run_dom


def test_projection_retains_details_and_reformats_time_without_a_read():
    run_dom("common.js", code=r'''
const stamp = "2026-11-27T08:30:00Z";
let requests = 0, fail = "", count = 9;
FX.get = async () => {
  requests++;
  if (fail === "endpoint") throw new Error("離線");
  return { panels: { gen: fail === "panel" ? { error: { message: "離線" } } : {
    as_of: stamp, cards: Array.from({ length: count }, (_, i) => ({ id: `g${i}`, as_of: stamp, state: "normal" })),
  } } };
};
const destroy = FX.mountProjection(main, "gen", "生成作業狀態", "#/gen");
await flush();
const detail = main.querySelector("details[data-projection-key]");
const summary = detail.querySelector("summary");
detail.open = true;
summary.focus();
const time = main.querySelector("time[data-fx-time]");
const format = FX.fmtTime;
FX.fmtTime = (value, mode) => `${format(value, mode)} ${FX.tzLabel()}`;
FX.setTz("utc");
assert.match(text(time), /UTC$/);
assert.equal(requests, 1);
assert.equal(document.activeElement, summary);

count++;
await advance(15000);
assert.equal(main.querySelector("details"), detail);
assert.equal(detail.querySelector("summary"), summary);
assert.equal(document.activeElement, summary);
assert.equal(detail.open, true);
assert.match(text(summary), /其餘 2 項/);
const lastOk = format(Date.now() / 1000, "sec");

fail = "panel";
await advance(15000);
assert.match(text(main.querySelector('[role="status"]')), /生成作業狀態讀取失敗，以下為保留內容/);
assert.ok(text(main).includes(lastOk));
assert.equal(main.querySelector("details"), detail);
assert.equal(detail.open, true);
assert.equal(document.activeElement, summary);

fail = "endpoint";
await advance(15000);
assert.ok([...main.querySelectorAll('[role="status"]')].some((node) => text(node).includes(lastOk)));
assert.equal(main.querySelector("details"), detail);
fail = "";
await advance(15000);
assert.doesNotMatch(text(main), /以下為保留內容/);
assert.equal(FX.tz, "utc");
destroy();
await advance(15000);
assert.equal(requests, 5);
''')


def test_shadow_auto_details_survive_polls_and_read_errors():
    run_dom("common.js", "shadow.js", code=r'''
let fail = "", skipped = 1;
FX.setTitle = () => {};
FX.get = async (path) => {
  if (path === fail) throw new Error("離線");
  if (path === "/api/shadow") return [];
  if (path === "/api/shadow/_auto") return {
    total: { count: 0, cap: 1 }, skipped: Array.from({ length: skipped }, (_, i) => ({ strategy: `s${i}` })),
  };
  if (path === "/api/projection/shadow") return { panels: {} };
  return null;
};
const view = FX.views.shadow(main);
await flush();
const detail = main.querySelector('details[data-refresh-key="shadow-auto-skipped"]');
const summary = detail.querySelector("summary");
detail.open = true;
summary.focus();
skipped++;
await advance(5000);
assert.equal(main.querySelector("details"), detail);
assert.equal(detail.open, true);
assert.equal(document.activeElement, summary);
assert.match(text(summary), /未加入 · 2/);

for (fail of ["/api/shadow/_auto", "/api/shadow"]) {
  await advance(5000);
  assert.equal(main.querySelector("details"), detail);
  assert.equal(detail.open, true);
  assert.equal(document.activeElement, summary);
  assert.match(text(main), /以下為保留內容（最後成功載入 /);
}
fail = "";
detail.open = false;
await advance(5000);
assert.equal(main.querySelector("details"), detail);
assert.equal(detail.open, false);
assert.doesNotMatch(text(main), /以下為保留內容/);
view.destroy();
''')

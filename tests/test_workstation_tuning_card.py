"""工作站卡片標「調優中」時，要看得到調優的進行數／上限、哪個策略哪一批、做到第幾組。"""
from m6_dom import run_dom

from fx.web.screen_jobs import TUNING_SLOTS, with_tuning


def _summary():
    return {"running": 2, "queued": 1, "active": [
        {"id": "aaa111", "strategy": "yt_x_i01", "version": 2, "status": "running", "worker": None,
         "cases_done": 7, "cases_total": 27, "message": ""},
        {"id": "bbb222", "strategy": "doc_y_i01", "version": 3, "status": "running", "worker": "windows-office",
         "cases_done": 9, "cases_total": 27, "message": ""},
        {"id": "ccc333", "strategy": "yt_z_i02", "version": 1, "status": "queued", "worker": "windows-office",
         "cases_done": 0, "cases_total": 12, "message": "等待資源"},
    ]}


def test_with_tuning_groups_batches_by_station():
    workers = [{"id": "auto"}, {"id": "local"}, {"id": "windows-office"}, {"id": "windows-mt4"}]
    rows = {w["id"]: w for w in with_tuning(workers, _summary())}
    assert "tuning" not in rows["auto"]
    assert rows["local"]["tuning"] == {"active": 1, "slots": TUNING_SLOTS, "queued": 0, "batches": [
        {"id": "aaa111", "code": "yt_x_i01", "version": 2, "state": "running", "done": 7, "total": 27, "message": None}]}
    office = rows["windows-office"]["tuning"]
    assert (office["active"], office["queued"]) == (1, 1)
    assert [b["id"] for b in office["batches"]] == ["bbb222", "ccc333"]
    assert rows["windows-mt4"]["tuning"] == {"active": 0, "slots": TUNING_SLOTS, "queued": 0, "batches": []}


def test_with_tuning_tolerates_empty_summary():
    rows = with_tuning([{"id": "local"}], None)
    assert rows[0]["tuning"]["batches"] == []


def test_tuning_card_shows_count_batch_and_progress():
    run_dom("common.js", "screen.js", code=r'''
FX.setTitle = () => {};
FX.mountProjection = () => () => {};
const tune = (id, code, version, state, done, total, message) => ({ id, code, version, state, done, total, message });
const mac = { id: "local", label: "本機", state: "busy", occupancy: "optimize", active_screens: 0,
  screen_slots: 2, free_slots: 0, available: false,
  tuning: { active: 1, slots: 1, queued: 0, batches: [tune("aaa111", "yt_x_i01", 2, "running", 7, 27, null)] } };
const office = { id: "windows-office", label: "DESKTOP-RF65F5L", state: "busy", occupancy: "optimize",
  active_screens: 0, screen_slots: 2, free_slots: 0, available: false,
  tuning: { active: 1, slots: 1, queued: 1, batches: [tune("bbb222", "doc_y_i01", 3, "running", 9, 27, null),
    tune("ccc333", "yt_z_i02", 1, "queued", 0, 12, "等待資源")] } };
const idle = { id: "windows-mt4", label: "DESKTOP-8J261U1", state: "ready", active_screens: 0,
  screen_slots: 2, free_slots: 2, available: true, tuning: { active: 0, slots: 1, queued: 0, batches: [] } };
FX.get = async (path) => {
  if (path === "/api/screen/jobs") return { jobs: [], strategies: [], summary: {}, workers: [mac, office, idle] };
  if (path === "/api/screen/cache") return { jobs: [], symbols: [] };
  if (path === "/api/screen") return { strategies: [] };
  throw new Error("Unexpected GET " + path);
};
const view = FX.views.screenList(main, new URLSearchParams("view=tasks"));
await flush();
const card = (label) => findText(main.querySelector(".screen-worker-slots"), "strong", label).closest("li");
assert.match(text(card("本機")), /調優中/);
assert.match(text(card("本機")), /篩選 0\/2 · 可再接 0 項/);
assert.match(text(card("本機")), /調優 1\/1/);
assert.match(text(card("本機")), /yt_x_i01 v2 · 第 7\/27 組/);
assert.match(text(card("本機")), /調優進行中，這台暫不接新的篩選/);
assert.deepEqual(card("本機").querySelectorAll("a").map((a) => a.getAttribute("href")), ["#/screen/yt_x_i01"]);
assert.match(text(card("DESKTOP-RF65F5L")), /調優 1\/1 · 排隊 1 批/);
assert.match(text(card("DESKTOP-RF65F5L")), /doc_y_i01 v3 · 第 9\/27 組/);
assert.match(text(card("DESKTOP-RF65F5L")), /yt_z_i02 v1 · 第 0\/12 組 · 排隊中 · 等待資源/);
assert.doesNotMatch(text(card("DESKTOP-8J261U1")), /調優|undefined/);
assert.match(text(card("DESKTOP-8J261U1")), /篩選 0\/2 · 可再接 2 項/);
view.destroy();
''')


def test_paused_batch_is_listed_but_not_counted_as_queued():
    summary = {"active": [{"id": "ddd444", "strategy": "yt_p_i01", "version": 2, "status": "paused",
                           "worker": "windows-mt4", "cases_done": 3, "cases_total": 27, "message": ""}]}
    tuning = with_tuning([{"id": "windows-mt4"}], summary)[0]["tuning"]
    assert (tuning["active"], tuning["queued"]) == (0, 0)
    assert [b["state"] for b in tuning["batches"]] == ["paused"]

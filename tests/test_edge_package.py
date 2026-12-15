"""E3 策略包共用核心：manifest 校驗、簽名、控制單、工作站核驗、生效時刻、交接差異、目標單閘門。"""
import copy
import json

import pandas as pd
import pytest

from fx.backtest import Close, Open, PlaceOrder
from fx.edge import ed25519
from fx.edge.package import (PackageError, build_control, build_manifest, canonical, check_against_local,
                             encode_manifest, entry_state, package_sha256, plan_transition, sign_control,
                             sign_manifest, validate_control, validate_entry_state, validate_manifest,
                             verify_control, verify_signed)
from fx.edge.package_gate import derive_gated, gate_book
from fx.edge.package_time import effective_at, effective_at_iso
from fx.live.target_book import derive_native, encode_book, intent_sha256, validate

from test_live_target_book import U, book_for, cfg, run_to

DEPS = "d" * 64
WS = "windows-office"
KEYS = ed25519.generate_keypair()


def entry(pipeline="p-eur", strategy="yt_alpha", version=1, magic=20270001, **over):
    e = {"strategy_id": f"{strategy}:v{version}", "strategy": strategy, "version": version, "pipeline": pipeline,
         "code_sha256": "b" * 64, "sheet_sha256": "c" * 64, "symbol": "EURUSD", "timeframe": "M15",
         "magic": magic, "sizing": "risk", "base_lots": 0.01, "max_lots": None, "priority": 100,
         "max_drawdown_pct": None, "mode": "paper",
         "eligibility": {"frozen": True, "passed": True, "shadow": True, "symbol": True}, "special": None}
    e.update(over)
    return e


def retiring(pipeline, strategy, magic, since, version=1):
    return {"strategy_id": f"{strategy}:v{version}", "pipeline": pipeline, "magic": magic, "since_version": since}


APPROVAL = {"kind": "review", "by": "user", "at": "2026-12-14T08:00:00+00:00", "note": None}
SPECIAL = {"kind": "special", "by": "user", "at": "2026-12-14T08:00:00+00:00", "note": "E3 演練"}
RISK = {"per_trade_risk_pct": 1.0, "max_open_risk_pct": 4.0, "breaker": {"daily_loss_pct": 1.5}}


def manifest(entries=None, *, version=1, prev=0, retiring_=(), approval=APPROVAL, **over):
    m = {"schema": "fx.strategy_package", "v": 1, "workstation": WS, "account": "real03", "version": version,
         "prev_version": prev, "engine_deps_sha256": DEPS, "created_at": "2026-12-14T08:00:00+00:00",
         "created_by": "總台", "approval": approval, "risk": RISK,
         "entries": [entry()] if entries is None else entries, "retiring": list(retiring_)}
    m.update(over)
    return copy.deepcopy(m)                      # 校驗測試會就地改，別改到共用的常數


# ── manifest 校驗 ──────────────────────────────────────
def test_good_manifest_validates_and_builder_matches():
    m = manifest()
    assert validate_manifest(m) is m
    built = build_manifest(workstation=WS, account="real03", version=1, prev_version=0, engine_deps_sha256=DEPS,
                           approval=APPROVAL, risk=RISK, entries=[entry()], created_at=m["created_at"])
    assert built == m


def _set(path, value):
    def mutate(m):
        obj = m
        for k in path[:-1]:
            obj = obj[k]
        if value is KeyError:
            del obj[path[-1]]
        else:
            obj[path[-1]] = value
    return mutate


@pytest.mark.parametrize("mutate,needle", [
    (_set(["extra"], 1), "不明欄位"),
    (_set(["schema"], "x"), "schema"),
    (_set(["v"], True), "schema"),
    (_set(["workstation"], "bad id!"), "workstation"),
    (_set(["account"], "Real03"), "account"),
    (_set(["version"], 0), "version"),
    (_set(["prev_version"], 1), "prev_version 必須小於"),
    (_set(["prev_version"], -1), "prev_version"),
    (_set(["engine_deps_sha256"], "D" * 64), "engine_deps_sha256"),
    (_set(["created_at"], "2026-12-14T08:00:00"), "created_at"),
    (_set(["created_at"], "2026-12-14T16:00:00+08:00"), "created_at"),
    (_set(["created_by"], " "), "created_by"),
    (_set(["approval", "kind"], "auto"), "approval.kind"),
    (_set(["approval", "extra"], 1), "approval 有不明欄位"),
    (_set(["risk"], {}), "risk"),
    (_set(["risk", "x"], float("nan")), "risk.x"),
    (_set(["risk", "x"], "1"), "risk.x"),
    (_set(["entries"], {}), "entries 必須是列表"),
    (_set(["entries", 0, "mode"], "live"), "mode 只許 paper"),
    (_set(["entries", 0, "strategy_id"], "yt_alpha:v2"), "strategy_id 必須等於"),
    (_set(["entries", 0, "strategy"], "Bad"), "strategy 不合法"),
    (_set(["entries", 0, "version"], 1.0), "version 必須是正整數"),
    (_set(["entries", 0, "pipeline"], "P_EUR"), "pipeline"),
    (_set(["entries", 0, "code_sha256"], "b" * 63), "code_sha256"),
    (_set(["entries", 0, "symbol"], "eurusd"), "symbol"),
    (_set(["entries", 0, "timeframe"], "M30"), "timeframe"),
    (_set(["entries", 0, "magic"], 0), "magic"),
    (_set(["entries", 0, "magic"], 2 ** 31), "magic"),
    (_set(["entries", 0, "magic"], True), "magic"),
    (_set(["entries", 0, "sizing"], "kelly"), "sizing"),
    (_set(["entries", 0, "base_lots"], 0.2), "base_lots"),
    (_set(["entries", 0, "max_lots"], 0), "max_lots"),
    (_set(["entries", 0, "priority"], 10001), "priority"),
    (_set(["entries", 0, "max_drawdown_pct"], 101), "max_drawdown_pct"),
    (_set(["entries", 0, "eligibility", "passed"], 1), "eligibility"),
    (_set(["entries", 0, "eligibility", "extra"], True), "eligibility 有不明欄位"),
    (_set(["entries", 0, "special"], ""), "special"),
    (_set(["entries", 0, "unknown"], 1), "不明欄位"),
    (_set(["entries", 0, "special"], KeyError), "缺欄位"),
])
def test_manifest_rejections(mutate, needle):
    m = manifest()
    mutate(m)
    with pytest.raises(PackageError) as exc:
        validate_manifest(m)
    assert any(needle in r for r in exc.value.reasons), exc.value.reasons


def test_failed_eligibility_requires_special_and_special_approval():
    e = entry(eligibility={"frozen": True, "passed": False, "shadow": True, "symbol": True})
    with pytest.raises(PackageError, match="special 必填"):
        validate_manifest(manifest([e], approval=SPECIAL))
    e["special"] = "E3 演練：未正式通過篩選"
    with pytest.raises(PackageError, match="approval.kind 必須是 special"):
        validate_manifest(manifest([e]))
    validate_manifest(manifest([e], approval=SPECIAL))
    with pytest.raises(PackageError, match="note 寫特批理由"):
        validate_manifest(manifest([e], approval={**SPECIAL, "note": "  "}))


FIVE = {"frozen": True, "passed": True, "shadow": True, "symbol": True, "holdout": True}


def test_eligibility_accepts_exactly_the_five_keys_or_the_legacy_four():
    from fx.edge.package import ELIGIBILITY_KEYS, LEGACY_ELIGIBILITY_KEYS
    assert ELIGIBILITY_KEYS == ("frozen", "passed", "shadow", "symbol", "holdout")
    assert set(LEGACY_ELIGIBILITY_KEYS) == set(ELIGIBILITY_KEYS) - {"holdout"}
    validate_manifest(manifest([entry(eligibility=dict(FIVE))]))                  # 新：五條
    validate_manifest(manifest([entry()]))                                        # 舊：四條照樣過
    mixed = manifest([entry("p-a", "yt_a", magic=1), entry("p-b", "yt_b", magic=2, eligibility=dict(FIVE))])
    validate_manifest(mixed)                                                      # 演練包沿用舊條目＋新條目
    for bad in ({k: v for k, v in FIVE.items() if k != "symbol"},                 # 缺一條（有 holdout）
                {"frozen": True, "passed": True, "shadow": True},                 # 舊四條缺一
                {**FIVE, "extra": True}):
        with pytest.raises(PackageError, match="eligibility"):
            validate_manifest(manifest([entry(eligibility=bad)]))


def test_second_round_not_passed_requires_special():
    e = entry(eligibility={**FIVE, "holdout": False})
    with pytest.raises(PackageError, match=r"special 必填：資格 \['holdout'\]"):
        validate_manifest(manifest([e], approval=SPECIAL))
    e["special"] = "第二輪未完成，特批"
    with pytest.raises(PackageError, match="approval.kind 必須是 special"):
        validate_manifest(manifest([e]))
    validate_manifest(manifest([e], approval=SPECIAL))


def test_four_key_package_signed_before_the_change_still_verifies_and_hands_over():
    old = manifest([entry()])
    data, sig = encode_manifest(old), sign_manifest(KEYS[0], old)
    assert verify_signed(KEYS[1], data, sig) == old
    new = manifest([entry(eligibility=dict(FIVE))], version=2, prev=1)
    plan = plan_transition(old, new, strict=True)
    back = plan_transition(new, old, strict=False)                                # 退回舊包的方向
    assert plan and back is not None


def test_magic_pipeline_and_strategy_uniqueness():
    a, b = entry("p-a", "yt_a", magic=1), entry("p-b", "yt_b", magic=1)
    with pytest.raises(PackageError, match="magic 1 與 entries"):
        validate_manifest(manifest([a, b]))
    b = entry("p-a", "yt_b", magic=2)
    with pytest.raises(PackageError, match="pipeline p-a"):
        validate_manifest(manifest([a, b]))
    b = entry("p-b", "yt_a", magic=2)
    with pytest.raises(PackageError, match="strategy_id yt_a:v1"):
        validate_manifest(manifest([a, b]))
    r = retiring("p-old", "yt_old", 1, 2)
    with pytest.raises(PackageError, match="magic 1"):
        validate_manifest(manifest([a], version=2, prev=1, retiring_=[r]))
    with pytest.raises(PackageError, match="保留的 magic"):
        validate_manifest(manifest([a]), reserved_magics=(1,))


def test_retiring_rules():
    r = retiring("p-old", "yt_old", 9, 2)
    validate_manifest(manifest(version=2, prev=1, retiring_=[r]))
    with pytest.raises(PackageError, match="首包"):
        validate_manifest(manifest(version=2, prev=0, retiring_=[r]))
    with pytest.raises(PackageError, match="since_version"):
        validate_manifest(manifest(version=2, prev=1, retiring_=[{**r, "since_version": 3}]))
    with pytest.raises(PackageError, match="strategy_id"):
        validate_manifest(manifest(version=2, prev=1, retiring_=[{**r, "strategy_id": "yt_old"}]))
    with pytest.raises(PackageError, match="不明欄位"):
        validate_manifest(manifest(version=2, prev=1, retiring_=[{**r, "x": 1}]))


# ── 規範編碼與簽名 ─────────────────────────────────────
def test_canonical_is_sorted_compact_utf8_and_rejects_nan():
    assert canonical({"b": 1, "a": "總台"}) == '{"a":"總台","b":1}'.encode("utf-8")
    with pytest.raises(ValueError):
        canonical({"x": float("inf")})
    m = manifest()
    assert package_sha256(m) == package_sha256(encode_manifest(m))


def test_sign_and_verify_roundtrip_and_tamper():
    sk, pk = KEYS
    m = manifest()
    data, sig = encode_manifest(m), sign_manifest(sk, m)
    assert verify_signed(pk, data, sig) == m
    for i in (0, len(data) // 2, len(data) - 1):
        bad = bytearray(data)
        bad[i] ^= 0x01
        with pytest.raises(PackageError):
            verify_signed(pk, bytes(bad), sig)
    with pytest.raises(PackageError, match="簽名不符"):
        verify_signed(ed25519.generate_keypair()[1], data, sig)
    with pytest.raises(PackageError, match="簽名不符"):
        verify_signed(pk, data, sig[:-1] + bytes([sig[-1] ^ 1]))


def test_verify_rejects_signed_but_invalid_or_non_canonical():
    sk, pk = KEYS
    bad = manifest()
    bad["entries"][0]["mode"] = "live"
    raw = canonical(bad)
    with pytest.raises(PackageError, match="mode 只許 paper"):
        verify_signed(pk, raw, ed25519.sign(sk, raw))            # 簽名對，但內容不合格
    pretty = json.dumps(manifest(), ensure_ascii=False, indent=1).encode("utf-8")
    with pytest.raises(PackageError, match="規範編碼"):
        verify_signed(pk, pretty, ed25519.sign(sk, pretty))
    dup = b'{"v":1,"v":1}'
    with pytest.raises(PackageError, match="重複的鍵"):
        verify_signed(pk, dup, ed25519.sign(sk, dup))
    with pytest.raises(PackageError):
        sign_manifest(sk, bad)                                    # 不合格的包不簽


# ── 控制單 ─────────────────────────────────────────────
def test_control_roundtrip_and_rejections():
    sk, pk = KEYS
    c = build_control(workstation=WS, from_version=4, to_version=3, issued_at="2026-12-14T09:00:00+00:00")
    assert c == {"schema": "fx.package_control", "v": 1, "workstation": WS, "action": "rollback",
                 "from": 4, "to": 3, "issued_at": "2026-12-14T09:00:00+00:00"}
    raw, sig = canonical(c), sign_control(sk, c)
    assert verify_control(pk, raw, sig) == c
    bad = raw.replace(b'"to":3', b'"to":2')
    with pytest.raises(PackageError, match="簽名不符"):
        verify_control(pk, bad, sig)
    for mutate, needle in [({"to": 4}, "to 必須小於"), ({"action": "delete"}, "action"), ({"from": 0}, "正整數"),
                           ({"issued_at": "yesterday"}, "issued_at"), ({"x": 1}, "不明欄位"),
                           ({"schema": "fx.strategy_package"}, "schema")]:
        with pytest.raises(PackageError) as exc:
            validate_control({**c, **mutate})
        assert any(needle in r for r in exc.value.reasons)


# ── 工作站核驗 ─────────────────────────────────────────
def pcfg(e):
    return {"id": e["pipeline"], "strategy": e["strategy"], "version": e["version"],
            "code_sha256": e["code_sha256"], "sheet_sha256": e["sheet_sha256"], "symbol": e["symbol"],
            "timeframe": e["timeframe"], "deps_sha256": DEPS}


def local(m, **over):
    kw = dict(local_deps_sha256=DEPS, active_version=0, workstation_id=WS,
              pipeline_configs={e["pipeline"]: pcfg(e) for e in m["entries"]})
    kw.update(over)
    return check_against_local(m, **kw)


def test_check_against_local_passes_and_each_rejection():
    m = manifest()
    assert local(m) == []
    assert any("工作站" in r for r in local(m, workstation_id="home"))
    assert any("engine_deps_sha256" in r for r in local(m, local_deps_sha256="e" * 64))
    assert any("prev_version" in r for r in local(m, active_version=1, active_manifest=manifest()))
    assert any("不存在" in r for r in local(m, pipeline_configs={}))
    for key, value in [("strategy", "yt_beta"), ("version", 2), ("code_sha256", "e" * 64), ("sheet_sha256", "e" * 64),
                       ("symbol", "XAUUSD"), ("timeframe", "H4")]:
        cfgs = {"p-eur": {**pcfg(m["entries"][0]), key: value}}
        assert any(key in r for r in local(m, pipeline_configs=cfgs)), key
    cfgs = {"p-eur": {**pcfg(m["entries"][0]), "deps_sha256": "e" * 64}}
    assert any("帳本引擎指紋" in r for r in local(m, pipeline_configs=cfgs))
    bad = copy.deepcopy(m)
    bad["entries"][0]["mode"] = "live"
    assert any("paper" in r for r in local(bad))
    assert any("保留" in r for r in local(m, reserved_magics=(20270001,)))
    assert any("已收過" in r for r in local(m, seen_versions=(1,)))


def test_check_against_local_transition_and_retiring_pipelines():
    v1 = manifest([entry("p-a", "yt_a", magic=1), entry("p-b", "yt_b", magic=2)])
    v2 = manifest([entry("p-a", "yt_a", magic=1)], version=2, prev=1, retiring_=[retiring("p-b", "yt_b", 2, 2)])
    cfgs = {e["pipeline"]: pcfg(e) for e in v1["entries"]}
    assert local(v2, active_version=1, active_manifest=v1, pipeline_configs=cfgs, seen_versions=(1,)) == []
    assert any("缺目前生效的包" in r for r in local(v2, active_version=1, pipeline_configs=cfgs))
    no_ret = manifest([entry("p-a", "yt_a", magic=1)], version=2, prev=1)
    assert any("retiring 裡" in r for r in local(no_ret, active_version=1, active_manifest=v1, pipeline_configs=cfgs))
    only_a = {"p-a": cfgs["p-a"]}
    assert any("retiring[0] 的管道 p-b 在本機不存在" in r
               for r in local(v2, active_version=1, active_manifest=v1, pipeline_configs=only_a))


# ── 交接差異 ───────────────────────────────────────────
def test_plan_transition_first_add_keep_remove():
    a, b, c = entry("p-a", "yt_a", magic=1), entry("p-b", "yt_b", magic=2), entry("p-c", "yt_c", magic=3)
    v1 = manifest([a, b])
    assert plan_transition(None, v1) == {"kept": [], "added": ["p-a", "p-b"], "removed": [], "retiring": [],
                                         "revived": [], "retiring_dropped": []}
    v2 = manifest([a, b, c], version=2, prev=1)
    assert plan_transition(v1, v2)["added"] == ["p-c"] and plan_transition(v1, v2)["kept"] == ["p-a", "p-b"]
    r = retiring("p-b", "yt_b", 2, 3)
    v3 = manifest([a, c], version=3, prev=2, retiring_=[r])
    plan = plan_transition(v2, v3)
    assert plan["removed"] == ["p-b"] and plan["kept"] == ["p-a", "p-c"] and plan["retiring"] == [r]
    # v4：p-b 仍退役中、p-a 移除；換一組加 p-d
    d = entry("p-d", "yt_d", magic=4)
    ra = retiring("p-a", "yt_a", 1, 4)
    v4 = manifest([c, d], version=4, prev=3, retiring_=[ra, r])
    plan = plan_transition(v3, v4)
    assert plan["removed"] == ["p-a"] and plan["added"] == ["p-d"] and [x["pipeline"] for x in plan["retiring"]] == [
        "p-a", "p-b"]
    # v5：p-b 退役完畢（不再列出）、p-a 又回來
    v5 = manifest([a, c, d], version=5, prev=4)
    plan = plan_transition(v4, v5)
    assert plan["revived"] == ["p-a"] and "p-a" in plan["added"] and plan["retiring_dropped"] == ["p-b"]


def test_plan_transition_strict_failures():
    a, b = entry("p-a", "yt_a", magic=1), entry("p-b", "yt_b", magic=2)
    v1 = manifest([a, b])
    with pytest.raises(PackageError, match="沒有列在新包的 retiring"):
        plan_transition(v1, manifest([a], version=2, prev=1))
    with pytest.raises(PackageError, match="strategy_id 或 magic"):
        plan_transition(v1, manifest([a], version=2, prev=1, retiring_=[retiring("p-b", "yt_b", 9, 2)]))
    with pytest.raises(PackageError, match="改了 strategy_id 或 magic"):
        plan_transition(v1, manifest([a, entry("p-b", "yt_b", magic=7)], version=2, prev=1))
    with pytest.raises(PackageError, match="既不是條目也不在退役中"):
        plan_transition(v1, manifest([a, b], version=2, prev=1, retiring_=[retiring("p-x", "yt_x", 5, 2)]))


def test_plan_transition_rollback_synthesizes_retiring():
    a, b = entry("p-a", "yt_a", magic=1), entry("p-b", "yt_b", magic=2)
    v3, v4 = manifest([a], version=3, prev=2), manifest([a, b], version=4, prev=3)
    with pytest.raises(PackageError):
        plan_transition(v4, v3)
    plan = plan_transition(v4, v3, strict=False)                    # 退回：v4 → v3
    assert plan["removed"] == ["p-b"] and plan["kept"] == ["p-a"]
    assert plan["retiring"] == [{"strategy_id": "yt_b:v1", "pipeline": "p-b", "magic": 2, "since_version": 4}]


# ── 生效時刻 ───────────────────────────────────────────
XAU = {"week_open": "Sun 18:00", "week_close": "Fri 17:00", "daily_break": ["17:00", "18:00"]}


@pytest.mark.parametrize("staged,tf,expect", [
    ("2026-12-14T10:07:00+00:00", "M1", "2026-12-14T10:08:00+00:00"),
    ("2026-12-14T10:07:00+00:00", "M15", "2026-12-14T10:15:00+00:00"),
    ("2026-12-14T10:15:00+00:00", "M15", "2026-12-14T10:30:00+00:00"),    # 剛好在收盤 ⟹ 再下一根
    ("2026-12-14T10:07:30+00:00", "H1", "2026-12-14T11:00:00+00:00"),
    ("2026-12-14T10:07:00+00:00", "H4", "2026-12-14T14:00:00+00:00"),    # 冬令：H4 邊界 22/2/6/10/14/18 UTC
    ("2026-07-15T12:00:00+00:00", "H4", "2026-07-15T13:00:00+00:00"),    # 夏令：21/1/5/9/13/17 UTC
    ("2026-12-14T10:07:00+00:00", "D1", "2026-12-14T22:00:00+00:00"),    # 冬令日界 = 紐約 17:00 = 22:00 UTC
    ("2026-07-15T12:00:00+00:00", "D1", "2026-07-15T21:00:00+00:00"),    # 夏令 21:00 UTC
    ("2026-12-18T21:50:00+00:00", "M15", "2026-12-18T22:00:00+00:00"),   # 週五收市前最後一根
    ("2026-12-18T23:00:00+00:00", "M15", "2026-12-20T22:15:00+00:00"),   # 週末 ⟹ 週日開市後第一根
    ("2026-12-19T12:00:00+00:00", "H1", "2026-12-20T23:00:00+00:00"),
    ("2026-12-19T12:00:00+00:00", "H4", "2026-12-21T02:00:00+00:00"),
    ("2026-12-19T12:00:00+00:00", "D1", "2026-12-21T22:00:00+00:00"),    # 週日開市的交易日收在週一 17:00 紐約
])
def test_effective_at_default_session(staged, tf, expect):
    assert effective_at_iso(staged, tf) == expect
    assert effective_at(staged, tf) == pd.Timestamp(expect).to_pydatetime()


def test_effective_at_uses_symbol_session_and_rejects_naive():
    # XAU 日內休市 17:00–18:00 紐約：休市中不會有 M15，H4 首根在週日 18:00 開市後收在 21:00 紐約
    assert effective_at_iso("2026-12-15T22:05:00+00:00", "M15", XAU) == "2026-12-15T23:15:00+00:00"
    assert effective_at_iso("2026-12-18T23:00:00+00:00", "H4", XAU) == "2026-12-21T02:00:00+00:00"
    assert effective_at_iso("2026-12-20T22:30:00+00:00", "M15", XAU) == "2026-12-20T23:15:00+00:00"
    with pytest.raises(ValueError):
        effective_at("2026-12-14T10:00:00", "M15")
    with pytest.raises(ValueError):
        effective_at("2026-12-14T10:00:00+00:00", "M30")


# ── 目標單閘門 ─────────────────────────────────────────
def gate(plan, n, state, **kw):
    c, snap, as_of = run_to(plan, n, **kw)
    book = derive_native(snap, c, seq=1, as_of_bar=as_of, valid_until=as_of + pd.Timedelta(minutes=1),
                         recorded_at=as_of)
    return book, gate_book(book, state, snapshot=snap)


def iso(s):
    return U(s).isoformat()


def test_gate_active_drops_positions_decided_before_effective():
    plan = {U("10:03"): Open("long", stop=1.0950, target=1.1100)}
    book, out = gate(plan, 6, entry_state("active", iso("10:04")))
    assert book["positions"][0]["leg_id"] == "t1"
    g = out["book"]
    assert g["positions"] == [] and out["dropped"] == [{"leg_id": "t1", "reason": "生效前的決策"}]
    assert g["intent_sha256"] == intent_sha256(g) != book["intent_sha256"]
    validate(g)
    encode_book(g)
    assert out["effective"] is True and out["done"] is False
    # 生效時刻剛好是決策時刻 ⟹ 認（≥）
    book, out = gate(plan, 6, entry_state("active", iso("10:03")))
    assert out["book"] == book and out["dropped"] == []


def test_gate_active_keeps_new_entering_leg_and_new_order():
    plan = {U("10:05"): Open("short", stop=1.1050)}
    book, out = gate(plan, 5, entry_state("active", iso("10:05")))
    assert out["book"]["positions"][0]["state"] == "entering" and out["book"] == book
    plan = {U("10:05"): PlaceOrder("stop", "long", price=1.1200, stop=1.0950)}
    book, out = gate(plan, 5, entry_state("active", iso("10:04")))
    assert out["book"]["pending"][0]["order_ref"] is None and out["book"] == book
    book, out = gate(plan, 7, entry_state("active", iso("10:04")))          # 掛單已生效（order_ref=1）
    assert out["book"]["pending"][0]["order_ref"] == 1 and out["book"] == book


def test_gate_active_never_follows_order_placed_before_effective_even_after_fill():
    from test_bt_fills import m1
    plan = {U("10:03"): PlaceOrder("stop", "long", price=1.1010, stop=1.0950, target=1.1100, expire_bars=20)}
    data = m1({8: (1.1000, 1.1020, 1.1000, 1.1015)}, n=30)
    state = entry_state("active", iso("10:05"))
    _, resting = gate(plan, 6, state, data=data)
    assert resting["book"]["pending"] == [] and resting["dropped"][0]["reason"] == "生效前的掛單"
    book, filled = gate(plan, 10, state, data=data)
    assert book["positions"][0]["entry_time"] >= iso("10:05")                # 成交在生效後……
    assert filled["book"]["positions"] == []                                  # ……但決策在生效前，不跟


def test_gate_kept_entry_is_pass_through():
    plan = {U("10:03"): Open("long", stop=1.0950), U("10:07"): Close("x"), U("10:09"): Open("short", stop=1.1050)}
    for n in (3, 5, 8, 10):
        book, out = gate(plan, n, entry_state("active", iso("10:00")))
        assert out["book"] == book and out["dropped"] == []


def test_gate_retiring_keeps_old_positions_until_exit_then_done():
    plan = {U("10:03"): Open("long", stop=1.0950), U("10:07"): Close("x"), U("10:09"): Open("short", stop=1.1050)}
    state = entry_state("retiring", iso("10:00"), retire_at=iso("10:05"))
    book, out = gate(plan, 4, state)                       # 退役尚未生效：照 active
    assert out["effective"] is False and out["book"] == book and not out["done"]
    book, out = gate(plan, 6, state)                       # 生效前已持有 ⟹ 照影子管到出場
    assert out["book"] == book and out["book"]["positions"][0]["leg_id"] == "t1" and not out["done"]
    book, out = gate(plan, 7, state)                       # 平倉指令待成交 ⟹ 目標已空
    assert out["book"]["positions"] == [] and out["done"] is True
    book, out = gate(plan, 9, state)                       # 退役後的新開倉指令（entering）不認
    assert book["positions"][0]["state"] == "entering" and out["book"]["positions"] == [] and out["done"]
    book, out = gate(plan, 11, state)                      # 成交後也不認
    assert book["positions"][0]["leg_id"] == "t2" and out["book"]["positions"] == [] and out["done"]
    assert out["dropped"] == [{"leg_id": "t2", "reason": "退役後的新倉"}]
    validate(out["book"])
    assert out["book"]["intent_sha256"] == intent_sha256(out["book"])


def test_gate_retiring_drops_all_orders():
    plan = {U("10:03"): PlaceOrder("stop", "long", price=1.1200, stop=1.0950)}
    state = entry_state("retiring", iso("10:00"), retire_at=iso("10:04"))
    book, out = gate(plan, 6, state)
    assert book["pending"] and out["book"]["pending"] == [] and out["done"] is True
    assert out["dropped"] == [{"leg_id": "t1", "reason": "退役中不掛單"}]


def test_gate_retiring_ignores_positions_never_followed():
    plan = {U("10:03"): Open("long", stop=1.0950)}
    state = entry_state("retiring", iso("10:04"), retire_at=iso("10:06"))
    _, out = gate(plan, 7, state)
    assert out["book"]["positions"] == [] and out["done"] is True


def test_gate_invalid_book_passes_unchanged_and_snapshot_must_match():
    c, snap, as_of = run_to({U("10:03"): Open("long", stop=1.0950)}, 5)
    kw = dict(seq=1, as_of_bar=as_of, valid_until=as_of + pd.Timedelta(minutes=1), recorded_at=as_of)
    broken = {**snap, "order": {"order_id": 1}}
    bad = derive_native(broken, c, **kw)
    assert bad["status"] == "invalid"
    out = gate_book(bad, entry_state("retiring", iso("10:00"), iso("10:01")), snapshot=broken)
    assert out["book"] == bad and out["done"] is False
    book = derive_native(snap, c, **kw)
    with pytest.raises(PackageError, match="已平倉筆數"):
        gate_book(book, entry_state("active", iso("10:00")), snapshot={**snap, "n_closed": 3})
    with pytest.raises(PackageError, match="找不到對應部位"):
        gate_book(book, entry_state("active", iso("10:00")), snapshot={**snap, "position": None})


def test_derive_gated_matches_derive_then_gate_and_json_snapshot():
    from fx.shadow.journal import encode
    c, snap, as_of = run_to({U("10:03"): Open("long", stop=1.0950)}, 6)
    kw = dict(seq=2, as_of_bar=as_of, valid_until=as_of + pd.Timedelta(minutes=1), recorded_at=as_of)
    state = entry_state("active", iso("10:04"))
    one = derive_gated(snap, c, state, **kw)
    two = derive_gated(json.loads(encode(snap)), c, state, **kw)
    assert one == two == gate_book(derive_native(snap, c, **kw), state, snapshot=snap)


@pytest.mark.parametrize("state,needle", [
    ({"role": "active", "active_since": "2026-12-14T10:00:00+00:00", "retire_at": "2026-12-14T11:00:00+00:00"},
     "retire_at 必須為 null"),
    ({"role": "retiring", "active_since": "2026-12-14T10:00:00+00:00", "retire_at": None}, "retire_at"),
    ({"role": "retiring", "active_since": "2026-12-14T10:00:00+00:00", "retire_at": "2026-12-14T09:00:00+00:00"},
     "不可早於"),
    ({"role": "added", "active_since": "2026-12-14T10:00:00+00:00", "retire_at": None}, "role"),
    ({"role": "active", "active_since": "2026-12-14 10:00", "retire_at": None}, "active_since"),
    ({"role": "active", "active_since": "2026-12-14T10:00:00+00:00"}, "缺欄位"),
])
def test_entry_state_rejections(state, needle):
    with pytest.raises(PackageError) as exc:
        validate_entry_state(state)
    assert any(needle in r for r in exc.value.reasons)


def test_gate_retiring_fill_exactly_at_retire_time_is_a_new_position():
    plan = {U("10:03"): Open("long", stop=1.0950)}
    book, out = gate(plan, 5, entry_state("retiring", iso("10:00"), retire_at=iso("10:03")))
    assert book["positions"][0]["entry_time"] == iso("10:03")
    assert out["book"]["positions"] == [] and out["done"] is True
    _, out = gate(plan, 5, entry_state("retiring", iso("10:00"), retire_at=iso("10:04")))
    assert out["book"]["positions"][0]["leg_id"] == "t1" and out["done"] is False

"""策略包 manifest v1 與控制單：格式、嚴格校驗、規範編碼、簽名、工作站核驗、交接差異。

設計：docs/工作站自治執行設計草案-2026-12-13.md §12（E3）。總台（Mac）打包、核准、簽名；工作站的包管理器
核驗、生效、交接。兩邊共用這一份，所以本模組**只用標準庫**（工作站 Windows 也能 import，不碰 fcntl、pandas）。

需要 pandas 的兩樣放在旁邊：
- ``package_time.effective_at``：生效時刻（判定周期的下一根 K 線收盤，K 線邊界與 fx.data.resample 同一口徑）；
- ``package_gate.gate_book``：把交接規則套到 target_book.derive_native 推導出的目標持倉單上。

公開 API（失敗一律拋 ``PackageError``，``reasons`` 列出全部中文原因）：
- ``validate_manifest(obj, *, reserved_magics=()) -> obj``：manifest v1 嚴格校驗（不明欄位拒收、型別、值域、
  mode 只許 paper／exec、資格與特批、magic／pipeline 不重複、strategy_id = 代號:v版本）；
- ``build_manifest(...) -> dict``：組一份 manifest 並校驗；
- ``canonical(obj) -> bytes``：規範 JSON（鍵排序、緊湊、ensure_ascii=False、UTF-8、allow_nan=False）；
- ``package_sha256(manifest | bytes) -> str``；
- ``sign_manifest(secret, manifest) -> sig``／``verify_signed(public, manifest_bytes, sig) -> manifest``；
- ``build_control``／``validate_control``／``sign_control``／``verify_control``：退回控制單；
- ``build_arm_control``（真倉開啟／撤銷）、``build_drill_control``（E4 驗收演練目標，只許 drill- 演練條目）；
- ``is_drill(pipeline)``：演練條目（drill- 管道；沒有影子帳本，工作站核驗不比對帳本 config）；
- ``check_against_local(manifest, ...) -> list[str]``：工作站核驗（空列表 = 通過）；
- ``plan_transition(old, new, *, strict=True) -> dict``：兩版之間的保留／新增／移除／退役差異；
- ``validate_entry_state`` / ``entry_state``：交給 ``package_gate.gate_book`` 的每條狀態。

條目的識別：一律用 ``pipeline``（工作站影子管道 id）。一條管道的帳本 config 固定了策略代號與版本，所以
pipeline 唯一決定 strategy_id；同一策略換管道 = 舊管道退役 + 新管道新增。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timedelta, timezone

from . import ed25519

SCHEMA = "fx.strategy_package"
CONTROL_SCHEMA = "fx.package_control"
VERSION = 1
MODES = ("paper", "exec")              # paper：只走紙上帳；exec（E4）：送到工作站當下登入的帳戶（真倉另有工作站閘門）
SIZINGS = ("risk", "fixed")
APPROVAL_KINDS = ("review", "special")
CONTROL_ACTIONS = ("rollback",)
ARM_ACTIONS = ("arm_real", "disarm_real")   # E4 真倉閘門：開啟／撤銷某個真倉帳號的送單（簽名控制單，帶帳號）
# E4 驗收演練（§13.3 P5 重跑）：管道代號以 drill- 開頭的條目是「演練條目」——沒有影子帳本，目標單只來自
# 總台簽名的 drill_book 控制單（包管理器照包內 strategy_id 組成目標單寫進 live_targets，網關照常按包的路由與
# 風控送單）。演練條目必須：代號 drill_…、mode exec、sizing fixed、base_lots 與 max_lots ≤ DRILL_MAX_LOTS、特批理由。
DRILL_PREFIX = "drill-"
DRILL_ACTIONS = ("drill_book",)
DRILL_MAX_LOTS = 0.02
DRILL_MAX_LEGS = 4
DRILL_VALID_S = (60, 7200)
DRILL_CODE_RE = re.compile(r"drill_[a-z0-9_]{1,42}")
LOGIN_MAX = 2 ** 31 - 1
TIMEFRAMES = ("M1", "M5", "M15", "H1", "H4", "D1")   # 有 K 線邊界規則（fx.data.resample + M1）的周期
ELIGIBILITY_KEYS = ("frozen", "passed", "shadow", "symbol", "holdout")   # 資格五條（與掛載頁同一套）；新草稿一律寫五條
# 2026-12-16 前簽發的包只有四條（沒有 holdout＝第二輪保留段驗證）。舊包照樣驗得過、退得回去：
# 一條條目的 eligibility 鍵集必須**正好**是五條或舊四條之一（不許缺一半、不許多出不明鍵）。
LEGACY_ELIGIBILITY_KEYS = ("frozen", "passed", "shadow", "symbol")
ELIGIBILITY_KEYSETS = (frozenset(ELIGIBILITY_KEYS), frozenset(LEGACY_ELIGIBILITY_KEYS))
MAGIC_MAX = 2 ** 31 - 1                # 與 fx.live.routing.MAGIC_RE_MAX 相同（不 import：live 端帶 pandas）

TOP_KEYS = frozenset({"schema", "v", "workstation", "account", "version", "prev_version", "engine_deps_sha256",
                      "created_at", "created_by", "approval", "risk", "entries", "retiring"})
APPROVAL_KEYS = frozenset({"kind", "by", "at", "note"})
ENTRY_KEYS = frozenset({"strategy_id", "strategy", "version", "pipeline", "code_sha256", "sheet_sha256", "symbol",
                        "timeframe", "magic", "sizing", "base_lots", "max_lots", "priority", "max_drawdown_pct",
                        "mode", "eligibility", "special"})
ENTRY_LIMIT_KEYS = frozenset({"account_binding", "entry_cap"})
RETIRING_KEYS = frozenset({"strategy_id", "pipeline", "magic", "since_version"})
CONTROL_KEYS = frozenset({"schema", "v", "workstation", "action", "from", "to", "issued_at"})
ARM_CONTROL_KEYS = frozenset({"schema", "v", "workstation", "action", "login", "issued_at"})
DRILL_CONTROL_KEYS = frozenset({"schema", "v", "workstation", "action", "pipeline", "issued_at", "valid_s",
                                "positions", "pending"})
# 工作站核驗：條目與管道帳本 config 必須逐項一致的欄位（條目鍵 → config 鍵）。
CONFIG_MATCH = (("strategy", "strategy"), ("version", "version"), ("code_sha256", "code_sha256"),
                ("sheet_sha256", "sheet_sha256"), ("symbol", "symbol"), ("timeframe", "timeframe"))

HEX64 = re.compile(r"[0-9a-f]{64}")
WORKSTATION_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}")    # 與 fx.shadow.hosts 相同
ACCOUNT_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,79}")            # 與 fx.live.mounts 相同
STRATEGY_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")                # 與 target_book.NATIVE_STRATEGY_ID 的代號部分相同
PIPELINE_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")            # 與 fx.shadow.runner.ID_RE 相同
SYMBOL_RE = re.compile(r"[A-Z0-9._]{3,20}")                      # 與 target_book 相同
TEXT_MAX = 2000


class PackageError(ValueError):
    """策略包或控制單不合格、驗簽失敗、交接不成立。``reasons`` 列出每一處（中文）。"""

    def __init__(self, reasons):
        self.reasons = [reasons] if isinstance(reasons, str) else list(reasons)
        super().__init__("策略包不合格：" + "；".join(self.reasons))


# ── 編碼 ───────────────────────────────────────────────
def canonical(obj) -> bytes:
    """規範 JSON 位元組：鍵排序、緊湊分隔、不轉義非 ASCII、UTF-8、拒 NaN/Inf。簽名就簽這串位元組。"""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def package_sha256(manifest) -> str:
    """manifest（dict 或其規範位元組）的 sha256 十六進位。"""
    data = manifest if isinstance(manifest, (bytes, bytearray)) else canonical(manifest)
    return hashlib.sha256(bytes(data)).hexdigest()


def _no_dup_pairs(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"重複的鍵 {k!r}")
        out[k] = v
    return out


def _parse_canonical(data: bytes, what: str):
    """解析並要求位元組正是規範編碼（拒重複鍵、拒非規範寫法）。"""
    try:
        obj = json.loads(bytes(data).decode("utf-8"), object_pairs_hook=_no_dup_pairs,
                         parse_constant=lambda c: (_ for _ in ()).throw(ValueError(f"不允許 {c}")))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PackageError(f"{what}不是合法的 UTF-8 JSON：{exc}") from None
    try:
        again = canonical(obj)
    except (TypeError, ValueError) as exc:
        raise PackageError(f"{what}無法規範編碼：{exc}") from None
    if again != bytes(data):
        raise PackageError(f"{what}不是規範編碼（鍵排序、緊湊、UTF-8）")
    return obj


# ── 小工具 ─────────────────────────────────────────────
def utc_now_iso() -> str:
    """目前 UTC 時刻的 ISO 字串（秒，+00:00），給 created_at／issued_at／approval.at 用。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_utc(value) -> datetime | None:
    """UTC ISO 字串 → 帶時區的 datetime；不是字串、不帶時區或偏移不為 0 ⟹ None。"""
    if not isinstance(value, str):
        return None
    try:
        t = datetime.fromisoformat(value)
    except ValueError:
        return None
    if t.tzinfo is None or t.utcoffset() != timedelta(0):
        return None
    return t


def is_drill(pipeline) -> bool:
    """演練條目（管道代號以 drill- 開頭）：沒有影子帳本，目標單只來自簽名的 drill_book 控制單。"""
    return isinstance(pipeline, str) and pipeline.startswith(DRILL_PREFIX)


def _is_int(v, lo=None, hi=None) -> bool:
    return (isinstance(v, int) and not isinstance(v, bool)
            and (lo is None or v >= lo) and (hi is None or v <= hi))


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _in_range(v, lo, hi) -> bool:
    """lo < v ≤ hi。"""
    return _is_num(v) and lo < v <= hi


def _text(v, *, allow_empty=False) -> bool:
    return isinstance(v, str) and len(v) <= TEXT_MAX and (allow_empty or bool(v.strip()))


def _keys(obj, expected, where, problems) -> bool:
    if not isinstance(obj, dict):
        problems.append(f"{where} 必須是物件")
        return False
    missing, extra = expected - obj.keys(), obj.keys() - expected
    if missing:
        problems.append(f"{where} 缺欄位 {sorted(missing)}")
    if extra:
        problems.append(f"{where} 有不明欄位 {sorted(extra)}")
    return not missing and not extra


def _check_risk(risk, where, problems, depth=0):
    """settings.live_gateway.risk 的數值：鍵是字串，值是有限數或（一層巢狀的）同類物件。

    語義校驗（範圍、單筆 ≤ 總額）在網關啟動時由 fx.live.risk_gate.parse_risk 做；這裡只保證可規範編碼、
    沒有混進非數值。"""
    if not isinstance(risk, dict) or (depth == 0 and not risk):
        problems.append(f"{where} 必須是非空物件")
        return
    for k, v in risk.items():
        if not isinstance(k, str) or not k:
            problems.append(f"{where} 的鍵必須是非空字串")
        elif isinstance(v, dict):
            if depth >= 1:
                problems.append(f"{where}.{k} 巢狀太深")
            else:
                _check_risk(v, f"{where}.{k}", problems, depth + 1)
        elif not _is_num(v):
            problems.append(f"{where}.{k} 必須是有限數")


# ── manifest 校驗 ─────────────────────────────────────
def _check_entry(e, where, problems) -> bool:
    # Keep the v1 mandatory keys exact. Older executors reject either extension
    # as an extra key before staging, even if the signature is valid.
    extras = ENTRY_LIMIT_KEYS.intersection(e) if isinstance(e, dict) else set()
    if not _keys(e, ENTRY_KEYS | extras, where, problems):
        return False
    ok = True

    def bad(msg):
        nonlocal ok
        ok = False
        problems.append(f"{where}.{msg}")

    if not isinstance(e["strategy"], str) or not STRATEGY_RE.fullmatch(e["strategy"]):
        bad("strategy 不合法（小寫字母開頭，只含小寫、數字、底線，≤48 字）")
    if not _is_int(e["version"], 1):
        bad("version 必須是正整數")
    if isinstance(e["strategy"], str) and _is_int(e["version"], 1):
        if e["strategy_id"] != f"{e['strategy']}:v{e['version']}":
            bad(f"strategy_id 必須等於 {e['strategy']}:v{e['version']}")
    elif not isinstance(e["strategy_id"], str):
        bad("strategy_id 必須是字串")
    if not isinstance(e["pipeline"], str) or not PIPELINE_RE.fullmatch(e["pipeline"]):
        bad("pipeline 不合法")
    for k in ("code_sha256", "sheet_sha256"):
        if not isinstance(e[k], str) or not HEX64.fullmatch(e[k]):
            bad(f"{k} 必須是 sha256（64 位小寫十六進位）")
    if not isinstance(e["symbol"], str) or not SYMBOL_RE.fullmatch(e["symbol"]):
        bad("symbol 不合法")
    if e["timeframe"] not in TIMEFRAMES:
        bad(f"timeframe 只能是 {'/'.join(TIMEFRAMES)}")
    if not _is_int(e["magic"], 1, MAGIC_MAX):
        bad(f"magic 必須是 1–{MAGIC_MAX} 的整數")
    if e["sizing"] not in SIZINGS:
        bad("sizing 只能是 risk/fixed")
    if not _in_range(e["base_lots"], 0, 0.1):
        bad("base_lots 必須在 (0, 0.1]")
    if e["max_lots"] is not None and not _in_range(e["max_lots"], 0, 100):
        bad("max_lots 必須在 (0, 100] 或 null")
    if "account_binding" in e:
        binding = e["account_binding"]
        if not _keys(binding, {"server", "logins"}, f"{where}.account_binding", problems):
            ok = False
        else:
            server, logins = binding["server"], binding["logins"]
            if not _text(server) or server != server.strip() or not server.isprintable():
                bad("account_binding.server 必須是完整伺服器名稱")
            if (not isinstance(logins, list) or not logins
                    or not all(_is_int(n, 1, LOGIN_MAX) for n in logins) or len(set(logins)) != len(logins)):
                bad("account_binding.logins 須為不重複的有效帳號清單")
    if "entry_cap" in e:
        cap = e["entry_cap"]
        if not _keys(cap, {"max_lots", "max_risk_pct"}, f"{where}.entry_cap", problems):
            ok = False
        else:
            for key in ("max_lots", "max_risk_pct"):
                value = cap[key]
                if type(value) not in (int, float) or not 0 < value <= 100:
                    bad(f"entry_cap.{key} 必須在 (0, 100]")
    if not _is_int(e["priority"], 0, 10000):
        bad("priority 必須是 0–10000 的整數")
    if e["max_drawdown_pct"] is not None and not _in_range(e["max_drawdown_pct"], 0, 100):
        bad("max_drawdown_pct 必須在 (0, 100] 或 null")
    if e["mode"] not in MODES:
        bad("mode 只許 paper／exec")
    el = e["eligibility"]
    keyset = frozenset(el) if isinstance(el, dict) and frozenset(el) in ELIGIBILITY_KEYSETS \
        else frozenset(ELIGIBILITY_KEYS)
    if _keys(el, keyset, f"{where}.eligibility", problems):
        order = [k for k in ELIGIBILITY_KEYS if k in keyset]
        if not all(isinstance(el[k], bool) for k in order):
            bad("eligibility 每一條都必須是 true/false")
        elif not all(el.values()) and not _text(e["special"]):
            failed = [k for k in order if not el[k]]
            bad(f"special 必填：資格 {failed} 不過，必須特批並寫理由")
    else:
        ok = False
    if e["special"] is not None and not _text(e["special"]):
        bad(f"special 必須是非空字串（≤{TEXT_MAX} 字）或 null")
    if is_drill(e["pipeline"]):
        if not isinstance(e["strategy"], str) or not DRILL_CODE_RE.fullmatch(e["strategy"]):
            bad("演練條目（drill- 管道）的 strategy 必須是 drill_ 開頭的代號")
        if e["mode"] != "exec" or e["sizing"] != "fixed":
            bad("演練條目只許 mode exec、sizing fixed")
        if not _in_range(e["base_lots"], 0, DRILL_MAX_LOTS) or e["max_lots"] is None \
                or not _in_range(e["max_lots"], 0, DRILL_MAX_LOTS):
            bad(f"演練條目的 base_lots 與 max_lots 必須在 (0, {DRILL_MAX_LOTS}]")
        if not _text(e["special"]):
            bad("演練條目必須特批並寫理由（special）")
    elif isinstance(e["strategy"], str) and e["strategy"].startswith("drill_"):
        bad("drill_ 開頭的代號只許用在演練條目（drill- 管道）")
    return ok


def _check_retiring(r, where, problems, version) -> bool:
    if not _keys(r, RETIRING_KEYS, where, problems):
        return False
    n = len(problems)
    sid = r["strategy_id"]
    m = re.fullmatch(r"([a-z][a-z0-9_]{0,47}):v([1-9][0-9]*)", sid) if isinstance(sid, str) else None
    if m is None:
        problems.append(f"{where}.strategy_id 不合法（代號:v版本）")
    if not isinstance(r["pipeline"], str) or not PIPELINE_RE.fullmatch(r["pipeline"]):
        problems.append(f"{where}.pipeline 不合法")
    if not _is_int(r["magic"], 1, MAGIC_MAX):
        problems.append(f"{where}.magic 必須是 1–{MAGIC_MAX} 的整數")
    if not _is_int(r["since_version"], 1) or (_is_int(version, 1) and r["since_version"] > version):
        problems.append(f"{where}.since_version 必須是 1 到本包版本之間的整數")
    return len(problems) == n


def validate_manifest(obj, *, reserved_magics=()) -> dict:
    """manifest v1 嚴格校驗；合格回傳原物件，不合拋 PackageError（列出全部原因）。

    reserved_magics：不得被策略使用的 magic（例如路由登記表 probe.magics）。
    """
    problems: list[str] = []
    if not _keys(obj, TOP_KEYS, "策略包", problems):
        raise PackageError(problems)
    if obj["schema"] != SCHEMA or not _is_int(obj["v"]) or obj["v"] != VERSION:
        problems.append(f"schema 必須是 {SCHEMA} v{VERSION}")
    if not isinstance(obj["workstation"], str) or not WORKSTATION_RE.fullmatch(obj["workstation"]):
        problems.append("workstation 不合法")
    if not isinstance(obj["account"], str) or not ACCOUNT_RE.fullmatch(obj["account"]):
        problems.append("account 不合法")
    version, prev = obj["version"], obj["prev_version"]
    if not _is_int(version, 1):
        problems.append("version 必須是正整數")
    if not _is_int(prev, 0):
        problems.append("prev_version 必須是非負整數（首包為 0）")
    elif _is_int(version, 1) and prev >= version:
        problems.append("prev_version 必須小於 version")
    if not isinstance(obj["engine_deps_sha256"], str) or not HEX64.fullmatch(obj["engine_deps_sha256"]):
        problems.append("engine_deps_sha256 必須是 sha256")
    if parse_utc(obj["created_at"]) is None:
        problems.append("created_at 必須是 UTC ISO 時刻（+00:00）")
    if not _text(obj["created_by"]):
        problems.append("created_by 必須是非空字串")
    ap = obj["approval"]
    special_approval = False
    if _keys(ap, APPROVAL_KEYS, "approval", problems):
        if ap["kind"] not in APPROVAL_KINDS:
            problems.append("approval.kind 只能是 review/special")
        special_approval = ap["kind"] == "special"
        if not _text(ap["by"]):
            problems.append("approval.by 必須是非空字串")
        if parse_utc(ap["at"]) is None:
            problems.append("approval.at 必須是 UTC ISO 時刻（+00:00）")
        if special_approval and not _text(ap["note"]):
            problems.append("approval.kind=special 必須在 note 寫特批理由")
        elif ap["note"] is not None and not _text(ap["note"], allow_empty=True):
            problems.append(f"approval.note 必須是字串（≤{TEXT_MAX} 字）或 null")
    _check_risk(obj["risk"], "risk", problems)

    entries, retiring = obj["entries"], obj["retiring"]
    good_entries, good_retiring = [], []
    if not isinstance(entries, list):
        problems.append("entries 必須是列表")
    else:
        for i, e in enumerate(entries):
            if _check_entry(e, f"entries[{i}]", problems):
                good_entries.append((f"entries[{i}]", e))
    if not isinstance(retiring, list):
        problems.append("retiring 必須是列表")
    else:
        if _is_int(prev, 0) and prev == 0 and retiring:
            problems.append("首包（prev_version=0）不可有退役條目")
        for i, r in enumerate(retiring):
            if _check_retiring(r, f"retiring[{i}]", problems, version):
                good_retiring.append((f"retiring[{i}]", r))

    if any(not all(e["eligibility"].values()) or e["special"] is not None for _, e in good_entries) \
            and isinstance(ap, dict) and ap.get("kind") == "review":
        problems.append("有條目資格不過或帶特批理由，approval.kind 必須是 special")
    reserved = set(reserved_magics)
    seen_magic, seen_pipe, seen_sid = {}, {}, {}
    for where, item in good_entries + good_retiring:
        mg, pipe = item["magic"], item["pipeline"]
        if mg in reserved:
            problems.append(f"{where}.magic {mg} 與保留的 magic（探測用）重複")
        if mg in seen_magic:
            problems.append(f"{where}.magic {mg} 與 {seen_magic[mg]} 重複")
        else:
            seen_magic[mg] = where
        if pipe in seen_pipe:
            problems.append(f"{where}.pipeline {pipe} 與 {seen_pipe[pipe]} 重複")
        else:
            seen_pipe[pipe] = where
        if where.startswith("entries"):
            sid = item["strategy_id"]
            if sid in seen_sid:
                problems.append(f"{where}.strategy_id {sid} 與 {seen_sid[sid]} 重複")
            else:
                seen_sid[sid] = where
    if not problems:
        try:
            canonical(obj)
        except (TypeError, ValueError) as exc:
            problems.append(f"無法規範編碼：{exc}")
    if problems:
        raise PackageError(problems)
    return obj


def build_manifest(*, workstation: str, account: str, version: int, prev_version: int, engine_deps_sha256: str,
                   approval: dict, risk: dict, entries: list, retiring: list = (), created_at: str | None = None,
                   created_by: str = "總台", reserved_magics=()) -> dict:
    """組一份 manifest v1 並校驗（created_at 省略 ⟹ 現在）。"""
    m = {"schema": SCHEMA, "v": VERSION, "workstation": workstation, "account": account, "version": version,
         "prev_version": prev_version, "engine_deps_sha256": engine_deps_sha256,
         "created_at": created_at or utc_now_iso(), "created_by": created_by, "approval": approval,
         "risk": risk, "entries": list(entries), "retiring": list(retiring)}
    return validate_manifest(m, reserved_magics=reserved_magics)


def encode_manifest(manifest: dict) -> bytes:
    """校驗後的規範位元組（寫檔、簽名、雜湊都用這串）。"""
    return canonical(validate_manifest(manifest))


# ── 簽名 ───────────────────────────────────────────────
def sign_manifest(secret: bytes, manifest: dict) -> bytes:
    """校驗後對規範位元組簽 Ed25519，回 64 位元組簽名（另存 ``<包>.sig``）。"""
    return ed25519.sign(secret, encode_manifest(manifest))


def verify_signed(public: bytes, manifest_bytes: bytes, sig_bytes: bytes, *, reserved_magics=()) -> dict:
    """先驗簽、再解析（必須是規範編碼）、再校驗；任何一步失敗拋 PackageError。回 manifest。"""
    if not isinstance(manifest_bytes, (bytes, bytearray)) or not isinstance(sig_bytes, (bytes, bytearray)):
        raise PackageError("策略包與簽名必須是位元組")
    if not ed25519.verify(public, bytes(manifest_bytes), bytes(sig_bytes)):
        raise PackageError("簽名不符（包被改過、簽名檔不對，或公鑰不是總台的）")
    obj = _parse_canonical(manifest_bytes, "策略包")
    return validate_manifest(obj, reserved_magics=reserved_magics)


# ── 控制單（退回）─────────────────────────────────────
def validate_control(obj) -> dict:
    """控制單 v1 嚴格校驗：rollback 的 from、to 為正整數且 to < from；arm_real／disarm_real 帶真倉帳號 login。"""
    problems: list[str] = []
    if isinstance(obj, dict) and obj.get("action") in ARM_ACTIONS:
        return _validate_arm(obj)
    if isinstance(obj, dict) and obj.get("action") in DRILL_ACTIONS:
        return _validate_drill(obj)
    if not _keys(obj, CONTROL_KEYS, "控制單", problems):
        raise PackageError(problems)
    if obj["schema"] != CONTROL_SCHEMA or not _is_int(obj["v"]) or obj["v"] != VERSION:
        problems.append(f"schema 必須是 {CONTROL_SCHEMA} v{VERSION}")
    if not isinstance(obj["workstation"], str) or not WORKSTATION_RE.fullmatch(obj["workstation"]):
        problems.append("workstation 不合法")
    if obj["action"] not in CONTROL_ACTIONS:
        problems.append(f"action 只能是 {'/'.join(CONTROL_ACTIONS)}")
    src, dst = obj["from"], obj["to"]
    if not _is_int(src, 1) or not _is_int(dst, 1):
        problems.append("from、to 必須是正整數")
    elif dst >= src:
        problems.append("退回的 to 必須小於 from")
    if parse_utc(obj["issued_at"]) is None:
        problems.append("issued_at 必須是 UTC ISO 時刻（+00:00）")
    if problems:
        raise PackageError(problems)
    return obj


def _validate_arm(obj) -> dict:
    problems: list[str] = []
    if not _keys(obj, ARM_CONTROL_KEYS, "真倉控制單", problems):
        raise PackageError(problems)
    if obj["schema"] != CONTROL_SCHEMA or not _is_int(obj["v"]) or obj["v"] != VERSION:
        problems.append(f"schema 必須是 {CONTROL_SCHEMA} v{VERSION}")
    if not isinstance(obj["workstation"], str) or not WORKSTATION_RE.fullmatch(obj["workstation"]):
        problems.append("workstation 不合法")
    if not _is_int(obj["login"], 1, LOGIN_MAX):
        problems.append(f"login 必須是 1–{LOGIN_MAX} 的整數（真倉帳號）")
    if parse_utc(obj["issued_at"]) is None:
        problems.append("issued_at 必須是 UTC ISO 時刻（+00:00）")
    if problems:
        raise PackageError(problems)
    return obj


def _validate_drill(obj) -> dict:
    """演練目標控制單：pipeline 必須是 drill- 管道；positions／pending 是目標單的條目（逐條的細格式由工作站
    組成目標單時按 fx.live.target_book 校驗），手數一律 null（按包內 base_lots 下單）；valid_s 是目標有效秒數。"""
    problems: list[str] = []
    if not _keys(obj, DRILL_CONTROL_KEYS, "演練控制單", problems):
        raise PackageError(problems)
    if obj["schema"] != CONTROL_SCHEMA or not _is_int(obj["v"]) or obj["v"] != VERSION:
        problems.append(f"schema 必須是 {CONTROL_SCHEMA} v{VERSION}")
    if not isinstance(obj["workstation"], str) or not WORKSTATION_RE.fullmatch(obj["workstation"]):
        problems.append("workstation 不合法")
    if not isinstance(obj["pipeline"], str) or not PIPELINE_RE.fullmatch(obj["pipeline"]) \
            or not is_drill(obj["pipeline"]):
        problems.append(f"pipeline 必須是 {DRILL_PREFIX} 開頭的演練管道")
    if parse_utc(obj["issued_at"]) is None:
        problems.append("issued_at 必須是 UTC ISO 時刻（+00:00）")
    if not _is_int(obj["valid_s"], *DRILL_VALID_S):
        problems.append(f"valid_s 必須是 {DRILL_VALID_S[0]}–{DRILL_VALID_S[1]} 的整數")
    legs = []
    for k in ("positions", "pending"):
        if not isinstance(obj[k], list):
            problems.append(f"{k} 必須是列表")
        else:
            legs += obj[k]
    if len(legs) > DRILL_MAX_LEGS:
        problems.append(f"演練目標最多 {DRILL_MAX_LEGS} 條（持倉＋掛單）")
    for i, leg in enumerate(legs):
        if not isinstance(leg, dict):
            problems.append(f"第 {i + 1} 條不是物件")
        elif leg.get("lots") is not None:
            problems.append(f"第 {i + 1} 條的 lots 必須是 null（手數按包內 base_lots）")
    if problems:
        raise PackageError(problems)
    return obj


def build_drill_control(*, workstation: str, pipeline: str, positions: list, pending: list, valid_s: int = 3600,
                        issued_at: str | None = None) -> dict:
    """演練目標控制單（E4 驗收）。工作站只接受 issued_at 比該管道上一份更晚、且不太舊的（防重放）。"""
    c = {"schema": CONTROL_SCHEMA, "v": VERSION, "workstation": workstation, "action": DRILL_ACTIONS[0],
         "pipeline": pipeline, "issued_at": issued_at or utc_now_iso(), "valid_s": valid_s,
         "positions": list(positions), "pending": list(pending)}
    return validate_control(c)


def build_arm_control(*, workstation: str, login: int, arm: bool, issued_at: str | None = None) -> dict:
    """真倉開啟（arm=True）／撤銷（arm=False）控制單。工作站只接受 issued_at 比該帳號上一份更晚的（防重放舊單）。"""
    c = {"schema": CONTROL_SCHEMA, "v": VERSION, "workstation": workstation,
         "action": "arm_real" if arm else "disarm_real", "login": login, "issued_at": issued_at or utc_now_iso()}
    return validate_control(c)


def build_control(*, workstation: str, from_version: int, to_version: int, issued_at: str | None = None,
                  action: str = "rollback") -> dict:
    c = {"schema": CONTROL_SCHEMA, "v": VERSION, "workstation": workstation, "action": action,
         "from": from_version, "to": to_version, "issued_at": issued_at or utc_now_iso()}
    return validate_control(c)


def encode_control(control: dict) -> bytes:
    return canonical(validate_control(control))


def sign_control(secret: bytes, control: dict) -> bytes:
    return ed25519.sign(secret, encode_control(control))


def verify_control(public: bytes, control_bytes: bytes, sig_bytes: bytes) -> dict:
    """先驗簽、再解析（規範編碼）、再校驗；失敗拋 PackageError。"""
    if not isinstance(control_bytes, (bytes, bytearray)) or not isinstance(sig_bytes, (bytes, bytearray)):
        raise PackageError("控制單與簽名必須是位元組")
    if not ed25519.verify(public, bytes(control_bytes), bytes(sig_bytes)):
        raise PackageError("控制單簽名不符")
    return validate_control(_parse_canonical(control_bytes, "控制單"))


# ── 交接差異 ───────────────────────────────────────────
def plan_transition(old: dict | None, new: dict, *, strict: bool = True) -> dict:
    """``old → new`` 的交接差異（條目以 pipeline 識別）。

    回傳 ``{"kept": [...], "added": [...], "removed": [...], "retiring": [退役條目...], "revived": [...],
    "retiring_dropped": [...]}``：
    - kept／added／removed：pipeline 列表（排序）；
    - retiring：交接後仍在退役中的條目（``{"strategy_id","pipeline","magic","since_version"}``）；
    - revived：新包條目裡、舊包還在退役中的 pipeline（也算在 added 裡；包管理器可決定是否沿用舊的起算時刻）；
    - retiring_dropped：舊包退役中、新包既不再退役也不再是條目的 pipeline（打包端判定已退役完畢）。

    strict=True（新包核驗）：removed 的每條必須出現在 new.retiring 且 strategy_id、magic 相同；new.retiring
      裡每條必須是這次移除的或舊包已在退役的；保留條目的 strategy_id、magic 不得改。不成立 ⟹ PackageError。
    strict=False（退回：現版 → 上一版）：上一版的 retiring 是寫給它自己的前一版的，所以 removed 沒列在裡面時
      自動補一筆退役（since_version = 舊包版本）；保留條目的 strategy_id、magic 仍不得改。
    """
    new_entries = {e["pipeline"]: e for e in new["entries"]}
    new_ret = {r["pipeline"]: r for r in new["retiring"]}
    old_entries = {} if old is None else {e["pipeline"]: e for e in old["entries"]}
    old_ret = {} if old is None else {r["pipeline"]: r for r in old["retiring"]}
    kept = sorted(set(new_entries) & set(old_entries))
    added = sorted(set(new_entries) - set(old_entries))
    removed = sorted(set(old_entries) - set(new_entries))
    problems = []
    for p in added:
        b = new_entries[p]
        for a in (*old_entries.values(), *old_ret.values()):
            if (a["strategy_id"] == b["strategy_id"] and
                    (a["pipeline"] != p or a["magic"] != b["magic"]) and
                    (ENTRY_LIMIT_KEYS.intersection(a) or ENTRY_LIMIT_KEYS.intersection(b))):
                problems.append(f"受限策略 {b['strategy_id']} 尚有另一管道或下單編號，須先完成退役")
    for p in kept:
        a, b = old_entries[p], new_entries[p]
        if a["strategy_id"] != b["strategy_id"] or a["magic"] != b["magic"]:
            problems.append(f"保留的管道 {p} 改了 strategy_id 或 magic（{a['strategy_id']}/{a['magic']} → "
                            f"{b['strategy_id']}/{b['magic']}），應改為退役舊的、新增新的")
    retiring = []
    for p in removed:
        e = old_entries[p]
        r = new_ret.get(p)
        if r is None:
            if strict:
                problems.append(f"移除的管道 {p} 沒有列在新包的 retiring 裡")
            else:
                retiring.append({"strategy_id": e["strategy_id"], "pipeline": p, "magic": e["magic"],
                                 "since_version": old["version"]})
        elif r["strategy_id"] != e["strategy_id"] or r["magic"] != e["magic"]:
            problems.append(f"退役的管道 {p} 的 strategy_id 或 magic 與上一版條目不同")
        else:
            retiring.append(dict(r))
    for p, r in new_ret.items():
        if p in removed:
            continue
        if p in old_ret:
            o = old_ret[p]
            if o["strategy_id"] != r["strategy_id"] or o["magic"] != r["magic"]:
                problems.append(f"退役中的管道 {p} 的 strategy_id 或 magic 與上一版不同")
                continue
            retiring.append(dict(r))
        elif strict:
            problems.append(f"新包的退役條目 {p} 在上一版既不是條目也不在退役中")
    if problems:
        raise PackageError(problems)
    revived = sorted(p for p in added if p in old_ret)
    dropped = sorted(p for p in old_ret if p not in new_ret and p not in new_entries
                     and p not in {r["pipeline"] for r in retiring})
    retiring.sort(key=lambda r: r["pipeline"])
    return {"kept": kept, "added": added, "removed": removed, "retiring": retiring,
            "revived": revived, "retiring_dropped": dropped}


# ── 工作站核驗 ─────────────────────────────────────────
def check_against_local(manifest, *, local_deps_sha256: str, active_version: int, pipeline_configs: dict,
                        workstation_id: str, active_manifest: dict | None = None, seen_versions=(),
                        reserved_magics=()) -> list[str]:
    """工作站對一份**已驗簽**的包做本機核驗；回傳原因列表（空 = 通過）。不拋。

    - manifest：verify_signed 的結果（這裡仍會再跑一次 validate_manifest，含 mode 只許 paper／exec、magic 不重複）；
    - local_deps_sha256：本機 ``deps_sha256()["combined"]``；
    - active_version：本機目前生效版本（還沒有 ⟹ 0）；
    - pipeline_configs：本機影子管道 id → 帳本 config（journal 的 config dict）；
    - active_manifest：目前生效的包（active_version > 0 時必給，用來核對交接：移除的必須進退役）；
    - seen_versions：本機已收過（核驗過）的所有版本號；新包版本必須大於其中最大者（退回後重送舊包不會再生效）；
    - reserved_magics：探測用 magic 等保留號。
    """
    try:
        validate_manifest(manifest, reserved_magics=reserved_magics)
    except PackageError as exc:
        return list(exc.reasons)
    reasons = []
    if manifest["workstation"] != workstation_id:
        reasons.append(f"包是給工作站 {manifest['workstation']} 的，本機是 {workstation_id}")
    if manifest["engine_deps_sha256"] != local_deps_sha256:
        reasons.append("engine_deps_sha256 與本機成交引擎指紋不同（程式碼版本不一致）")
    if manifest["prev_version"] != active_version:
        reasons.append(f"prev_version={manifest['prev_version']} 不等於本機目前生效版本 {active_version}")
    seen = [v for v in seen_versions if _is_int(v)]
    if seen and manifest["version"] <= max(seen):
        reasons.append(f"版本 {manifest['version']} 不大於本機已收過的最大版本 {max(seen)}（退回後要重新核准成新版本）")
    configs = pipeline_configs if isinstance(pipeline_configs, dict) else {}
    for i, e in enumerate(manifest["entries"]):
        p = e["pipeline"]
        if is_drill(p):
            continue                                            # 演練條目沒有影子帳本（目標單只來自簽名控制單）
        cfg = configs.get(p)
        if not isinstance(cfg, dict):
            reasons.append(f"entries[{i}] 的管道 {p} 在本機不存在")
            continue
        for ek, ck in CONFIG_MATCH:
            have = cfg.get(ck)
            if ek == "version":
                have = have if _is_int(have) else None
            if have != e[ek]:
                reasons.append(f"entries[{i}] 管道 {p} 的 {ek} 與本機帳本不同（包 {e[ek]!r}，本機 {have!r}）")
        if "deps_sha256" in cfg and cfg["deps_sha256"] != manifest["engine_deps_sha256"]:
            reasons.append(f"entries[{i}] 管道 {p} 的帳本引擎指紋與包不同")
    for i, r in enumerate(manifest["retiring"]):
        p = r["pipeline"]
        if is_drill(p):
            continue
        cfg = configs.get(p)
        if not isinstance(cfg, dict):
            reasons.append(f"retiring[{i}] 的管道 {p} 在本機不存在")
        elif f"{cfg.get('strategy')}:v{cfg.get('version')}" != r["strategy_id"]:
            reasons.append(f"retiring[{i}] 管道 {p} 的策略與本機帳本不同")
    if active_version > 0:
        if active_manifest is None:
            reasons.append("缺目前生效的包，無法核對交接")
        elif active_manifest.get("version") != active_version:
            reasons.append("提供的生效包版本與 active_version 不符")
        else:
            try:
                plan_transition(active_manifest, manifest, strict=True)
            except PackageError as exc:
                reasons.extend(exc.reasons)
            except (KeyError, TypeError) as exc:                # 本機存的生效包壞了
                reasons.append(f"目前生效的包格式異常，無法核對交接：{type(exc).__name__}: {exc}")
    return reasons


# ── 每條的閘門狀態（給 package_gate.gate_book）──────────
ROLES = ("active", "retiring")
STATE_KEYS = frozenset({"role", "active_since", "retire_at"})


def entry_state(role: str, active_since: str, retire_at: str | None = None) -> dict:
    """組一份閘門狀態並校驗。

    - active：跟這條管道；只認決策時刻 ≥ active_since 的倉與掛單（新增時 = 該條生效時刻；保留時沿用最初的）；
    - retiring：退役；retire_at = 退役生效時刻；只留 active_since ≤ 決策、且成交 < retire_at 的持倉，掛單全撤。
    """
    return validate_entry_state({"role": role, "active_since": active_since, "retire_at": retire_at})


def validate_entry_state(state) -> dict:
    problems: list[str] = []
    if not _keys(state, STATE_KEYS, "閘門狀態", problems):
        raise PackageError(problems)
    if state["role"] not in ROLES:
        problems.append("role 只能是 active/retiring")
    since = parse_utc(state["active_since"])
    if since is None:
        problems.append("active_since 必須是 UTC ISO 時刻")
    if state["role"] == "retiring":
        at = parse_utc(state["retire_at"])
        if at is None:
            problems.append("退役必須有 retire_at（UTC ISO 時刻）")
        elif since is not None and at < since:
            problems.append("retire_at 不可早於 active_since")
    elif state["retire_at"] is not None:
        problems.append("active 的 retire_at 必須為 null")
    if problems:
        raise PackageError(problems)
    return state

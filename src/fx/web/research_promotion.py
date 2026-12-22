"""Track one human-nominated tune-only research case through the native B screening process."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import math
import re
import sqlite3
import tempfile
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Lock, Thread

from ..backtest.costs import backtest_overrides_mismatch
from ..operations import tune_batch, tune_registration as registration
from ..operations.admission import AdmissionClosed
from ..operations.batches import BatchOperations
from ..screen import tune_gate
from ..screen.legacy_history import historical_evidence, locations
from ..screen.v2_lineage import LineageError, LineageLedger
from ..screen.v2_upgrade import upgrade_block_reason, validate_registered_upgrade
from ..stratgen import retune
from ..stratgen.freeze import freeze_status, read_freeze, read_verify
from ..stratgen.sheet import CODE_NAME, SHEET_NAME, parse
from .api import ApiError, RUN_ID_RE
from .optimize import MANUAL_DEEP_MAX_CASES
from .optimize_balance import case_depletion
from ..backtest.simulation import DEPLETION_MESSAGE, first_balance_depletion

IDENTITY = ("version", *tune_batch.HASH_FIELDS)
LABEL = {
    "none": "尚未提名",
    "queued": "人工提名已登記",
    "qualifying": "正式第一批複核中",
    "screening": "等待正式篩選結果",
    "approved": "第二批通過，可正式使用",
    "rejected": "提名未通過",
    "blocked": "提名暫停",
}
FINAL = {"approved", "rejected", "blocked"}
RETRY = (
    OSError,
    sqlite3.OperationalError,
    tune_batch.ConsoleUnavailable,
    registration.TuneRegistrationStorageError,
    retune.RetuneStorageError,
)
INVALID = (
    ApiError,
    ValueError,
    KeyError,
    TypeError,
    LineageError,
    retune.RetuneRefused,
    tune_batch.TuneBatchError,
)
LOG = logging.getLogger(__name__)


def _check(ok, message, status=409):
    if not ok:
        raise ApiError(status, message)


def _identity(row):
    return {k: row.get(k) for k in IDENTITY}


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def _bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()


def _file(root, relative):
    path = root / relative
    _check(path.is_relative_to(root) and path.resolve() == path, "研究或資格收據路徑不符")
    return path


def _load(path):
    _check(not path.is_symlink(), "收據不能是符號連結")
    try:
        row = json.loads(path.read_bytes())
    except (OSError, ValueError):
        raise ApiError(409, "無法讀取原始收據 " + path.name) from None
    _check(isinstance(row, dict), "收據格式不符")
    return row


def _same_params(left, right):
    if not isinstance(left, dict) or not isinstance(right, dict) or left.keys() != right.keys():
        return False
    return all(left[k] == right[k] and isinstance(left[k], bool) == isinstance(right[k], bool) for k in left)


def _changed_values(params, defaults):
    _check(
        params.keys() == defaults.keys()
        and all(type(v) in (bool, int, float) and math.isfinite(v) for v in params.values()),
        "所選案例的完整參數不符",
    )
    return {
        k: v
        for k, v in params.items()
        if defaults[k] != v or isinstance(defaults[k], bool) != isinstance(v, bool)
    }


def _constraints(directory):
    try:
        return registration.build_entry(directory).get("constraints", [])
    except registration.TuneRegistrationError as exc:
        raise ApiError(409, f"尚無可執行的正式調參方案：{exc}") from None


def _allowed_point(params, constraints):
    _check(
        all(tune_batch.eval_constraint(expr, params) for expr in constraints),
        "所選參數不符合正式調參登記的範圍或交叉約束",
    )


def _existing_centre(directory, stage, target):
    screen = stage.get("screen") or {}
    return (
        stage.get("phase") in ("screen", "done")
        and screen.get("version") == target["version"]
        and all(screen[k] == target[k] for k in tune_batch.HASH_FIELDS if k in screen)
        and tune_gate.untuned_b_reason(directory, target["version"]) is None
    )


def _when(value):
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)
    except (ValueError, TypeError):
        raise ApiError(409, "研究日期收據格式不符") from None


def _batch(root, code, batch_id):
    _check(
        isinstance(code, str)
        and tune_batch.CODE_RE.fullmatch(code)
        and isinstance(batch_id, str)
        and tune_batch.JOB_ID_RE.fullmatch(batch_id),
        "無效的研究策略或批次",
        400,
    )
    p = _file(root, Path("runs/_optimization") / batch_id / "batch.json")
    if not p.is_file():
        raise ApiError(404, "找不到研究批次")
    batch = _load(p)
    _check(batch.get("strategy") == code and batch.get("id") == batch_id, "研究批次身分不符", 404)
    return batch


def _completed_research_cases(batch):
    """Return completed rows from a terminal manual research batch, including partial successes."""
    _check(
        batch.get("mode") == "manual_deep"
        and batch.get("basis") == "usd"
        and batch.get("status") in ("done", "failed"),
        "請選擇已結束的手動深度研究批次",
    )
    cases = batch.get("cases")
    _check(
        isinstance(cases, list)
        and 2 <= len(cases) <= MANUAL_DEEP_MAX_CASES
        and all(
            isinstance(case, dict)
            and case.get("id") == f"{index:02d}"
            and case.get("status") in ("done", "failed")
            and isinstance(case.get("params"), dict)
            for index, case in enumerate(cases, 1)
        ),
        "研究批次仍有未結束的案例或案例收據缺漏",
    )
    completed = [case for case in cases if case["status"] == "done"]
    _check(completed, "此研究批次沒有已完成的案例可提名")
    run_ids = [case.get("run_id") for case in completed]
    _check(
        all(isinstance(rid, str) and RUN_ID_RE.fullmatch(rid) and ".." not in rid for rid in run_ids)
        and len(set(run_ids)) == len(completed),
        "已完成案例的運算收據缺漏或重複",
    )
    return completed


def _research(root, optimizer, batch, case_id):
    code, batch_id = batch["strategy"], batch["id"]
    completed = _completed_research_cases(batch)
    ident = _identity(batch)
    _check(
        type(ident["version"]) is int
        and ident["version"] >= 1
        and all(
            isinstance(ident[k], str) and re.fullmatch("[0-9a-f]{64}", ident[k]) for k in tune_batch.HASH_FIELDS
        ),
        "研究缺少來源凍結指紋",
    )
    _check(
        isinstance(case_id, str) and any(c["id"] == case_id for c in batch["cases"]),
        "找不到所選的研究案例",
        400,
    )
    c = next((c for c in completed if c["id"] == case_id), None)
    _check(c is not None, "只能提名已完成的研究案例")
    _check(not (c.get("summary") or {}).get("balance_depletion"), DEPLETION_MESSAGE)
    snapshot = _file(root, Path("runs/_optimization") / batch_id / "strategies" / code)
    frozen = freeze_status(snapshot)
    _check(
        frozen["status"] == "frozen" and not frozen.get("deps_changed") and _identity(frozen) == ident,
        "研究的凍結快照或系統依賴已改變",
    )
    sheet = parse(_file(snapshot, SHEET_NAME))
    source_raw = _file(snapshot, CODE_NAME).read_bytes()
    source = source_raw.decode("utf-8")
    defaults = retune.read_defaults(source)
    symbol, tf = sheet.info_value("品種"), sheet.info_value("判定週期")
    _check(c.get("tf") == tf, "正式驗證只接受原策略規則單的判定週期")
    selected = _changed_values(c["params"], defaults)
    request = c.get("request") or {}
    _check(
        request.get("strategy") == code
        and request.get("tf") == tf
        and request.get("symbol") == symbol
        and _same_params(request.get("params"), c["params"])
        and request.get("start") == batch.get("start")
        and request.get("end") == batch.get("end"),
        "研究請求與選定案例不符",
    )
    from ..backtest.segments import segment_range

    start, end = segment_range(optimizer.app.segments, "tune")
    _check(
        _when(start) <= _when(request["start"]) < _when(request["end"]) <= _when(end), "研究資料超出調參區間"
    )
    actual = optimizer._market_files(request)
    _check(actual and actual == batch.get("market_files"), "研究行情不存在或已更新")
    run = _file(root, Path("runs") / c["run_id"])
    params, summary = _load(_file(run, "params.json")), _load(_file(run, "summary.json"))
    _check(not summary.get("balance_depletion"), DEPLETION_MESSAGE)
    tag = f"opt-{batch_id}-{case_id}"
    _check(
        params.get("run_id") == c["run_id"]
        and params.get("tag") == tag
        and _identity(params.get("strategy_freeze") or {}) == ident
        and params.get("strategy_key") == code
        and params.get("symbol") == symbol
        and params.get("timeframe") == tf
        and _when(params.get("start")) == _when(request["start"])
        and _when(params.get("end")) == _when(request["end"])
        and params.get("holdout") is False
        and params.get("entrypoint") == "optimize"
        and _same_params(params.get("strategy_params"), c["params"])
        and not backtest_overrides_mismatch(params, request),
        "所選案例的原始運算、交易參數、區間或凍結收據不符",
    )
    recorded = c.get("summary") or {}
    _check(
        type(summary.get("n_trades")) is int
        and summary["n_trades"] >= 0
        and summary["n_trades"] == recorded.get("n_trades")
        and all(
            summary.get(k) == v
            or (summary["n_trades"] == 0 and k in ("net_pnl_usd", "max_drawdown_pct") and v == 0)
            for k, v in recorded.items()
        ),
        "所選案例的原始成績與研究收據不符",
    )
    artifacts = {}
    for name in ("params.json", "summary.json", "trades.json", "rejects.json", "orders.json"):
        path = _file(run, name)
        if name == "orders.json" and not path.exists():
            _check(not summary.get("n_orders") and not summary.get("n_order_entries"), "所選案例的掛單收據遺失")
            artifacts[name] = None
            continue
        _check(path.is_file(), "所選案例遺失原始產物 " + name)
        raw = path.read_bytes()
        if name in ("trades.json", "rejects.json", "orders.json"):
            try:
                rows = json.loads(raw)
            except (ValueError, UnicodeError):
                raise ApiError(409, "無法核對原始交易或委託收據 " + name) from None
            count = {"trades.json": "n_trades", "rejects.json": "n_rejects", "orders.json": "n_orders"}[name]
            _check(
                isinstance(rows, list)
                and all(isinstance(row, dict) for row in rows)
                and (count not in summary or len(rows) == summary[count]),
                "交易、排除或掛單數量與摘要不符",
            )
            if name == "trades.json":
                _check(first_balance_depletion(rows) is None, DEPLETION_MESSAGE)
        artifacts[name] = _hash(raw)
    try:
        updated = (
            retune.prepare_retune_source(source, sheet, selected)[1].encode("utf-8") if selected else source_raw
        )
    except retune.RetuneRefused as e:
        raise ApiError(409, str(e)) from None
    return {
        "code": code,
        "batch_id": batch_id,
        "case_id": case_id,
        "source": ident,
        "family_id": ((read_freeze(snapshot) or {}).get("current") or {}).get("screen_v2", {}).get("family_id"),
        "symbol": symbol,
        "tf": tf,
        "params": c["params"],
        "changes": selected,
        "run_id": c["run_id"],
        "batch_sha256": _hash(_file(root, Path("runs/_optimization") / batch_id / "batch.json").read_bytes()),
        "artifacts": artifacts,
        "target_version": ident["version"] + bool(selected),
        "expected_code_sha256": _hash(updated),
    }


@contextmanager
def _ledger_snapshot(path):
    """Capture committed WAL frames without creating a journal or lock on the source."""

    def signature(file):
        try:
            st = file.stat()
            return st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
        except FileNotFoundError:
            return None

    wal = path.with_name(path.name + "-wal")
    before = signature(path), signature(wal)
    if not before[0]:
        yield None
        return
    with tempfile.TemporaryDirectory() as tmp:
        replica = Path(tmp) / "lineage.db"
        try:
            replica.write_bytes(path.read_bytes())
            if before[1] and before[1][1]:
                replica.with_name(replica.name + "-wal").write_bytes(wal.read_bytes())
        except FileNotFoundError:
            yield None
            return
        if before != (signature(path), signature(wal)):
            yield None
            return
        with closing(sqlite3.connect(replica)) as db:
            db.row_factory = sqlite3.Row
            yield db


def _family_guard(directory, frozen, symbol, *, changes, own_reason=None, preview=False):
    """Check the same family versions and historical uses for preview, submission and recovery."""
    history_keys = (
        "issues",
        # 用戶 2026-12-06 裁定：舊系統的封存判決只是歷史，按新兩輪流程重跑，不擋提名。
        "current_record",
        "validation_pending",
        "validation_uses",
        "holdout_uses",
        "fixed_anchor",
    )
    family = frozen["screen_v2"]["family_id"]
    log, _, _, db_path = locations(directory.parent.parent)

    def unused(directory, identity):
        history = historical_evidence(directory, identity)
        _check(
            not any(history[k] for k in history_keys), "來源或同家族版本已有篩選、驗證或保留段紀錄，或原件不齊"
        )

    unused(directory, frozen)
    if not db_path.is_file():
        _check(frozen["version"] == 1, "家族帳本缺漏")
        return
    ledger = None if preview else LineageLedger(db_path)
    with (_ledger_snapshot(db_path) if preview else closing(ledger._connect())) as db:
        _check(db is not None, "家族帳本正在更新，請稍後重新核對")
        db.execute("BEGIN")
        key = (symbol, family)
        row = db.execute(
            "SELECT classification, upgrades FROM families WHERE symbol=? AND family_id=?", key
        ).fetchone()
        if row is None:
            _check(frozen["version"] == 1, "無法核對已升版策略的家族")
            return
        _check(row["classification"] == "B", "來源與家族帳本的分類不同")
        for table, reason in [
            ("first_round_reservations", "家族已有正式第一輪預約或結果"),
            ("holdout_reservations", "家族已有保留段預約或結果"),
        ]:
            _check(
                not db.execute(f"SELECT 1 FROM {table} WHERE symbol=? AND family_id=?", key).fetchone(), reason
            )
        intents = db.execute(
            "SELECT version_id, rationale FROM upgrade_intents WHERE symbol=? AND family_id=? AND bound=0", key
        ).fetchall()
        target = f"{directory.name}:v{frozen['version'] + 1}"
        _check(
            all(intent["version_id"] == target and intent["rationale"] == own_reason for intent in intents),
            "家族已有不同的未完成升版登記",
        )
        _check(not changes or row["upgrades"] < 2 or bool(intents), "此家族的兩次升版額度已用完")
        source_found = False
        for version in db.execute(
            "SELECT strategy_code,version_id,freeze_fingerprints FROM versions WHERE symbol=? AND family_id=?",
            key,
        ):
            name = version["strategy_code"]
            _check(tune_batch.CODE_RE.fullmatch(name), "家族的策略代號無法核實")
            fingerprints = json.loads(version["freeze_fingerprints"])
            _check(
                isinstance(fingerprints, dict) and all(
                    isinstance(fingerprints.get(k), str) and re.fullmatch("[0-9a-f]{64}", fingerprints[k])
                    for k in tune_batch.HASH_FIELDS
                ),
                "家族的版本凍結指紋無法核實",
            )
            version_id = re.fullmatch(re.escape(name) + r":v([1-9][0-9]*)", version["version_id"])
            _check(version_id, "家族的策略版本無法核實")
            number = int(version_id[1])
            if name == directory.name and number == frozen["version"]:
                _check(
                    all(fingerprints.get(k) == frozen[k] for k in tune_batch.HASH_FIELDS),
                    "來源凍結指紋與家族帳本不同",
                )
                source_found = True
            else:
                unused(directory.parent / name, dict(fingerprints, version=number))
        _check(source_found, "家族帳本缺少此來源凍結版本")
        if ledger is not None:
            why = upgrade_block_reason(
                ledger.get_family(symbol, family, connection=db),
                symbol, strategies_dir=directory.parent, ledger=ledger, validation_log=log,
            )
            _check(not why, why)


def _approved_record(directory, identity, family, symbol):
    """Return the published native verdict. Missing or changing evidence stays pending."""
    from ..screen import batch_state, core, v2_correlation, v2_rules

    root = directory.parent.parent
    log, _, cohorts, ledger = locations(root)
    code, version = directory.name, identity["version"]
    hashes = {key: identity[key] for key in tune_batch.HASH_FIELDS}
    if not v2_correlation.SYMBOL_RE.fullmatch(symbol):
        return None
    try:
        # Native publishers take this lock exclusively before changing either pointer.
        # Opening an existing lock read-only also keeps a first status lookup side-effect free.
        with _file(cohorts, f".{symbol}-B.lock").open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            if batch_state.cohort_publisher(root / ".cache", cohorts, symbol, "B"):
                return None
            record = _load(_file(directory, core.RECORD_NAME))
            lineage = record.get("lineage") or {}
            if (
                _identity(record) != identity
                or record.get("code") != code
                or record.get("symbol") != symbol
                or record.get("tune_only")
                or record.get("ruleset_id") != "two_round_v2"
                or lineage.get("classification") != "B"
                or lineage.get("family_id") != family
                or record.get("pending_batch_sha256")
                or record.get("cancelled_batch_sha256")
            ):
                return None
            if batch := record.get("published_batch_sha256"):
                publication = batch_state.publication(root / ".cache", batch)
                if (
                    publication.get("state") != "published"
                    or publication.get("versions", {}).get(code) != version
                    or batch_state.cancellation_requested(root / ".cache", batch)
                ):
                    return None
            digest = record["rules_hash"]
            config = (record.get("rules_snapshot") or {}).get("rules_config") or record.get("config")
            if config is None:
                config = v2_rules.load_rules().config
            if (
                config.get("ruleset_id") != "two_round_v2"
                or v2_rules.canonical_hash(config) != digest
                or record.get("timeframe") != parse(_file(directory, SHEET_NAME)).info_value("判定週期")
            ):
                return None

            with _ledger_snapshot(ledger) as db:
                if db is None:
                    return None
                reservation = db.execute(
                    """
                    SELECT r.ruleset_id, r.rules_hash, r.request_fingerprint, v.freeze_fingerprints
                    FROM first_round_reservations r JOIN versions v USING(symbol, family_id, version_id)
                    JOIN families f USING(symbol, family_id)
                    WHERE r.symbol=? AND r.family_id=? AND r.version_id=? AND v.strategy_code=?
                      AND f.classification='B'
                """,
                    (symbol, family, f"{code}:v{version}", code),
                ).fetchone()
            if (
                reservation is None
                or reservation["ruleset_id"] != record["ruleset_id"]
                or reservation["rules_hash"] != digest
                or reservation["request_fingerprint"] != lineage.get("request_fingerprint")
                or json.loads(reservation["freeze_fingerprints"]) != hashes
            ):
                return None

            artifact = _load(_file(cohorts, f"{symbol}-B.json"))
            if (
                not v2_correlation._artifact_integrity(artifact)
                or artifact["symbol"] != symbol
                or artifact["classification"] != "B"
                or artifact["rules_hash"] != digest
            ):
                return None
            members = {member["code"]: member for member in artifact["members"]}
            # This is the native read-only reconciliation used when a published batch is reopened.
            verdict = core._published_batch_decisions(
                {digest: {code: (directory, record)}}, {(symbol, "B"): (artifact, members)}, {digest: config}
            )[code]
            state = verdict["cohort"]["status"]
            if verdict["passed"] is not (state == "candidate"):
                return None
            gates = [verdict["gates"][str(i)]["status"] for i in range(1, 6)]
            if state == "statistical_fail":
                failed = gates.index("fail")
                if gates != ["pass"] * failed + ["fail"] + ["not_reached"] * (4 - failed):
                    return None
                if failed < 4:
                    return False
            elif state not in ("candidate", "redundant") or gates != ["pass"] * 5:
                return None

            # A completed gate 5 has exactly one durable use for these frozen bytes.
            passed = gates[-1] == "pass"
            use = verdict["validation_use"]
            if (
                use.get("passed") is not passed
                or use != verdict["gates"]["5"].get("validation_use")
                or core.validation_pending_path(log, code, **hashes).exists()
            ):
                return None
            rows = [line.split("\t") for line in log.read_text(encoding="utf-8").splitlines()]
            matches = [
                row
                for row in rows
                if len(row) >= 5
                and row[1] == code
                and row[3:5] == [hashes["sheet_sha256"], hashes["code_sha256"]]
            ]
            window = config["intervals"]["b_validate"]
            dates = [_when(window["start"]), _when(window["end_exclusive"])]
            if (
                len(matches) != 1
                or len(matches[0]) != 10
                or matches[0][2] != f"v{version}"
                or matches[0][5:7] != [symbol, verdict["timeframe"]]
                or matches[0][9] != ("通過" if passed else "不通過")
                or [_when(value) for value in matches[0][7:9]] != dates
                or [_when(value) for value in verdict["ranges"]["validate"]] != dates
                or [_when(value) for value in use["range"]] != dates
            ):
                return None
            return {"candidate": True, "redundant": False, "statistical_fail": False}[state]
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        sqlite3.DatabaseError,
        core.ScreenRefused,
        ApiError,
    ):
        return None


class ResearchPromotions:
    """The signed nomination survives an HTTP retry. Its worker never chooses a research row."""

    def __init__(self, formal):
        self.formal, self.server, self.root = formal, formal.server, formal.root
        self.docs = self.root / "docs" / "research-promotions"
        self.work = self.root / ".cache" / "research-promotions"
        self.control = Lock()
        self.stop = Event()
        self.thread = None

    def _paths(self, batch):
        code, v = batch["strategy"], batch.get("version")
        _check(type(v) is int and v > 0, "來源版本不符")
        key = f"{code}-v{v}"
        return (
            _file(self.root, Path("docs/research-promotions") / (key + ".json")),
            _file(self.root, Path(".cache/research-promotions") / (key + ".json")),
        )

    @contextmanager
    def _lock(self, name, *, wait=False):
        root = _file(self.root, ".cache/research-promotions")
        root.mkdir(parents=True, exist_ok=True)
        with _file(root, name + ".lock").open("a+b") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError:
                yield False
                return
            yield True

    def _receipt(self, p, *, committed_only=False):
        committed = tune_batch._git_head_blob(self.root, p.relative_to(self.root).as_posix())
        if committed_only and committed is None:
            return None, False
        _check(not p.is_symlink(), "提名收據不能是符號連結")
        raw = p.read_bytes() if p.is_file() else None
        _check(
            committed is None or committed == raw,
            "提名收據與 Git 已提交原件不符",
        )
        if raw is None:
            return None, False
        try:
            row = json.loads(raw)
        except ValueError:
            raise ApiError(409, "提名收據格式不符") from None
        _check(
            isinstance(row, dict) and row.get("schema") == "manual_research_nomination_v1"
            and row.get("request_sha256")
            == _hash(_bytes({k: v for k, v in row.items() if k != "request_sha256"})),
            "提名身分不完整",
        )
        return row, committed is not None

    def _signed(self, p):
        row, committed = self._receipt(p)
        _check(committed, "提名收據尚未提交 Git")
        return row

    def _status(self, nomination, status_path):
        progress = (
            _load(status_path)
            if status_path.exists()
            else {"state": "queued", "message": "等待正式複核", "request_sha256": nomination["request_sha256"]}
        )
        _check(progress.get("request_sha256") == nomination["request_sha256"], "提名進度與已提交收據不符")
        return progress

    def _view(self, nomination, progress):
        state = progress["state"]
        usable = False
        if state == "approved":
            directory = self.root / "strategies" / nomination["code"]
            current = freeze_status(directory)
            usable = (
                current["status"] == "frozen"
                and not current.get("deps_changed")
                and _identity(current) == progress.get("target")
                and tune_gate.untuned_b_reason(directory, current["version"]) is None
                and _approved_record(
                    directory, _identity(current), nomination["family_id"], nomination["symbol"]
                )
                is True
            )
        return {
            k: nomination[k]
            for k in ("code", "batch_id", "case_id", "params", "tf", "target_version", "request_sha256")
        } | {
            "state": state,
            "label": LABEL[state],
            "message": progress.get("message", ""),
            "formal_usable": bool(usable),
            "can_submit": False,
            "source_version": nomination["source"]["version"],
            "screen_job_id": progress.get("screen_job_id"),
            "target": progress.get("target"),
        }

    def get(self, code, batch_id):
        batch = _batch(self.root, code, batch_id)
        nomination_path, status_path = self._paths(batch)
        available = {"state": "none", "label": LABEL["none"], "can_submit": False, "formal_usable": False}
        nomination, committed = self._receipt(nomination_path)
        if nomination:
            _check(
                nomination.get("code") == code and nomination.get("source") == _identity(batch),
                "提名收據與來源凍結身分不同",
            )
            if nomination["batch_id"] != batch_id:
                return available | {
                    "message": f"此來源版本已由研究批次 {nomination['batch_id']} 提名案例 {nomination['case_id']}。",
                }
            if committed:
                return self._view(nomination, self._status(nomination, status_path))
        try:
            directory = _file(self.root, Path("strategies") / code)
            status = freeze_status(directory)
            frozen = (read_freeze(directory) or {}).get("current") or {}
            completed = _completed_research_cases(batch)
            _check(
                status["status"] == "frozen"
                and not status.get("deps_changed")
                and _identity(status) == _identity(batch),
                "來源版本已變動，或其凍結與研究批次不符",
            )
            meta = frozen.get("screen_v2") or {}
            _check(
                meta.get("classification") == "B" and meta.get("family_id"), "只有已凍結的原生 B 類策略可提名"
            )
            _check(code not in self.claimed_codes(), "此策略已有一組待審候選，請等該提名完成")
            sheet = parse(directory / SHEET_NAME)
            symbol, tf = sheet.info_value("品種"), sheet.info_value("判定週期")
            defaults = retune.read_defaults((directory / CODE_NAME).read_text())
            candidates = [case for case in completed if case.get("tf") == tf]
            failures = []
            ids = []
            case_reasons = {
                case["id"]: "此候選運算失敗，無法提名" for case in batch["cases"] if case["status"] == "failed"
            }
            case_reasons.update(
                {case["id"]: "案例的判定週期與原規則單不同" for case in completed if case.get("tf") != tf}
            )
            for case in candidates:
                if case_depletion(self.root / "runs", batch, case) is not None:
                    case_reasons[case["id"]] = DEPLETION_MESSAGE
                    failures.append(DEPLETION_MESSAGE)
            candidates = [case for case in candidates if case["id"] not in case_reasons]
            if nomination:
                case_reasons.update(
                    {case["id"]: "請繼續完成同一來源版本的原提名"
                     for case in candidates if case["id"] != nomination["case_id"]}
                )
                candidates = [case for case in candidates if case["id"] == nomination["case_id"]]
            for changing in (False, True):
                rows = [case for case in candidates if (not _same_params(case["params"], defaults)) == changing]
                if not rows:
                    continue
                try:
                    candidate_source = {
                        "code": code,
                        "source": _identity(batch),
                        "family_id": meta["family_id"],
                        "symbol": symbol,
                        "changes": changing,
                    }
                    self._initial(directory, candidate_source, preview=True)
                    constraints = _constraints(directory) if changing else ()
                    for row in rows:
                        try:
                            if changing:
                                values = _changed_values(row["params"], defaults)
                                retune.check_values(sheet, defaults, values)
                                _allowed_point(row["params"], constraints)
                            ids.append(row["id"])
                        except (ApiError, retune.RetuneRefused) as exc:
                            case_reasons[row["id"]] = str(exc)
                            failures.append(str(exc))
                except ApiError as exc:
                    failures.append(exc.message)
                    case_reasons.update({row["id"]: exc.message for row in rows})
            if not ids:
                return available | {
                    "case_block_reasons": case_reasons,
                    "message": next(iter(failures), "研究批次沒有與規則單判定週期相符的案例"),
                }
            return available | {
                "can_submit": True,
                "eligible_case_ids": ids,
                "case_block_reasons": case_reasons,
                "message": (
                    "原提名尚未完成登記，可重新確認同一案例。"
                    if nomination else "可提名符合規則單判定週期的一組參數，並沿用相符的正式結果或獨立複核。"
                ),
            }
        except (
            ApiError,
            ValueError,
            KeyError,
            TypeError,
            LineageError,
            tune_batch.TuneBatchError,
            sqlite3.Error,
            OSError,
        ) as exc:
            return available | {"message": str(exc)}

    def _initial(self, directory, nomination, *, preview=False):
        current = (read_freeze(directory) or {}).get("current") or {}
        frozen = freeze_status(directory)
        _check(
            frozen["status"] == "frozen"
            and not frozen.get("deps_changed")
            and _identity(frozen) == nomination["source"],
            "來源已升版或凍結指紋改變",
        )
        _check(
            (current.get("screen_v2") or {}).get("classification") == "B"
            and current["screen_v2"].get("family_id") == nomination["family_id"]
            and isinstance(nomination["family_id"], str),
            "此候選沒有原生 B 類家族來源證據",
        )
        verify = read_verify(directory) or {}
        _check(
            verify.get("passed") is True and _identity(verify) == nomination["source"], "來源校驗與凍結版本不符"
        )
        if not nomination["changes"]:
            verdict = _approved_record(
                directory, nomination["source"], nomination["family_id"], nomination["symbol"]
            )
            if verdict is True:
                _check(
                    tune_gate.untuned_b_reason(directory, current["version"]) is None,
                    "已完成篩選的版本缺少獨立正式調參證據",
                )
                return True
            _check(verdict is not False, "此凍結版本已由正式篩選否決，保留原判")
        from .formal_tuning import _Registry

        match, fault = _Registry(self.root).find(nomination["code"], current)
        _check(not fault, fault)
        if match:
            _, _, stage, paused = match
            _check(not paused, "既有清單已由管理者暫停，請先完成原正式方案")
            if not nomination["changes"] and stage.get("phase") in ("screen", "done"):
                _check(
                    _existing_centre(directory, stage, nomination["source"]),
                    "無法核對原方案的正式高原、鎖定參數或篩選交接",
                )
                if (
                    stage["phase"] == "done"
                    or self.server.screen_jobs.get(nomination["code"], current["version"])
                    or (
                        (directory / "篩選記錄.json").is_file()
                        and _identity(_load(directory / "篩選記錄.json")) == nomination["source"]
                    )
                ):
                    return False
                match = None
            if match:
                _check(
                    stage.get("phase") == "first_batch_fail",
                    "此凍結版本已有正式方案，請待原流程完成並沿用原收據",
                )
                _check(nomination["changes"], "原預設參數已有第一批終止結果，保留原判")
                _check(
                    tune_gate.untuned_b_reason(directory, nomination["source"]["version"])
                    == tune_gate.EXCLUDED_REASON,
                    "原版本的第一批自然否決缺少可重新計算的正式收據",
                )
        _family_guard(
            directory, current, nomination["symbol"], changes=bool(nomination["changes"]),
            own_reason=nomination.get("rationale"), preview=preview,
        )
        members = BatchOperations.screen_members(self.root / ".cache")
        reason = self.formal._scope(directory, current, members)
        _check(not reason, reason)
        _check(
            not self.server.screen_jobs.get(nomination["code"], nomination["source"]["version"]),
            "已有此版本的正式篩選收據",
        )
        return False

    def submit(self, code, batch_id, body):
        _check(
            isinstance(body, dict) and set(body) == {"case_id", *IDENTITY} and type(body["version"]) is int,
            "請指定研究案例、原凍結版本與兩個指紋",
            400,
        )
        batch = _batch(self.root, code, batch_id)
        _check(_identity(batch) == _identity(body), "顯示的研究凍結版本已變更")
        nomination_path, status_path = self._paths(batch)

        def existing(nomination):
            _check(
                nomination["code"] == code and nomination["batch_id"] == batch_id
                and nomination["case_id"] == body["case_id"]
                and nomination["source"] == _identity(body),
                "同一來源版本已提名另一組參數，請沿用原提名",
            )
            return self._view(nomination, self._status(nomination, status_path))

        with self._lock(code + "-submit", wait=True), self.formal.registration_lock:
            prior, committed = self._receipt(nomination_path)
            if committed:
                view = existing(prior)
            else:
                _check(code not in self.claimed_codes(), "此策略已有一組待審候選，請等原始提名完成")
                nomination = _research(self.root, self.server.optimizer, batch, body["case_id"])
                directory = _file(self.root, Path("strategies") / code)
                approved = self._initial(directory, nomination)
                if nomination["changes"]:
                    _allowed_point(nomination["params"], _constraints(directory))
                nomination.update(
                    schema="manual_research_nomination_v1",
                    created=tune_batch._now(),
                    source_commit=registration._git(self.root, "rev-parse", "HEAD").stdout.decode().strip(),
                    rationale=f"人工提名調參段研究 {batch_id} 案例 {nomination['case_id']}，收據 {nomination_path.relative_to(self.root).as_posix()}；"
                    "固定本組參數，再由事前登記的固定手數正式高原與 B 類門檻獨立複核。",
                )
                if prior:
                    orphan = prior
                    _check(
                        all(
                            orphan.get(k) == v
                            for k, v in nomination.items()
                            if k not in ("created", "source_commit")
                        )
                        and re.fullmatch("[a-f0-9]{40}|[a-f0-9]{64}", str(orphan.get("source_commit")))
                        and registration._git(
                            self.root,
                            "merge-base",
                            "--is-ancestor",
                            orphan["source_commit"],
                            "HEAD",
                            check=False,
                        ).returncode
                        == 0,
                        "已寫入但尚未提交的收據與這次提名不符",
                    )
                    _when(orphan.get("created"))
                    nomination.update(created=orphan["created"], source_commit=orphan["source_commit"])
                for name in retune.BACKUP_FILES:
                    raw = registration._git(
                        self.root, "cat-file", "blob", f"{nomination['source_commit']}:strategies/{code}/{name}"
                    ).stdout
                    _check(raw == _file(directory, name).read_bytes(), "升版前需先提交完整原凍結及校驗產物")
                nomination["request_sha256"] = _hash(_bytes(nomination))
                nomination_path.parent.mkdir(parents=True, exist_ok=True)
                # Unique path per source version, while holding the same repo-wide Git lock as grid registrations.
                with _file(self.root, ".cache/tune-registration.lock").open("a+b") as git_lock:
                    fcntl.flock(git_lock, fcntl.LOCK_EX)
                    registration._commit(self.root, nomination_path, _bytes(nomination))
                progress = self._status(nomination, status_path)
                if approved:
                    progress.update(
                        state="approved",
                        message="沿用此凍結版本已通過的第二批結果",
                        target=nomination["source"],
                    )
                    tune_batch._atomic_write(status_path, progress)
                view = self._view(nomination, progress)
        if view["state"] not in FINAL:
            self.wake()
        return view

    def claimed_codes(self):
        result = set()
        if not self.docs.is_dir():
            return result
        for path in self.docs.glob("*.json"):
            if match := re.fullmatch(r"([a-z][a-z0-9_]{0,47})-v[1-9][0-9]*\.json", path.name):
                state = self.work / path.name
                try:
                    nomination, committed = self._receipt(path, committed_only=True)
                    if not committed:
                        continue
                    complete = (nomination.get("code") == match[1] and state.is_file()
                                and self._status(nomination, state)["state"] in FINAL)
                except (*RETRY, *INVALID):
                    complete = False
                if not complete:
                    result.add(match[1])
        return result

    def wake(self):
        with self.control:
            if self.stop.is_set() or self.thread and self.thread.is_alive() or not self.claimed_codes():
                return
            self.thread = Thread(target=self._pump, name="research-promotion", daemon=True)
            self.thread.start()

    def close(self):
        self.stop.set()
        with self.control:
            thread = self.thread
        if thread:
            thread.join()

    def _pump(self):
        while not self.stop.is_set():
            with self.control:
                if not self.claimed_codes():
                    # An explicit submission commits before acquiring this same lock in wake().
                    self.thread = None
                    return
            try:
                with self.server.admission_gate.work_lease("explicit-research-promotion"):
                    if not self.server._admission_closed:
                        self.tick()
            except (AdmissionClosed, *RETRY):
                pass
            if self.stop.wait(5):
                break

    def tick(self):
        """One bounded dispatch pass. Long verification runs in the named worker, never in POST."""
        if not self.docs.is_dir():
            return
        for nomination_path in sorted(self.docs.glob("*.json")):
            if self.stop.is_set():
                return
            status_path = _file(self.root, Path(".cache/research-promotions") / nomination_path.name)
            try:
                nomination = self._signed(nomination_path)
                _check(
                    nomination_path.name == f"{nomination['code']}-v{nomination['source']['version']}.json"
                    and tune_batch.CODE_RE.fullmatch(nomination["code"]),
                    "提名檔名與來源不符",
                )
                with self._lock(nomination["code"]) as acquired:
                    if not acquired:
                        continue
                    progress = self._status(nomination, status_path)
                    if progress["state"] in FINAL:
                        continue
                    try:
                        self._advance(nomination, progress, status_path)
                    except RETRY:
                        raise
                    except INVALID as exc:
                        progress.update(state="blocked", message=str(exc)[:600])
                        tune_batch._atomic_write(status_path, progress)
            except (*RETRY, *INVALID) as exc:
                LOG.warning("人工提名 %s 等待核對：%s", nomination_path.name, exc)

    def _advance(self, nomination, progress, status_path):
        code = nomination["code"]
        directory = _file(self.root, Path("strategies") / code)
        raw = _batch(self.root, code, nomination["batch_id"])
        _check(
            all(
                nomination[k] == v
                for k, v in _research(self.root, self.server.optimizer, raw, nomination["case_id"]).items()
            ),
            "提名後研究原件或凍結快照已變動",
        )
        current = (read_freeze(directory) or {}).get("current") or {}
        if not progress.get("target"):
            from .formal_tuning import _Registry

            match, fault = _Registry(self.root).find(code, nomination["source"])
            _check(not fault, fault)
            if match:
                existing = tune_batch.TuneBatchRunner(
                    match[0], repo_root=self.root, client=self.formal.client, progress=lambda _: None
                )
                guard = existing._runner_lock()
            else:
                guard = nullcontext(True)
            with guard as acquired:
                if not acquired:
                    return
                if nomination["changes"]:
                    self._freeze_candidate(directory, nomination, progress, status_path)
                else:
                    if self._initial(directory, nomination):
                        progress.update(
                            state="approved", target=nomination["source"], message="沿用已通過的第二批結果"
                        )
                        tune_batch._atomic_write(status_path, progress)
                        return
                current = (read_freeze(directory) or {}).get("current") or {}
                _check(
                    current.get("version") == nomination["target_version"]
                    and current.get("code_sha256") == nomination["expected_code_sha256"],
                    "目標凍結版本或程式與提名不同",
                )
                progress.update(
                    target=_identity(current), state="qualifying", message="核對固定手數的正式調參網格"
                )
                tune_batch._atomic_write(status_path, progress)
        frozen = freeze_status(directory)
        _check(
            frozen["status"] == "frozen"
            and not frozen.get("deps_changed")
            and _identity(frozen) == progress["target"]
            and frozen["version"] == nomination["target_version"]
            and frozen["code_sha256"] == nomination["expected_code_sha256"]
            and _same_params(retune.read_defaults((directory / CODE_NAME).read_text()), nomination["params"]),
            "目前版本與鎖定的候選參數或指紋不同",
        )
        from .formal_tuning import _Registry

        match, fault = _Registry(self.root).find(code, current)
        _check(not fault, fault)
        if match:
            path, entry, prior, paused = match
            _check(not paused, "正式調優清單已暫停")
            _check(
                _identity(entry) == progress["target"]
                or (not nomination["changes"] and _existing_centre(directory, prior, progress["target"])),
                "已有不同來源的正式調優，請核對收據",
            )
        else:
            path = registration.register(
                self.root,
                directory,
                current,
                research_candidate={
                    "request_sha256": nomination["request_sha256"],
                    "params": nomination["params"],
                },
            )
        runner = tune_batch.TuneBatchRunner(
            path, repo_root=self.root, client=self.formal.client, progress=lambda _: None
        )
        # Historical plans contain unrelated strategies. Preserve their checkpoint entries and
        # advance only the strategy named by this explicit nomination.
        runner.entries = {code: runner.entries[code]}
        registered = runner.manifest.get("research_candidate")
        if nomination["changes"] or registered:
            _check(
                registered == {"request_sha256": nomination["request_sha256"], "params": nomination["params"]},
                "候選版本已有不同事前註冊清單",
            )
        self._drive(nomination, progress, status_path, runner)

    def _freeze_candidate(self, directory, nomination, progress, status_path):
        """Recover only the exact draft, verification and Git source announced before editing."""
        from ..stratgen import freeze
        from ..stratgen.sheet import normalized_text, set_status_and_freeze_log
        from ..screen.v2_upgrade import _validate_committed_reason

        old = nomination["source"]
        family, symbol = nomination["family_id"], nomination["symbol"]
        version_id = f"{directory.name}:v{nomination['target_version']}"
        current = (read_freeze(directory) or {}).get("current") or {}
        target_num = nomination["target_version"]

        def original(name):
            return registration._git(
                self.root,
                "cat-file",
                "blob",
                f"{nomination['source_commit']}:strategies/{directory.name}/{name}",
            ).stdout

        def intent():
            ledger = LineageLedger(locations(self.root)[3])
            ev = ledger.upgrade_intent(symbol, family, version_id)
            _check(ev and ev["rationale"] == nomination["rationale"], "此前凍結或申報不是本次人工提名")
            _validate_committed_reason(ev)
            return ev

        status = freeze_status(directory)
        if current.get("version") == old["version"] and status["status"] != "frozen":
            _check(
                progress.get("draft_sha256")
                and progress.get("draft_sheet_fingerprint")
                and (directory / "凍結.json").read_bytes() == original("凍結.json"),
                "中斷的凍結版本無法安全核對",
            )
            ev = intent()
            actual_sheet = (directory / SHEET_NAME).read_bytes()
            actual_code = (directory / CODE_NAME).read_bytes()
            verify = read_verify(directory) or {}
            _check(
                _hash(actual_sheet) in (_hash(original(SHEET_NAME)), progress["draft_sha256"])
                and _hash(actual_code) in (old["code_sha256"], nomination["expected_code_sha256"])
                and (
                    (directory / "校驗記錄.json").read_bytes() == original("校驗記錄.json")
                    or (verify.get("version"), verify.get("sheet_sha256"), verify.get("code_sha256"))
                    == (target_num, progress["draft_sheet_fingerprint"], nomination["expected_code_sha256"])
                ),
                "中斷後的策略檔案不是申報時的原件或此次預期產物",
            )
            if ev.get("bound"):
                _check(
                    verify.get("passed") is True and verify.get("version") == target_num,
                    "家族已綁定但凍結校驗收據缺漏",
                )
                freeze.freeze(directory)
                current = read_freeze(directory)["current"]
            else:
                for name in retune.BACKUP_FILES:
                    (directory / name).write_bytes(original(name))
        if current.get("version") == old["version"]:
            self._initial(directory, nomination)

            def prepared(sheet_text, source_text):
                _check(
                    _hash(source_text.encode()) == nomination["expected_code_sha256"],
                    "待寫入的候選實作與提名不符",
                )
                progress.update(
                    state="qualifying",
                    message="驗證提名參數並凍結待審版本",
                    draft_sha256=_hash(sheet_text.encode()),
                    draft_sheet_fingerprint=_hash(normalized_text(sheet_text).encode()),
                )
                tune_batch._atomic_write(status_path, progress)

            retune.retune(
                directory,
                nomination["changes"],
                reason=nomination["rationale"],
                symbol=symbol,
                expected_version=old["version"],
                today=nomination["created"][:10],
                before_write=prepared,
                progress=lambda _: None,
            )
            current = read_freeze(directory)["current"]
        _check(
            current.get("version") == target_num
            and current.get("code_sha256") == nomination["expected_code_sha256"]
            and current.get("sheet_sha256") == progress.get("draft_sheet_fingerprint"),
            "目前目標非本次預先登記的凍結產物",
        )
        ev = intent()
        _check(bool(ev.get("bound")), "人工提名尚未綁定到家族的凍結版本")
        validate_registered_upgrade(directory, symbol)
        if _hash((directory / SHEET_NAME).read_bytes()) == progress["draft_sha256"]:
            hist = read_freeze(directory)["history"]
            rows = [
                f"- v{h['version']}（{h['date']}）凍結。規則單指紋 `{h['sheet_sha256'][:16]}…`，"
                f"strategy.py 指紋 `{h['code_sha256'][:16]}…`，完整值見 凍結.json。"
                for h in hist
            ]
            new = set_status_and_freeze_log((directory / SHEET_NAME).read_text(), "已凍結", rows)
            _check(
                _hash(normalized_text(new).encode()) == current["sheet_sha256"],
                "完成凍結狀態顯示會改變規則指紋",
            )
            (directory / SHEET_NAME).write_text(new, encoding="utf-8")
        verify = read_verify(directory) or {}
        _check(
            verify.get("passed") is True and _identity(verify) == _identity(current),
            "待審候選缺少指定凍結版本的校驗收據",
        )
        try:
            tune_batch.commit_retuned(directory, {"from_version": old["version"], "to_version": target_num})
        except RuntimeError as exc:
            # The native Git writer can encounter a busy index after the verified freeze was persisted.
            raise registration.TuneRegistrationStorageError(str(exc)) from exc

    def _drive(self, nomination, progress, status_path, runner):
        code = nomination["code"]
        directory = self.root / "strategies" / code
        target = progress["target"]

        def choose(_, allowed):
            occupied = self.server.optimizer.occupied_workers()
            probes = {
                h["id"]: h
                for h in self.server.screen_worker_inventory()
                if h.get("state") == "ready" and h.get("enabled", True) and h.get("research_enabled", True)
            }
            from .screen_jobs import admissible

            for worker in [*(w for w in probes if admissible(probes[w])), "local"]:
                if (
                    worker in allowed
                    and worker not in occupied
                    and self.server.compute_pool.can_start(worker, "optimize", probe=probes.get(worker))
                ):
                    return worker
            return None

        def permit(c, v):
            if self.stop.is_set() or self.server._admission_closed or c != code or v != target["version"]:
                return False
            stage = runner.state["strategies"][code]
            chosen = (stage.get("plateau") or {}).get("params") or {}
            if any(nomination["params"].get(k) != value for k, value in chosen.items()):
                return False
            current = (read_freeze(directory) or {}).get("current") or {}
            if _identity(current) != target:
                return False
            return not self.formal._admission(
                directory,
                current,
                BatchOperations.screen_members(self.root / ".cache"),
                handoff=stage["phase"] == "screen",
            )

        runner.tick(choose_worker=choose, can_submit=permit)
        stage = runner.state["strategies"][code]
        phase = stage["phase"]
        chosen = (stage.get("plateau") or {}).get("params") or {}
        if phase in ("candidate_not_selected", "first_batch_fail") or any(
            nomination["params"].get(k) != v for k, v in chosen.items()
        ):
            progress.update(state="rejected", message="提名參數未由獨立的固定手數正式高原複核選中")
        elif phase == "error" and stage.get("resume"):
            # Transient candidate failures keep the nomination open; a retried batch resumes it.
            progress.update(state="qualifying", message="部分候選暫時失敗，等待重試後接續正式調參")
        elif phase in ("error", "refused"):
            progress.update(state="blocked", message=stage.get("error") or "正式調優程序無法完成")
        elif phase == "done":
            _check(
                tune_gate.untuned_b_reason(directory, target["version"]) is None, "缺少正式高原、調參或送篩收據"
            )
            receipt = stage["screen"]
            _check(_existing_centre(directory, stage, target), "篩選任務身分與提名不符")
            verdict = _approved_record(directory, target, nomination["family_id"], nomination["symbol"])
            if verdict is True:
                progress.update(state="approved", message="本版本已通過第二批驗證與正式篩選")
            elif verdict is False:
                progress.update(state="rejected", message="正式篩選未合格，保留原判")
            else:
                job = self.server.screen_jobs.get(code, target["version"], include_identity=True)
                from ..screen.core import read_record

                record = read_record(directory) or {}
                pending = (
                    _identity(record) == target
                    and (record.get("cohort") or {}).get("status") == "pending_cohort"
                )
                if receipt.get("state") == "recorded" and not job:
                    _check(_identity(record) == target, "正式篩選記錄的版本或指紋不符")
                    job_id = None
                    completed = True
                else:
                    _check(
                        job and _identity(job) == target and job.get("id") == receipt.get("job_id"),
                        "正式篩選任務或結果收據缺漏，暫停核對",
                    )
                    _check(
                        job["state"] in ("queued", "running", "done"),
                        "篩選任務已終止但缺少相符結果，暫停核對",
                    )
                    job_id = job["id"]
                    completed = job["state"] == "done"
                message = (
                    "統計篩選已完成，等待同批正式候選裁定與驗證收據核實"
                    if pending or completed
                    else "已送正式篩選，通過首批門檻才動用第二批驗證"
                )
                progress.update(state="screening", message=message, screen_job_id=job_id)
        else:
            progress.update(state="qualifying", message="正在以正式固定手數調參及複核所選參數")
        tune_batch._atomic_write(status_path, progress)

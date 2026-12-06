"""自動發現倉庫根下 strategies/<代號>/strategy.py。

約定：模塊裡有一個 Strategy 類和一個 DEFAULTS 字典。登記鍵就是目錄名（代號）。
- 只有規則單、還沒有 strategy.py 的目錄：跳過，不算錯。
- 加載失敗（語法錯、缺 Strategy/DEFAULTS、import 報錯……）：記進錯誤表，不影響其他策略。
模塊以 fx.strategies.ext_<代號> 的名字加載、包為 fx.strategies，
所以策略裡 `from ..indicators import sma` 這種相對寫法與 `from fx.indicators import sma` 等價。
"""
from __future__ import annotations

import importlib.util
import inspect
import os
import re
import sys
import traceback
from functools import wraps
from pathlib import Path
import json

from ..data.config import ROOT

# 環境變量 FX_STRATEGIES_DIR 可把策略目錄指到別處：策略生成流程讓代理在隔離的工作目錄裡跑
# `python -m fx strategy lint|verify <代號>` 時用它（見 src/fx/genflow/）。不設時就是倉庫根 strategies/。
STRATEGIES_DIR = Path(os.environ["FX_STRATEGIES_DIR"]).resolve() if os.environ.get("FX_STRATEGIES_DIR") else ROOT / "strategies"
CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")
PACKAGE = "fx.strategies"
REVIEWED_SHADOW_COT_EXTENSION_SHA256 = "d548d4780693bfd608a800196d55e337c883e47293159fb4a873bd233a13b7c2"


class StrategyLoadError(Exception):
    pass


def open_live_cot_store(binding: dict, *, index_sha256: str | None = None,
                        extension_manifest_sha256: str | None = None):
    """Open a worker-local composite feed using only the code-authorized feed id."""
    from ..data import config
    from ..data.cot import CotStore
    from ..data.cot_live import CotLiveStore

    base_sha = binding.get("cot_data_manifest_sha256")
    release_policy = binding.get("release_time_policy")
    feed_id = binding.get("cot_live_feed_id")
    if (not isinstance(base_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", base_sha)
            or not isinstance(feed_id, str) or not re.fullmatch(r"[0-9a-f]{64}", feed_id)):
        raise StrategyLoadError("COT shadow binding lacks a valid pinned history/feed identity")
    cot_root = config.cot_data_dir()
    if cot_root.is_symlink():
        raise StrategyLoadError("worker COT root must not be a symlink")
    live_root = cot_root / "live" / feed_id
    if (cot_root / "live").is_symlink() or live_root.is_symlink():
        raise StrategyLoadError("worker COT live feed path must not be a symlink")
    history = CotStore.from_manifest_sha(cot_root, base_sha,
                                         release_time_policy=release_policy)
    store = CotLiveStore(history, live_root, index_sha256=index_sha256,
                         release_time_policy=release_policy)
    if (getattr(store, "feed_id", None) or getattr(store, "live_feed_id", None)) != feed_id or store.base_manifest_sha256 != base_sha:
        raise StrategyLoadError("worker COT live feed does not match frozen source binding")
    if extension_manifest_sha256 is not None:
        if extension_manifest_sha256 != REVIEWED_SHADOW_COT_EXTENSION_SHA256:
            raise StrategyLoadError("shadow COT extension is not the reviewed immutable manifest")
        from ..data.cot_extension import CotExtensionStore
        extension = CotStore.from_manifest_sha(cot_root, extension_manifest_sha256,
                                               release_time_policy=release_policy)
        store = CotExtensionStore(history, extension, live_store=store,
            expected_base_manifest_sha256=base_sha,
            expected_extension_manifest_sha256=extension_manifest_sha256,
            expected_live_manifest_sha256=index_sha256,
            release_time_policy=release_policy)
    return _attach_cot_warmup(store, binding)


def _attach_cot_warmup(store, binding: dict):
    prefix_sha = binding.get("cot_warmup_manifest_sha256")
    if prefix_sha is None:
        return store
    from ..data import config
    from ..data.cot import CotStore
    from ..data.cot_context import normalize_requirements
    from ..data.cot_prefix import CotWarmupStore

    requirements = normalize_requirements(binding.get("requirements"))
    allowed = [req for req in requirements if req.get("minimum_history_reports", 1) > 1
               or any(field.startswith("change_") for field in req.get("fields", ()))]
    if not allowed:
        raise StrategyLoadError("COT warmup SHA is bound but no source requirement needs prior reports")
    root = config.cot_data_dir()
    if root.is_symlink() or (root / "snapshots").is_symlink():
        raise StrategyLoadError("worker COT warmup paths must not be symlinks")

    release_policy = getattr(store, "release_time_policy", None)

    def load_pinned(digest):
        return CotStore.from_manifest_sha(root, digest,
                                          release_time_policy=release_policy)

    try:
        return CotWarmupStore(store, prefix_sha, allowed, load_pinned)
    except (TypeError, ValueError) as exc:
        raise StrategyLoadError(f"COT warmup binding cannot be opened safely: {exc}") from None


def peek_live_cot_head_sha256(binding: dict) -> str:
    """Hash the small local HEAD envelope without loading its source timeline.

    A caller may skip expensive timeline reconstruction only when this exact
    current-head hash matches a previously verified run pin. A changed head is
    always reopened through CotLiveStore's complete chain/source validation.
    """
    import hashlib
    from ..data import config
    from ..data.cot_live import _genesis

    base_sha = binding.get("cot_data_manifest_sha256")
    feed_id = binding.get("cot_live_feed_id")
    if (not isinstance(base_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", base_sha)
            or not isinstance(feed_id, str) or not re.fullmatch(r"[0-9a-f]{64}", feed_id)):
        raise StrategyLoadError("COT shadow binding lacks a valid history/feed identity")
    root = config.cot_data_dir()
    live_root = root / "live" / feed_id
    head_path = live_root / "HEAD.json"
    if root.is_symlink() or (root / "live").is_symlink() or live_root.is_symlink() or head_path.is_symlink():
        raise StrategyLoadError("worker COT cache paths must not be symlinks")
    if not head_path.exists():
        return hashlib.sha256(_genesis(base_sha)).hexdigest()
    raw = head_path.read_bytes()
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise StrategyLoadError("COT live HEAD is unreadable") from exc
    if (not isinstance(value, dict) or value.get("schema") != "fx-cot-live-head-v1"
            or value.get("base_manifest_sha256") != base_sha
            or type(value.get("sequence")) is not int
            or not isinstance(value.get("releases"), list)
            or value["sequence"] != len(value["releases"])):
        raise StrategyLoadError("COT live HEAD does not match frozen binding")
    if raw != json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                         allow_nan=False).encode("utf-8"):
        raise StrategyLoadError("COT live HEAD is not canonical JSON")
    return hashlib.sha256(raw).hexdigest()


def open_second_round_cot_store(binding: dict, extension_manifest_sha256: str, *,
                                live_index_sha256: str | None = None):
    """Pin the authorized base, reviewed historical extension, and live HEAD for one request.

    The extension lives under a worker-local trusted cache root. Its path and digest are
    selected by coordinator configuration, never by a strategy or job request.
    """
    from ..data import config
    from ..data.cot import CotStore
    from ..data.cot_extension import CotExtensionStore
    from ..data.cot_live import CotLiveStore

    base_sha = binding.get("cot_data_manifest_sha256")
    release_policy = binding.get("release_time_policy")
    if (not isinstance(base_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", base_sha)
            or not isinstance(extension_manifest_sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", extension_manifest_sha256)):
        raise StrategyLoadError("second-round COT needs pinned base and extension manifest SHAs")
    cot_root = config.cot_data_dir()
    extension_root = cot_root
    feed_id = binding.get("cot_live_feed_id")
    live_root = cot_root / "live" / str(feed_id)
    for path in (cot_root, cot_root / "snapshots", cot_root / "live", live_root):
        if path.is_symlink():
            raise StrategyLoadError("second-round COT cache paths must not be symlinks")
    if not live_root.is_dir() or not (live_root / "HEAD.json").is_file():
        raise StrategyLoadError("second-round COT requires an already installed live HEAD; it will not create one")
    history = CotStore.from_manifest_sha(cot_root, base_sha,
                                         release_time_policy=release_policy)
    extension = CotStore.from_manifest_sha(extension_root, extension_manifest_sha256,
                                           release_time_policy=release_policy)
    if ((extension._manifest.get("build_info") or {}).get("extension_of_base_manifest_sha256") != base_sha):
        raise StrategyLoadError("second-round COT extension is not built from the frozen base")
    live = CotLiveStore(history, live_root, index_sha256=live_index_sha256,
                        release_time_policy=release_policy)
    if getattr(live, "feed_id", None) != feed_id:
        raise StrategyLoadError("second-round COT live feed differs from the frozen source binding")
    store = CotExtensionStore(history, extension, live_store=live,
        expected_base_manifest_sha256=base_sha,
        expected_extension_manifest_sha256=extension_manifest_sha256,
        expected_live_manifest_sha256=live_index_sha256,
        release_time_policy=release_policy)
    return _attach_cot_warmup(store, binding)


def module_name(code: str) -> str:
    return f"{PACKAGE}.ext_{code}"


def load_module(code_dir: Path):
    """執行 strategy.py 並返回模塊；失敗拋 StrategyLoadError（中文說明）。"""
    code_dir = Path(code_dir)
    code = code_dir.name
    path = code_dir / "strategy.py"
    if not CODE_RE.fullmatch(code):
        raise StrategyLoadError(f"目錄名 {code!r} 不是合法代號（小寫英文開頭，只含小寫英文、數字、底線）")
    if not path.is_file():
        raise StrategyLoadError(f"{code}：沒有 strategy.py")
    name = module_name(code)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = PACKAGE
    old = sys.modules.get(name)
    sys.modules[name] = mod                       # dataclass 等需要在 sys.modules 裡找得到模塊
    try:
        spec.loader.exec_module(mod)
    except SyntaxError as e:
        _restore(name, old)
        raise StrategyLoadError(f"{code}：strategy.py 第 {e.lineno} 行語法錯誤：{e.msg}") from None
    except Exception as e:
        _restore(name, old)
        tb = traceback.extract_tb(e.__traceback__)
        where = next((f"第 {f.lineno} 行" for f in reversed(tb) if f.filename == str(path)), "")
        raise StrategyLoadError(f"{code}：加載 strategy.py 時出錯{('（' + where + '）') if where else ''}："
                                f"{type(e).__name__}: {e}") from None
    cls = getattr(mod, "Strategy", None)
    defaults = getattr(mod, "DEFAULTS", None)
    if not isinstance(cls, type):
        _restore(name, old)
        raise StrategyLoadError(f"{code}：strategy.py 裡沒有 Strategy 類")
    if not isinstance(defaults, dict):
        _restore(name, old)
        raise StrategyLoadError(f"{code}：strategy.py 裡沒有 DEFAULTS 字典")
    if not callable(getattr(cls, "on_bar", None)):
        _restore(name, old)
        raise StrategyLoadError(f"{code}：Strategy 類沒有 on_bar 方法")
    mod.Strategy = _with_declared_params(cls, defaults)
    return mod


def _with_declared_params(cls, defaults):
    """Expose accepted frozen parameters to the registry, backtest ledger and optimizer."""
    @wraps(cls, updated=())
    class Strategy(cls):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            # Some implementations keep only execution fields such as self.span.
            # Keep a strategy's own normalized params whenever it exposes them.
            if not hasattr(self, "params"):
                supplied = kwargs
                if args:
                    supplied = {**inspect.signature(cls).bind_partial(*args).arguments, **kwargs}
                values = dict(defaults)
                for name in defaults.keys() & supplied.keys():
                    value = supplied[name]
                    # The CLI parses an integral spelling such as 5.0 written as '5' as int.
                    if type(defaults[name]) is float and type(value) is int:
                        value = float(value)
                    elif type(defaults[name]) is int and type(value) is float and value.is_integer():
                        value = int(value)
                    values[name] = value
                object.__setattr__(self, "params", values)

    return Strategy


def _restore(name, old):
    if old is None:
        sys.modules.pop(name, None)
    else:
        sys.modules[name] = old


def load_class(code_dir: Path, *, cot_binding: dict | None = None, cot_store=None):
    cls = load_module(code_dir).Strategy
    requirements = getattr(cls, "COT_REQUIREMENTS", None)
    code_dir = Path(code_dir)
    frozen_binding = state_binding = None
    freeze_path = code_dir / "凍結.json"
    state_path = code_dir / "流程狀態.json"
    try:
        if freeze_path.is_file() and not freeze_path.is_symlink():
            frozen = json.loads(freeze_path.read_text(encoding="utf-8"))
            frozen_binding = ((frozen.get("current") or {}).get("cot_binding")
                              if isinstance(frozen, dict) else None)
        if state_path.is_file() and not state_path.is_symlink():
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state_binding = ((state.get("source_capture") or {}).get("cot_binding")
                             or (state.get("origin") or {}).get("cot_binding"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise StrategyLoadError(f"{code_dir.name}：COT 來源／凍結綁定無法讀取：{exc}") from None
    if frozen_binding is not None and state_binding is not None and frozen_binding != state_binding:
        raise StrategyLoadError(f"{code_dir.name}：凍結 COT 綁定與來源收件綁定不一致")
    saved_binding = frozen_binding or state_binding
    if cot_binding is not None and saved_binding is not None and cot_binding != saved_binding:
        raise StrategyLoadError(f"{code_dir.name}：呼叫端 COT 綁定與凍結／收件來源不同")
    binding = cot_binding or saved_binding
    if requirements is None:
        if binding is not None:
            raise StrategyLoadError(f"{code_dir.name}：來源要求 COT，但 Strategy 未宣告 COT_REQUIREMENTS")
        return cls
    try:
        from ..data import config
        from ..data.cot import CotStore
        from ..data.cot_context import CotContextError, adapt_strategy, normalize_requirements
        from ..inbox.cot_eligibility import verify_binding, verify_source_binding
        from ..stratgen.freeze import FREEZE_NAME

        if not isinstance(binding, dict) or not verify_binding(binding):
            raise ValueError("COT 策略缺少來源逐鍵核准的凍結／收件綁定")
        if state_binding is not None and not verify_source_binding(code_dir, binding):
            raise ValueError("收件封存原件與 COT 來源逐鍵授權不一致")
        declared = [dict(item) for item in normalize_requirements(requirements)]
        normalized_binding = [dict(item) for item in normalize_requirements(binding.get("requirements"))]
        if json.dumps(declared, ensure_ascii=False, sort_keys=True, separators=(",", ":")) != \
                json.dumps(normalized_binding, ensure_ascii=False, sort_keys=True, separators=(",", ":")):
            raise ValueError("策略 COT_REQUIREMENTS 與來源逐鍵核准契約不同")
        if cot_store is not None:
            from ..data.cot_extension import CotExtensionStore
            from ..data.cot_live import CotLiveStore
            from ..data.cot_prefix import CotWarmupStore
            if not isinstance(cot_store, (CotStore, CotLiveStore, CotExtensionStore, CotWarmupStore)):
                raise ValueError("COT store must be a verified snapshot or trusted COT timeline")
            if isinstance(cot_store, CotStore) and not cot_store.verify_sources:
                raise ValueError("COT snapshot source verification is disabled")
        release_policy = binding.get("release_time_policy")
        if release_policy not in (None, "ny_next_session_open_v1"):
            raise ValueError("凍結 COT release-time policy is unsupported")
        store = cot_store or CotStore.from_manifest_sha(
            config.cot_data_dir(), binding["cot_data_manifest_sha256"],
            release_time_policy=release_policy)
        base_sha = getattr(store, "base_manifest_sha256", None) or getattr(store, "manifest_sha256", None)
        if base_sha != binding.get("cot_data_manifest_sha256"):
            raise ValueError("本機 COT 資料 manifest 與來源核准版本不同")
        if getattr(store, "release_time_policy", None) != release_policy:
            raise ValueError("本機 COT reader 的發布時段政策與凍結綁定不同")
        expected_feed = binding.get("cot_live_feed_id")
        actual_feed = getattr(store, "feed_id", None) or getattr(store, "live_feed_id", None)
        if expected_feed is not None and actual_feed is not None and actual_feed != expected_feed:
            raise ValueError("COT live feed identity 與逐鍵核准契約不同")
        from ..data.cot_prefix import CotWarmupStore
        if not isinstance(store, CotWarmupStore):
            store = _attach_cot_warmup(store, binding)
    except Exception as exc:
        raise StrategyLoadError(f"{Path(code_dir).name}：COT 契約或核實資料不可用：{exc}") from None

    class CotBoundStrategy(cls):
        COT_REQUIREMENTS = requirements

        def __init__(self, *args, **kwargs):
            object.__setattr__(self, "_cot_delegate", adapt_strategy(cls(*args, **kwargs), store))

        def on_bar(self, ctx):
            return self._cot_delegate.on_bar(ctx)

        def cot_evidence(self, *, include_actions=False):
            return self._cot_delegate.evidence(include_actions=include_actions)

        def __getattr__(self, name):
            return getattr(self._cot_delegate._strategy, name)

    CotBoundStrategy.__name__ = cls.__name__
    CotBoundStrategy.__qualname__ = cls.__qualname__
    CotBoundStrategy.__module__ = cls.__module__
    return CotBoundStrategy


def discover(root: Path = STRATEGIES_DIR, reserved=()) -> tuple[dict, dict]:
    """返回 ({代號: Strategy 類}, {代號: 加載失敗的原因})。沒有 strategy.py 的目錄不出現在任何一邊。"""
    found, errors = {}, {}
    root = Path(root)
    if not root.is_dir():
        return found, errors
    for d in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith((".", "_"))):
        if not (d / "strategy.py").is_file():
            continue
        if d.name in reserved:
            errors[d.name] = f"{d.name}：與內置策略重名，請換一個代號"
            continue
        try:
            found[d.name] = load_class(d)
        except StrategyLoadError as e:
            errors[d.name] = str(e)
    return found, errors

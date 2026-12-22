"""高原中心選參（2026-11-23 篩選改進計劃第二節 B 類第 3 步、第七節裁定）。

只吃調參段成績，純函數，不讀檔、不跑回測。

定義（用戶 11-23 裁定＋本模組的明確化）：
- 網格點 = 各搜尋軸取值的笛卡兒積；每軸按數值升序排，索引空間裡相鄰取值相差一格。
- 鄰居 = 每個搜尋軸上索引差都不超過該軸半徑的其他網格點（不含自己）；該軸半徑 =
  min(``radius``（預設 2）, max(1, (檔數 − 1) // 2))，即 3 檔用 ±1、5 檔以上用 ±2。單軸、邊角點自然只有較少的鄰居。
- 「賺錢」= 有成績、筆數 ≥ ``min_trades``（B 類調參段最少 20 筆）且每筆期望（點）> 0。
  成績缺失（回測失敗或網格點沒跑到）與筆數不足的點一律算不賺錢。
- 合格中心 = 自己賺錢，且至少有一個鄰居，且賺錢鄰居佔全部鄰居 ≥ ``min_fraction``（70%）。
  沒有任何鄰居（整個網格只有一個點）無從判斷高原，不合格。
- 鄰域平均 = 中心加全部鄰居的每筆期望平均；計平均時，缺失成績算 0，
  筆數不足的點算 min(期望, 0)（不能用樣本不足的正數拉高平均，但虧損照算）。
- 多個合格中心時取鄰域平均最高者；並列時取離預設值最近者（各軸 |值−預設| ÷ 軸跨度 之和；
  軸只有一個值時該軸距離記 0），再並列按各軸索引的字典序取最小者。完全確定。
- 沒有合格中心 ⟹ 第一批不合格（status="first_batch_fail"）。

類別型參數（布林開關、字串選項）不調：軸上出現非數字值直接拒絕。
"""
from __future__ import annotations

import itertools
import math

FIRST_BATCH_FAIL = "first_batch_fail"
SELECTED = "selected"


def _is_number(value) -> bool:
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and math.isfinite(float(value)))


def _key(params: dict, names: list[str]) -> tuple:
    return tuple(float(params[n]) for n in names)


def normalize_axes(axes: dict) -> dict[str, list]:
    """驗證搜尋軸：非空、純數字、無重複；返回按數值升序的副本。"""
    if not isinstance(axes, dict) or not axes:
        raise ValueError("至少要有一個搜尋軸")
    out = {}
    for name, values in axes.items():
        if not isinstance(name, str) or not name:
            raise ValueError("參數名不對")
        if not isinstance(values, (list, tuple)) or not values:
            raise ValueError(f"{name} 的網格不能為空")
        if not all(_is_number(v) for v in values):
            raise ValueError(f"{name} 是類別型參數或含非數字取值；類別型參數不調")
        if len({float(v) for v in values}) != len(values):
            raise ValueError(f"{name} 的網格有重複取值")
        out[name] = sorted(values, key=float)
    return out


def _profitable(row: dict | None, min_trades: int) -> bool:
    if row is None or row.get("balance_depletion"):
        return False
    e, n = row.get("expectancy_pips"), row.get("n_trades")
    return _is_number(e) and _is_number(n) and n >= min_trades and e > 0


def _avg_value(row: dict | None, min_trades: int) -> float:
    if row is None:
        return 0.0
    e, n = row.get("expectancy_pips"), row.get("n_trades")
    if not _is_number(e):
        return 0.0
    if row.get("balance_depletion") or not _is_number(n) or n < min_trades:
        return min(float(e), 0.0)
    return float(e)


def select_plateau_centre(axes: dict, cases: list[dict], *, default: dict | None = None,
                          min_trades: int = 20, radius: int = 2, min_fraction: float = 0.7) -> dict:
    """在網格上選高原中心。

    ``axes``：{參數: [取值...]}，只含搜尋軸。
    ``cases``：每組 {"params": {...}, "expectancy_pips": float|None, "n_trades": int}；
    params 可含非搜尋參數（忽略），但搜尋軸的值必須齊全。不在網格上的組合（例如網格外的基準）忽略。
    ``default``：凍結版本的預設值，只用於並列時的「離預設最近」。

    返回 {"status": "selected"|"first_batch_fail", "params": {...}|None, "centre": {...}|None,
          "points": [每個網格點的判讀]}。
    """
    if not isinstance(radius, int) or radius < 1:
        raise ValueError("radius 至少為 1")
    if not 0 < min_fraction <= 1:
        raise ValueError("min_fraction 須在 (0, 1]")
    axes = normalize_axes(axes)
    names = list(axes)
    default = default or {}
    rows: dict[tuple, dict] = {}
    for case in cases:
        params = case.get("params") or {}
        if any(n not in params or not _is_number(params[n]) for n in names):
            raise ValueError("成績缺少搜尋軸的參數值")
        k = _key(params, names)
        if k in rows:
            raise ValueError(f"同一網格點有兩份成績：{dict(zip(names, k))}")
        rows[k] = case

    index_of = {n: {float(v): i for i, v in enumerate(axes[n])} for n in names}
    grid = list(itertools.product(*(range(len(axes[n])) for n in names)))
    by_idx = {}
    for idx in grid:
        values = tuple(float(axes[n][i]) for n, i in zip(names, idx))
        by_idx[idx] = rows.get(values)   # 網格外的成績（如不在網格上的基準）自然取不到

    spans = {n: float(axes[n][-1]) - float(axes[n][0]) for n in names}

    def distance_to_default(idx) -> float:
        total = 0.0
        for n, i in zip(names, idx):
            if n in default and _is_number(default[n]) and spans[n] > 0:
                total += abs(float(axes[n][i]) - float(default[n])) / spans[n]
        return total

    # 每軸半徑按網格大小自適應（用戶 2026-11-23 裁定）：min(radius, 檔數減一後的一半，至少 1)。
    # 3 檔的軸用 ±1，5 檔以上用 ±2；否則 3 檔 ±2 會把整個網格當鄰居，人人鄰域平均相同、恆選預設值。
    axis_radius = [min(radius, max(1, (len(axes[n]) - 1) // 2)) for n in names]
    points = []
    for idx in grid:
        neigh = [j for j in grid if j != idx and all(abs(a - b) <= r for a, b, r in zip(idx, j, axis_radius))]
        row = by_idx[idx]
        own = _profitable(row, min_trades)
        n_prof = sum(_profitable(by_idx[j], min_trades) for j in neigh)
        frac = n_prof / len(neigh) if neigh else None
        avg = (_avg_value(row, min_trades) + sum(_avg_value(by_idx[j], min_trades) for j in neigh)) / (1 + len(neigh))
        eligible = own and bool(neigh) and frac >= min_fraction - 1e-12
        points.append({
            "params": {n: axes[n][i] for n, i in zip(names, idx)}, "index": list(idx),
            "expectancy_pips": None if row is None else row.get("expectancy_pips"),
            "n_trades": None if row is None else row.get("n_trades"),
            "missing": row is None, "profitable": own, "n_neighbours": len(neigh),
            "n_profitable_neighbours": n_prof, "profitable_fraction": frac,
            "neighbourhood_mean_pips": avg, "distance_to_default": distance_to_default(idx),
            "eligible": eligible,
        })
    eligible = [p for p in points if p["eligible"]]
    rules = {"radius": radius, "axis_radius": dict(zip(names, axis_radius)),
             "min_fraction": min_fraction, "min_trades": min_trades}
    if not eligible:
        return {"status": FIRST_BATCH_FAIL, "params": None, "centre": None, "points": points, "rules": rules}
    best = min(eligible, key=lambda p: (-p["neighbourhood_mean_pips"], p["distance_to_default"], tuple(p["index"])))
    return {"status": SELECTED, "params": dict(best["params"]), "centre": best, "points": points, "rules": rules}


def select_fixed_baseline(cases: list[dict], *, min_trades: int = 20, radius: int = 2,
                          min_fraction: float = 0.7) -> dict:
    """凍結版本沒有可調數值參數（登記的核心網格為空）時的選參：只看凍結預設值那一組基準。

    用戶 2026-12-08 裁定：不滯留，直接以凍結預設值在調參段回測一次。判準與高原的「賺錢」相同
    （筆數 ≥ ``min_trades`` 且每筆期望 > 0）：賺錢 ⟹ 選定、參數不變（params 為空）；否則第一批不合格。
    沒有鄰居可言，所以不看 ``min_fraction``；返回結構與 :func:`select_plateau_centre` 相同。
    """
    if len(cases) > 1 or any(not case.get("baseline") for case in cases):
        raise ValueError("固定參數只應有凍結預設值的基準一組成績")
    row = cases[0] if cases else None
    own = _profitable(row, min_trades)
    point = {"params": {}, "index": [],
             "expectancy_pips": None if row is None else row.get("expectancy_pips"),
             "n_trades": None if row is None else row.get("n_trades"),
             "missing": row is None, "profitable": own, "n_neighbours": 0, "n_profitable_neighbours": 0,
             "profitable_fraction": None, "neighbourhood_mean_pips": _avg_value(row, min_trades),
             "distance_to_default": 0.0, "eligible": own}
    rules = {"radius": radius, "axis_radius": {}, "min_fraction": min_fraction, "min_trades": min_trades,
             "fixed_baseline": True}
    if not own:
        return {"status": FIRST_BATCH_FAIL, "params": None, "centre": None, "points": [point], "rules": rules}
    return {"status": SELECTED, "params": {}, "centre": point, "points": [point], "rules": rules}


def select_registered(axes: dict, cases: list[dict], *, default: dict | None = None,
                      min_trades: int = 20, radius: int = 2, min_fraction: float = 0.7) -> dict:
    """事前登記的核心網格選參：核心為空（固定參數）走基準判準，否則走高原中心。"""
    if isinstance(axes, dict) and not axes:
        return select_fixed_baseline(cases, min_trades=min_trades, radius=radius, min_fraction=min_fraction)
    return select_plateau_centre(axes, cases, default=default, min_trades=min_trades, radius=radius,
                                 min_fraction=min_fraction)

"""Primary-agent independent audit; no production feature/quality imports."""
import hashlib
import json
from pathlib import Path
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / ".cache/acceptance/regime-v3-20261119"
OUT.mkdir(parents=True, exist_ok=True)
results = {}
x = np.arange(120, dtype=float)
X = np.column_stack((np.ones(120), x))
inv = np.linalg.inv(X.T @ X)
for symbol in ('EURUSD', 'XAUUSD'):
    directory = ROOT / 'reports/regime/v3' / symbol / 'H4'
    files = sorted(directory.glob('20??.parquet'))
    assert {p.stem for p in files} <= {str(y) for y in range(2015, 2021)}
    df = pd.concat([pd.read_parquet(p) for p in files], ignore_index=True).sort_values('close_time').reset_index(drop=True)
    t = pd.to_datetime(df.close_time, utc=True)
    assert ((t >= pd.Timestamp('2015-01-01', tz='UTC')) & (t < pd.Timestamp('2021-01-01', tz='UTC'))).all()
    close = df.mid_close.to_numpy(float)
    valid = df.complete.to_numpy(bool) & df.valid_observation.to_numpy(bool) & np.isfinite(close) & (close > 0)
    indices = np.flatnonzero(valid)
    segments = df.segment_id.to_numpy()
    samples = {'strong': [], 'weak': []}
    for pos, i in enumerate(indices):
        q = df.iloc[i].quadrant
        if pd.isna(q):
            continue
        future = indices[pos+1:pos+121]
        if len(future) != 120 or not np.all(segments[future] == segments[i]):
            continue
        y = np.log(close[future])
        beta = np.linalg.lstsq(X, y, rcond=None)[0]
        residual = y - X @ beta
        sse = float(residual @ residual)
        if sse <= 0:
            continue
        stderr = np.sqrt((sse / 118) * inv[1, 1])
        value = abs(float(beta[1] / stderr))
        if np.isfinite(value):
            samples['strong' if str(q).startswith('trend_strong_') else 'weak'].append(value)
    s, w = np.array(samples['strong']), np.array(samples['weak'])
    ratio = float(s.mean() / w.mean()) if len(s) and len(w) and w.mean() else None
    ranks = pd.Series(np.r_[s, w]).rank(method='average').to_numpy()
    auc = float((ranks[:len(s)].sum() - len(s)*(len(s)+1)/2)/(len(s)*len(w))) if len(s) and len(w) else None
    results[symbol] = {'strong_count':len(s), 'weak_count':len(w), 'strong_mean':float(s.mean()), 'weak_mean':float(w.mean()), 'mean_ratio':ratio, 'mann_whitney_auc':auc, 'context_sha256':{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in files}, 'method':'Independent numpy.linalg.lstsq with intercept; covariance inverse(X.T X)*SSE/118; pooled average-rank Mann–Whitney U. Next120 excludes current, same segment, valid H4 only.'}
(OUT/'independent-audit.json').write_text(json.dumps(results, ensure_ascii=False, indent=2, sort_keys=True)+'\n')
print(json.dumps(results, ensure_ascii=False, indent=2, sort_keys=True))

"""Doc 7.7: does 7974 under-react to USDJPY? Train only. Usage: python -m src.rulebt.fx7974"""
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from src.rulebt.checks import log_experiment
from src.rulebt.data import load_frame, split_window

CODE, W, COST = "79740", 20, 0.001


def series(root: Path) -> pd.DataFrame:
    fr = load_frame("train", root, codes=(CODE,))
    p = fr.set_index("Date")["c"].ffill()
    tpx = pd.read_parquet(root / "jquants/indices_bars_daily.parquet").query("Code == '0000'")
    tpx = tpx.assign(Date=pd.to_datetime(tpx["Date"])).set_index("Date")["C"].sort_index()
    fx = pd.read_parquet(root / "fx/usdjpy_yahoo_daily.parquet").set_index("Date")["Close"].dropna().sort_index()
    d = pd.DataFrame({"p": p, "tpx": tpx.reindex(p.index).ffill()})
    # FX known at the Tokyo close of D: the last Yahoo daily bar dated strictly before D
    fxd = fx.copy()
    fxd.index = fxd.index + pd.Timedelta(days=1)  # bar dated D-1 becomes usable on D
    d["fx"] = fxd.reindex(fxd.index.union(d.index)).ffill().reindex(d.index)
    d["in_window"] = fr.set_index("Date")["in_window"]
    for n in (5, W):
        d[f"ex{n}"] = d["p"] / d["p"].shift(n) - d["tpx"] / d["tpx"].shift(n)
        d[f"fx{n}"] = d["fx"] / d["fx"].shift(n) - 1
        d[f"fex{n}"] = d["p"].shift(-n) / d["p"] - d["tpx"].shift(-n) / d["tpx"]  # NaN past the split end
    # expanding beta from non-overlapping 20-day windows that ended on or before D
    pts = d.iloc[W::W][["ex20", "fx20"]].dropna()
    beta = pd.Series(np.nan, index=d.index)
    for i in range(12, len(pts) + 1):
        x, y = pts["fx20"].iloc[:i], pts["ex20"].iloc[:i]
        beta.loc[pts.index[i - 1]] = np.polyfit(x, y, 1)[0]
    d["beta"] = beta.ffill()
    d["M"] = d["beta"] * d["fx20"] - d["ex20"]
    d["M_sd"] = d["M"].expanding(min_periods=60).std().shift(1)
    return d


def corr_t(x: pd.Series, y: pd.Series) -> dict:
    z = pd.concat([x, y], axis=1).dropna()
    r = z.iloc[:, 0].corr(z.iloc[:, 1])
    n = len(z)
    return {"n": n, "corr": float(r), "t": float(r * np.sqrt((n - 2) / (1 - r * r)))}


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    root = Path("data")
    d = series(root)
    w = d[d["in_window"].fillna(False).astype(bool)]
    res = {}
    # H1: contemporaneous sensitivity over the whole train window, non-overlapping
    pts = w.iloc[::W]
    x, y = pts["fx20"], pts["ex20"]
    ok = x.notna() & y.notna()
    b, a = np.polyfit(x[ok], y[ok], 1)
    resid = y[ok] - (a + b * x[ok])
    se = resid.std(ddof=2) / (x[ok].std(ddof=1) * np.sqrt(ok.sum() - 1))
    res["H1_beta"] = {"beta": float(b), "t": float(b / se), "n": int(ok.sum())}
    # H2 (main): M -> next 20-day excess, non-overlapping
    res["H2"] = corr_t(pts["M"], pts["fex20"])
    res["H2_by_year"] = {int(yr): float(g["M"].corr(g["fex20"])) for yr, g in w.groupby(w.index.year)}
    res["side"] = {"fx5->fex5": corr_t(w.iloc[::5]["fx5"], w.iloc[::5]["fex5"]),
                   "fx20->fex20": corr_t(pts["fx20"], pts["fex20"])}
    # rule
    trades, i, idx = [], 0, list(w.index)
    while i < len(idx):
        r = w.iloc[i]
        if pd.notna(r["M"]) and pd.notna(r["M_sd"]) and r["M"] > r["M_sd"] and pd.notna(r["fex20"]):
            j = i + W
            raw = w["p"].iloc[j] / r["p"] - 1
            trades.append({"entry": idx[i].date(), "M_sd": float(r["M"] / r["M_sd"]), "raw": float(raw - 2 * COST),
                           "excess": float(r["fex20"] - 2 * COST)})
            i = j
        else:
            i += 1
    tr = pd.DataFrame(trades)
    pool = w["fex20"].dropna()
    rng = np.random.default_rng(7)
    rand = np.array([pool.sample(len(tr), random_state=rng.integers(1 << 31)).mean() - 2 * COST for _ in range(1000)]) if len(tr) else np.array([])
    res["rule"] = {"n": int(len(tr)), "excess_net": float(tr["excess"].mean()) if len(tr) else None,
                   "raw_net": float(tr["raw"].mean()) if len(tr) else None,
                   "win": float((tr["excess"] > 0).mean()) if len(tr) else None,
                   "random_mean": float(rand.mean()) if len(rand) else None,
                   "p_value": float((1 + (rand >= tr["excess"].mean()).sum()) / 1001) if len(tr) else None,
                   "trades": trades}
    res["context"] = {"all_20d_excess_mean": float(pool.mean()), "buy_hold_7974_ann": float(
        (w["p"].iloc[-1] / w["p"].iloc[0]) ** (245 / len(w)) - 1), "topix_ann": float((w["tpx"].iloc[-1] / w["tpx"].iloc[0]) ** (245 / len(w)) - 1)}
    log_experiment(root, {"strategy": "fx7974", "kind": "train_study", "split": "train", "params": {"W": W, "cost": COST},
                          "result": {k: v for k, v in res.items() if k != "rule"} | {"rule": {k: v for k, v in res["rule"].items() if k != "trades"}}})
    (root / "rulebt/reports/fx7974_train.json").write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(json.dumps(res, ensure_ascii=False, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

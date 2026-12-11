"""Buy at the close on a down day, sell the next day (doc 7.4). Baseline plus a LightGBM walk-forward inside
train. Usage: python -m src.rulebt.dipbuy [--split train]"""
import argparse
import json
import sys
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

from src.rulebt.checks import log_experiment
from src.rulebt.data import code_pos, lag, load_frame
from src.rulebt.strategies import atr, close_ff, roll_valid, rsi, sma

SIDE_COST = 0.001
TOP_K = 10
TEST_YEARS = (2019, 2020, 2021, 2022)
PARAMS = dict(objective="regression", learning_rate=0.05, num_leaves=31, min_data_in_leaf=200,
              feature_fraction=0.8, bagging_fraction=0.8, bagging_freq=1, verbose=-1, seed=7)
ROUNDS = 300
FEATURES = ["r1", "r_oc", "gap", "ibs", "r5", "r20", "d_ma5", "d_ma20", "d_ma60", "rsi2", "rsi14", "atr_pct",
            "range_atr", "vol_ratio", "ln_va20", "mkt", "rel", "dow"]


def build(fr: pd.DataFrame, all_dates: bool = False) -> pd.DataFrame:
    """all_dates: keep rows before the split window too (to train on earlier years)."""
    pos = code_pos(fr)
    cf = close_ff(fr)
    pc = lag(cf, pos, 1)
    c, o, h, l = fr["c"], fr["o"], fr["h"], fr["l"]
    a = atr(fr)
    d = pd.DataFrame({"Date": fr["Date"], "Code": fr["Code"]})
    d["r1"] = c / pc - 1
    d["r_oc"] = c / o - 1
    d["gap"] = o / pc - 1
    d["ibs"] = ((c - l) / (h - l)).where(h > l)
    d["r5"] = cf / lag(cf, pos, 5) - 1
    d["r20"] = cf / lag(cf, pos, 20) - 1
    for n in (5, 20, 60):
        d[f"d_ma{n}"] = cf / sma(fr, n) - 1
    d["rsi2"], d["rsi14"] = rsi(fr, 2), rsi(fr, 14)
    d["atr_pct"] = a / cf
    d["range_atr"] = (h - l) / a
    d["vol_ratio"] = fr["v"] / lag(roll_valid(fr["v"], pos, 20, "mean"), pos, 1)
    d["ln_va20"] = np.log(roll_valid(fr["va"], pos, 20, "mean"))
    elig = fr["eligible"] if all_dates else fr["eligible"] & fr["in_window"]
    d["mkt"] = d["r1"].where(elig).groupby(fr["Date"]).transform("mean")
    d["rel"] = d["r1"] - d["mkt"]
    d["dow"] = fr["Date"].dt.dayofweek
    d["down_size"] = d["r1"] / d["atr_pct"]
    # next-row values within the same code
    same = fr["Code"].shift(-1) == fr["Code"]
    nxt = lambda s: s.shift(-1).where(same)
    n_o, n_c, n_h, n_l = nxt(o), nxt(c), nxt(h), nxt(l)
    n_trad, n_dn = nxt(fr["tradable"]).fillna(False).astype(bool), nxt(fr["dn_lock"]).fillna(False).astype(bool)
    locked_open = n_dn & (n_o == n_l)  # opened limit-down: cannot sell at the open
    d["ret_A"] = (n_o.where(~locked_open, n_c) / c - 1).where(n_trad)
    d["ret_B"] = (n_c / c - 1).where(n_trad)
    # last 3 trading days of March / September: next day may be ex-dividend (prices not dividend-adjusted)
    dates = pd.Series(np.sort(fr["Date"].unique()))
    left = dates.groupby(dates.dt.to_period("M")).rank(ascending=False)
    exdiv = set(dates[(left <= 3) & dates.dt.month.isin([3, 9])])
    d["ok"] = elig & fr["tradable"] & n_trad & ~fr["Date"].isin(exdiv)
    d["down"] = d["ok"] & (d["r1"] < 0)
    return d


def stats(daily: pd.Series, per_trade: pd.Series, cost: float) -> dict:
    net = daily - cost
    return {"n_days": int(daily.size), "n_trades": int(per_trade.size), "gross": float(per_trade.mean()),
            "net": float(per_trade.mean() - cost), "daily_net_t": float(net.mean() / net.std() * np.sqrt(net.size)),
            "win_rate": float((per_trade > cost).mean())}


def baseline(d: pd.DataFrame) -> dict:
    out = {}
    for lab in ("ret_A", "ret_B"):
        cost = 2 * SIDE_COST
        r = {}
        for name, m in (("all", d["ok"]), ("down", d["down"])):
            x = d.loc[m & d[lab].notna()]
            r[name] = stats(x.groupby("Date")[lab].mean(), x[lab], cost)
        x = d.loc[d["down"] & d[lab].notna()].copy()
        # quintile 0 = largest drop relative to ATR; days with few down stocks still get ranks
        x["q"] = (np.ceil(x.groupby("Date")["down_size"].rank(pct=True) * 5) - 1).clip(0, 4)
        r["down_quintile"] = {int(q): stats(g.groupby("Date")[lab].mean(), g[lab], cost) for q, g in x.groupby("q")}
        r["down_by_year"] = {int(y): float(g[lab].mean() - cost) for y, g in x.groupby(x["Date"].dt.year)}
        out[lab] = r
    return out


def walkforward(d: pd.DataFrame, lab: str) -> pd.DataFrame:
    rows = d.loc[d["down"] & d[lab].notna()].copy()
    rows["year"] = rows["Date"].dt.year
    picks = []
    for y in TEST_YEARS:
        tr = rows[rows["year"] < y]
        tr = tr[tr["Date"] < tr["Date"].max()]  # purge the last day: its label reaches into year y
        te = rows[rows["year"] == y].copy()
        model = lgb.train(PARAMS, lgb.Dataset(tr[FEATURES], tr[lab]), ROUNDS)
        te["pred"] = model.predict(te[FEATURES])
        te["rank"] = te.groupby("Date")["pred"].rank(ascending=False, method="first")
        te["pool_mean"] = te.groupby("Date")[lab].transform("mean")
        picks.append(te[te["rank"] <= TOP_K])
        imp = pd.Series(model.feature_importance("gain"), FEATURES).sort_values(ascending=False)
        print(f"  {lab} {y}: top features {list(imp.index[:5])}", flush=True)
    return pd.concat(picks)


def model_report(p: pd.DataFrame, lab: str) -> dict:
    cost = 2 * SIDE_COST
    daily = p.groupby("Date")[lab].mean()
    pool = p.groupby("Date")["pool_mean"].first()
    r = stats(daily, p[lab], cost)
    r["cost2x_net"] = float(p[lab].mean() - 2 * cost)
    r["pool_gross_same_days"] = float(pool.mean())
    ex = daily - pool
    r["excess_vs_pool"] = float(ex.mean())
    r["excess_t"] = float(ex.mean() / ex.std() * np.sqrt(ex.size))
    r["by_year"] = {int(y): {"n": int(len(g)), "net": float(g[lab].mean() - cost),
                             "excess_vs_pool": float((g.groupby("Date")[lab].mean() - g.groupby("Date")["pool_mean"].first()).mean())}
                    for y, g in p.groupby(p["Date"].dt.year)}
    yrs = [v["net"] for v in r["by_year"].values()]
    r["pass"] = bool(r["net"] > 0 and r["daily_net_t"] > 2 and sum(v > 0 for v in yrs) >= 3
                     and r["excess_vs_pool"] > 0 and r["cost2x_net"] > 0)
    return r


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", default="train", choices=["train"])
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    root = Path("data")
    fr = load_frame(a.split, root)
    d = build(fr)
    res = {"baseline": baseline(d), "model": {}}
    log_experiment(root, {"strategy": "dipbuy", "kind": "baseline", "split": a.split, "params": {"side_cost": SIDE_COST},
                          "stats": {k: v["down"] for k, v in res["baseline"].items()}})
    for lab in ("ret_A", "ret_B"):
        p = walkforward(d, lab)
        res["model"][lab] = model_report(p, lab)
        log_experiment(root, {"strategy": "dipbuy", "kind": f"lgbm_{lab}", "split": a.split,
                              "params": {"top_k": TOP_K, "rounds": ROUNDS, **PARAMS, "test_years": TEST_YEARS},
                              "stats": {k: v for k, v in res["model"][lab].items() if k != "by_year"}})
    out = root / "rulebt" / "reports" / f"dipbuy_{a.split}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, ensure_ascii=False, indent=1, default=float), encoding="utf-8")
    print(json.dumps(res, ensure_ascii=False, indent=1, default=float))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

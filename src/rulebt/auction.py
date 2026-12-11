"""Doc 7.5: auction-cost re-registration of the overnight dip-buy model and #9 gap_fade, checked once on valid.
Usage: python -m src.rulebt.auction"""
import json
import sys
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

from src.rulebt.checks import lag_signals, log_experiment, random_baseline
from src.rulebt.data import load_frame, split_window
from src.rulebt.dipbuy import FEATURES, PARAMS, ROUNDS, TOP_K, build
from src.rulebt.engine import Costs, simulate
from src.rulebt.strategies import gap_fade

AUCTION, INTRADAY = 0.0003, 0.001  # side costs
AUCTION_EXITS = {"time", "stop_gap", "target_gap", "end", "delist"}


def _daily(x: pd.Series, dates: pd.Series) -> dict:
    d = x.groupby(dates).mean()
    return {"n_days": int(d.size), "mean": float(x.mean()), "daily_t": float(d.mean() / d.std() * np.sqrt(d.size)),
            "by_year": {int(y): float(g.mean()) for y, g in x.groupby(pd.to_datetime(dates).dt.year)}}


def overnight(fr: pd.DataFrame) -> dict:
    d = build(fr, all_dates=True)
    lab = "ret_A"
    rows = d.loc[d["down"] & d[lab].notna()]
    train_end = split_window("train")[1]
    tr = rows[(rows["Date"] >= split_window("train")[0]) & (rows["Date"] <= train_end)]
    tr = tr[tr["Date"] < tr["Date"].max()]  # last train day's label reaches into valid
    va = rows[rows["Date"] > train_end].copy()
    model = lgb.train(PARAMS, lgb.Dataset(tr[FEATURES], tr[lab]), ROUNDS)
    va["pred"] = model.predict(va[FEATURES])
    va["pool_mean"] = va.groupby("Date")[lab].transform("mean")
    p = va[va.groupby("Date")["pred"].rank(ascending=False, method="first") <= TOP_K]
    res = {"n_trades": int(len(p)), "gross": float(p[lab].mean()), "pool_gross_same_days": float(p["pool_mean"].mean())}
    ex = p.groupby("Date")[lab].mean() - p.groupby("Date")["pool_mean"].first()
    res["excess_vs_pool"], res["excess_t"] = float(ex.mean()), float(ex.mean() / ex.std() * np.sqrt(ex.size))
    for name, side in (("auction", AUCTION), ("auction_2x", 2 * AUCTION), ("flat_0.1pct", 0.001)):
        res[name] = _daily(p[lab] - 2 * side, p["Date"])
    a, a2 = res["auction"], res["auction_2x"]
    res["pass"] = bool(a["mean"] > 0 and a["daily_t"] > 2 and all(v > 0 for v in a["by_year"].values())
                       and a2["mean"] > 0 and res["excess_vs_pool"] > 0)
    return res


def _net(tr: pd.DataFrame, k: float = 1.0) -> pd.Series:
    exit_cost = np.where(tr["reason"].isin(AUCTION_EXITS), AUCTION, INTRADAY)
    return tr["gross"] - k * (AUCTION + exit_cost)


def gap_fade_check(fr: pd.DataFrame, runs: int = 200) -> dict:
    zero = Costs(side_cost=0.0)
    sig = gap_fade(fr, g=0.5)
    tr, _, _ = simulate(fr, sig, zero)
    lt, _, _ = simulate(fr, lag_signals(fr, sig), zero)
    res = {"n_trades": int(len(tr)), "gross": float(tr["gross"].mean()), "reasons": tr["reason"].value_counts().to_dict(),
           "lag1_gross": float(lt["gross"].mean())}
    res["auction"] = _daily(_net(tr), tr["entry_date"])
    res["auction_2x"] = _daily(_net(tr, 2.0), tr["entry_date"])
    res["flat_0.1pct"] = _daily(tr["gross"] - 0.002, tr["entry_date"])
    rb = random_baseline(fr, tr, n=runs, seed=7, costs=zero)  # compares gross: random trades are open->close too
    res["random"] = {k: rb[k] for k in ("random_mean", "random_p05", "random_p95", "p_value")}
    a = res["auction"]
    res["pass"] = bool(len(tr) >= 100 and a["mean"] > 0 and a["daily_t"] > 2 and all(v > 0 for v in a["by_year"].values())
                       and res["auction_2x"]["mean"] > 0 and res["lag1_gross"] < res["gross"] and rb["p_value"] < 0.025)
    return res


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    root = Path("data")
    fr = load_frame("valid", root)
    out = {"overnight": overnight(fr), "gap_fade": gap_fade_check(fr)}
    for k, v in out.items():
        log_experiment(root, {"strategy": f"{k}_auction", "kind": "valid_check", "split": "valid",
                              "params": {"auction_side": AUCTION, "intraday_side": INTRADAY}, "result": v})
    path = root / "rulebt" / "reports" / "auction_valid.json"
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=float), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=1, default=float))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

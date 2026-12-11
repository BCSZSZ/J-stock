"""Engine-level checks on real data (train split by default; no research strategy is run here).

    .venv/Scripts/python.exe -m src.rulebt.run datacheck            # data integrity report
    .venv/Scripts/python.exe -m src.rulebt.run selftest [--runs 100] # do the validity checks catch a leak?

selftest runs two deliberately meaningless strategies through every check:
    noise   random long entries (0.2% of eligible rows), 5-row hold, no stops: the lag test should
            barely move it and it should sit in the middle of the random baseline
    oracle  buys when the NEXT close is > 2% above today's (reads the future on purpose): the
            lag test must collapse it and the random baseline must flag it (p ~ 0.01)
Outputs go to data/rulebt/selftest/; every run is appended to data/rulebt/experiments.jsonl.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np
import pandas as pd

from src.rulebt.checks import lag_signals, log_experiment, random_baseline, trade_charts
from src.rulebt.data import BARS_FILE, load_frame, split_window
from src.rulebt.engine import Costs, portfolio, simulate
from src.rulebt.metrics import by_year, equity_stats, trade_stats, universe_benchmark


def datacheck(root: Path, split: str) -> dict:
    fr = load_frame(split, root)
    start, end = split_window(split)
    win = fr[fr["in_window"]]
    last = fr.groupby("Code")["Date"].max()
    ever_elig = win.loc[win["eligible"], "Code"].unique()
    elig = win[win["eligible"]]
    bars = pd.read_parquet(root / BARS_FILE, columns=["Date", "Code", "C", "Vo", "Va", "AdjFactor"],
                           filters=[("Date", ">=", start.strftime("%Y-%m-%d")), ("Date", "<=", end.strftime("%Y-%m-%d"))])
    bars = bars.sort_values(["Code", "Date"])
    raw_ret = bars.groupby("Code")["C"].pct_change(fill_method=None)
    adj_days = bars["AdjFactor"].fillna(1) != 1
    adj_ret = fr.loc[fr["in_window"], ["Date", "Code", "c"]].assign(
        r=lambda d: d.groupby("Code")["c"].pct_change(fill_method=None))
    adj_on = bars.loc[adj_days, ["Date", "Code"]].assign(Date=lambda d: pd.to_datetime(d["Date"])).merge(adj_ret, on=["Date", "Code"])
    vwap_ratio = (bars["Va"] / (bars["Vo"] * bars["C"])).replace([np.inf, -np.inf], np.nan)
    rep = {
        "split": split, "window": [str(start.date()), str(min(end, fr["Date"].max()).date())],
        "max_date_loaded": str(fr["Date"].max().date()),
        "rows": len(fr), "codes": int(fr["Code"].nunique()), "trading_days": int(win["Date"].nunique()),
        "duplicate_rows": int(fr.duplicated(["Date", "Code"]).sum()),
        "eligible_per_day": elig.groupby("Date").size().describe()[["min", "mean", "max"]].round(1).to_dict(),
        "codes_ever_eligible": len(ever_elig),
        "eligible_codes_whose_data_ends_inside_window": int((last.reindex(ever_elig) < fr["Date"].max()).sum()),
        "eligible_rows_without_trades": int((~elig["tradable"]).sum()),
        "eligible_rows_up_lock": int(elig["up_lock"].sum()), "eligible_rows_dn_lock": int(elig["dn_lock"].sum()),
        "eligible_rows_up_locked_open": int((elig["up_lock"] & (elig["o"] == elig["h"])).sum()),
        "adj_factor_days": int(adj_days.sum()),
        "adj_days_raw_abs_ret_gt_30pct": int((raw_ret[adj_days].abs() > 0.3).sum()),
        "adj_days_adjusted_abs_ret_gt_30pct": int((adj_on["r"].abs() > 0.3).sum()),
        "va_over_vo_x_close_median": float(vwap_ratio.median()),
        "va_over_vo_x_close_p01_p99": [float(vwap_ratio.quantile(0.01)), float(vwap_ratio.quantile(0.99))],
        "shortable_share_of_eligible": float(elig["shortable"].mean()),
    }
    return rep


def _noise(fr: pd.DataFrame, rng) -> pd.DataFrame:
    return pd.DataFrame({"entry": rng.random(len(fr)) < 0.002, "max_hold": 5.0}, index=fr.index)


def _oracle(fr: pd.DataFrame, rng) -> pd.DataFrame:
    nxt = fr.groupby("Code", sort=False)["c"].shift(-1)  # the leak, on purpose
    return pd.DataFrame({"entry": (nxt > fr["c"] * 1.02) & (rng.random(len(fr)) < 0.05), "max_hold": 1.0}, index=fr.index)


def evaluate(fr: pd.DataFrame, sig: pd.DataFrame, slots: int, costs: Costs) -> dict:
    tr, paths, skipped = simulate(fr, sig, costs)
    daily = portfolio(fr, tr, paths, slots)
    return {"trades": tr, "paths": paths, "daily": daily, "skipped": skipped,
            "stats": trade_stats(tr), "book": equity_stats(daily, slots)}


def selftest(root: Path, split: str, runs: int, slots: int) -> dict:
    fr = load_frame(split, root)
    costs = Costs()
    out_dir = root / "rulebt" / "selftest"
    bench = universe_benchmark(fr)
    years = len(bench) / 245
    report = {"split": split, "buy_and_hold_universe_ann": float((1 + bench).prod() ** (1 / years) - 1)}
    for name, fn in (("noise", _noise), ("oracle", _oracle)):
        t0 = time.time()
        sig = fn(fr, np.random.default_rng(1))
        base = evaluate(fr, sig, slots, costs)
        lagged = evaluate(fr, lag_signals(fr, sig), slots, costs)
        rb = random_baseline(fr, base["trades"], n=runs, seed=2, costs=costs)
        yr = by_year(base["trades"], base["daily"])
        chart = trade_charts(fr, base["trades"], out_dir / f"{name}_trades.html", title=f"selftest {name} ({split})")
        res = {"stats": base["stats"], "book": base["book"], "skipped": base["skipped"],
               "lag1": {"expectancy": lagged["stats"]["expectancy"], "n_trades": lagged["stats"]["n_trades"],
                        "ann_return": lagged["book"]["ann_return"]},
               "random_baseline": rb, "by_year": yr.round(4).reset_index().to_dict("records"),
               "charts": str(chart), "seconds": round(time.time() - t0, 1)}
        n_runs = log_experiment(root, {"kind": "selftest", "strategy": name, "split": split, "params": {"slots": slots},
                                       "costs": costs.__dict__, "stats": res["stats"], "book": res["book"],
                                       "lag1": res["lag1"], "random_baseline": rb})
        res["experiment_log_runs"] = n_runs
        report[name] = res
    return report


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["datacheck", "selftest"])
    ap.add_argument("--data-root", default="data")
    ap.add_argument("--split", default="train", choices=["train", "valid"])  # test is not reachable from here
    ap.add_argument("--runs", type=int, default=100)
    ap.add_argument("--slots", type=int, default=10)
    a = ap.parse_args()
    root = Path(a.data_root)
    rep = datacheck(root, a.split) if a.cmd == "datacheck" else selftest(root, a.split, a.runs, a.slots)
    out = root / "rulebt" / f"{a.cmd}_{a.split}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rep, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    print(json.dumps(rep, indent=2, ensure_ascii=False, default=str))
    print(f"-> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

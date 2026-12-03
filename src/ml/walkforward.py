"""Walk-forward training and evaluation of the cross-sectional ranking model.

Expanding-window folds by calendar year; a purge gap of HORIZON+1 trading days separates
train from test so no training label overlaps the test period. The last year is a final
holdout and is only evaluated with --holdout.

    .venv/Scripts/python.exe -m src.ml.walkforward [--holdout]
"""

import argparse
import json
from datetime import datetime
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

from src.ml.panel import FEATURES, HORIZON, PANEL_FILE

PURGE = HORIZON + 1
TEST_YEARS = [2024, 2025]
HOLDOUT_YEAR = 2026
PARAMS = {
    "objective": "regression", "metric": "None", "learning_rate": 0.05, "num_leaves": 31,
    "min_data_in_leaf": 2000, "feature_fraction": 0.7, "bagging_fraction": 0.7, "bagging_freq": 1,
    "lambda_l2": 10.0, "verbose": -1, "seed": 42, "num_threads": 8,
}
BASELINES = {"rev5": ("ret_5", -1.0), "mom60": ("ret_60", 1.0)}
TOP_N, KEEP_N = 20, 40
COSTS = (0.0005, 0.001, 0.002)
BORROW_RATE = 0.011
PERIODS_PER_YEAR = 245 / HORIZON


def daily_ic(df: pd.DataFrame, score: str, target: str = "fwd") -> pd.Series:
    """Spearman correlation between score and target across stocks, per date."""
    d = df[["Date", score, target]].dropna()
    g = d.groupby("Date")
    a = g[score].rank() - g[score].transform("size").add(1) / 2
    b = g[target].rank() - g[target].transform("size").add(1) / 2
    num = (a * b).groupby(d["Date"]).sum()
    den = np.sqrt((a * a).groupby(d["Date"]).sum() * (b * b).groupby(d["Date"]).sum())
    return num / den


def split_dates(dates: np.ndarray, test_year: int):
    """(train_dates, test_dates) with PURGE trading days dropped before the test start."""
    years = pd.DatetimeIndex(dates).year
    test = dates[years == test_year]
    before = dates[dates < test.min()] if len(test) else dates[:0]
    return before[:-PURGE] if len(before) > PURGE else before[:0], test


def _ic_feval(dates: np.ndarray):
    def feval(preds, ds):
        d = pd.DataFrame({"Date": dates, "p": preds, "y": ds.get_label()})
        return "ic", float(daily_ic(d, "p", "y").mean()), True
    return feval


def train_fold(panel: pd.DataFrame, train_dates: np.ndarray):
    """Early-stop on the last 15% of training dates (purged), then return the model."""
    split = int(len(train_dates) * 0.85)
    fit_dates, valid_dates = train_dates[:split - PURGE], train_dates[split:]
    tr = panel[panel["Date"].isin(fit_dates) & panel["y"].notna()]
    va = panel[panel["Date"].isin(valid_dates) & panel["y"].notna()]
    dtr = lgb.Dataset(tr[FEATURES], tr["y"], free_raw_data=True)
    dva = lgb.Dataset(va[FEATURES], va["y"], reference=dtr)
    model = lgb.train(PARAMS, dtr, num_boost_round=2000, valid_sets=[dva], feval=_ic_feval(va["Date"].to_numpy()),
                      callbacks=[lgb.early_stopping(100, verbose=False)])
    return model, len(tr), float(model.best_score["valid_0"]["ic"])


def backtest(df: pd.DataFrame, score: str, universe_rank: int = 1000):
    """Top-N equal weight, rebalanced every HORIZON days with a keep-if-in-top-KEEP_N buffer.

    Averaged over the HORIZON possible start offsets, which equals a portfolio split into
    HORIZON tranches rebalanced on consecutive days. Holdings without a forward return
    (suspended / delisted) are counted at 0%.
    """
    cand = df[(df["liq_rank"] <= universe_rank) & ~df["blocked"] & df[score].notna()]
    by_date = {d: g.sort_values(score, ascending=False) for d, g in cand.groupby("Date")}
    dates = sorted(by_date)
    rows = []
    for off in range(HORIZON):
        reb = dates[off::HORIZON]
        held: list = []
        for i, d in enumerate(reb):
            g = by_date[d]
            codes = g["Code"].tolist()
            top_keep = set(codes[:KEEP_N])
            new = [c for c in held if c in top_keep]
            for c in codes:
                if len(new) >= TOP_N:
                    break
                if c not in new:
                    new.append(c)
            bought = len(set(new) - set(held))
            sold = len(set(held) - set(new))
            turnover = (bought + sold) / TOP_N
            fwd = g.set_index("Code").loc[new, "fwd"]
            nxt = reb[i + 1] if i + 1 < len(reb) else d + pd.Timedelta(days=7)
            rows.append({"offset": off, "Date": d, "long": fwd.fillna(0).mean(), "missing": int(fwd.isna().sum()),
                         "mkt": g["fwd"].mean(), "topix": g["topix_fwd"].iloc[0], "turnover": turnover,
                         "cal_days": (nxt - d).days})
            held = new
    return pd.DataFrame(rows)


def summarize_backtest(bt: pd.DataFrame) -> dict:
    out = {"turnover_per_rebalance": round(float(bt["turnover"].mean()), 3), "missing_fwd": int(bt["missing"].sum())}
    bt = bt.dropna(subset=["long", "topix"])
    hedged = bt["long"] - bt["topix"] - BORROW_RATE * bt["cal_days"] / 365
    for name, ret in (("long_only", bt["long"]), ("hedged", hedged), ("vs_universe", bt["long"] - bt["mkt"])):
        for cost in (0.0,) + COSTS:
            net = ret - cost * bt["turnover"]
            per_off = net.groupby(bt["offset"])
            ann = float(per_off.mean().mean() * PERIODS_PER_YEAR)
            sharpe = float((per_off.mean() / per_off.std()).mean() * np.sqrt(PERIODS_PER_YEAR))
            out[f"{name}@{cost:.2%}"] = {"ann": round(ann, 4), "sharpe": round(sharpe, 2)}
    return out


def evaluate(df: pd.DataFrame, score: str) -> dict:
    ic = daily_ic(df, score)
    res = {"ic_mean": round(float(ic.mean()), 4), "icir": round(float(ic.mean() / ic.std()), 3),
           "ic_pos_days": round(float((ic > 0).mean()), 3), "days": int(ic.size)}
    top500 = df[df["liq_rank"] <= 500]
    res["ic_mean_top500"] = round(float(daily_ic(top500, score).mean()), 4)
    q = df.dropna(subset=[score, "fwd"]).copy()
    q["q"] = q.groupby("Date")[score].transform(lambda s: pd.qcut(s.rank(method="first"), 5, labels=False))
    q["ex"] = q["fwd"] - q.groupby("Date")["fwd"].transform("mean")
    res["quintile_excess_5d"] = [round(float(v), 5) for v in q.groupby("q")["ex"].mean()]
    res["top1000"] = summarize_backtest(backtest(df, score, 1000))
    res["top500"] = summarize_backtest(backtest(df, score, 500))
    return res


def run(data_root: Path, holdout: bool) -> dict:
    panel = pd.read_parquet(data_root / PANEL_FILE)
    for name, (col, sign) in BASELINES.items():
        panel[name] = sign * panel[col]
    dates = np.sort(panel["Date"].unique())
    years = TEST_YEARS + ([HOLDOUT_YEAR] if holdout else [])
    preds, folds, importance = [], [], []
    for year in years:
        train_dates, test_dates = split_dates(dates, year)
        model, n_train, valid_ic = train_fold(panel, train_dates)
        test = panel[panel["Date"].isin(test_dates)].copy()
        test["model"] = model.predict(test[FEATURES], num_iteration=model.best_iteration)
        preds.append(test)
        importance.append(pd.Series(model.feature_importance("gain"), index=FEATURES, name=year))
        folds.append({"test_year": year, "train": f"{pd.Timestamp(train_dates[0]).date()} ~ "
                      f"{pd.Timestamp(train_dates[-1]).date()}", "train_rows": n_train,
                      "best_iter": model.best_iteration, "valid_ic": round(valid_ic, 4)})
        print(f"fold {year}: train {folds[-1]['train']} ({n_train} rows), best_iter {model.best_iteration}, "
              f"valid IC {valid_ic:.4f}", flush=True)
    oos = pd.concat(preds, ignore_index=True)
    oos[["Date", "Code", "model", "fwd", "topix_fwd", "liq_rank", "blocked"]].to_parquet(
        data_root / "ml" / "oos_predictions.parquet", index=False)
    report = {"folds": folds, "by_year": {}, "overall": {}}
    for score in ["model"] + list(BASELINES):
        report["overall"][score] = evaluate(oos, score)
        for year in years:
            report["by_year"].setdefault(str(year), {})[score] = evaluate(oos[oos["Date"].dt.year == year], score)
    imp = pd.concat(importance, axis=1).mean(axis=1)
    report["importance_gain_share"] = (imp / imp.sum()).sort_values(ascending=False).head(20).round(4).to_dict()
    return report


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-root", default="data")
    ap.add_argument("--holdout", action="store_true", help=f"also evaluate the {HOLDOUT_YEAR} holdout year")
    args = ap.parse_args()
    root = Path(args.data_root)
    report = run(root, args.holdout)
    out = root / "ml" / "reports" / f"phase1_{datetime.now():%Y%m%d_%H%M}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    for score, r in report["overall"].items():
        b = r["top1000"]
        print(f"{score:6s} IC {r['ic_mean']:+.4f} ICIR {r['icir']:+.3f} top500-IC {r['ic_mean_top500']:+.4f} | "
              f"top{TOP_N} hedged ann: gross {b['hedged@0.00%']['ann']:+.1%} "
              f"@0.1% {b['hedged@0.10%']['ann']:+.1%} @0.2% {b['hedged@0.20%']['ann']:+.1%} "
              f"turnover {b['turnover_per_rebalance']:.2f}")
    print(f"-> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

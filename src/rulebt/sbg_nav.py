"""Doc 7.8: does SoftBank Group's (9984) discount to NAV predict its excess return? Train only.

Usage: python -m src.rulebt.sbg_nav
Quarterly figures are the first-reported values in SBG's IR data sheets (data/sbg_ir/datasheet_fy*_q*.xlsx,
sheets "Financial Indicators of SBG" / "NAV & LTV"), trillions of yen. V = equity value of holdings,
L = adjusted net interest-bearing debt; listed lines are rolled forward daily, everything else held constant.
"""
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from src.rulebt.checks import log_experiment
from src.rulebt.data import load_frame

CODE, W, W2, COST, ZMIN = "99840", 20, 60, 0.001, 120
# period, disclosure date (15:00), JP / US valuation dates, V, L, Alibaba, SoftBank Corp, Sprint/T-Mobile, Yahoo Japan
Q = pd.DataFrame([
    ("fy2018Q3", "2019-02-06", "2019-02-05", "2019-02-05", 25.38, 3.63, 12.11, 4.33, 2.69, 0.59),
    ("fy2018Q4", "2019-05-09", "2019-05-09", "2019-05-08", 27.30, 4.44, 13.06, 4.46, 2.82, 0.62),
    ("fy2019Q1", "2019-08-07", "2019-08-07", "2019-08-06", 25.85, 4.90, 11.28, 4.70, 2.90, 0.0),
    ("fy2019Q2", "2019-11-06", "2019-11-06", "2019-11-05", 26.92, 4.54, 13.35, 4.79, 3.13, 0.0),
    ("fy2019Q3", "2020-02-12", "2020-02-12", "2020-02-11", 29.85, 4.80, 16.08, 4.79, 3.23, 0.0),
    ("fy2019Q4", "2020-05-18", "2020-05-18", "2020-05-15", 25.25, 3.58, 14.68, 4.48, 3.17, 0.0),
    ("fy2020Q1", "2020-08-11", "2020-08-07", "2020-08-10", 27.40, 3.02, 17.71, 4.29, 1.47, 0.0),
    ("fy2020Q2", "2020-11-09", "2020-09-30", "2020-09-30", 30.94, 3.64, 20.96, 2.25, 1.51, 0.0),
    ("fy2020Q3", "2021-02-08", "2020-12-31", "2020-12-31", 26.91, 4.02, 16.23, 2.48, 1.81, 0.0),
    ("fy2020Q4", "2021-05-12", "2021-03-31", "2021-03-31", 29.81, 3.71, 16.91, 2.75, 1.77, 0.0),
    ("fy2021Q1", "2021-08-10", "2021-06-30", "2021-06-30", 31.58, 5.12, 12.38, 2.28, 1.88, 0.0),
    ("fy2021Q2", "2021-11-08", "2021-09-30", "2021-09-30", 25.70, 4.81, 7.27, 2.40, 0.78, 0.0),
    ("fy2021Q3", "2022-02-08", "2021-12-31", "2021-12-31", 24.66, 5.32, 5.97, 2.29, 0.74, 0.0),
    ("fy2021Q4", "2022-05-12", "2022-03-31", "2022-03-31", 23.18, 4.72, 5.23, 2.24, 0.96, 0.0),
    ("fy2022Q1", "2022-08-08", "2022-06-30", "2022-06-30", 21.66, 3.15, 4.48, 2.39, 1.00, 0.0),
    ("fy2022Q2", "2022-11-11", "2022-09-30", "2022-09-30", 19.68, 2.96, 3.03, 2.21, 1.15, 0.0),
], columns=["period", "disc", "val_jp", "val_us", "V", "L", "baba", "sbkk", "tmus", "yahoo"])
for c in ("disc", "val_jp", "val_us"):
    Q[c] = pd.to_datetime(Q[c])


def asof(s: pd.Series, dates: pd.Index, lag_days: int = 0) -> pd.Series:
    """Last value of s dated on or before each date - lag_days."""
    s = s.dropna().sort_index()
    return s.reindex(s.index.union(dates - pd.Timedelta(days=lag_days))).ffill().reindex(dates - pd.Timedelta(days=lag_days)).set_axis(dates)


def nav_on(q: pd.Series, dates: pd.Index, px: dict) -> pd.Series:
    """NAV (trillion yen) on Tokyo dates, rolling q's listed holdings forward from its valuation dates."""
    us_t = {k: asof(px[k] * px["fx"].reindex(px[k].index).ffill(), dates, 1) for k in ("BABA", "TMUS")}
    us_0 = {k: asof(px[k] * px["fx"].reindex(px[k].index).ffill(), pd.DatetimeIndex([q["val_us"]])).iloc[0] for k in ("BABA", "TMUS")}
    jp_r = {k: asof(px[k], dates) / asof(px[k], pd.DatetimeIndex([q["val_jp"]])).iloc[0] for k in ("94340", "46890")}
    return (q["V"] - q["L"] + q["baba"] * (us_t["BABA"] / us_0["BABA"] - 1) + q["tmus"] * (us_t["TMUS"] / us_0["TMUS"] - 1)
            + q["sbkk"] * (jp_r["94340"] - 1) + q["yahoo"] * (jp_r["46890"] - 1))


def series(root: Path) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    fr = load_frame("train", root, codes=(CODE,)).set_index("Date")
    raw = pd.read_parquet(root / "jquants/equities_bars_daily.parquet", columns=["Date", "Code", "C", "AdjFactor"],
                          filters=[("Code", "in", [CODE, "94340", "46890"])])
    raw = raw.assign(Date=pd.to_datetime(raw["Date"]))
    raw = raw[(raw["Date"] >= "2018-12-01") & (raw["Date"] <= "2022-12-31")]
    for c in ("94340", "46890"):
        assert (raw.loc[raw["Code"] == c, "AdjFactor"] == 1).all(), f"{c} has a split in range"
    jp = raw.pivot(index="Date", columns="Code", values="C")
    us = pd.read_parquet(root / "sbg_ir/us_close_yahoo.parquet").set_index("Date")
    fx = pd.read_parquet(root / "fx/usdjpy_yahoo_daily.parquet").set_index("Date")["Close"]
    px = {"BABA": us["BABA"], "TMUS": us["TMUS"], "fx": fx, "94340": jp["94340"], "46890": jp["46890"]}
    tpx = pd.read_parquet(root / "jquants/indices_bars_daily.parquet").query("Code == '0000'")
    tpx = tpx.assign(Date=pd.to_datetime(tpx["Date"])).set_index("Date")["C"].sort_index()

    d = pd.DataFrame({"p": fr["c"].ffill(), "in_window": fr["in_window"]})
    d = d[d.index >= Q["disc"].min() + pd.Timedelta(days=1)]
    d["tpx"] = tpx.reindex(d.index).ffill()
    d["k"] = np.searchsorted(Q["disc"].values, d.index.values, side="left") - 1  # last period disclosed strictly before D
    d["nav"] = np.nan
    for k, g in d.groupby("k"):
        d.loc[g.index, "nav"] = nav_on(Q.iloc[k], g.index, px).values
    # market cap: raw close x shares (ex treasury) from the same report, corrected for splits after the report
    fs = pd.read_parquet(root / "jquants/fins_summary.parquet", columns=["DiscDate", "Code", "DocType", "CurPerEn", "ShOutFY", "TrShFY"])
    fs = fs[(fs["Code"] == CODE) & fs["DocType"].str.contains("FinancialStatements")].drop_duplicates("CurPerEn")
    fs = fs.assign(DiscDate=pd.to_datetime(fs["DiscDate"]), sh=fs["ShOutFY"] - fs["TrShFY"]).set_index("DiscDate")["sh"]
    Q["shares"] = fs.reindex(Q["disc"]).values
    assert Q["shares"].notna().all()
    split = raw[raw["Code"] == CODE].set_index("Date")["AdjFactor"]
    disc_k, mult = Q["disc"].values[d["k"]], np.ones(len(d))
    for dt, f in split[split != 1].items():
        mult[(d.index >= dt) & (disc_k < dt)] /= f
    d["mcap"] = jp[CODE].reindex(d.index).values * Q["shares"].values[d["k"]] * mult / 1e12
    d["disc_rate"] = 1 - d["mcap"] / d["nav"]
    past = d["disc_rate"].shift(1)
    d["z"] = (d["disc_rate"] - past.expanding(ZMIN).mean()) / past.expanding(ZMIN).std()
    for n in (W, W2):
        d[f"fex{n}"] = d["p"].shift(-n) / d["p"] - d["tpx"].shift(-n) / d["tpx"]  # NaN past the train end
    return d, Q, px


def corr_t(x: pd.Series, y: pd.Series) -> dict:
    z = pd.concat([x, y], axis=1).dropna()
    r, n = z.iloc[:, 0].corr(z.iloc[:, 1]), len(z)
    return {"n": n, "corr": float(r), "t": float(r * np.sqrt((n - 2) / (1 - r * r)))}


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    root = Path("data")
    d, q, px = series(root)
    res = {}
    # approximation check: period k-1 rolled forward to period k's JP valuation date vs period k's reported NAV
    chk = []
    for k in range(1, len(q)):
        dt = pd.DatetimeIndex([q["val_jp"].iloc[k]])
        est = float(nav_on(q.iloc[k - 1], dt, px).iloc[0])
        chk.append({"period": q["period"].iloc[k], "reported": round(float(q["V"].iloc[k] - q["L"].iloc[k]), 2),
                    "rolled_from_prev": round(est, 2), "held_const": round(float(q["V"].iloc[k - 1] - q["L"].iloc[k - 1]), 2)})
    ck = pd.DataFrame(chk)
    res["nav_check"] = {"mean_abs_err_rolled": float((ck["rolled_from_prev"] / ck["reported"] - 1).abs().mean()),
                        "mean_abs_err_const": float((ck["held_const"] / ck["reported"] - 1).abs().mean()), "rows": chk}
    res["discount_by_year"] = {int(y): {"mean": float(g.mean()), "min": float(g.min()), "max": float(g.max())}
                               for y, g in d["disc_rate"].groupby(d.index.year)}
    w = d[d["in_window"].fillna(False).astype(bool) & d["z"].notna()]
    pts = w.iloc[::W]
    res["main_20d"] = corr_t(pts["z"], pts["fex20"])
    res["main_by_year"] = {int(y): corr_t(g["z"], g["fex20"]) for y, g in pts.groupby(pts.index.year)}
    ex20 = pts[pts.index.year != 2020]
    res["main_ex2020"] = corr_t(ex20["z"], ex20["fex20"])
    res["side_60d"] = corr_t(w.iloc[::W2]["z"], w.iloc[::W2]["fex60"])
    res["side_level_20d"] = corr_t(pts["disc_rate"], pts["fex20"])
    trades, i, idx = [], 0, list(w.index)
    while i < len(idx):
        r = w.iloc[i]
        if r["z"] > 1 and pd.notna(r["fex20"]):
            j = i + W  # w is a contiguous run of trading days
            trades.append({"entry": idx[i].date(), "z": round(float(r["z"]), 2), "disc": round(float(r["disc_rate"]), 3),
                           "raw": float(w["p"].iloc[j] / r["p"] - 1 - 2 * COST), "excess": float(r["fex20"] - 2 * COST)})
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
    res["context"] = {"z_start": str(w.index.min().date()), "z_end": str(w.index.max().date()), "days": int(len(w)),
                      "all_20d_excess_mean": float(pool.mean())}
    log_experiment(root, {"strategy": "sbg_nav", "kind": "train_study", "split": "train",
                          "params": {"W": W, "W2": W2, "cost": COST, "zmin": ZMIN},
                          "result": {k: v for k, v in res.items() if k not in ("rule", "nav_check")}
                          | {"nav_check": {k: v for k, v in res["nav_check"].items() if k != "rows"}}
                          | {"rule": {k: v for k, v in res["rule"].items() if k != "trades"}}})
    (root / "rulebt/reports/sbg_nav_train.json").write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    d.to_parquet(root / "rulebt/reports/sbg_nav_daily.parquet")
    print(json.dumps(res, ensure_ascii=False, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

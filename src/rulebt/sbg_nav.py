"""Doc 7.8: does SoftBank Group's (9984) discount to NAV predict its excess return? Train only.

Usage: python -m src.rulebt.sbg_nav            (doc 7.8, train)
       python -m src.rulebt.sbg_nav --valid    (doc 7.9, valid: 60-day and discount-level hypotheses)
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
# period, disclosure date (15:00), JP / US valuation dates, V, L, Alibaba, SoftBank Corp, Sprint/T-Mobile, Yahoo Japan,
# Arm (only for periods valued after its 2023-09-14 listing; earlier Arm values stay inside V and are held constant)
QTR = pd.DataFrame([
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
    ("fy2022Q3", "2023-02-07", "2022-12-31", "2022-12-31", 16.93, 3.08, 2.05, 2.29, 1.15, 0.0),
    ("fy2022Q4", "2023-05-11", "2023-03-31", "2023-03-31", 15.87, 1.75, 0.71, 2.37, 1.23, 0.0),
    ("fy2023Q1", "2023-08-08", "2023-06-30", "2023-06-30", 16.90, 1.35, 0.02, 2.39, 1.20, 0.0),
    ("fy2023Q2", "2023-11-09", "2023-09-30", "2023-09-30", 18.35, 1.94, 0.01, 2.67, 1.27, 0.0, 4.33),
    ("fy2023Q3", "2024-02-08", "2023-12-31", "2023-12-31", 21.72, 2.49, 0.01, 2.80, 1.62, 0.0, 6.93),
    ("fy2023Q4", "2024-05-13", "2024-03-31", "2024-03-31", 30.35, 2.55, 0.01, 3.16, 1.76, 0.0, 14.36),
    ("fy2024Q1", "2024-08-07", "2024-06-30", "2024-06-30", 38.26, 2.98, 0.01, 3.20, 2.42, 0.0, 21.02),
    ("fy2024Q2", "2024-11-12", "2024-09-30", "2024-09-30", 33.14, 4.13, 0.01, 3.06, 2.51, 0.0, 16.50),
], columns=["period", "disc", "val_jp", "val_us", "V", "L", "baba", "sbkk", "tmus", "yahoo", "arm"]).fillna({"arm": 0.0})
for c in ("disc", "val_jp", "val_us"):
    QTR[c] = pd.to_datetime(QTR[c])


def asof(s: pd.Series, dates: pd.Index, lag_days: int = 0) -> pd.Series:
    """Last value of s dated on or before each date - lag_days."""
    s = s.dropna().sort_index()
    return s.reindex(s.index.union(dates - pd.Timedelta(days=lag_days))).ffill().reindex(dates - pd.Timedelta(days=lag_days)).set_axis(dates)


def nav_on(q: pd.Series, dates: pd.Index, px: dict) -> pd.Series:
    """NAV (trillion yen) on Tokyo dates, rolling q's listed holdings forward from its valuation dates."""
    us = {"baba": "BABA", "tmus": "TMUS", "arm": "ARM"}
    nav = q["V"] - q["L"]
    for col, tk in us.items():
        if q[col]:
            yen = px[tk] * px["fx"].reindex(px[tk].index).ffill()
            nav = nav + q[col] * (asof(yen, dates, 1) / asof(yen, pd.DatetimeIndex([q["val_us"]])).iloc[0] - 1)
    for col, c in (("sbkk", "94340"), ("yahoo", "46890")):
        if q[col]:
            nav = nav + q[col] * (asof(px[c], dates) / asof(px[c], pd.DatetimeIndex([q["val_jp"]])).iloc[0] - 1)
    return nav


def series(root: Path, splits: tuple[str, ...] = ("train",)) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    frs = [load_frame(sp, root, codes=(CODE,)).assign(split=sp) for sp in splits]
    fr = pd.concat(frs).sort_values(["Date", "in_window"]).drop_duplicates("Date", keep="last").set_index("Date")
    end = fr.index.max()
    Q = QTR[QTR["disc"] <= end].copy()
    raw = pd.read_parquet(root / "jquants/equities_bars_daily.parquet", columns=["Date", "Code", "C", "AdjFactor"],
                          filters=[("Code", "in", [CODE, "94340", "46890"])])
    raw = raw.assign(Date=pd.to_datetime(raw["Date"]))
    raw = raw[(raw["Date"] >= "2018-12-01") & (raw["Date"] <= end)]
    jp = raw.pivot(index="Date", columns="Code", values="C")
    fac = raw.pivot(index="Date", columns="Code", values="AdjFactor").fillna(1.0)
    # holdings use split-adjusted closes (9434 split 10:1 on 2024-10-01); 9984 stays raw for market cap below
    adj = jp * fac[::-1].cumprod()[::-1].shift(-1).fillna(1.0)
    us = pd.read_parquet(root / "sbg_ir/us_close_yahoo.parquet").set_index("Date")
    fx = pd.read_parquet(root / "fx/usdjpy_yahoo_daily.parquet").set_index("Date")["Close"]
    us, fx = us[us.index <= end], fx[fx.index <= end]
    px = {"BABA": us["BABA"], "TMUS": us["TMUS"], "ARM": us["ARM"], "fx": fx, "94340": adj["94340"], "46890": adj["46890"]}
    tpx = pd.read_parquet(root / "jquants/indices_bars_daily.parquet").query("Code == '0000'")
    tpx = tpx.assign(Date=pd.to_datetime(tpx["Date"])).set_index("Date")["C"].sort_index()

    d = pd.DataFrame({"p": fr["c"].ffill(), "in_window": fr["in_window"], "split": fr["split"]})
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
        d[f"fex{n}"] = d["p"].shift(-n) / d["p"] - d["tpx"].shift(-n) / d["tpx"]  # NaN past the last split's end
    return d, Q, px


def corr_t(x: pd.Series, y: pd.Series) -> dict:
    z = pd.concat([x, y], axis=1).dropna()
    r, n = z.iloc[:, 0].corr(z.iloc[:, 1]), len(z)
    return {"n": n, "corr": float(r), "t": float(r * np.sqrt((n - 2) / (1 - r * r)))}


def nw_slope(x: pd.Series, y: pd.Series, lags: int) -> dict:
    """OLS slope of y on x with a Newey-West (Bartlett) t-stat."""
    z = pd.concat([x, y], axis=1).dropna()
    xc = z.iloc[:, 0] - z.iloc[:, 0].mean()
    b = float((xc * z.iloc[:, 1]).sum() / (xc * xc).sum())
    u = (z.iloc[:, 1] - z.iloc[:, 1].mean() - b * xc).values
    g = xc.values * u
    s = (g * g).sum() + 2 * sum((1 - l / (lags + 1)) * (g[l:] * g[:-l]).sum() for l in range(1, min(lags, len(g) - 1) + 1))
    return {"n": len(z), "slope": b, "t_nw": float(b / np.sqrt(s / (xc * xc).sum() ** 2))}


def main_valid() -> int:
    """Doc 7.9: z -> 60-day excess (H1) and discount level -> 20-day excess (H2) on valid, run once."""
    root = Path("data")
    d, q, px = series(root, ("train", "valid"))
    v = d[(d["split"] == "valid") & d["in_window"].fillna(False).astype(bool)]
    res = {}
    chk = []
    for k in range(1, len(q)):
        if q["disc"].iloc[k] < v.index.min():
            continue
        dt = pd.DatetimeIndex([q["val_jp"].iloc[k]])
        chk.append({"period": q["period"].iloc[k], "reported": round(float(q["V"].iloc[k] - q["L"].iloc[k]), 2),
                    "rolled_from_prev": round(float(nav_on(q.iloc[k - 1], dt, px).iloc[0]), 2),
                    "held_const": round(float(q["V"].iloc[k - 1] - q["L"].iloc[k - 1]), 2)})
    ck = pd.DataFrame(chk)
    res["nav_check"] = {"mean_abs_err_rolled": float((ck["rolled_from_prev"] / ck["reported"] - 1).abs().mean()),
                        "mean_abs_err_const": float((ck["held_const"] / ck["reported"] - 1).abs().mean()), "rows": chk}
    res["discount_by_year"] = {int(y): {"mean": float(g.mean()), "min": float(g.min()), "max": float(g.max())}
                               for y, g in v["disc_rate"].groupby(v.index.year)}
    res["H1_60d_nw"] = nw_slope(v["z"], v["fex60"], W2)
    res["H1_60d_nonoverlap"] = corr_t(v.iloc[::W2]["z"], v.iloc[::W2]["fex60"]) | {
        "points": [(str(i.date()), round(float(r["z"]), 2), round(float(r["fex60"]), 3)) for i, r in v.iloc[::W2].iterrows() if pd.notna(r["fex60"])]}
    pts = v.iloc[::W]
    res["H2_level_20d"] = corr_t(pts["disc_rate"], pts["fex20"])
    res["H2_by_year"] = {int(y): corr_t(g["disc_rate"], g["fex20"]) for y, g in pts.groupby(pts.index.year)}
    res["pass"] = {"H1": res["H1_60d_nw"]["slope"] > 0 and res["H1_60d_nw"]["t_nw"] > 2.24,
                   "H2": res["H2_level_20d"]["corr"] > 0 and res["H2_level_20d"]["t"] > 2.24}
    # holding rule (reported only): hold 9984 for the next day when D is above the median of all earlier D
    med = d["disc_rate"].shift(1).expanding(ZMIN).median()
    hold = (d["disc_rate"] > med).astype(float).where(med.notna())
    nxt = d["p"].shift(-1) / d["p"] - d["tpx"].shift(-1) / d["tpx"]
    h, r = hold.reindex(v.index), nxt.reindex(v.index)
    ok = r.notna() & h.notna()
    sw = h[ok].diff().abs().fillna(h[ok].iloc[0]).sum()
    res["hold_rule"] = {"days_held": int(h[ok].sum()), "days_flat": int((1 - h[ok]).sum()),
                        "held_mean_daily_excess": float(r[ok][h[ok] == 1].mean()), "flat_mean_daily_excess": float(r[ok][h[ok] == 0].mean()),
                        "held_cum_excess_net": float(r[ok][h[ok] == 1].sum() - sw * COST), "switches": int(sw),
                        "all_days_mean_daily_excess": float(r[ok].mean())}
    res["context"] = {"start": str(v.index.min().date()), "end": str(v.index.max().date()), "days": int(len(v)),
                      "z_mean": float(v["z"].mean()), "z_min": float(v["z"].min()), "z_max": float(v["z"].max())}
    log_experiment(root, {"strategy": "sbg_nav_7.9", "kind": "valid_check", "split": "valid",
                          "params": {"W": W, "W2": W2, "cost": COST, "zmin": ZMIN, "t_gate": 2.24},
                          "result": {k: v_ for k, v_ in res.items() if k not in ("nav_check", "H1_60d_nonoverlap")}
                          | {"nav_check": {k: v_ for k, v_ in res["nav_check"].items() if k != "rows"}}
                          | {"H1_60d_nonoverlap": {k: v_ for k, v_ in res["H1_60d_nonoverlap"].items() if k != "points"}}})
    (root / "rulebt/reports/sbg_nav_valid.json").write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    d.to_parquet(root / "rulebt/reports/sbg_nav_daily_valid.parquet")
    print(json.dumps(res, ensure_ascii=False, indent=1, default=str))
    return 0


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
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main_valid() if "--valid" in sys.argv[1:] else main())

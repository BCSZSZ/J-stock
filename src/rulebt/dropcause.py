"""Doc 7.6: big drops split by cause (financial disclosure / market / margin pressure / no news), forward
returns from the close, no model. Train only. Usage: python -m src.rulebt.dropcause"""
import ast
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from src.rulebt.checks import log_experiment
from src.rulebt.data import code_pos, lag, load_frame
from src.rulebt.strategies import atr, close_ff, roll_valid

DROP_ATR = -1.5
HORIZONS = {"on": "next open", "d1": "1 day", "d3": "3 days", "d5": "5 days"}
ALERT_FLAGS = ("Restricted", "DailyPublication", "Monitoring", "RestrictedByJSF")


def _trading_next(dates: np.ndarray, d: pd.Series, after: pd.Series) -> pd.Series:
    """First trading date >= d, or > d when `after`."""
    i = np.searchsorted(dates, d.to_numpy(), side="left")
    on = (i < len(dates)) & (dates[np.minimum(i, len(dates) - 1)] == d.to_numpy())
    i = np.where(on & after.to_numpy(), i + 1, i)
    return pd.Series(np.where(i < len(dates), dates[np.minimum(i, len(dates) - 1)], np.datetime64("NaT")), index=d.index)


def events(root: Path) -> pd.DataFrame:
    f5, fr = load_frame("train", root), load_frame("train", root, top_n=1000)
    assert len(f5) == len(fr) and (f5["Code"].to_numpy() == fr["Code"].to_numpy()).all()
    pos, cf = code_pos(fr), close_ff(fr)
    a_pct = atr(fr) / cf
    d = pd.DataFrame({"Date": fr["Date"], "Code": fr["Code"]})
    d["tier"] = np.where(f5["eligible"], 1, np.where(fr["eligible"], 2, 0))
    d["r1"] = fr["c"] / lag(cf, pos, 1) - 1
    d["drop_atr"] = d["r1"] / a_pct
    d["gap_atr"] = (fr["o"] / lag(cf, pos, 1) - 1) / a_pct
    d["vol_ratio"] = fr["v"] / lag(roll_valid(fr["v"], pos, 20, "mean"), pos, 1)
    d["prev_down"] = lag(d["r1"], pos, 1) < 0
    same = lambda k: fr["Code"].shift(-k) == fr["Code"]
    d["on"] = (fr["o"].shift(-1) / fr["c"] - 1).where(same(1))
    for k in (1, 3, 5):
        d[f"d{k}"] = (fr["c"].shift(-k) / fr["c"] - 1).where(same(k))
    for k in (1, 3, 5):  # from the next open (short entries cannot rely on the closing auction)
        d[f"o{k}"] = (fr["c"].shift(-k) / fr["o"].shift(-1) - 1).where(same(k))
    d["shortable"] = f5["shortable"].to_numpy()
    nxt_ok = fr["tradable"].shift(-1).where(same(1)).fillna(False).astype(bool)

    dates = np.sort(fr["Date"].unique())
    ds = pd.Series(dates)
    left = ds.groupby(ds.dt.to_period("M")).rank(ascending=False)
    exdiv = set(ds[(left <= 7) & ds.dt.month.isin([3, 9])])

    # 1. financial disclosure reacting on day t
    fs = pd.read_parquet(root / "jquants/fins_summary.parquet", columns=["DiscDate", "DiscTime", "Code"])
    fs["DiscDate"] = pd.to_datetime(fs["DiscDate"])
    after = ~(fs["DiscTime"].fillna("") < "15:00") | (fs["DiscTime"].fillna("") == "")
    fs["Date"] = _trading_next(dates, fs["DiscDate"], after)
    news = fs[["Code", "Date"]].dropna().drop_duplicates().assign(news=True)
    # unknown time: the disclosure day itself also counts
    unk = fs.loc[fs["DiscTime"].fillna("") == "", ["Code"]].assign(Date=_trading_next(dates, fs["DiscDate"], after & False))
    news = pd.concat([news, unk.dropna().assign(news=True)]).drop_duplicates(["Code", "Date"])
    d = d.merge(news, on=["Code", "Date"], how="left")
    d["news"] = d["news"].fillna(False).astype(bool)

    # 2. market: TOPIX day return
    tpx = pd.read_parquet(root / "jquants/indices_bars_daily.parquet").query("Code == '0000'")
    tpx = tpx.assign(Date=pd.to_datetime(tpx["Date"])).set_index("Date")["C"].sort_index()
    d["topix_r"] = d["Date"].map(tpx.pct_change())

    # 3. margin pressure: alert list within t-5..t, or margin long balance / 20d volume in the top 20%
    al = pd.read_parquet(root / "jquants/markets_margin_alert.parquet", columns=["PubDate", "Code", "PubReason"])
    flag = al["PubReason"].map(lambda s: any(ast.literal_eval(s).get(k) == "1" for k in ALERT_FLAGS))
    al = al.loc[flag, ["Code", "PubDate"]].assign(Date=lambda x: pd.to_datetime(x["PubDate"]), alert=1.0)
    d = d.merge(al[["Code", "Date", "alert"]].drop_duplicates(["Code", "Date"]), on=["Code", "Date"], how="left")
    d["alert6"] = roll_valid(d["alert"].fillna(0.0), pos, 6, "max").fillna(0) > 0
    mi = pd.read_parquet(root / "jquants/markets_margin_interest.parquet", columns=["Date", "Code", "LongVol"])
    mi["known"] = pd.to_datetime(mi["Date"]) + pd.Timedelta(days=5)
    raw_vol = (fr["va"] / fr["raw_c"]).where(fr["tradable"])
    d["raw_vol20"] = roll_valid(raw_vol, pos, 20, "mean")
    d = pd.merge_asof(d.sort_values("Date"), mi.sort_values("known")[["known", "Code", "LongVol"]],
                      left_on="Date", right_on="known", by="Code", direction="backward").sort_values(["Code", "Date"])
    d = d.reset_index(drop=True)
    d["margin_days"] = d["LongVol"] / d["raw_vol20"]
    pool1 = d["tier"] == 1
    d["margin_top"] = d["margin_days"].where(pool1).groupby(d["Date"]).rank(pct=True) > 0.8
    d.loc[d["tier"] == 2, "margin_top"] = (d["margin_days"].where(d["tier"] == 2).groupby(d["Date"]).rank(pct=True) > 0.8)

    for h in HORIZONS:  # same-horizon average over the tier-1 pool, for excess returns
        d[f"{h}_pool"] = d[h].where(pool1).groupby(d["Date"]).transform("mean")
    ev = d[(d["tier"] > 0) & (d["drop_atr"] <= DROP_ATR) & nxt_ok.to_numpy() & ~d["Date"].isin(exdiv)
           & (d["Date"] >= pd.Timestamp("2017-04-01"))].copy()
    ev["cause"] = np.select([ev["news"], ev["topix_r"] <= -0.015, ev["alert6"] | ev["margin_top"].fillna(False)],
                            ["1 disclosure", "2 market", "3 margin"], "4 no news")
    return ev


def summarize(x: pd.DataFrame) -> dict:
    out = {"n": int(len(x))}
    for h in HORIZONS:
        y = x[[h, f"{h}_pool", "Date"]].dropna()
        for name, v in (("gross", y[h]), ("excess", y[h] - y[f"{h}_pool"])):
            dd = v.groupby(y["Date"]).mean()
            yr = v.groupby(y["Date"].dt.year).mean()
            out[f"{h}_{name}"] = float(v.mean())
            out[f"{h}_{name}_t"] = float(dd.mean() / dd.std() * np.sqrt(len(dd))) if len(dd) > 2 else np.nan
            out[f"{h}_{name}_yrs_pos"] = f"{int((yr > 0).sum())}/{len(yr)}"
    return out


def worthy(s: dict) -> list:
    return [h for h in HORIZONS if s[f"{h}_gross"] > 0.0025 and s[f"{h}_gross_t"] > 3
            and int(s[f"{h}_gross_yrs_pos"].split("/")[0]) >= 4]


def table(rows: dict) -> str:
    head = "| 组 | 事件数 | " + " | ".join(f"{v} 毛（t）/ 超额" for v in HORIZONS.values()) + " |"
    lines = [head, "|---|---:|" + "---:|" * len(HORIZONS)]
    for k, s in rows.items():
        cells = [f"{s[f'{h}_gross']:+.2%}（{s[f'{h}_gross_t']:.1f}）/ {s[f'{h}_excess']:+.2%}" for h in HORIZONS]
        lines.append(f"| {k} | {s['n']:,} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    root = Path("data")
    ev = events(root)
    res = {}
    for tier in (1, 2):
        e = ev[ev["tier"] == tier]
        rows = {"all big drops": summarize(e)}
        for c, g in e.groupby("cause"):
            rows[c] = summarize(g)
        nn = e[e["cause"] == "4 no news"]
        for name, m in (("4 gap down", nn["gap_atr"] <= -1), ("4 no gap", nn["gap_atr"] > -1),
                        ("4 volume x2+", nn["vol_ratio"] >= 2), ("4 normal volume", nn["vol_ratio"] < 2),
                        ("4 down 2 days", nn["prev_down"]), ("4 first down day", ~nn["prev_down"])):
            rows[name] = summarize(nn[m])
        res[f"tier{tier}"] = rows
        print(f"\n## tier {tier} ({'top 500' if tier == 1 else 'rank 501-1000'})\n")
        print(table(rows))
        print("worth a strategy:", {k: worthy(s) for k, s in rows.items() if worthy(s)} or "none")
    log_experiment(root, {"strategy": "dropcause", "kind": "split", "split": "train", "params": {"drop_atr": DROP_ATR},
                          "result": {t: {k: {h: s[f"{h}_gross"] for h in HORIZONS} for k, s in r.items()} for t, r in res.items()}})
    path = root / "rulebt" / "reports" / "dropcause_train.json"
    path.write_text(json.dumps(res, ensure_ascii=False, indent=1, default=float), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

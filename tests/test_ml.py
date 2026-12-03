import numpy as np
import pandas as pd

from src.ml import walkforward
from src.ml.panel import HORIZON, build_panel_frame


def _inputs(n=40):
    dates = pd.bdate_range("2026-01-05", periods=n).strftime("%Y-%m-%d")
    rows = []
    for code, base in (("11110", 100.0), ("22220", 200.0), ("13060", 300.0)):
        for i, d in enumerate(dates):
            c = base + i
            rows.append({"Date": d, "Code": code, "O": c - 0.5, "H": c + 1, "L": c - 1, "C": c, "UL": 0,
                         "Vo": 1000.0, "Va": 1e6, "AdjFactor": 1.0})
    bars = pd.DataFrame(rows)
    bars.loc[(bars.Code == "22220") & (bars.Date == dates[31]), ["UL", "O", "H"]] = [1, 210.0, 210.0]
    master = bars[["Date", "Code"]].assign(ProdCat=np.where(bars.Code == "13060", 14, 11), Mkt=111, S33=1)
    topix = pd.DataFrame({"Date": dates, "Open": np.arange(n) + 1000.0, "Close": np.arange(n) + 1000.5})
    return bars, master, topix


def test_panel_label_features_and_universe():
    bars, master, topix = _inputs()
    p = build_panel_frame(bars, master, topix, min_adv=0, min_days=25, min_price=0)

    assert set(p["Code"]) == {"11110", "22220"}  # ETF excluded
    a = p[p.Code == "11110"].set_index("Date")
    t = a.index[0]  # first row in universe = bar 25 (min_days=25)
    assert t == pd.Timestamp(bars["Date"].unique()[25])
    # ret_5 only looks back: C(t) / C(t-5)
    assert np.isclose(a.loc[t, "ret_5"], 125 / 120 - 1)
    # label: open(t+1) -> open(t+1+HORIZON)
    assert np.isclose(a.loc[t, "fwd"], (126 + HORIZON - 0.5) / 125.5 - 1)
    # last HORIZON+1 rows have no label
    assert a["fwd"].isna().sum() == HORIZON + 1


def test_blocked_entry_and_no_cross_code_leak():
    bars, master, topix = _inputs()
    p = build_panel_frame(bars, master, topix, min_adv=0, min_days=0, min_price=0, top_n=10)
    b = p[p.Code == "22220"].set_index("Date")
    signal_day = pd.Timestamp(bars["Date"].unique()[30])
    # bar 31 opened at limit-up -> the signal from bar 30 cannot be bought and gets no y
    assert b.loc[signal_day, "blocked"] and np.isnan(b.loc[signal_day, "y"])
    assert not b.drop(signal_day)["blocked"].any()
    # second code's rolling features start fresh (adv20 needs its own 20 bars, ret_60 its own 60)
    assert b.index[0] == pd.Timestamp(bars["Date"].unique()[19])
    assert b["ret_60"].isna().all()


def test_split_dates_purges_before_test_year():
    dates = pd.bdate_range("2023-11-01", "2024-02-28").to_numpy()
    train, test = walkforward.split_dates(dates, 2024)
    assert pd.Timestamp(test[0]) == pd.Timestamp("2024-01-01")
    gap = np.sum((dates > train[-1]) & (dates < test[0]))
    assert gap == walkforward.PURGE


def test_backtest_buffer_keeps_holdings_and_counts_turnover():
    dates = pd.bdate_range("2026-01-05", periods=2 * HORIZON)
    rows = []
    for i, d in enumerate(dates):
        for k in range(50):
            # stock 0 slips to rank 30 after the first rebalance: inside the keep buffer
            score = 100 - k if not (k == 0 and i >= HORIZON) else 100 - 30.5
            rows.append({"Date": d, "Code": f"{k:04d}", "s": score, "fwd": 0.01, "topix_fwd": 0.0,
                         "liq_rank": k + 1, "blocked": False, "S33": k % 3})
    bt = walkforward.backtest(pd.DataFrame(rows), "s")
    first, second = bt[bt.offset == 0].iloc[0], bt[bt.offset == 0].iloc[1]
    assert first["turnover"] == 1.0  # initial buy
    assert second["turnover"] == 0.0  # stock 0 kept by the buffer
    assert np.isclose(bt["long"], 0.01).all()


def test_market_and_sector_features(monkeypatch):
    from src.ml import panel as panel_mod
    bars, master, topix = _inputs()
    monkeypatch.setattr(panel_mod, "MIN_SECTOR_STOCKS", 2)
    p = build_panel_frame(bars, master, topix, min_adv=0, min_days=25, min_price=0)
    d = p[p.Date == p.Date.max()].set_index("Code")
    assert np.isclose(d["sec_ret_5"].iloc[0], d["ret_5"].mean())
    assert np.isclose(d.loc["11110", "ret_5_vs_sec"], d.loc["11110", "ret_5"] - d["ret_5"].mean())
    assert np.isclose(d["mkt_ret_5"].iloc[0], (1039.5) / (1034.5) - 1)
    assert d["breadth_ma25"].iloc[0] == 1.0  # both rising steadily
    monkeypatch.setattr(panel_mod, "MIN_SECTOR_STOCKS", 3)
    p = build_panel_frame(bars, master, topix, min_adv=0, min_days=25, min_price=0)
    assert p["sec_ret_5"].isna().all()  # sector too small

"""Build the date x stock training panel for the cross-sectional ranking model.

One row per (Date, Code) in the point-in-time liquidity universe. Every feature uses data
up to the close of Date only; the label is the open(t+1) -> open(t+6) return, ranked
within that day's universe (y in 0..1).

    .venv/Scripts/python.exe -m src.ml.panel          # -> data/ml/panel.parquet
"""

import argparse
import logging
from pathlib import Path

import numpy as np
import pandas as pd

from src.data.market_sync import BARS_FILE, to_ticker

logger = logging.getLogger(__name__)

HORIZON = 5  # holding days: enter at open t+1, exit at open t+1+HORIZON
PANEL_FILE = Path("ml") / "panel.parquet"
MIN_SECTOR_STOCKS = 5

OWN_FEATURES = ["ret_1", "ret_5", "ret_20", "ret_60", "vol_20", "vol_ratio_20", "ma5_gap", "ma25_gap",
                "range_1", "gap_1", "high60_gap", "log_adv20", "beta_60"]
RANK_FEATURES = [f"{c}_rank" for c in OWN_FEATURES]
# Existing data/features indicators: scale-free ones as-is, price/volume levels as ratios.
INDICATOR_DIRECT = ["RSI_14", "ADX_14", "Stoch_K", "BB_PctB", "BB_Width", "ATR_Ratio", "TrendStrength_200",
                    "Volume_Surge_20_120", "ATR_Z_60"]
INDICATOR_DERIVED = ["ema20_gap", "ema50_gap", "cloud_top_gap", "cloud_bot_gap", "tenkan_kijun", "macd_hist_n",
                     "obv_slope_n", "llv9_gap", "bb_squeeze"]
INDICATOR_SOURCE = ["Date", "Close", "EMA_20", "EMA_50", "Ichi_Tenkan", "Ichi_Kijun", "Ichi_SpanA", "Ichi_SpanB",
                    "MACD_Hist", "OBV_Slope_20", "Volume_SMA_20", "LLV_9", "BB_Width_Q20_100"] + INDICATOR_DIRECT
# Same value for every stock on a date: only useful in combination with stock features.
MARKET_FEATURES = ["mkt_ret_5", "mkt_ret_20", "mkt_vol_20", "mkt_ma200_gap", "breadth_ma25"]
# Sector averages over universe stocks only; the raw 33-sector code is a separate group
# because as a categorical it lets the model memorise "this sector was strong".
SECTOR_FEATURES = ["sec_ret_5", "sec_ret_20", "sec_ret_60", "ret_5_vs_sec", "ret_20_vs_sec", "vol_20_vs_sec"]
FEATURE_GROUPS = {
    "base": OWN_FEATURES + RANK_FEATURES + INDICATOR_DIRECT + INDICATOR_DERIVED,  # phase 1
    "market": MARKET_FEATURES,
    "sector": SECTOR_FEATURES,
    "sector_code": ["S33"],
}
CATEGORICAL = ["S33"]
FEATURES = [c for g in FEATURE_GROUPS.values() for c in g]


def _lag(s: pd.Series, pos: np.ndarray, k: int) -> pd.Series:
    """s shifted by k rows within each code (frame sorted by Code, Date; pos = row index in code)."""
    out = s.shift(k)
    return out.where(pos >= k)


def _lead(s: pd.Series, pos_from_end: np.ndarray, k: int) -> pd.Series:
    out = s.shift(-k)
    return out.where(pos_from_end >= k)


def _roll(s: pd.Series, pos: np.ndarray, w: int, fn: str) -> pd.Series:
    out = getattr(s.rolling(w), fn)()
    return out.where(pos >= w - 1)


def build_panel_frame(bars: pd.DataFrame, master: pd.DataFrame, topix: pd.DataFrame, *, top_n: int = 1000,
                      min_adv: float = 5e7, min_days: int = 60, min_price: float = 100.0) -> pd.DataFrame:
    """bars: raw J-Quants bars (Date, Code, O, H, L, C, UL, Vo, Va, AdjFactor), Date as YYYY-MM-DD.
    master: daily listing snapshots (Date, Code, ProdCat, Mkt, S33). topix: Date, Open, Close."""
    df = bars[["Date", "Code", "O", "H", "L", "C", "UL", "Vo", "Va", "AdjFactor"]].copy()
    df["Date"] = pd.to_datetime(df["Date"])
    df = df.sort_values(["Code", "Date"]).reset_index(drop=True)
    code = df["Code"]
    pos = df.groupby("Code", sort=False).cumcount().to_numpy()
    pos_end = df[::-1].groupby("Code", sort=False).cumcount()[::-1].to_numpy()

    f = df["AdjFactor"].fillna(1.0)
    after = f[::-1].groupby(code[::-1], sort=False).cumprod()[::-1] / f
    raw_c, raw_o, raw_h = df["C"], df["O"], df["H"]
    o, h, l, c = (df[k] * after for k in ["O", "H", "L", "C"])
    vo = df["Vo"] / after

    out = df[["Date", "Code"]].copy()
    c1 = _lag(c, pos, 1)
    out["ret_1"] = c / c1 - 1
    for k in (5, 20, 60):
        out[f"ret_{k}"] = c / _lag(c, pos, k) - 1
    out["vol_20"] = _roll(out["ret_1"], pos, 20, "std")
    out["vol_ratio_20"] = vo / _roll(vo, pos, 20, "mean")
    out["ma5_gap"] = c / _roll(c, pos, 5, "mean") - 1
    out["ma25_gap"] = c / _roll(c, pos, 25, "mean") - 1
    out["range_1"] = (h - l) / c
    out["gap_1"] = o / c1 - 1
    out["high60_gap"] = c / _roll(h, pos, 60, "max") - 1
    adv20 = _roll(df["Va"], pos, 20, "mean")
    out["log_adv20"] = np.log1p(adv20)

    tpx = topix[["Date", "Open", "Close"]].copy()
    tpx["Date"] = pd.to_datetime(tpx["Date"])
    tpx = tpx.sort_values("Date").reset_index(drop=True)
    tpx["m"] = tpx["Close"].pct_change(fill_method=None)
    tpx["topix_fwd"] = tpx["Open"].shift(-(1 + HORIZON)) / tpx["Open"].shift(-1) - 1
    tpx["mkt_ret_5"] = tpx["Close"].pct_change(5, fill_method=None)
    tpx["mkt_ret_20"] = tpx["Close"].pct_change(20, fill_method=None)
    tpx["mkt_vol_20"] = tpx["m"].rolling(20).std()
    tpx["mkt_ma200_gap"] = tpx["Close"] / tpx["Close"].rolling(200).mean() - 1
    m = df["Date"].map(tpx.set_index("Date")["m"])
    r = out["ret_1"]
    cov = _roll(r * m, pos, 60, "mean") - _roll(r, pos, 60, "mean") * _roll(m, pos, 60, "mean")
    var = _roll(m * m, pos, 60, "mean") - _roll(m, pos, 60, "mean") ** 2
    out["beta_60"] = cov / var

    # Label: enter at next open, exit HORIZON days later at the open.
    out["fwd"] = _lead(o, pos_end, 1 + HORIZON) / _lead(o, pos_end, 1) - 1
    out["topix_fwd"] = df["Date"].map(tpx.set_index("Date")["topix_fwd"])
    # Opened at limit-up and never traded lower: a buy order at the open does not fill.
    out["blocked"] = (_lead(df["UL"], pos_end, 1) == 1) & (_lead(raw_o, pos_end, 1) == _lead(raw_h, pos_end, 1))

    mst = master[["Date", "Code", "ProdCat", "Mkt", "S33"]].copy()
    mst["Date"] = pd.to_datetime(mst["Date"])
    out = out.merge(mst, on=["Date", "Code"], how="left")
    eligible = ((out["ProdCat"] == 11) & (out["Mkt"] != 105)  # domestic common stock, not TOKYO PRO MARKET
                & (pos >= min_days) & (raw_c >= min_price) & (adv20 >= min_adv)).to_numpy()
    out["adv20"] = adv20
    out["liq_rank"] = out["adv20"].where(eligible).groupby(out["Date"]).rank(ascending=False, method="first")
    out = out[out["liq_rank"] <= top_n].reset_index(drop=True)

    labelled = out["fwd"].notna() & ~out["blocked"]
    out["y"] = out["fwd"].where(labelled).groupby(out["Date"]).rank(pct=True)
    for col in OWN_FEATURES:
        out[f"{col}_rank"] = out.groupby("Date")[col].rank(pct=True)

    mkt = tpx.set_index("Date")
    for col in ["mkt_ret_5", "mkt_ret_20", "mkt_vol_20", "mkt_ma200_gap"]:
        out[col] = out["Date"].map(mkt[col])
    out["breadth_ma25"] = (out["ma25_gap"] > 0).astype(float).where(out["ma25_gap"].notna()).groupby(out["Date"]).transform("mean")

    sec = out.groupby(["Date", "S33"])
    enough = sec["Code"].transform("size") >= MIN_SECTOR_STOCKS
    for k in (5, 20, 60):
        out[f"sec_ret_{k}"] = sec[f"ret_{k}"].transform("mean").where(enough)
    out["ret_5_vs_sec"] = out["ret_5"] - out["sec_ret_5"]
    out["ret_20_vs_sec"] = out["ret_20"] - out["sec_ret_20"]
    out["vol_20_vs_sec"] = (out["vol_20"] / sec["vol_20"].transform("median") - 1).where(enough)
    return out


def add_indicator_features(panel: pd.DataFrame, features_dir: Path) -> pd.DataFrame:
    """Join the scale-free / ratio versions of data/features/{ticker}_features.parquet."""
    frames = []
    for code in panel["Code"].unique():
        path = features_dir / f"{to_ticker(code)}_features.parquet"
        if not path.exists():
            continue
        d = pd.read_parquet(path, columns=INDICATOR_SOURCE)
        d["Code"] = code
        frames.append(d)
    ind = pd.concat(frames, ignore_index=True)
    ind["Date"] = pd.to_datetime(ind["Date"])
    c = ind["Close"]
    ind["ema20_gap"] = c / ind["EMA_20"] - 1
    ind["ema50_gap"] = c / ind["EMA_50"] - 1
    ind["cloud_top_gap"] = c / ind[["Ichi_SpanA", "Ichi_SpanB"]].max(axis=1, skipna=False) - 1
    ind["cloud_bot_gap"] = c / ind[["Ichi_SpanA", "Ichi_SpanB"]].min(axis=1, skipna=False) - 1
    ind["tenkan_kijun"] = ind["Ichi_Tenkan"] / ind["Ichi_Kijun"] - 1
    ind["macd_hist_n"] = ind["MACD_Hist"] / c
    ind["obv_slope_n"] = ind["OBV_Slope_20"] / ind["Volume_SMA_20"]
    ind["llv9_gap"] = c / ind["LLV_9"] - 1
    ind["bb_squeeze"] = ind["BB_Width"] / ind["BB_Width_Q20_100"]
    ind = ind[["Date", "Code"] + INDICATOR_DIRECT + INDICATOR_DERIVED]
    ind = ind.replace([np.inf, -np.inf], np.nan)
    return panel.merge(ind, on=["Date", "Code"], how="left")


def build_panel(data_root: Path) -> pd.DataFrame:
    bars = pd.read_parquet(data_root / BARS_FILE,
                           columns=["Date", "Code", "O", "H", "L", "C", "UL", "Vo", "Va", "AdjFactor"])
    master = pd.read_parquet(data_root / "jquants" / "equities_master.parquet",
                             columns=["Date", "Code", "ProdCat", "Mkt", "S33"])
    topix = pd.read_parquet(data_root / "benchmarks" / "topix_daily.parquet")
    panel = build_panel_frame(bars, master, topix)
    del bars, master
    panel = add_indicator_features(panel, data_root / "features")
    num = panel.select_dtypes("float64").columns
    panel[num] = panel[num].astype("float32")
    return panel


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-root", default="data")
    args = ap.parse_args()
    root = Path(args.data_root)
    panel = build_panel(root)
    path = root / PANEL_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    panel.to_parquet(path, index=False)
    days = panel.groupby("Date").size()
    print(f"panel: {len(panel)} rows, {panel['Code'].nunique()} codes, {len(days)} days "
          f"({panel['Date'].min().date()} ~ {panel['Date'].max().date()}), {days.mean():.0f} stocks/day, "
          f"labelled {panel['y'].notna().mean():.1%}, blocked {panel['blocked'].sum()}")
    print("feature coverage (non-null share):")
    cov = panel[FEATURES].notna().mean().sort_values()
    print(cov.head(10).round(3).to_string())
    print(f"-> {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

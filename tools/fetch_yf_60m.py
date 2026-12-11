"""Fetch Yahoo Finance 60-minute bars for the rule-backtest pool (exploratory; unofficial source).

Pool: every domestic common stock that was in the top-500 turnover universe on any day since --start,
plus the ETFs 1306 and 1321. Saves one parquet per batch under data/intraday/yf_60m/ and skips batches
already saved, so it can be rerun after an interruption.

Known data issues (checked against J-Quants daily, 2026-12-11): since the 2024-11-05 move to a 15:30 close,
the last bar often misses the closing auction and the first bar's open often differs from the official open;
volume is 0 on many bars (the 09:00 bar most days). Highs and lows are mostly accurate. Delisted codes are absent.
"""
import argparse
import time
from pathlib import Path

import pandas as pd
import yfinance as yf

from src.rulebt.data import build_frame

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "intraday" / "yf_60m"


def pool_codes(start: str) -> list[str]:
    bars = pd.read_parquet(ROOT / "data/jquants/equities_bars_daily.parquet",
                           columns=["Date", "Code", "O", "H", "L", "C", "UL", "LL", "Vo", "Va", "AdjFactor"])
    master = pd.read_parquet(ROOT / "data/jquants/equities_master.parquet",
                             columns=["Date", "Code", "ProdCat", "Mkt", "Mrgn", "S33"])
    # history before start is needed for the 60-row and 20-day turnover rules
    bars = bars[pd.to_datetime(bars["Date"]) >= pd.Timestamp(start) - pd.Timedelta(days=150)]
    fr = build_frame(bars, master, pd.Timestamp(start), pd.Timestamp("2099-12-31"))
    codes = sorted(fr.loc[fr["in_window"] & fr["eligible"], "Code"].unique())
    return codes + ["13060", "13210"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2023-12-01")
    ap.add_argument("--batch", type=int, default=50)
    ap.add_argument("--pause", type=float, default=2.0)
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    codes = pool_codes(a.start)
    pd.Series(codes, name="Code").to_csv(OUT / "codes.csv", index=False)
    print(f"{len(codes)} codes", flush=True)
    for b in range(0, len(codes), a.batch):
        path = OUT / f"batch_{b // a.batch:03d}.parquet"
        if path.exists():
            continue
        chunk = codes[b:b + a.batch]
        tick = {c[:4] + ".T": c for c in chunk}
        df = yf.download(list(tick), period="730d", interval="60m", group_by="ticker", auto_adjust=False,
                         prepost=False, progress=False, threads=True)
        rows = []
        for t, c in tick.items():
            if t not in df.columns.get_level_values(0):
                continue
            d = df[t].dropna(how="all")
            if d.empty:
                continue
            d = d.rename(columns=str.lower).rename(columns={"adj close": "adj_close"})
            d.index = d.index.tz_convert("Asia/Tokyo").tz_localize(None)
            rows.append(d.rename_axis("Datetime").reset_index().assign(Code=c))
        got = pd.concat(rows, ignore_index=True) if rows else pd.DataFrame()
        got.to_parquet(path, index=False)
        print(f"batch {b // a.batch}: {len(rows)}/{len(chunk)} codes, {len(got)} rows", flush=True)
        time.sleep(a.pause)


if __name__ == "__main__":
    main()

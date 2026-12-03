"""Rebuild the per-ticker data lake from the J-Quants bulk downloads.

  raw_prices/{ticker}.parquet               from data/jquants/equities_bars_daily.parquet
                                            (split adjustment recomputed over full history)
  raw_financials/{ticker}_financials.parquet from data/jquants_bulk/fins/summary/*.csv.gz
  benchmarks/topix_daily.parquet            from data/jquants/indices_bars_daily_topix.parquet

Rows in existing files that pre-date the bulk history (Light plan starts 2021-12) are kept.

    .venv/Scripts/python.exe tools/fetch_jquants_bulk.py
    .venv/Scripts/python.exe tools/rebuild_from_bulk.py [--history-dir data/raw_prices_backup_YYYYMMDD]
"""

import argparse
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.data.market_sync import rebuild_raw_prices, to_ticker  # noqa: E402

DATA = Path("data")


def rebuild_financials() -> None:
    files = sorted((DATA / "jquants_bulk" / "fins" / "summary").rglob("*.csv.gz"))
    # Same format as the API-fetched files: every column str, blanks as "".
    bulk = pd.concat([pd.read_csv(f, dtype=str, keep_default_na=False) for f in files], ignore_index=True)
    out_dir = DATA / "raw_financials"
    kept = 0
    for code, new in bulk.groupby("Code", sort=True):
        path = out_dir / f"{to_ticker(code)}_financials.parquet"
        frames = [new]
        if path.exists():
            old = pd.read_parquet(path)
            old = old[~old["DiscNo"].isin(new["DiscNo"])]
            kept += len(old)
            frames.insert(0, old)
        df = pd.concat(frames, ignore_index=True).fillna("").astype("str").drop_duplicates("DiscNo", keep="last")
        df.sort_values(["DiscDate", "DiscNo"]).reset_index(drop=True).to_parquet(path, index=False)
    print(f"financials: {bulk['Code'].nunique()} files from {len(bulk)} disclosures; kept {kept} older rows")


def rebuild_topix() -> None:
    new = pd.read_parquet(DATA / "jquants" / "indices_bars_daily_topix.parquet")
    new = new.rename(columns={"O": "Open", "H": "High", "L": "Low", "C": "Close"})
    new["Date"] = pd.to_datetime(new["Date"]).astype("datetime64[us]")
    path = DATA / "benchmarks" / "topix_daily.parquet"
    old = pd.read_parquet(path) if path.exists() else new.iloc[:0]
    old["Date"] = pd.to_datetime(old["Date"]).astype("datetime64[us]")
    overlap = old.merge(new, on="Date", suffixes=("_old", ""))
    diff = (overlap["Close"] - overlap["Close_old"]).abs().max() if len(overlap) else 0.0
    older = old[old["Date"] < new["Date"].min()]
    df = pd.concat([older, new[old.columns]], ignore_index=True).sort_values("Date")
    df.to_parquet(path, index=False)
    print(f"topix: {len(df)} rows ({len(older)} older kept), {df['Date'].min().date()} ~ {df['Date'].max().date()}, "
          f"max close diff on overlap {diff:.4f}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--history-dir", help="read pre-bulk price rows from here (e.g. a backup) instead of raw_prices")
    args = ap.parse_args()

    r = rebuild_raw_prices(DATA, history_dir=args.history_dir)
    print(f"raw_prices: wrote {r['written']} files; kept {r['kept_old_rows']} pre-bulk rows; {len(r['notes'])} notes")
    for n in r["notes"]:
        print("  " + n)
    rebuild_financials()
    rebuild_topix()
    return 0


if __name__ == "__main__":
    sys.exit(main())

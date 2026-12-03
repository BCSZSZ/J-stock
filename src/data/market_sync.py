"""Market-wide price data built from J-Quants raw daily bars.

The source of truth is data/jquants/equities_bars_daily.parquet: unadjusted bars for
every listed code plus AdjFactor (seeded by tools/fetch_jquants_bulk.py, then extended
one trading day per request by sync_daily_bars). Per-ticker raw_prices files are always
regenerated from it, so split adjustment is recomputed over the full history:

    adj_price(t)  = raw_price(t)  * prod(AdjFactor(s) for s > t)
    adj_volume(t) = raw_volume(t) / prod(AdjFactor(s) for s > t)
"""

import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable, Optional

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

BARS_FILE = Path("jquants") / "equities_bars_daily.parquet"
BAR_COLUMNS = ["Date", "Code", "O", "H", "L", "C", "UL", "LL", "Vo", "Va", "AdjFactor", "MktCap", "ExRT"]
PRICE_COLS = ["Open", "High", "Low", "Close"]
OVERLAP_DAYS = 20
MAX_RATIO_SPREAD = 0.01


def to_ticker(code: str) -> str:
    """J-Quants 5-char code -> project ticker ('72030' -> '7203', '130A0' -> '130A')."""
    return code[:4] if len(code) == 5 and code.endswith("0") else code


def adjust_bars(g: pd.DataFrame) -> pd.DataFrame:
    """Raw bars of one code -> project OHLCV with split adjustment to the latest basis."""
    g = g.sort_values("Date")
    f = g["AdjFactor"].fillna(1.0).to_numpy()
    after = np.concatenate([np.cumprod(f[::-1])[::-1][1:], [1.0]])  # product of factors strictly after t
    return pd.DataFrame(
        {
            "Date": pd.to_datetime(g["Date"]).astype("datetime64[us]").to_numpy(),
            "Open": g["O"].to_numpy() * after,
            "High": g["H"].to_numpy() * after,
            "Low": g["L"].to_numpy() * after,
            "Close": g["C"].to_numpy() * after,
            "Volume": g["Vo"].to_numpy() / after,
        }
    )


def _prepend_old_history(new: pd.DataFrame, old_path: Path) -> tuple[pd.DataFrame, int, str]:
    """Keep rows older than the bar history from an existing file, rescaled via the overlap ratio."""
    if not old_path.exists():
        return new, 0, ""
    old = pd.read_parquet(old_path)
    old["Date"] = pd.to_datetime(old["Date"]).astype("datetime64[us]")
    older = old[old["Date"] < new["Date"].min()]
    if older.empty:
        return new, 0, ""
    ov = old.merge(new, on="Date", suffixes=("_old", "")).dropna(subset=["Close_old", "Close"])
    ov = ov[ov["Close_old"] > 0].head(OVERLAP_DAYS)
    if ov.empty:
        return new, 0, "no overlap; old rows dropped"
    ratios = ov["Close"] / ov["Close_old"]
    ratio = float(ratios.median())
    spread = float((ratios.max() - ratios.min()) / ratio)
    if spread > MAX_RATIO_SPREAD:
        return new, 0, f"overlap ratio unstable ({spread:.2%}); old rows dropped"
    older = older.copy()
    older[PRICE_COLS] = older[PRICE_COLS] * ratio
    older["Volume"] = older["Volume"] / ratio
    note = "" if abs(ratio - 1) < 1e-3 else f"old rows rescaled x{ratio:.6g}"
    return pd.concat([older[new.columns], new], ignore_index=True), len(older), note


def rebuild_raw_prices(
    data_root: str | Path = "data",
    codes: Optional[Iterable[str]] = None,
    history_dir: Optional[str | Path] = None,
) -> dict:
    """Regenerate data_root/raw_prices/{ticker}.parquet from the raw bar store.

    codes: J-Quants codes to rebuild (default: all). history_dir: where to read rows older
    than the bar store from (default: raw_prices itself, which makes reruns idempotent).
    """
    data_root = Path(data_root)
    out_dir = data_root / "raw_prices"
    history_dir = Path(history_dir) if history_dir else out_dir
    cols = ["Date", "Code", "O", "H", "L", "C", "Vo", "AdjFactor"]
    bars = pd.read_parquet(data_root / BARS_FILE, columns=cols)
    if codes is not None:
        bars = bars[bars["Code"].isin(set(codes))]
    out_dir.mkdir(parents=True, exist_ok=True)
    notes, kept, written = [], 0, 0
    for code, g in bars.groupby("Code", sort=True):
        ticker = to_ticker(code)
        df, n_old, note = _prepend_old_history(adjust_bars(g), history_dir / f"{ticker}.parquet")
        df.to_parquet(out_dir / f"{ticker}.parquet", index=False)
        written += 1
        kept += n_old
        if note:
            notes.append(f"{ticker}: {note}")
    return {"written": written, "kept_old_rows": kept, "notes": notes}


def sync_daily_bars(client, data_root: str | Path = "data", today: Optional[date] = None) -> list[str]:
    """Append every weekday after the store's last date, one by-date request each.

    Returns the dates that had data. A day without data yet (holiday, or not yet
    published) is simply retried on the next run, since the store's max date is unchanged.
    """
    path = Path(data_root) / BARS_FILE
    store = pd.read_parquet(path)
    last = datetime.strptime(str(store["Date"].max()), "%Y-%m-%d").date()
    today = today or datetime.now().date()

    new_frames, new_dates = [], []
    day = last + timedelta(days=1)
    while day <= today:
        if day.weekday() < 5:
            d = day.strftime("%Y-%m-%d")
            rows = client.get_daily_bars_by_date(d)
            if rows:
                df = pd.DataFrame(rows).reindex(columns=BAR_COLUMNS)
                new_frames.append(df)
                new_dates.append(d)
                logger.info(f"Market bars {d}: {len(df)} codes")
        day += timedelta(days=1)

    if not new_frames:
        return []
    new = pd.concat(new_frames, ignore_index=True)
    for col in BAR_COLUMNS[2:]:
        new[col] = pd.to_numeric(new[col], errors="coerce").astype(store[col].dtype)
    new["Date"] = new["Date"].astype(store["Date"].dtype)
    new["Code"] = new["Code"].astype(store["Code"].dtype)
    merged = pd.concat([store, new], ignore_index=True).drop_duplicates(["Date", "Code"], keep="last")
    tmp = path.with_suffix(".parquet.part")
    merged.to_parquet(tmp, index=False)
    tmp.replace(path)
    return new_dates


def sync_market_prices(client, data_root: str | Path = "data") -> Optional[dict]:
    """Daily entry point: extend the bar store, then rebuild raw_prices for the codes that changed.

    Returns None when no bar store exists (caller should fall back to per-ticker fetch).
    """
    if not (Path(data_root) / BARS_FILE).exists():
        return None
    new_dates = sync_daily_bars(client, data_root)
    if not new_dates:
        return {"new_dates": [], "written": 0}
    bars = pd.read_parquet(Path(data_root) / BARS_FILE, columns=["Date", "Code"])
    codes = bars.loc[bars["Date"].isin(new_dates), "Code"].unique()
    result = rebuild_raw_prices(data_root, codes=codes)
    result["new_dates"] = new_dates
    return result

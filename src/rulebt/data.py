"""Daily bar frame for rule-strategy backtests.

Data splits were fixed on 2026-12-11, before any strategy was run on them:

    train  2017-04-01 .. 2022-12-31     (data starts 2016-12; the universe needs 60 rows of history)
    valid  2023-01-01 .. 2024-12-31
    test   2025-01-01 .. (latest)     -- needs allow_test=True, only on the user's explicit instruction

A split's frame holds every row from the start of the data (2016-12) up to the split end, so
indicators may use earlier history, but nothing after the split end is read. Split adjustment
uses only the AdjFactors inside that range, so prices are on the basis of the split's last day
and no later corporate action leaks in. Only rows with in_window=True may produce signals; a
trade still open at the split end is closed at the last close (exit reason "end").

Columns (one row per Code x trading day, sorted by Code, Date):
    o h l c v       split-adjusted OHLC and volume (shares); NaN on days without trades
    raw_c va        unadjusted close (yen), turnover (yen)
    up_lock dn_lock J-Quants UL / LL: the day touched the daily price limit
    tradable        the day has trades (o not NaN)
    eligible        point-in-time universe: domestic common stock, not TOKYO PRO, raw close
                    >= 100, >= 60 rows of history, top_n by 20-day mean turnover. With codes=
                    (a fixed list, e.g. ETFs): those codes on every day with trades and >= 60 rows
    shortable       貸借銘柄 on that day (master Mrgn == 2)
    s33             33-sector code
    in_window       Date inside the split
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

SPLITS = {
    "train": ("2017-04-01", "2022-12-31"),
    "valid": ("2023-01-01", "2024-12-31"),
    "test": ("2025-01-01", "2099-12-31"),
}
BARS_FILE = Path("jquants") / "equities_bars_daily.parquet"
MASTER_FILE = Path("jquants") / "equities_master.parquet"
CACHE_DIR = Path("rulebt") / "cache"
MIN_DAYS = 60
MIN_PRICE = 100.0
ADV_WINDOW = 20


class SplitLocked(PermissionError):
    pass


def split_window(split: str) -> tuple[pd.Timestamp, pd.Timestamp]:
    start, end = SPLITS[split]
    return pd.Timestamp(start), pd.Timestamp(end)


def check_access(split: str, allow_test: bool) -> None:
    if split not in SPLITS:
        raise ValueError(f"unknown split {split!r}; choose from {list(SPLITS)}")
    if split == "test" and not allow_test:
        raise SplitLocked("the test split is locked; it may be read only on the user's explicit instruction")


def build_frame(bars: pd.DataFrame, master: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp,
                top_n: int = 500, codes: tuple[str, ...] | None = None) -> pd.DataFrame:
    """bars: raw J-Quants bars (Date, Code, O, H, L, C, UL, LL, Vo, Va, AdjFactor), Date as string or datetime.
    master: daily listing snapshots (Date, Code, ProdCat, Mkt, Mrgn, S33)."""
    df = bars.copy()
    df["Date"] = pd.to_datetime(df["Date"])
    df = df[df["Date"] <= end]
    mst = master.copy()
    mst["Date"] = pd.to_datetime(mst["Date"])
    mst = mst[mst["Date"] <= end]
    # Keep codes that are ever a domestic common stock outside TOKYO PRO inside the range.
    common = mst.loc[(mst["ProdCat"] == 11) & (mst["Mkt"] != 105), "Code"].unique() if codes is None else list(codes)
    df = df[df["Code"].isin(common)].sort_values(["Code", "Date"]).reset_index(drop=True)

    code = df["Code"]
    f = df["AdjFactor"].fillna(1.0)
    after = f[::-1].groupby(code[::-1], sort=False).cumprod()[::-1] / f  # product of factors strictly after t
    out = pd.DataFrame({"Date": df["Date"], "Code": code})
    for src, dst in (("O", "o"), ("H", "h"), ("L", "l"), ("C", "c")):
        out[dst] = df[src] * after
    out["v"] = df["Vo"] / after
    out["raw_c"] = df["C"]
    out["va"] = df["Va"]
    out["up_lock"] = df["UL"].fillna(0).astype(bool)
    out["dn_lock"] = df["LL"].fillna(0).astype(bool)
    out["tradable"] = df["O"].notna() & df["H"].notna() & df["L"].notna() & df["C"].notna()

    pos = out.groupby("Code", sort=False).cumcount().to_numpy()
    adv = out["va"].fillna(0.0).rolling(ADV_WINDOW).mean().where(pos >= ADV_WINDOW - 1)
    out = out.merge(mst[["Date", "Code", "ProdCat", "Mkt", "Mrgn", "S33"]], on=["Date", "Code"], how="left")
    if codes is None:
        ok = ((out["ProdCat"] == 11) & (out["Mkt"] != 105) & (pos >= MIN_DAYS) & (out["raw_c"] >= MIN_PRICE)
              & out["tradable"] & (adv > 0)).to_numpy()
        rank = adv.where(ok).groupby(out["Date"]).rank(ascending=False, method="first")
        out["eligible"] = (rank <= top_n).to_numpy()
    else:
        out["eligible"] = (out["tradable"] & (pos >= MIN_DAYS)).to_numpy()
    out["shortable"] = (out["Mrgn"] == 2).to_numpy()
    out["s33"] = out["S33"]
    out["in_window"] = (out["Date"] >= start).to_numpy()
    out = out.drop(columns=["ProdCat", "Mkt", "Mrgn", "S33"])
    return out.sort_values(["Code", "Date"]).reset_index(drop=True)


def load_frame(split: str, data_root: str | Path = "data", *, top_n: int = 500, codes: tuple[str, ...] | None = None,
               allow_test: bool = False, use_cache: bool = True) -> pd.DataFrame:
    check_access(split, allow_test)
    root = Path(data_root)
    start, end = split_window(split)
    src = [root / BARS_FILE, root / MASTER_FILE]
    key = "|".join([split, Path(__file__).read_text(encoding="utf-8")]
                   + [f"{p.stat().st_mtime_ns}:{p.stat().st_size}" for p in src])
    prefix = f"{split}_n{top_n}_" if codes is None else f"{split}_codes{'-'.join(sorted(codes))}_"
    cache = root / CACHE_DIR / f"{prefix}{hashlib.sha1(key.encode()).hexdigest()[:12]}.parquet"
    if use_cache and cache.exists():
        return pd.read_parquet(cache)
    bars = pd.read_parquet(src[0], columns=["Date", "Code", "O", "H", "L", "C", "UL", "LL", "Vo", "Va", "AdjFactor"],
                           filters=[("Date", "<=", end.strftime("%Y-%m-%d"))])
    master = pd.read_parquet(src[1], columns=["Date", "Code", "ProdCat", "Mkt", "Mrgn", "S33"],
                             filters=[("Date", "<=", end.strftime("%Y-%m-%d"))])
    frame = build_frame(bars, master, start, end, top_n=top_n, codes=codes)
    if use_cache:
        cache.parent.mkdir(parents=True, exist_ok=True)
        for old in cache.parent.glob(f"{prefix}*.parquet"):
            old.unlink()
        frame.to_parquet(cache, index=False)
    return frame


# ---- indicator helpers: frame is sorted by Code, Date; these never cross a code boundary ----

def code_pos(frame: pd.DataFrame) -> np.ndarray:
    return frame.groupby("Code", sort=False).cumcount().to_numpy()


def lag(s: pd.Series, pos: np.ndarray, k: int = 1) -> pd.Series:
    """Value k rows earlier within the same code (k > 0 only: no lead helper on purpose)."""
    if k <= 0:
        raise ValueError("lag needs k > 0")
    return s.shift(k).where(pos >= k)


def roll(s: pd.Series, pos: np.ndarray, w: int, fn: str) -> pd.Series:
    """Trailing w-row window ending at the current row, within the same code."""
    return getattr(s.rolling(w), fn)().where(pos >= w - 1)

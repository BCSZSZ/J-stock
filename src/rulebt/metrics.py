"""Standard report numbers for every rule strategy."""

from __future__ import annotations

import numpy as np
import pandas as pd

from src.rulebt.engine import ROWS_PER_YEAR


def trade_stats(tr: pd.DataFrame) -> dict:
    if tr.empty:
        return {"n_trades": 0}
    net = tr["net"]
    win, loss = net[net > 0], net[net <= 0]
    return {
        "n_trades": int(len(tr)),
        "win_rate": float((net > 0).mean()),
        "avg_win": float(win.mean()) if len(win) else 0.0,
        "avg_loss": float(loss.mean()) if len(loss) else 0.0,
        "payoff": float(win.mean() / -loss.mean()) if len(win) and len(loss) and loss.mean() < 0 else np.nan,
        "expectancy": float(net.mean()),
        "expectancy_gross": float(tr["gross"].mean()),
        "median_net": float(net.median()),
        "t_stat": float(net.mean() / net.std(ddof=1) * np.sqrt(len(net))) if len(net) > 1 and net.std() > 0 else np.nan,
        "profit_factor": float(win.sum() / -loss.sum()) if loss.sum() < 0 else np.inf,
        "avg_hold_rows": float(tr["hold_rows"].mean()),
        "mae_p50": float(tr["mae"].median()), "mae_p10": float(tr["mae"].quantile(0.1)),
        "mfe_p50": float(tr["mfe"].median()), "mfe_p90": float(tr["mfe"].quantile(0.9)),
        "reasons": tr["reason"].value_counts().to_dict(),
    }


def equity_stats(daily: pd.DataFrame, slots: int) -> dict:
    r = daily["ret"]
    eq = (1 + r).cumprod()
    years = len(r) / ROWS_PER_YEAR
    dd = eq / np.maximum(eq.cummax(), 1.0) - 1  # the peak starts at the initial capital
    return {
        "slots": slots,
        "ann_return": float(eq.iloc[-1] ** (1 / years) - 1) if years > 0 else np.nan,
        "ann_vol": float(r.std() * np.sqrt(ROWS_PER_YEAR)),
        "sharpe": float(r.mean() / r.std() * np.sqrt(ROWS_PER_YEAR)) if r.std() > 0 else np.nan,
        "max_drawdown": float(dd.min()),
        "utilization": float((daily["n_open"].clip(upper=slots) / slots).mean()),
        "n_accepted": len(daily.attrs.get("accepted", [])),
    }


def by_year(tr: pd.DataFrame, daily: pd.DataFrame) -> pd.DataFrame:
    y = tr.groupby(tr["entry_date"].dt.year)["net"].agg(n="size", expectancy="mean", win_rate=lambda x: (x > 0).mean())
    y["book_return"] = (1 + daily["ret"]).groupby(daily.index.year).prod() - 1
    return y


def universe_benchmark(frame: pd.DataFrame) -> pd.Series:
    """Equal-weight daily close-to-close return of the stocks eligible on the previous day (buy-and-hold proxy)."""
    prev_c = frame.groupby("Code", sort=False)["c"].shift(1)
    prev_elig = frame.groupby("Code", sort=False)["eligible"].shift(1, fill_value=False)
    r = (frame["c"] / prev_c - 1).where(prev_elig & frame["in_window"])
    return r.groupby(frame["Date"]).mean().loc[lambda s: s.index >= frame.loc[frame["in_window"], "Date"].min()].fillna(0.0)

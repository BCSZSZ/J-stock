"""Backtest-validity checks: signal lag, random-entry baseline, trade charts, experiment log."""

from __future__ import annotations

import html
import json
import subprocess
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

from src.rulebt.engine import Costs, normalize_signals, simulate

LOG_FILE = Path("rulebt") / "experiments.jsonl"


def lag_signals(frame: pd.DataFrame, sig: pd.DataFrame, k: int = 1) -> pd.DataFrame:
    """Every signal column moved k rows later within its code: the same orders, placed k days late."""
    s = normalize_signals(frame, sig)
    out = s.groupby(frame["Code"], sort=False).shift(k)
    out["entry"] = out["entry"].fillna(False).astype(bool)
    out["exit_sig"] = out["exit_sig"].fillna(False).astype(bool)
    out["side"] = out["side"].fillna(1).astype(int)
    return out


def random_signals(frame: pd.DataFrame, trades: pd.DataFrame, rng: np.random.Generator,
                   mode: str = "market") -> pd.DataFrame:
    """Market-order entries on random eligible rows with the strategy's trade count, sides and
    holding periods (time exit only, no stop). mode "market": any eligible row in the window;
    "within_code": a random eligible row of the same code as each strategy trade (tests timing only)."""
    nxt_tradable = frame.groupby("Code", sort=False)["tradable"].shift(-1, fill_value=False)
    pool = frame["in_window"] & frame["eligible"] & nxt_tradable
    sig = pd.DataFrame({"entry": False, "side": 1, "max_hold": np.nan}, index=frame.index)
    holds = trades["hold_rows"].to_numpy()
    sides = trades["side"].to_numpy()
    pools = {1: pool.to_numpy(), -1: (pool & frame["shortable"]).to_numpy()}
    rows = np.full(len(trades), -1)
    if mode == "market":
        for sd, p in pools.items():
            m, cand = sides == sd, np.flatnonzero(p)
            if m.any() and len(cand):
                rows[m] = rng.choice(cand, m.sum())
    elif mode == "within_code":
        codes = frame["Code"].to_numpy()
        by = {sd: pd.Series(np.flatnonzero(p)).groupby(codes[p]).apply(np.asarray) for sd, p in pools.items()}
        for k, (c, sd) in enumerate(zip(trades["Code"], sides)):
            if c in by[sd].index:
                rows[k] = rng.choice(by[sd][c])
    else:
        raise ValueError(mode)
    holds, sides = holds[rows >= 0], sides[rows >= 0]
    rows = rows[rows >= 0]
    rows, keep = np.unique(rows, return_index=True)
    sig.loc[sig.index[rows], "entry"] = True
    sig.loc[sig.index[rows], "side"] = sides[keep]
    sig.loc[sig.index[rows], "max_hold"] = holds[keep]
    return sig


def random_baseline(frame: pd.DataFrame, trades: pd.DataFrame, n: int = 100, seed: int = 0, mode: str = "market",
                    costs: Costs = Costs()) -> dict:
    rng = np.random.default_rng(seed)
    means, counts = [], []
    for _ in range(n):
        tr, _, _ = simulate(frame, random_signals(frame, trades, rng, mode), costs)
        means.append(tr["net"].mean())
        counts.append(len(tr))
    means = np.array(means)
    strat = trades["net"].mean()
    return {
        "mode": mode, "runs": n, "strategy_expectancy": float(strat),
        "random_mean": float(means.mean()), "random_p05": float(np.quantile(means, 0.05)),
        "random_p95": float(np.quantile(means, 0.95)), "random_trades_mean": float(np.mean(counts)),
        "p_value": float((1 + (means >= strat).sum()) / (1 + n)),
    }


# ---------------------------------------------------------------- charts

def _trade_svg(frame: pd.DataFrame, t: pd.Series, before: int = 30, after: int = 10, w: int = 760, hgt: int = 300) -> str:
    code_rows = frame.index[frame["Code"] == t["Code"]]
    lo_row, hi_row = max(code_rows[0], t["signal_row"] - before), min(code_rows[-1], t["exit_row"] + after)
    d = frame.loc[lo_row:hi_row]
    levels = [x for x in (t["entry_px"], t["exit_px"], t["stop0"], t["target0"]) if pd.notna(x)]
    pmin = np.nanmin(np.concatenate([d["l"].to_numpy(), levels]))
    pmax = np.nanmax(np.concatenate([d["h"].to_numpy(), levels]))
    pad = (pmax - pmin) * 0.05 or 1.0
    pmin, pmax = pmin - pad, pmax + pad
    cw = (w - 60) / len(d)
    y = lambda p: 10 + (pmax - p) / (pmax - pmin) * (hgt - 40)
    x = lambda r: 50 + (r - lo_row + 0.5) * cw
    out = [f'<svg width="{w}" height="{hgt}" xmlns="http://www.w3.org/2000/svg" style="background:#fff;font:11px sans-serif">']
    for r, row in d.iterrows():
        if not row["tradable"]:
            continue
        col = "#c33" if row["c"] < row["o"] else "#2a7"
        out.append(f'<line x1="{x(r):.1f}" x2="{x(r):.1f}" y1="{y(row["h"]):.1f}" y2="{y(row["l"]):.1f}" stroke="{col}"/>')
        top, bot = max(row["o"], row["c"]), min(row["o"], row["c"])
        out.append(f'<rect x="{x(r) - cw * 0.35:.1f}" y="{y(top):.1f}" width="{cw * 0.7:.1f}" '
                   f'height="{max(y(bot) - y(top), 1):.1f}" fill="{col}"/>')
    for val, color, label in ((t["stop0"], "#c33", "stop"), (t["target0"], "#27c", "target")):
        if pd.notna(val):
            out.append(f'<line x1="50" x2="{w - 10}" y1="{y(val):.1f}" y2="{y(val):.1f}" stroke="{color}" stroke-dasharray="4 3"/>'
                       f'<text x="4" y="{y(val) + 4:.1f}" fill="{color}">{label}</text>')
    xs = x(t["signal_row"])
    out.append(f'<line x1="{xs:.1f}" x2="{xs:.1f}" y1="10" y2="{hgt - 30}" stroke="#999" stroke-dasharray="2 2"/>')
    for r, p, mark, color in ((t["entry_row"], t["entry_px"], "▲" if t["side"] == 1 else "▼", "#06c"),
                              (t["exit_row"], t["exit_px"], "✕", "#000")):
        out.append(f'<text x="{x(r) - 5:.1f}" y="{y(p) + 4:.1f}" fill="{color}" font-size="14">{mark}</text>')
    first, last = d["Date"].iloc[0].date(), d["Date"].iloc[-1].date()
    out.append(f'<text x="50" y="{hgt - 8}">{first}</text><text x="{w - 80}" y="{hgt - 8}">{last}</text></svg>')
    return "".join(out)


def trade_charts(frame: pd.DataFrame, trades: pd.DataFrame, path: Path, n: int = 20, seed: int = 0, title: str = "") -> Path:
    """HTML page with n random trades: candles, signal day (grey dashed), entry ▲/▼, exit ✕, initial stop/target."""
    pick = trades.sample(min(n, len(trades)), random_state=seed).sort_values("entry_date")
    parts = [f"<html><meta charset='utf-8'><title>{html.escape(title)}</title><body style='font:13px sans-serif'>",
             f"<h2>{html.escape(title)}</h2>"]
    for _, t in pick.iterrows():
        parts.append(f"<h4>{t['Code']} signal {t['signal_date'].date()} | entry {t['entry_date'].date()} @ {t['entry_px']:.1f}"
                     f" | exit {t['exit_date'].date()} @ {t['exit_px']:.1f} ({t['reason']}) | net {t['net']:+.2%}</h4>")
        parts.append(_trade_svg(frame, t))
    parts.append("</body></html>")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(parts), encoding="utf-8")
    return path


# ---------------------------------------------------------------- experiment log

def _git_state() -> dict:
    try:
        head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
        dirty = bool(subprocess.run(["git", "status", "--porcelain", "src/rulebt"], capture_output=True, text=True).stdout.strip())
        return {"git_head": head, "rulebt_dirty": dirty}
    except OSError:
        return {}


def log_experiment(data_root: str | Path, record: dict) -> int:
    """Append one run to data/rulebt/experiments.jsonl (never rewritten). Returns the number of runs logged so far."""
    path = Path(data_root) / LOG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = {"ts": datetime.now().isoformat(timespec="seconds"), **_git_state(), **record}
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    with path.open(encoding="utf-8") as f:
        return sum(1 for _ in f)

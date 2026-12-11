"""Trade simulator shared by every rule strategy.

A strategy is one function frame -> signal DataFrame aligned to the frame's rows. A True
`entry` on row t means "decided after the close of t"; the order works on the next row only.

Signal columns (only `entry` is required):
    entry     bool   signal at the close of this row
    side      +1 long / -1 short (default +1); shorts need `shortable` on the signal day
    entry_stop       NaN: market order at the next open. Otherwise a stop order on the next day
                     only: long fills at max(open, level) if high >= level (short: min, low <=)
    entry_stop_off   stop order at (next open + off) instead (long; short: open - off), e.g. a
                     volatility breakout; fills at that level if the day reaches it
    open_min open_max  market orders only: skip unless the next open is inside [min, max]
    stop             protective stop price (NaN = none)
    stop_dist        stop at fill - dist (short: fill + dist), when the stop depends on the fill
    target           take-profit price (NaN = none)
    target_r         take profit at entry + r * (entry - stop), from the actual fill (NaN = none)
    trail            chandelier distance in price: after each close the stop moves to
                     max(stop, highest high since entry - trail) (short: mirrored)
    max_hold         0: exit at the entry day's close. N >= 1: exit at the open N rows after the
                     entry (N full rows held, open to open). NaN: no time exit
    exit_sig  bool   per-row exit rule evaluated at the close; the exit fills at the next open
    rank             portfolio priority when slots are full, higher first (default: turnover)

Fill rules:
    - a market buy is not filled if the day opened at the upper price limit (UL and open == high);
      a stop buy is not filled on a limit-locked day (UL and high == low); shorts mirrored
    - on each later row: an open beyond the stop exits at the open; an open beyond the target
      exits at the open; then low <= stop exits at the stop; then high >= target exits at the
      target. Stop is checked first, so a row touching both counts as a stop (conservative)
    - a sell cannot fill on a day locked at the lower limit all day, nor on a day without trades;
      the exit (stop, time or signal) is retried at the next tradable open. If the day opened at
      the lower limit and traded higher later, a due exit fills at the limit price (the low)
    - time exits count rows with no trades too; an exit_sig on such a row is ignored
    - one position per code per side at a time; signals while a position is open are ignored
    - a position still open at the last row of the frame exits at that row's close:
      reason "end" at the split end, "delist" if the code's data stops earlier

Costs: `side_cost` per side as a fraction of price (slippage + commission; no stamp duty in
Japan); shorts also pay `borrow` per year, charged per row held as borrow / 245.

Each trade also carries its daily P&L path in units of entry notional, which sums exactly to
the trade's net return; `portfolio` uses it to build a daily equity curve.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import pandas as pd

ROWS_PER_YEAR = 245


@dataclass(frozen=True)
class Costs:
    side_cost: float = 0.001
    borrow: float = 0.011


SIGNAL_DEFAULTS = {"side": 1, "entry_stop": np.nan, "entry_stop_off": np.nan, "stop_dist": np.nan, "open_min": np.nan, "open_max": np.nan, "stop": np.nan,
                   "target": np.nan, "target_r": np.nan, "trail": np.nan, "max_hold": np.nan, "exit_sig": False}


def normalize_signals(frame: pd.DataFrame, sig: pd.DataFrame) -> pd.DataFrame:
    if len(sig) != len(frame) or not sig.index.equals(frame.index):
        raise ValueError("signal frame must be aligned to the data frame's rows")
    if "entry" not in sig:
        raise ValueError("signal frame needs an 'entry' column")
    out = pd.DataFrame(index=frame.index)
    out["entry"] = sig["entry"].fillna(False).astype(bool)
    for col, default in SIGNAL_DEFAULTS.items():
        out[col] = sig[col] if col in sig else default
    out["exit_sig"] = out["exit_sig"].fillna(False).astype(bool)
    out["side"] = out["side"].fillna(1).astype(int)
    if not out["side"].isin([1, -1]).all():
        raise ValueError("side must be +1 or -1")
    out["rank"] = sig["rank"] if "rank" in sig else frame["va"]
    return out


def _sim_one(i, end, last_row, side, P, exit_sig, s, cost_side, borrow_row):
    """Simulate one signal on row i of a code whose last row is `end`. P: long-equivalent arrays
    (prices negated for shorts, limit flags swapped), as Python lists for fast element access.
    Returns (trade dict, path rows, pnl) or a skip reason string."""
    o, h, l, c, up, dn, tradable = P
    isnan = math.isnan
    e = i + 1
    if e > end:
        return "no_next_row"
    if not tradable[e]:
        return "untradable"
    oe, he, le = o[e], h[e], l[e]
    lvl = s["entry_stop"] if isnan(s["entry_stop_off"]) else oe + s["entry_stop_off"]
    if isnan(lvl):
        if up[e] and oe == he:
            return "limit_locked"
        px = oe
    else:
        if he < lvl:
            return "not_triggered"
        if up[e] and he == le:
            return "limit_locked"
        px = max(oe, lvl)
    stop = s["stop"] if not isnan(s["stop"]) else -math.inf
    if not isnan(s["stop_dist"]):
        stop = max(stop, px - s["stop_dist"])
    target = s["target"] if not isnan(s["target"]) else math.inf
    if not isnan(s["target_r"]) and math.isfinite(stop):
        target = px + s["target_r"] * (px - stop)
    trail = s["trail"]
    max_hold = s["max_hold"]
    init_stop, init_target = stop, target

    base = abs(px)
    held = []  # rows held through their close
    lo, hi = px, px
    hh = he
    pending = None
    exit_px = exit_row = reason = None
    for j in range(e, end + 1):
        locked = dn[j] and h[j] == l[j]  # whole day at the lower limit: no sell fills
        if j > e:
            if not tradable[j]:
                continue
            oj = o[j]
            if pending is None and max_hold >= 1 and j - e >= max_hold:  # also when row e+N-1 had no trades
                pending = "time"
            want = pending if pending is not None else ("stop_gap" if oj <= stop else None)
            if want is not None:
                if not (dn[j] and oj == l[j]):
                    exit_px, exit_row, reason = oj, j, want
                    break
                if not locked:  # opened at the lower limit, traded higher later: fill at the limit price
                    exit_px, exit_row, reason = l[j], j, want
                    break
                pending = want  # locked all day: retry at the next tradable open
                lo, hi = min(lo, l[j]), max(hi, h[j])
                held.append(j)
                continue
            if oj >= target:
                exit_px, exit_row, reason = oj, j, "target_gap"
                break
        if l[j] <= stop:
            if not locked:
                exit_px, exit_row, reason = (stop if j > e else min(stop, px)), j, "stop"
                break
            pending = pending or "stop"
        if h[j] >= target:
            exit_px, exit_row, reason = (target if j > e else max(target, px)), j, "target"
            break
        lo, hi = min(lo, l[j]), max(hi, h[j])
        if max_hold == 0 and not locked:
            exit_px, exit_row, reason = c[j], j, "time"
            break
        held.append(j)
        if pending is None:
            if max_hold == 0 or (max_hold >= 1 and j - e + 1 >= max_hold):  # NaN compares False
                pending = "time"
            elif exit_sig[j]:
                pending = "signal"
        if not isnan(trail):
            hh = max(hh, h[j])
            stop = max(stop, hh - trail)
    if exit_px is None:  # ran out of rows: exit at the last close held
        exit_row = held.pop()
        exit_px = c[exit_row]
        reason = "end" if last_row else "delist"
    lo, hi = min(lo, exit_px), max(hi, exit_px)
    rows = held + [exit_row]
    marks = [px] + [c[r] for r in held] + [exit_px]
    pnl = [(marks[k + 1] - marks[k]) / base - borrow_row for k in range(len(rows))]
    pnl[0] -= cost_side
    pnl[-1] -= cost_side * abs(exit_px) / base
    trade = {
        "signal_row": i, "entry_row": e, "exit_row": exit_row,
        "entry_px": side * px, "exit_px": side * exit_px, "reason": reason,
        "stop0": side * init_stop if math.isfinite(init_stop) else math.nan,
        "target0": side * init_target if math.isfinite(init_target) else math.nan,
        "mae": (lo - px) / base, "mfe": (hi - px) / base,
    }
    return trade, rows, pnl


_CACHE: dict = {}


def _frame_arrays(frame: pd.DataFrame) -> dict:
    """Per-frame arrays, built once and reused while the same frame object is passed again (the
    random baseline simulates one frame hundreds of times). Frames must not be mutated in place."""
    if _CACHE.get("frame") is frame:
        return _CACHE["arrays"]
    if not frame.index.equals(pd.RangeIndex(len(frame))):
        raise ValueError("frame needs a RangeIndex (use load_frame / reset_index)")
    code = frame["Code"].to_numpy()
    dates = frame["Date"].to_numpy()
    if (code[1:] < code[:-1]).any() or ((code[1:] == code[:-1]) & (dates[1:] <= dates[:-1])).any():
        raise ValueError("frame must be sorted by Code, Date")
    n = len(frame)
    brk = np.flatnonzero(code[1:] != code[:-1]) + 1
    code_end = np.repeat(np.append(brk, n) - 1, np.diff(np.concatenate([[0], brk, [n]])))
    o, h, l, c = (frame[k].to_numpy(dtype=float) for k in ("o", "h", "l", "c"))
    up, dn, tradable = (frame[k].to_numpy(dtype=bool).tolist() for k in ("up_lock", "dn_lock", "tradable"))
    arrays = {
        "code": code, "dates": dates, "o": o, "tradable_np": frame["tradable"].to_numpy(dtype=bool),
        "code_end": code_end, "is_last": (dates[code_end] == dates.max()),
        "base_ok": frame["in_window"].to_numpy(dtype=bool) & frame["eligible"].to_numpy(dtype=bool),
        "shortable": frame["shortable"].to_numpy(dtype=bool),
        1: (o.tolist(), h.tolist(), l.tolist(), c.tolist(), up, dn, tradable),
        -1: ((-o).tolist(), (-l).tolist(), (-h).tolist(), (-c).tolist(), dn, up, tradable),
    }
    _CACHE.clear()
    _CACHE.update(frame=frame, arrays=arrays)
    return arrays


SIGNAL_LEVELS = ("entry_stop", "stop", "target", "open_min", "open_max")  # prices: negated for shorts
SIGNAL_FLOATS = ("entry_stop", "entry_stop_off", "stop_dist", "open_min", "open_max", "stop", "target",
                 "target_r", "trail", "max_hold")


def simulate(frame: pd.DataFrame, sig: pd.DataFrame, costs: Costs = Costs()) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """Returns (trades, paths, skipped): paths has one row per (trade, row held) with its P&L."""
    A = _frame_arrays(frame)
    s = normalize_signals(frame, sig)
    code, dates, o, code_end = A["code"], A["dates"], A["o"], A["code_end"]
    side_arr = s["side"].to_numpy()
    ok = s["entry"].to_numpy() & A["base_ok"] & ((side_arr == 1) | A["shortable"])
    cand = np.flatnonzero(ok)
    ex = s["exit_sig"].to_numpy(dtype=bool).tolist()
    cols = {k: s[k].to_numpy(dtype=float)[cand].tolist() for k in SIGNAL_FLOATS}
    c_side, c_end, c_last = side_arr[cand].tolist(), code_end[cand].tolist(), A["is_last"][code_end[cand]].tolist()
    nxt_ok = np.zeros(len(cand), dtype=bool)
    has_next = cand + 1 <= code_end[cand]
    nxt_ok[has_next] = A["tradable_np"][cand[has_next] + 1]
    nxt_open = np.where(nxt_ok, o[np.minimum(cand + 1, len(o) - 1)], np.nan).tolist()
    nxt_ok = nxt_ok.tolist()
    isnan = math.isnan
    borrow_row = costs.borrow / ROWS_PER_YEAR
    trades, path_rows, path_pnl, path_tid = [], [], [], []
    skipped: dict[str, int] = {}
    busy_until = {1: -1, -1: -1}
    cur_code_end = -1
    for k, i in enumerate(cand.tolist()):
        if c_end[k] != cur_code_end:
            cur_code_end = c_end[k]
            busy_until = {1: -1, -1: -1}
        sd = c_side[k]
        if i < busy_until[sd]:
            skipped["position_open"] = skipped.get("position_open", 0) + 1
            continue
        rec = {name: v[k] for name, v in cols.items()}
        if isnan(rec["entry_stop"]) and isnan(rec["entry_stop_off"]) and nxt_ok[k]:
            nxt = nxt_open[k]
            if (not isnan(rec["open_min"]) and not nxt >= rec["open_min"]) or \
               (not isnan(rec["open_max"]) and not nxt <= rec["open_max"]):
                skipped["open_gate"] = skipped.get("open_gate", 0) + 1
                continue
        if sd == -1:
            for name in SIGNAL_LEVELS:
                rec[name] = -rec[name]
        res = _sim_one(i, c_end[k], c_last[k], sd, A[sd], ex, rec, costs.side_cost,
                       borrow_row if sd == -1 else 0.0)
        if isinstance(res, str):
            skipped[res] = skipped.get(res, 0) + 1
            continue
        t, rows, pnl = res
        t["side"] = sd
        busy_until[sd] = t["exit_row"]
        tid = len(trades)
        trades.append(t)
        path_rows.extend(rows)
        path_pnl.extend(pnl)
        path_tid.extend([tid] * len(rows))

    tr = pd.DataFrame(trades, columns=["signal_row", "entry_row", "exit_row", "entry_px", "exit_px", "reason",
                                       "stop0", "target0", "mae", "mfe", "side"])
    paths = pd.DataFrame({"trade": np.asarray(path_tid, dtype=int), "row": np.asarray(path_rows, dtype=int),
                          "pnl": np.asarray(path_pnl, dtype=float)})
    if len(tr):
        tr["Code"] = code[tr["signal_row"]]
        tr["signal_date"] = dates[tr["signal_row"]]
        tr["entry_date"] = dates[tr["entry_row"]]
        tr["exit_date"] = dates[tr["exit_row"]]
        tr["hold_rows"] = tr["exit_row"] - tr["entry_row"]
        tr["gross"] = tr["side"] * (tr["exit_px"] / tr["entry_px"] - 1)
        tr["net"] = paths.groupby("trade")["pnl"].sum().reindex(tr.index).to_numpy()
        tr["rank"] = s["rank"].to_numpy()[tr["signal_row"]]
        paths["Date"] = dates[paths["row"]]
    return tr, paths, skipped


def portfolio(frame: pd.DataFrame, trades: pd.DataFrame, paths: pd.DataFrame, slots: int = 10) -> pd.DataFrame:
    """Daily equity of a book with `slots` equal slots: each accepted trade takes 1/slots of equity,
    its P&L measured on entry notional. A trade is skipped when all slots are busy on its entry
    day (same-day candidates by rank, highest first); a slot frees the day after its exit."""
    days = pd.DatetimeIndex(np.sort(frame.loc[frame["in_window"], "Date"].unique()))
    if trades.empty:
        return pd.DataFrame({"ret": 0.0, "n_open": 0, "equity": 1.0}, index=days)
    order = trades.sort_values(["entry_date", "rank"], ascending=[True, False]).index
    accepted, open_exits = [], []
    for tid in order:
        d = trades.at[tid, "entry_date"]
        open_exits = [x for x in open_exits if x >= d]
        if len(open_exits) < slots:
            accepted.append(tid)
            open_exits.append(trades.at[tid, "exit_date"])
    acc = paths[paths["trade"].isin(accepted)]
    ret = (acc.groupby("Date")["pnl"].sum() / slots).reindex(days, fill_value=0.0)
    t = trades.loc[accepted]
    n_open = np.zeros(len(days), dtype=int)
    a = np.searchsorted(days.values, t["entry_date"].values)
    b = np.searchsorted(days.values, t["exit_date"].values, side="right")
    np.add.at(n_open, a, 1)
    np.add.at(n_open, b[b < len(days)], -1)
    out = pd.DataFrame({"ret": ret.to_numpy(), "n_open": np.cumsum(n_open)}, index=days)
    out["equity"] = (1 + out["ret"]).cumprod()
    out.attrs["accepted"] = accepted
    return out

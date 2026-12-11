"""Rule strategies: one signal function each, plus its pre-registered study (docs/RULE_BACKTEST_FRAMEWORK_zh.md section 7).

Each function takes a load_frame() frame and keyword parameters, and returns a signal frame
aligned to its rows (columns documented in src/rulebt/engine.py), or a list of them when one row
can carry orders on both sides. Row t is the signal day; every series below uses rows <= t only.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from src.rulebt.data import code_pos, lag, roll

# ---------------------------------------------------------------- indicators (cached per frame)

_IND: dict = {}


def _cached(fr: pd.DataFrame, key: tuple, fn):
    if _IND.get("frame") is not fr:
        _IND.clear()
        _IND["frame"] = fr
    if key not in _IND:
        _IND[key] = fn()
    return _IND[key]


def _pos(fr):
    return _cached(fr, ("pos",), lambda: code_pos(fr))


def close_ff(fr):
    """Close carried over rows without trades, so moving averages do not break on a halt day."""
    return _cached(fr, ("c_ff",), lambda: fr.groupby("Code", sort=False)["c"].ffill())


def _ewm(fr, s: pd.Series, alpha: float, warm: int) -> pd.Series:
    out = s.groupby(fr["Code"].to_numpy(), sort=False).ewm(alpha=alpha, adjust=False).mean()
    return out.reset_index(level=0, drop=True).reindex(s.index).where(_pos(fr) >= warm)


def roll_valid(s: pd.Series, pos, w: int, fn: str) -> pd.Series:
    """Trailing w-row window within the code, skipping rows without trades (NaN) instead of
    letting one halt day blank the whole window."""
    return getattr(s.rolling(w, min_periods=1), fn)().where(pos >= w - 1)


def sma(fr, n: int) -> pd.Series:
    return _cached(fr, ("sma", n), lambda: roll(close_ff(fr), _pos(fr), n, "mean"))


def ema(fr, s_key: str, s: pd.Series, span: int, warm: int) -> pd.Series:
    return _cached(fr, ("ema", s_key, span, warm), lambda: _ewm(fr, s, 2 / (span + 1), warm))


def atr(fr, n: int = 14) -> pd.Series:
    def calc():
        pc = lag(close_ff(fr), _pos(fr), 1)
        tr = pd.concat([fr["h"] - fr["l"], (fr["h"] - pc).abs(), (fr["l"] - pc).abs()], axis=1).max(axis=1, skipna=False)
        tr = tr.fillna(fr["h"] - fr["l"])  # first row of a code: no previous close
        return _ewm(fr, tr, 1 / n, n)
    return _cached(fr, ("atr", n), calc)


def rsi(fr, n: int = 14) -> pd.Series:
    def calc():
        d = close_ff(fr) - lag(close_ff(fr), _pos(fr), 1)
        up, dn = _ewm(fr, d.clip(lower=0), 1 / n, n), _ewm(fr, (-d).clip(lower=0), 1 / n, n)
        return 100 - 100 / (1 + up / dn)
    return _cached(fr, ("rsi", n), calc)


def adx(fr, n: int = 14) -> pd.Series:
    def calc():
        pos = _pos(fr)
        uh, dl = fr["h"] - lag(fr["h"], pos, 1), lag(fr["l"], pos, 1) - fr["l"]
        pdm = uh.where((uh > dl) & (uh > 0), 0.0).where(uh.notna())
        mdm = dl.where((dl > uh) & (dl > 0), 0.0).where(dl.notna())
        a = atr(fr, n)
        pdi, mdi = 100 * _ewm(fr, pdm, 1 / n, n) / a, 100 * _ewm(fr, mdm, 1 / n, n) / a
        dx = 100 * (pdi - mdi).abs() / (pdi + mdi)
        return _ewm(fr, dx, 1 / n, 2 * n)
    return _cached(fr, ("adx", n), calc)


def xs_rank(fr, s: pd.Series) -> pd.Series:
    """Percentile rank among the stocks eligible on the same date (1 = highest)."""
    return s.where(fr["eligible"]).groupby(fr["Date"]).rank(pct=True)


def _sig(fr, entry, **cols) -> pd.DataFrame:
    return pd.DataFrame({"entry": entry.fillna(False).astype(bool), **cols}, index=fr.index)


# ---------------------------------------------------------------- strategies (doc 7.1 - 7.3)

def ibs(fr: pd.DataFrame, thr: float = 0.2, ma: int = 200, exit_ibs: float = 0.8, hold: int = 5) -> pd.DataFrame:
    """#8, doc 7.1. Buy the next open when IBS < thr and close > MA(ma); sell the next open after a close
    with IBS > exit_ibs or close > the previous high; time exit after `hold` rows."""
    pos = _pos(fr)
    span = fr["h"] - fr["l"]
    ibs_ = ((fr["c"] - fr["l"]) / span).where(span > 0)
    return _sig(fr, (ibs_ < thr) & (fr["c"] > sma(fr, ma)), max_hold=float(hold),
                exit_sig=(ibs_ > exit_ibs) | (fr["c"] > lag(fr["h"], pos, 1)))


def nr7_inside(fr, R: float = 2.0, H: int = 3, nr: int = 7) -> list[pd.DataFrame]:
    """#1. Narrowest range of `nr` rows and an inside bar: buy stop at the high and sell stop at the
    low for the next day; stop at the other end; target R x risk from the fill; out after H rows."""
    pos = _pos(fr)
    h, l = fr["h"], fr["l"]
    rng = h - l
    e = (rng <= roll_valid(rng, pos, nr, "min")) & (rng > 0) & (h < lag(h, pos, 1)) & (l > lag(l, pos, 1))
    common = {"target_r": float(R), "max_hold": float(H)}
    return [_sig(fr, e, side=1, entry_stop=h, stop=l, **common),
            _sig(fr, e, side=-1, entry_stop=l, stop=h, **common)]


def donchian(fr, N: int = 20, m: float = 1.5, q: float = 0.2, stop_atr: float = 2.0, exit_n: int = 10,
             vol_n: int = 20, sq_len: int = 10, sq_win: int = 100) -> pd.DataFrame:
    """#2. Close above the prior N closes on volume > m x prior vol_n average, after a squeeze
    (ATR/close percentile within sq_win rows, averaged over the sq_len rows before t, <= q)."""
    pos = _pos(fr)
    c = fr["c"]
    prior_high = lag(roll(close_ff(fr), pos, N, "max"), pos, 1)
    prior_vol = lag(roll_valid(fr["v"], pos, vol_n, "mean"), pos, 1)
    x = atr(fr) / close_ff(fr)
    pct = _cached(fr, ("atr_pct", sq_win), lambda: x.rolling(sq_win).rank(pct=True).where(pos >= sq_win - 1))
    squeeze = lag(roll(pct, pos, sq_len, "mean"), pos, 1)
    return _sig(fr, (c > prior_high) & (fr["v"] > m * prior_vol) & (squeeze <= q),
                stop_dist=stop_atr * atr(fr), exit_sig=c < lag(roll_valid(fr["l"], pos, exit_n, "min"), pos, 1))


def williams(fr, k: float = 0.6, ma: int = 20) -> pd.DataFrame:
    """#3. Close > MA(ma): next day buy stop at open + k x today's range, out at that day's close."""
    return _sig(fr, fr["c"] > sma(fr, ma), entry_stop_off=k * (fr["h"] - fr["l"]), max_hold=0.0)


def ma20_pullback(fr, a: float = 25.0, chand: float = 3.0, ma_fast: int = 20, ma_slow: int = 50, slope: int = 5,
                  band: float = 0.01, rsi_lo: float = 40.0, rsi_hi: float = 50.0) -> pd.DataFrame:
    """#4. Uptrend (close > MA50, MA20 rising over `slope` rows, ADX > a); low within MA20..MA20 x (1+band);
    RSI in [lo, hi]. Buy stop at the high; stop MA20 - ATR; chandelier chand x ATR (full position)."""
    pos = _pos(fr)
    mf = sma(fr, ma_fast)
    r = rsi(fr)
    e = ((fr["c"] > sma(fr, ma_slow)) & (mf > lag(mf, pos, slope)) & (adx(fr) > a)
         & (fr["l"] >= mf) & (fr["l"] <= mf * (1 + band)) & (r >= rsi_lo) & (r <= rsi_hi))
    return _sig(fr, e, entry_stop=fr["h"], stop=mf - atr(fr), trail=chand * atr(fr))


def macd_zero(fr, H: int = 8, ma: int = 60, stop_n: int = 5, fast: int = 12, slow: int = 26, sig_n: int = 9) -> pd.DataFrame:
    """#5. MACD crosses above its signal line while above zero, with MACD > 0 on every row since the
    last bearish cross; close > MA(ma). Stop at the stop_n-row low; out on a bearish cross or after H rows."""
    pos = _pos(fr)
    c = close_ff(fr)
    m = (ema(fr, "c", c, fast, slow) - ema(fr, "c", c, slow, slow)).where(pos >= slow)
    s = ema(fr, f"macd{fast}_{slow}", m, sig_n, slow + sig_n)
    up = (m > s) & (lag(m, pos, 1) <= lag(s, pos, 1))
    down = (m < s) & (lag(m, pos, 1) >= lag(s, pos, 1))
    seg = down.astype(int).groupby(fr["Code"], sort=False).cumsum()
    min_since = m.groupby([fr["Code"], seg], sort=False).cummin()
    e = up & (m > 0) & (min_since > 0) & (fr["c"] > sma(fr, ma))
    return _sig(fr, e, stop=roll_valid(fr["l"], pos, stop_n, "min"), max_hold=float(H), exit_sig=m < s)


def strong_pullback(fr, p: float = 0.1, k: float = 1.5, mom: int = 60, ma: int = 20, drop_n: int = 3,
                    high_n: int = 5, hold: int = 5) -> pd.DataFrame:
    """#6. Top p of the pool by mom-row return; close fell more than k x ATR over drop_n rows while
    every close of those rows stayed above MA(ma). Out when close < MA, close is a high_n-row high,
    or after `hold` rows."""
    pos = _pos(fr)
    c, mav = fr["c"], sma(fr, ma)
    top = xs_rank(fr, c / lag(close_ff(fr), pos, mom) - 1) > 1 - p  # strict: exactly p of the pool
    drop = c - lag(close_ff(fr), pos, drop_n) < -k * atr(fr)
    above = roll((c > mav).astype(float).where(c.notna()), pos, drop_n, "min") == 1
    return _sig(fr, top & drop & above, max_hold=float(hold),
                exit_sig=(c < mav) | (c >= roll_valid(c, pos, high_n, "max")))


def xs_reversal(fr, L: int = 5, H: int = 5, frac: float = 0.1) -> pd.DataFrame:
    """#7. Bottom frac of the pool by L-row return (not locked limit-down that day); hold H rows."""
    pos = _pos(fr)
    worst = xs_rank(fr, fr["c"] / lag(close_ff(fr), pos, L) - 1) <= frac
    locked = fr["dn_lock"] & (fr["h"] == fr["l"])
    return _sig(fr, worst & ~locked, max_hold=float(H))


def gap_fade(fr, g: float = 0.5, ma: int = 50, stop_atr: float = 1.0) -> pd.DataFrame:
    """#9. Close > MA(ma); next day buy at the open only if it opens below low - g x ATR; stop 1 ATR
    below the fill, target today's close (gap fill), out at that day's close."""
    a = atr(fr)
    return _sig(fr, fr["c"] > sma(fr, ma), open_max=fr["l"] - g * a, stop_dist=stop_atr * a,
                target=fr["c"], max_hold=0.0)


def gap_go(fr, g: float = 1.0, m: float = 2.0, H: int = 5, ma_exit: int = 5, vol_n: int = 20) -> pd.DataFrame:
    """#10. Today opened more than g x yesterday's ATR above yesterday's high, on volume > m x the prior
    vol_n average, closing in the upper half. Buy the next open if it is still above yesterday's high;
    stop there; out on a close below MA(ma_exit) or after H rows."""
    pos = _pos(fr)
    ph = lag(fr["h"], pos, 1)
    span = fr["h"] - fr["l"]
    e = ((fr["o"] - ph > g * lag(atr(fr), pos, 1)) & (fr["v"] > m * lag(roll_valid(fr["v"], pos, vol_n, "mean"), pos, 1))
         & (span > 0) & ((fr["c"] - fr["l"]) / span >= 0.5))
    return _sig(fr, e, open_min=ph, stop=ph, max_hold=float(H), exit_sig=fr["c"] < sma(fr, ma_exit))


ETF_CODES = ("13060", "13210")

STUDIES = {
    "ibs": {"fn": ibs, "defaults": {"thr": 0.2, "ma": 200, "exit_ibs": 0.8, "hold": 5},
            "grid": {"thr": [0.1, 0.2, 0.3]}, "slots": 10},
    "ibs_etf": {  # doc 7.2
        "fn": ibs, "defaults": {"thr": 0.2, "ma": 200, "exit_ibs": 0.8, "hold": 5},
        "grid": {"thr": [0.1, 0.2, 0.3]}, "slots": 2, "codes": ETF_CODES, "info_side_cost": 0.0003},
    # doc 7.3
    "nr7_inside": {"fn": nr7_inside, "defaults": {"R": 2.0, "H": 3, "nr": 7},
                   "grid": {"R": [1.5, 2.0, 3.0], "H": [3, 5]}, "slots": 10},
    "donchian": {"fn": donchian, "defaults": {"N": 20, "m": 1.5, "q": 0.2, "stop_atr": 2.0, "exit_n": 10, "vol_n": 20,
                                              "sq_len": 10, "sq_win": 100},
                 "grid": {"N": [20, 55], "m": [1.5, 2.0], "q": [0.2, 0.3]}, "slots": 10},
    "williams": {"fn": williams, "defaults": {"k": 0.6, "ma": 20}, "grid": {"k": [0.5, 0.6, 0.7]}, "slots": 10},
    "ma20_pullback": {"fn": ma20_pullback, "defaults": {"a": 25.0, "chand": 3.0, "ma_fast": 20, "ma_slow": 50, "slope": 5,
                                                        "band": 0.01, "rsi_lo": 40.0, "rsi_hi": 50.0},
                      "grid": {"a": [20.0, 25.0, 30.0], "chand": [2.0, 3.0]}, "slots": 10},
    "macd_zero": {"fn": macd_zero, "defaults": {"H": 8, "ma": 60, "stop_n": 5, "fast": 12, "slow": 26, "sig_n": 9},
                  "grid": {"H": [5, 8, 13]}, "slots": 10},
    "strong_pullback": {"fn": strong_pullback, "defaults": {"p": 0.1, "k": 1.5, "mom": 60, "ma": 20, "drop_n": 3,
                                                            "high_n": 5, "hold": 5},
                        "grid": {"p": [0.1, 0.2], "k": [1.0, 1.5, 2.0]}, "slots": 10},
    "xs_reversal": {"fn": xs_reversal, "defaults": {"L": 5, "H": 5, "frac": 0.1},
                    "grid": {"L": [5, 10], "H": [5, 10]}, "slots": lambda p: int(round(500 * p["frac"])) * int(p["H"])},
    "gap_fade": {"fn": gap_fade, "defaults": {"g": 0.5, "ma": 50, "stop_atr": 1.0}, "grid": {"g": [0.5, 1.0]}, "slots": 10},
    "gap_go": {"fn": gap_go, "defaults": {"g": 1.0, "m": 2.0, "H": 5, "ma_exit": 5, "vol_n": 20},
               "grid": {"g": [0.5, 1.0], "m": [2.0, 3.0], "H": [5, 10]}, "slots": 10},
}


# ---------------------------------------------------------------- #11 month end (close to close, outside the engine)

def month_end_trades(fr: pd.DataFrame, side_cost: float, shift: int = 0, hold: int = 3) -> pd.DataFrame:
    """Buy at the close of each month's last trading day (+shift rows), sell at the close `hold`
    trading days later (the 3rd trading day of the next month). The exchange calendar is known in
    advance, so knowing a day is the month's last is not look-ahead. Trades whose exit falls after
    the frame's last row are dropped."""
    days = pd.DatetimeIndex(np.sort(fr["Date"].unique()))
    last = days[1:][days[1:].month != days[:-1].month]
    last = pd.DatetimeIndex([days[np.searchsorted(days, d) - 1] for d in last])
    starts = [days[i + shift] for i in np.searchsorted(days, last) if i + shift + hold < len(days)]
    rows = []
    for code, g in fr.groupby("Code", sort=False):
        g = g.set_index("Date")
        for d0 in starts:
            i = days.get_loc(d0)
            d1 = days[i + hold]
            if d0 not in g.index or d1 not in g.index or not g.at[d0, "in_window"]:
                continue
            c0, c1 = g.at[d0, "c"], g.at[d1, "c"]
            if np.isnan(c0) or np.isnan(c1):
                continue
            mid = g.loc[days[i + 1]:d1]
            rows.append({"Code": code, "signal_date": d0, "entry_date": d0, "exit_date": d1, "entry_px": c0, "exit_px": c1,
                         "gross": c1 / c0 - 1, "net": (c1 * (1 - side_cost) - c0 * (1 + side_cost)) / c0,
                         "hold_rows": hold, "reason": "time", "mae": mid["l"].min() / c0 - 1,
                         "mfe": mid["h"].max() / c0 - 1, "side": 1})
    return pd.DataFrame(rows)


def random_close_trades(fr: pd.DataFrame, n: int, side_cost: float, rng, hold: int = 3) -> pd.Series:
    """Net returns of n close-to-close trades held `hold` rows, on random in-window rows of the same codes."""
    g = fr.groupby("Code", sort=False)["c"]
    fwd = (g.shift(-hold) * (1 - side_cost) - fr["c"] * (1 + side_cost)) / fr["c"]
    pool = fwd[fr["in_window"] & fr["eligible"] & fwd.notna()]
    return pool.sample(n, replace=True, random_state=rng.integers(1 << 31))

"""Known-answer tests for src.rulebt: hand-built price paths with the fills worked out by hand."""

import numpy as np
import pandas as pd
import pytest

from src.rulebt.checks import lag_signals
from src.rulebt.data import SplitLocked, build_frame, check_access, lag, roll, code_pos
from src.rulebt.engine import Costs, portfolio, simulate

NO_COST = Costs(side_cost=0.0, borrow=0.0)


def make_frame(bars, code="1111", start="2020-01-06", **flags):
    """bars: list of (o, h, l, c) or None for a day without trades."""
    rows = [b if b is not None else (np.nan,) * 4 for b in bars]
    df = pd.DataFrame(rows, columns=["o", "h", "l", "c"])
    df.insert(0, "Code", code)
    df.insert(0, "Date", pd.bdate_range(start, periods=len(df)))
    df["v"] = 1000.0
    df["raw_c"] = df["c"]
    df["va"] = 1e8
    df["tradable"] = df["o"].notna()
    df["up_lock"] = False
    df["dn_lock"] = False
    df["eligible"] = True
    df["shortable"] = True
    df["s33"] = "1"
    df["in_window"] = True
    for k, v in flags.items():
        df[k] = v
    return df


def signal(frame, row, **cols):
    sig = pd.DataFrame({"entry": False}, index=frame.index)
    sig.loc[row, "entry"] = True
    for k, v in cols.items():
        sig[k] = np.nan if k not in ("exit_sig", "side") else (False if k == "exit_sig" else 1)
        if isinstance(v, (list, np.ndarray, pd.Series)):
            sig[k] = v
        else:
            sig.loc[row, k] = v
    return sig


def run(frame, sig, costs=NO_COST):
    tr, paths, skipped = simulate(frame, sig, costs)
    return tr, paths, skipped


FLAT = (100, 101, 99, 100)


def test_market_entry_next_open_and_time_exit_at_open():
    f = make_frame([FLAT, (102, 104, 101, 103), (103, 105, 102, 104), (106, 107, 105, 106), (107, 108, 106, 107)])
    tr, paths, _ = run(f, signal(f, 0, max_hold=2))
    t = tr.iloc[0]
    assert (t.entry_row, t.entry_px) == (1, 102)
    assert (t.exit_row, t.exit_px, t.reason) == (3, 106, "time")  # 2 rows held, out at the 3rd open
    assert t.net == pytest.approx(106 / 102 - 1)
    assert paths["pnl"].sum() == pytest.approx(t.net)


def test_hold_zero_exits_at_entry_close():
    f = make_frame([FLAT, (102, 104, 101, 103), FLAT])
    t = run(f, signal(f, 0, max_hold=0))[0].iloc[0]
    assert (t.exit_row, t.exit_px, t.reason) == (1, 103, "time")


def test_stop_entry_fills_at_level_or_gap_open_and_not_when_untouched():
    f = make_frame([FLAT, (100, 103, 99, 102), FLAT])
    assert run(f, signal(f, 0, entry_stop=102.5, max_hold=1))[0].iloc[0].entry_px == 102.5
    f2 = make_frame([FLAT, (104, 105, 103, 104), FLAT])
    assert run(f2, signal(f2, 0, entry_stop=102.5, max_hold=1))[0].iloc[0].entry_px == 104  # gapped over: open
    tr, _, skipped = run(f, signal(f, 0, entry_stop=103.5, max_hold=1))
    assert tr.empty and skipped == {"not_triggered": 1}
    # the stop order only lives one day: a later touch does not fill
    f3 = make_frame([FLAT, FLAT, (100, 110, 99, 105)])
    assert run(f3, signal(f3, 0, entry_stop=103))[0].empty


def test_stop_and_target_same_row_counts_as_stop():
    f = make_frame([FLAT, FLAT, (100, 112, 90, 100), FLAT])
    t = run(f, signal(f, 0, stop=95, target=110))[0].iloc[0]
    assert (t.reason, t.exit_px, t.exit_row) == ("stop", 95, 2)


def test_gap_through_stop_fills_at_open():
    f = make_frame([FLAT, FLAT, (90, 92, 88, 91), FLAT])
    t = run(f, signal(f, 0, stop=95))[0].iloc[0]
    assert (t.reason, t.exit_px) == ("stop_gap", 90)
    f2 = make_frame([FLAT, FLAT, (115, 116, 114, 115), FLAT])
    t2 = run(f2, signal(f2, 0, target=110))[0].iloc[0]
    assert (t2.reason, t2.exit_px) == ("target_gap", 115)


def test_target_r_uses_actual_fill():
    f = make_frame([FLAT, (100, 103, 99.5, 102), (102, 106.6, 101, 105), FLAT])
    # stop entry fills at 102, stop 99 -> R = 3, 2R target = 108: not reached
    t = run(f, signal(f, 0, entry_stop=102, stop=99, target_r=2, max_hold=2))[0].iloc[0]
    assert t.target0 == pytest.approx(108) and (t.reason, t.exit_px) == ("time", 100)
    f2 = make_frame([FLAT, (100, 103, 99.5, 102), (102, 109, 101, 105), FLAT])
    t2 = run(f2, signal(f2, 0, entry_stop=102, stop=99, target_r=2))[0].iloc[0]
    assert (t2.reason, t2.exit_px) == ("target", 108)


def test_exit_signal_fills_next_open():
    f = make_frame([FLAT, FLAT, FLAT, (101, 102, 100, 101), FLAT])
    ex = [False, False, True, False, False]
    t = run(f, signal(f, 0, exit_sig=ex))[0].iloc[0]
    assert (t.exit_row, t.exit_px, t.reason) == (3, 101, "signal")
    # a signal on the entry day's close also counts
    t2 = run(f, signal(f, 0, exit_sig=[False, True, False, False, False]))[0].iloc[0]
    assert t2.exit_row == 2


def test_suspended_day_postpones_exit_and_counts_as_a_row():
    f = make_frame([FLAT, FLAT, None, (98, 99, 97, 98), FLAT])
    t = run(f, signal(f, 0, max_hold=1))[0].iloc[0]
    assert (t.exit_row, t.exit_px) == (3, 98)
    _, _, skipped = run(f, signal(f, 1, max_hold=1))
    assert skipped == {"untradable": 1}


def test_limit_locks():
    up = [False, True, False]
    f = make_frame([FLAT, (110, 110, 105, 108), FLAT], up_lock=up)
    _, _, skipped = run(f, signal(f, 0))
    assert skipped == {"limit_locked": 1}
    # locked at the lower limit all day: the stop cannot fill, exit retried next open
    dn = [False, False, True, False]
    f2 = make_frame([FLAT, FLAT, (85, 85, 85, 85), (84, 86, 83, 85)], dn_lock=dn)
    t = run(f2, signal(f2, 0, stop=95))[0].iloc[0]
    assert (t.exit_row, t.exit_px, t.reason) == (3, 84, "stop_gap")


def test_short_mirrors_long():
    f = make_frame([FLAT, (100, 101, 97, 98), (97, 98, 94, 95), FLAT])
    t = run(f, signal(f, 0, side=-1, entry_stop=98, stop=102, target=95))[0].iloc[0]
    assert t.entry_px == 98 and t.exit_px == 95 and t.reason == "target"
    assert t.net == pytest.approx(1 - 95 / 98)
    f2 = make_frame([FLAT, (97, 98, 96, 97), FLAT])  # gap down through the sell stop: fills at the open
    assert run(f2, signal(f2, 0, side=-1, entry_stop=98, max_hold=1))[0].iloc[0].entry_px == 97
    # not shortable: no trade
    f3 = make_frame([FLAT, FLAT, FLAT], shortable=False)
    assert run(f3, signal(f3, 0, side=-1))[0].empty


def test_trailing_stop_follows_highest_high():
    f = make_frame([FLAT, (100, 105, 99, 104), (104, 110, 103, 109), (109, 109, 104, 105), FLAT])
    t = run(f, signal(f, 0, trail=5))[0].iloc[0]
    assert (t.exit_row, t.exit_px, t.reason) == (3, 105, "stop")  # 110 - 5


def test_costs_and_borrow():
    f = make_frame([FLAT, (100, 101, 99, 100), FLAT, (110, 111, 109, 110)])
    t = run(f, signal(f, 0, max_hold=2), Costs(side_cost=0.001, borrow=0))[0].iloc[0]
    assert t.net == pytest.approx((110 * 0.999 - 100 * 1.001) / 100)
    ts = run(f, signal(f, 0, side=-1, max_hold=2), Costs(side_cost=0.0, borrow=0.0245))[0].iloc[0]
    assert ts.net == pytest.approx(-0.10 - 3 * 0.0245 / 245)  # 3 rows on the path (2 held + exit row)


def test_one_position_per_code_and_window_end():
    f = make_frame([FLAT] * 6)
    entries = [True, True, False, True, False, False]  # row 1 is skipped; row 3 closes after the exit
    tr, _, skipped = run(f, pd.DataFrame({"entry": entries, "max_hold": 2.0}, index=f.index))
    assert list(tr.entry_row) == [1, 4] and skipped == {"position_open": 1}
    t = run(f, signal(f, 3))[0].iloc[0]
    assert (t.exit_row, t.reason) == (5, "end")


def test_signals_outside_window_or_universe_ignored():
    f = make_frame([FLAT] * 4, in_window=[False, True, True, True], eligible=[True, True, False, True])
    sig = pd.DataFrame({"entry": True, "max_hold": 1.0}, index=f.index)
    tr = run(f, sig)[0]
    assert list(tr.signal_row) == [1]


def test_lag_signals_moves_everything_one_row_within_code():
    a, b = make_frame([FLAT] * 3, code="A"), make_frame([FLAT] * 3, code="B")
    f = pd.concat([a, b], ignore_index=True)
    sig = pd.DataFrame({"entry": [False, False, True, True, False, False], "stop": [1, 2, 3, 4, 5, 6.0]}, index=f.index)
    lagged = lag_signals(f, sig)
    assert list(lagged["entry"]) == [False, False, False, False, True, False]  # A's last-row signal does not spill into B
    assert np.isnan(lagged.loc[3, "stop"]) and lagged.loc[4, "stop"] == 4


def test_portfolio_slots_and_path_sum():
    a = make_frame([FLAT, (100, 101, 99, 110), (110, 111, 109, 110), FLAT], code="A")
    b = make_frame([FLAT, (100, 101, 99, 90), (90, 91, 89, 90), FLAT], code="B")
    f = pd.concat([a, b], ignore_index=True)
    sig = pd.DataFrame({"entry": [True, False, False, False] * 2, "max_hold": 2.0, "rank": [2, 0, 0, 0, 1, 0, 0, 0]}, index=f.index)
    tr, paths, _ = run(f, sig)
    one = portfolio(f, tr, paths, slots=1)
    assert one.attrs["accepted"] == [0]  # A has the higher rank
    assert one["ret"].sum() == pytest.approx(tr.loc[0, "net"])
    two = portfolio(f, tr, paths, slots=2)
    assert two["ret"].sum() == pytest.approx(tr["net"].sum() / 2)


def test_known_pattern_fires_on_expected_bar():
    """9 falling bars then a long-lower-shadow bar on double volume: a toy rule must fire on bar 9 only."""
    bars = [(100 - i, 100.5 - i, 98.8 - i, 99 - i) for i in range(9)] + [(91, 91.5, 85, 91.2), (91, 92, 90, 91)]
    f = make_frame(bars)
    f.loc[9, "v"] = 2500.0
    pos = code_pos(f)
    down = (f["c"] < lag(f["c"], pos)).astype(float)
    shadow = (f[["o", "c"]].min(axis=1) - f["l"]) / (f["h"] - f["l"])
    rule = (roll(down, pos, 9, "sum").pipe(lag, pos, 1) >= 8) & (shadow > 0.6) & (f["v"] > 2 * roll(f["v"], pos, 5, "mean").pipe(lag, pos, 1))
    assert list(np.flatnonzero(rule)) == [9]


def test_build_frame_adjusts_with_in_range_factors_only_and_locks_test():
    bars = pd.DataFrame({
        "Date": ["2020-01-06", "2020-01-07", "2020-01-08", "2020-01-09"], "Code": "11110",
        "O": [200, 200, 100, 100], "H": [200, 200, 100, 100], "L": [200, 200, 100, 100], "C": [200, 200, 100, 100],
        "UL": 0, "LL": 0, "Vo": [10, 10, 20, 20], "Va": [2000.0] * 4, "AdjFactor": [1, 1, 0.5, 0.25]})
    master = pd.DataFrame({"Date": bars["Date"], "Code": "11110", "ProdCat": 11, "Mkt": 111, "Mrgn": 2, "S33": "50"})
    fr = build_frame(bars, master, pd.Timestamp("2020-01-07"), pd.Timestamp("2020-01-08"))
    assert len(fr) == 3  # 01-09 and its 0.25 factor are after the range end and never read
    assert list(fr["c"]) == [100, 100, 100] and list(fr["v"]) == [20, 20, 20]
    assert list(fr["in_window"]) == [False, True, True]
    with pytest.raises(SplitLocked):
        check_access("test", allow_test=False)
    check_access("test", allow_test=True)


def test_entry_stop_from_open_and_stop_from_fill():
    f = make_frame([FLAT, (100, 104, 99, 103), FLAT])
    t = run(f, signal(f, 0, entry_stop_off=3, max_hold=0))[0].iloc[0]
    assert (t.entry_px, t.exit_px) == (103, 103)  # open 100 + 3
    ts = run(f, signal(f, 0, side=-1, entry_stop_off=1, max_hold=0))[0].iloc[0]
    assert ts.entry_px == 99  # open 100 - 1
    # gap-down open entry (open_max gate), stop 2 below the fill, exit at the close
    f2 = make_frame([FLAT, (95, 97, 92.5, 96), FLAT])
    t2 = run(f2, signal(f2, 0, open_max=97, stop_dist=2, max_hold=0))[0].iloc[0]
    assert (t2.entry_px, t2.stop0, t2.exit_px, t2.reason) == (95, 93, 93, "stop")
    assert run(f2, signal(f2, 0, open_max=94, max_hold=0))[2] == {"open_gate": 1}


# ---- regressions from the independent review (2026-12-11) ----

def test_limit_down_open_that_trades_later_fills_stop_at_the_limit_not_above_the_high():
    f = make_frame([FLAT, FLAT, (85, 90, 85, 88), FLAT], dn_lock=[False, False, True, False])
    t = run(f, signal(f, 0, stop=95))[0].iloc[0]
    assert (t.exit_row, t.exit_px, t.reason) == (2, 85, "stop_gap")
    fs = make_frame([FLAT, FLAT, (115, 115, 110, 112), FLAT], up_lock=[False, False, True, False])
    ts = run(fs, signal(fs, 0, side=-1, stop=105))[0].iloc[0]
    assert (ts.exit_row, ts.exit_px) == (2, 115)


def test_stop_hit_on_locked_day_is_retried_next_open():
    f = make_frame([FLAT, FLAT, (85, 85, 85, 85), (96, 98, 95.5, 97), FLAT, FLAT],
                   dn_lock=[False, False, True, False, False, False])
    t = run(f, signal(f, 0, stop=95))[0].iloc[0]
    assert (t.exit_row, t.exit_px, t.reason) == (3, 96, "stop_gap")


def test_time_exit_not_delayed_by_suspended_row():
    f = make_frame([FLAT, FLAT, None, (101, 102, 100, 101), (105, 106, 104, 105)])
    t = run(f, signal(f, 0, max_hold=2))[0].iloc[0]
    assert (t.exit_row, t.exit_px, t.reason) == (3, 101, "time")


def test_drawdown_counts_losses_from_initial_capital():
    from src.rulebt.metrics import equity_stats
    daily = pd.DataFrame({"ret": [-0.1, 0.0, 0.0], "n_open": [1, 1, 1]})
    assert equity_stats(daily, 1)["max_drawdown"] == pytest.approx(-0.1)


def test_untradable_next_day_is_not_an_open_gate_skip():
    f = make_frame([FLAT, None, FLAT])
    assert run(f, signal(f, 0, open_max=200))[2] == {"untradable": 1}


def test_random_signals_respect_shortable():
    from src.rulebt.checks import random_signals
    f = make_frame([FLAT] * 6, shortable=False)
    trades = pd.DataFrame({"hold_rows": [1, 1], "side": [1, -1], "Code": ["1111", "1111"]})
    for mode in ("market", "within_code"):
        sig = random_signals(f, trades, np.random.default_rng(0), mode)
        assert sig["entry"].sum() == 1 and (sig.loc[sig["entry"], "side"] == 1).all()


def test_fixed_code_universe_ignores_product_and_rank_filters():
    dates = pd.bdate_range("2020-01-06", periods=70).strftime("%Y-%m-%d")
    bars = pd.concat([pd.DataFrame({"Date": dates, "Code": c, "O": 50.0, "H": 51.0, "L": 49.0, "C": 50.0, "UL": 0, "LL": 0,
                                    "Vo": 1.0, "Va": va, "AdjFactor": 1.0}) for c, va in (("13060", 1.0), ("72030", 1e9))])
    master = bars[["Date", "Code"]].assign(ProdCat=np.where(bars["Code"] == "13060", 14, 11), Mkt=111, Mrgn=2, S33="50")
    fr = build_frame(bars, master, pd.Timestamp("2020-01-06"), pd.Timestamp("2020-12-31"), codes=("13060",))
    assert set(fr["Code"]) == {"13060"}
    assert not fr["eligible"].iloc[:60].any() and fr["eligible"].iloc[60:].all()  # 60 rows of history, price < 100 is fine

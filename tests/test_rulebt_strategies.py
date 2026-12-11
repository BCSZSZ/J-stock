"""Signal functions of src.rulebt.strategies: no look-ahead (truncation invariance) and hand-checked triggers."""

import numpy as np
import pandas as pd
import pytest

from src.rulebt import strategies as S
from tests.test_rulebt import FLAT, make_frame


def random_panel(n_codes=12, n_rows=320, seed=0):
    rng = np.random.default_rng(seed)
    frames = []
    for k in range(n_codes):
        r = rng.normal(0, 0.02, n_rows)
        c = 1000 * np.exp(np.cumsum(r))
        o = c * np.exp(rng.normal(0, 0.01, n_rows))
        h = np.maximum(o, c) * np.exp(np.abs(rng.normal(0, 0.01, n_rows)))
        l = np.minimum(o, c) * np.exp(-np.abs(rng.normal(0, 0.01, n_rows)))
        f = make_frame(list(zip(o, h, l, c)), code=f"{1000 + k}")
        f["v"] = rng.lognormal(10, 0.5, n_rows)
        f["va"] = f["v"] * f["c"]
        frames.append(f)
    fr = pd.concat(frames, ignore_index=True)
    fr.loc[fr.sample(frac=0.005, random_state=seed).index, ["o", "h", "l", "c"]] = np.nan  # a few halts
    fr["tradable"] = fr["o"].notna()
    fr["dn_lock"] = False
    return fr


def _as_list(x):
    return x if isinstance(x, list) else [x]


@pytest.mark.parametrize("name", [k for k in S.STUDIES])
def test_signals_do_not_change_when_future_rows_are_removed(name):
    fr = random_panel()
    cut = fr["Date"].unique()[250]
    params = S.STUDIES[name]["defaults"]
    full = _as_list(S.STUDIES[name]["fn"](fr, **params))
    part_fr = fr[fr["Date"] <= cut].reset_index(drop=True)
    part = _as_list(S.STUDIES[name]["fn"](part_fr, **params))
    keep = (fr["Date"] <= cut).to_numpy()
    for a, b in zip(full, part):
        a = a[keep].reset_index(drop=True)
        assert a["entry"].sum() > 0 or name in ("ma20_pullback", "donchian", "gap_go", "gap_fade", "strong_pullback")
        pd.testing.assert_frame_equal(a, b.reset_index(drop=True), check_dtype=False)


def test_nr7_inside_levels():
    bars = [(100, 110 - i, 90 + i, 100) for i in range(7)] + [(100, 103.5, 96.5, 100)]
    f = make_frame(bars)
    long, short = S.nr7_inside(f)
    assert list(np.flatnonzero(long["entry"])) == [6, 7] or list(np.flatnonzero(long["entry"])) == [7]
    assert (long.loc[7, "entry_stop"], long.loc[7, "stop"]) == (103.5, 96.5)
    assert (short.loc[7, "side"], short.loc[7, "entry_stop"], short.loc[7, "stop"]) == (-1, 96.5, 103.5)


def test_donchian_breakout_compares_with_prior_closes_only():
    bars = [FLAT] * 30 + [(100, 106, 99, 105)]
    f = make_frame(bars)
    f.loc[30, "v"] = 5000.0
    sig = S.donchian(f, N=20, m=1.5, q=1.0, sq_len=2, sq_win=5)
    assert sig["entry"].tolist() == [False] * 30 + [True]


def test_williams_and_gap_rules():
    f = make_frame([FLAT] * 25 + [(100, 104, 99, 103)])
    w = S.williams(f, k=0.5, ma=20)
    assert w.loc[25, "entry"] and w.loc[25, "entry_stop_off"] == pytest.approx(2.5) and w.loc[25, "max_hold"] == 0
    g = make_frame([FLAT] * 25 + [(106, 108, 105, 107.5)])
    g.loc[25, "v"] = 3000.0
    sig = S.gap_go(g, g=1.0, m=2.0)
    assert sig.loc[25, "entry"] and sig.loc[25, "open_min"] == 101 and sig.loc[25, "stop"] == 101
    assert sig["entry"].sum() == 1


def test_xs_reversal_picks_the_worst_eligible_stock_per_day():
    a = make_frame([FLAT] * 8, code="A")
    b = make_frame([FLAT] * 7 + [(100, 101, 80, 80)], code="B")
    c = make_frame([FLAT] * 7 + [(100, 101, 60, 60)], code="C")
    fr = pd.concat([a, b, c], ignore_index=True)
    fr.loc[fr["Code"] == "C", "eligible"] = False
    sig = S.xs_reversal(fr, L=5, H=5, frac=0.5)
    assert fr.loc[sig["entry"], "Code"].tolist() == ["B"]


def test_month_end_dates_and_return():
    days = pd.bdate_range("2021-01-25", "2021-02-10")
    f = make_frame([(100.0, 101.0, 99.0, 100.0 + i) for i in range(len(days))], start="2021-01-25")
    t = S.month_end_trades(f, side_cost=0.0)
    assert len(t) == 1
    assert (t.iloc[0].entry_date, t.iloc[0].exit_date) == (pd.Timestamp("2021-01-29"), pd.Timestamp("2021-02-03"))
    assert t.iloc[0].net == pytest.approx(107 / 104 - 1)

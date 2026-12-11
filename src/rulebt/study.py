"""Run a strategy's pre-registered study and write the standard report.

    .venv/Scripts/python.exe -m src.rulebt.study ibs --split train          # grid, pick, robustness
    .venv/Scripts/python.exe -m src.rulebt.study ibs --split valid --set thr=0.2 --runs 1000

train: every grid point is run (trade stats + book), the pick follows the pre-registered rule
(highest expectancy averaged over the cell and every cell at most one step away in each grid
dimension), then the pick gets the full report and +-20% on every numeric parameter, doubled
costs, 1-day signal lag and the random-entry baseline. A signal function may return a list of
signal frames (e.g. a long and a short order on the same row); their trades are pooled.
valid: only the given parameters, full report. Every simulation is appended to the experiment log.
Reports: data/rulebt/reports/<strategy>_<split>.{json,md} and <strategy>_<split>_trades.html.
"""

from __future__ import annotations

import argparse
import itertools
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from src.rulebt.checks import lag_signals, log_experiment, random_baseline, trade_charts
from src.rulebt.data import load_frame, split_window
from src.rulebt.engine import Costs, portfolio, simulate
from src.rulebt.metrics import by_year, equity_stats, trade_stats, universe_benchmark
from src.rulebt.strategies import ETF_CODES, STUDIES, month_end_trades, random_close_trades

REPORT_DIR = Path("rulebt") / "reports"


def regimes(root: Path, split: str) -> pd.DataFrame:
    """TOPIX state on each date, from data up to that date only: trend = close above its 200-day
    mean; vol = 20-day realised volatility above 20% a year."""
    _, end = split_window(split)
    t = pd.read_parquet(root / "benchmarks" / "topix_daily.parquet", columns=["Date", "Close"])
    t["Date"] = pd.to_datetime(t["Date"])
    t = t[t["Date"] <= end].sort_values("Date").set_index("Date")
    r = t["Close"].pct_change(fill_method=None)
    return pd.DataFrame({
        "trend": np.where(t["Close"] > t["Close"].rolling(200).mean(), "up", "down"),
        "vol": np.where(r.rolling(20).std() * np.sqrt(245) > 0.20, "high", "low"),
    }, index=t.index)


def sim(fr, sig, costs):
    """simulate() for one signal frame or a list of them (trades pooled, trade ids renumbered)."""
    if isinstance(sig, pd.DataFrame):
        return simulate(fr, sig, costs)
    trs, pts, skipped = [], [], {}
    for one in sig:
        tr, paths, sk = simulate(fr, one, costs)
        paths = paths.assign(trade=paths["trade"] + sum(len(t) for t in trs))
        trs.append(tr)
        pts.append(paths)
        for k, v in sk.items():
            skipped[k] = skipped.get(k, 0) + v
    return pd.concat(trs, ignore_index=True), pd.concat(pts, ignore_index=True), skipped


def lagged(fr, sig):
    return lag_signals(fr, sig) if isinstance(sig, pd.DataFrame) else [lag_signals(fr, s) for s in sig]


def slots_for(name, params):
    sl = STUDIES[name]["slots"]
    return sl(params) if callable(sl) else sl


def run(fr, name, params, split, root, costs, slots, kind):
    sig = STUDIES[name]["fn"](fr, **params)  # STUDIES keys may share a signal function
    tr, paths, skipped = sim(fr, sig, costs)
    daily = portfolio(fr, tr, paths, slots)
    res = {"stats": trade_stats(tr), "book": equity_stats(daily, slots), "skipped": skipped}
    n = log_experiment(root, {"kind": kind, "strategy": name, "split": split, "params": params,
                              "costs": costs.__dict__, "slots": slots, "stats": res["stats"], "book": res["book"]})
    res["log_runs"] = n
    return res, sig, tr, daily


def full_report(fr, name, params, split, root, slots, runs, reg) -> dict:
    costs = Costs()
    res, sig, tr, daily = run(fr, name, params, split, root, costs, slots, "report")
    lt, lp, _ = sim(fr, lagged(fr, sig), costs)
    log_experiment(root, {"kind": "lag1", "strategy": name, "split": split, "params": params, "stats": trade_stats(lt)})
    c2 = Costs(side_cost=costs.side_cost * 2, borrow=costs.borrow * 2)
    t2, _, _ = sim(fr, sig, c2)
    log_experiment(root, {"kind": "cost2x", "strategy": name, "split": split, "params": params, "stats": trade_stats(t2)})
    info = {}
    if "info_side_cost" in STUDIES[name]:  # reported only, never used for pass/fail
        ti, _, _ = sim(fr, sig, Costs(side_cost=STUDIES[name]["info_side_cost"]))
        info = {"side_cost": STUDIES[name]["info_side_cost"], "stats": trade_stats(ti)}
        log_experiment(root, {"kind": "info_cost", "strategy": name, "split": split, "params": params, "stats": info["stats"]})
    if tr.empty:
        empty = {"n_trades": 0}
        return {"params": params, **res, "by_year": [], "by_regime": {}, "lag1": trade_stats(lt), "cost2x": empty,
                "info_cost": {}, "random_baseline": None, "top2_years_share_of_positive_profit": np.nan,
                "buy_and_hold_universe_ann": np.nan, "charts": "—"}
    rb = random_baseline(fr, tr, n=runs, seed=7, costs=costs)
    log_experiment(root, {"kind": "random_baseline", "strategy": name, "split": split, "params": params, "result": rb})
    yr = by_year(tr, daily)
    g = tr.join(reg, on="signal_date")
    by_regime = {k: g.groupby(k)["net"].agg(n="size", expectancy="mean", win_rate=lambda x: (x > 0).mean()).round(5)
                 .to_dict("index") for k in ("trend", "vol")}
    bench = universe_benchmark(fr)
    years = len(bench) / 245
    yr_profit = tr.groupby(tr["entry_date"].dt.year)["net"].sum()
    top2 = yr_profit.sort_values(ascending=False).head(2).sum() / yr_profit[yr_profit > 0].sum() if (yr_profit > 0).any() else np.nan
    chart = trade_charts(fr, tr, root / REPORT_DIR / f"{name}_{split}_trades.html", seed=11,
                         title=f"{name} {split} {params}")
    return {
        "params": params, **res, "by_year": yr.round(5).reset_index().to_dict("records"), "by_regime": by_regime,
        "lag1": trade_stats(lt), "cost2x": trade_stats(t2), "info_cost": info, "random_baseline": rb,
        "top2_years_share_of_positive_profit": float(top2),
        "buy_and_hold_universe_ann": float((1 + bench).prod() ** (1 / years) - 1), "charts": str(chart),
    }


def neighbours(defaults: dict, picked: dict) -> list[tuple[str, dict]]:
    out = []
    for k, v in {**defaults, **picked}.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        for f in (0.8, 1.2):
            nv = int(round(v * f)) if isinstance(v, int) else round(v * f, 4)
            out.append((f"{k}x{f}", {**defaults, **picked, k: nv}))
    return out


def study_train(name: str, root: Path, runs: int) -> dict:
    st = STUDIES[name]
    fr = load_frame("train", root, codes=st.get("codes"))
    keys = list(st["grid"])
    axes = [st["grid"][k] for k in keys]
    cells = list(itertools.product(*[range(len(a)) for a in axes]))
    grid = {}
    for cell in cells:
        p = {**st["defaults"], **{k: axes[d][i] for d, (k, i) in enumerate(zip(keys, cell))}}
        grid[cell] = run(fr, name, p, "train", root, Costs(), slots_for(name, p), "grid")[0]
    exp = {c: grid[c]["stats"].get("expectancy", np.nan) for c in cells}
    smooth = {c: float(np.nanmean([exp[o] for o in cells if max(abs(a - b) for a, b in zip(c, o)) <= 1]))
              for c in cells}
    traded = [c for c in cells if not np.isnan(exp[c])]  # a cell without trades has no expectancy to pick
    best = max(traded or cells, key=lambda c: -np.inf if np.isnan(smooth[c]) else smooth[c])
    pick = {k: axes[d][best[d]] for d, k in enumerate(keys)}
    params = {**st["defaults"], **pick}
    reg = regimes(root, "train")
    rep = full_report(fr, name, params, "train", root, slots_for(name, params), runs, reg)
    nb = {}
    for label, p in neighbours(st["defaults"], pick):
        res, *_ = run(fr, name, p, "train", root, Costs(), slots_for(name, p), "neighbour")
        nb[label] = {"params": p, "expectancy": res["stats"].get("expectancy", np.nan),
                     "n_trades": res["stats"]["n_trades"], "ann_return": res["book"]["ann_return"]}
    label = lambda c: ", ".join(f"{k}={axes[d][c[d]]}" for d, k in enumerate(keys))
    return {"strategy": name, "split": "train",
            "grid": {label(c): {"expectancy": exp[c], "n_trades": grid[c]["stats"]["n_trades"],
                                "win_rate": grid[c]["stats"].get("win_rate", np.nan),
                                "ann_return": grid[c]["book"]["ann_return"], "smoothed": smooth[c]} for c in cells},
            "pick": pick, "report": rep, "neighbours": nb}


def study_valid(name: str, root: Path, runs: int, params: dict) -> dict:
    st = STUDIES[name]
    params = {**st["defaults"], **params}
    fr = load_frame("valid", root, codes=st.get("codes"))
    rep = full_report(fr, name, params, "valid", root, slots_for(name, params), runs, regimes(root, "valid"))
    return {"strategy": name, "split": "valid", "report": rep}


def study_month_end(root: Path, split: str, runs: int) -> dict:
    """#11 (doc 7.3): no parameters, so train runs the report directly; close-to-close outside the engine."""
    fr = load_frame(split, root, codes=ETF_CODES)
    c = Costs().side_cost
    tr = month_end_trades(fr, c)
    lag1 = month_end_trades(fr, c, shift=1)
    c2 = month_end_trades(fr, 2 * c)
    rng = np.random.default_rng(7)
    means = np.array([random_close_trades(fr, len(tr), c, rng).mean() for _ in range(runs)])
    rb = {"mode": "same ETFs, random start, 3-row hold", "runs": runs, "strategy_expectancy": float(tr["net"].mean()),
          "random_mean": float(means.mean()), "random_p05": float(np.quantile(means, 0.05)),
          "random_p95": float(np.quantile(means, 0.95)), "p_value": float((1 + (means >= tr["net"].mean()).sum()) / (1 + runs))}
    for kind, t in (("report", tr), ("lag1", lag1), ("cost2x", c2)):
        log_experiment(root, {"kind": kind, "strategy": "month_end", "split": split, "params": {}, "stats": trade_stats(t)})
    log_experiment(root, {"kind": "random_baseline", "strategy": "month_end", "split": split, "params": {}, "result": rb})
    yr = tr.groupby(tr["entry_date"].dt.year)["net"].agg(n="size", expectancy="mean", win_rate=lambda x: (x > 0).mean())
    yr["book_return"] = np.nan
    reg = regimes(root, split)
    g = tr.join(reg, on="signal_date")
    by_regime = {k: g.groupby(k)["net"].agg(n="size", expectancy="mean", win_rate=lambda x: (x > 0).mean()).round(5)
                 .to_dict("index") for k in ("trend", "vol")}
    yp = tr.groupby(tr["entry_date"].dt.year)["net"].sum()
    top2 = yp.sort_values(ascending=False).head(2).sum() / yp[yp > 0].sum() if (yp > 0).any() else np.nan
    bench = universe_benchmark(fr)
    nan_book = {"slots": 2, "ann_return": np.nan, "ann_vol": np.nan, "sharpe": np.nan, "max_drawdown": np.nan,
                "utilization": np.nan}  # no book for this one: see trade stats
    rep = {"params": {}, "stats": trade_stats(tr), "book": nan_book, "skipped": {},
           "by_year": yr.round(5).reset_index().to_dict("records"), "by_regime": by_regime,
           "lag1": trade_stats(lag1), "cost2x": trade_stats(c2), "info_cost": {}, "random_baseline": rb,
           "top2_years_share_of_positive_profit": float(top2),
           "buy_and_hold_universe_ann": float((1 + bench).prod() ** (245 / len(bench)) - 1), "charts": "—"}
    return {"strategy": "month_end", "split": split, "report": rep}


def _rate(x):
    return "—" if x is None or (isinstance(x, float) and np.isnan(x)) else f"{x:.1%}"


def _pct(x):
    return "—" if x is None or (isinstance(x, float) and np.isnan(x)) else f"{x:+.2%}"


def markdown(r: dict) -> str:
    rep, s = r["report"], r["report"]["stats"]
    b, rb = rep["book"], rep["random_baseline"]
    lines = [f"# {r['strategy']} — {r['split']}", "", f"参数：`{rep['params']}`", ""]
    if s["n_trades"] == 0:
        lines += ["选定参数下没有交易。", ""]
        if "grid" in r:
            lines += ["| 格点 | 交易数 | 每笔净期望 |", "|---|---:|---:|"]
            lines += [f"| {k} | {g['n_trades']} | {_pct(g['expectancy'])} |" for k, g in r["grid"].items()]
        return "\n".join(lines)
    if "grid" in r:
        lines += ["## 网格", "", "| 值 | 交易数 | 胜率 | 每笔净期望 | 平滑后 | 组合年化 |", "|---|---:|---:|---:|---:|---:|"]
        lines += [f"| {k} | {g['n_trades']} | {_rate(g['win_rate'])} | {_pct(g['expectancy'])} | {_pct(g['smoothed'])} | {_pct(g['ann_return'])} |"
                  for k, g in r["grid"].items()]
        lines += ["", f"选定：`{r['pick']}`", ""]
    lines += ["## 标准指标", "", "| 指标 | 值 |", "|---|---:|",
              f"| 交易数 | {s['n_trades']} |", f"| 胜率 | {s['win_rate']:.1%} |",
              f"| 平均盈利 / 平均亏损 | {_pct(s['avg_win'])} / {_pct(s['avg_loss'])} |",
              f"| 每笔净期望（扣成本前） | {_pct(s['expectancy'])}（{_pct(s['expectancy_gross'])}），t {s['t_stat']:.2f} |",
              f"| 盈利因子 | {s['profit_factor']:.2f} |", f"| 平均持仓行数 | {s['avg_hold_rows']:.2f} |",
              f"| 组合（{b['slots']} 槽）年化 / 波动 / 夏普 | {_pct(b['ann_return'])} / {b['ann_vol']:.1%} / {b['sharpe']:.2f} |",
              f"| 最大回撤 | {_pct(b['max_drawdown'])} |", f"| 资金占用率 | {b['utilization']:.1%} |",
              f"| 池内等权买入持有年化 | {_pct(rep['buy_and_hold_universe_ann'])} |",
              f"| MAE 中位 / 10% 分位 | {_pct(s['mae_p50'])} / {_pct(s['mae_p10'])} |",
              f"| MFE 中位 / 90% 分位 | {_pct(s['mfe_p50'])} / {_pct(s['mfe_p90'])} |",
              f"| 出场原因 | {s['reasons']} |", f"| 未成交 / 跳过 | {rep['skipped']} |", "",
              "## 检验", "", "| 检验 | 结果 |", "|---|---:|",
              f"| 成本翻倍后每笔期望 | {_pct(rep['cost2x']['expectancy'])} |",
              *([f"| 参考：单边成本 {rep['info_cost']['side_cost']:.2%} 时每笔期望（不用于判定） | {_pct(rep['info_cost']['stats']['expectancy'])} |"]
                if rep.get("info_cost") else []),
              f"| 信号推迟 1 天 | {_pct(rep['lag1']['expectancy'])}（{rep['lag1']['n_trades']} 笔） |",
              f"| 随机入场 {rb['runs']} 次 均值 [5%, 95%] | {_pct(rb['random_mean'])} [{_pct(rb['random_p05'])}, {_pct(rb['random_p95'])}] |",
              f"| 随机基准 p 值 | {rb['p_value']:.4f} |",
              f"| 利润最多的两年占全部盈利年份利润 | {rep['top2_years_share_of_positive_profit']:.0%} |", ""]
    if "neighbours" in r:
        lines += ["## 参数 ±20%", "", "| 变动 | 交易数 | 每笔净期望 | 组合年化 |", "|---|---:|---:|---:|"]
        lines += [f"| {k} | {v['n_trades']} | {_pct(v['expectancy'])} | {_pct(v['ann_return'])} |" for k, v in r["neighbours"].items()]
        lines.append("")
    lines += ["## 逐年", "", "| 年 | 交易数 | 每笔净期望 | 胜率 | 组合收益 |", "|---|---:|---:|---:|---:|"]
    lines += [f"| {y['entry_date']} | {y['n']} | {_pct(y['expectancy'])} | {y['win_rate']:.1%} | {_pct(y['book_return'])} |"
              for y in rep["by_year"]]
    lines += ["", "## 市场状态（信号日 TOPIX）", "", "| 分组 | 交易数 | 每笔净期望 | 胜率 |", "|---|---:|---:|---:|"]
    for k, d in rep["by_regime"].items():
        lines += [f"| {k}={g} | {v['n']} | {_pct(v['expectancy'])} | {v['win_rate']:.1%} |" for g, v in d.items()]
    lines += ["", f"抽查图：`{rep['charts']}`", ""]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("strategy", choices=list(STUDIES) + ["month_end"])
    ap.add_argument("--split", default="train", choices=["train", "valid"])  # test is not reachable from here
    ap.add_argument("--data-root", default="data")
    ap.add_argument("--runs", type=int, default=200)  # doc 7.3: p can reach 0.005
    ap.add_argument("--set", action="append", default=[], help="param=value for --split valid")
    a = ap.parse_args()
    root = Path(a.data_root)
    if a.strategy == "month_end":
        r = study_month_end(root, a.split, a.runs)
    elif a.split == "train":
        r = study_train(a.strategy, root, a.runs)
    else:
        defaults = STUDIES[a.strategy]["defaults"]
        params = {k: type(defaults[k])(v) for k, v in (x.split("=", 1) for x in a.set)}
        r = study_valid(a.strategy, root, a.runs, params)
    out = root / REPORT_DIR / f"{a.strategy}_{a.split}"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.with_suffix(".json").write_text(json.dumps(r, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    out.with_suffix(".md").write_text(markdown(r), encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    print(markdown(r))
    print(f"-> {out}.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

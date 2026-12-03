"""Download the J-Quants EDINET datasets (Standard plan, API only, no bulk CSV).

The endpoints filter on submission date, so history is fetched one weekday per request:

  /edinet/major-shareholders        from 2016-06-01
  /edinet/cross-shareholdings       from 2020-03-31
  /edinet/large-volume-shareholders from 2021-07-01

Raw:          data/jquants_edinet/<dataset>/<YYYY-MM>.jsonl.gz  (one JSON record per line)
Consolidated: data/jquants/edinet_<dataset>.parquet               (nested fields as JSON strings)

Only the plan's history window (Standard: last 10 years) is requested.
Re-runnable: finished months are skipped; the current month is always refetched.

    .venv/Scripts/python.exe tools/fetch_jquants_edinet.py [--consolidate-only]
"""

import argparse
import gzip
import json
import os
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import requests
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fetch_jquants_bulk import OUT_DIR, api_get  # noqa: E402  (shared throttle / retry)

DATASETS = {
    "major-shareholders": date(2016, 6, 1),
    "cross-shareholdings": date(2020, 3, 31),
    "large-volume-shareholders": date(2021, 7, 1),
}
RAW_DIR = Path("data/jquants_edinet")
HISTORY_YEARS = 10  # Standard plan; earlier dates return 400


def fetch_day(session: requests.Session, dataset: str, day: date) -> list:
    rows, params = [], {"date": day.isoformat()}
    while True:
        j = api_get(session, f"/edinet/{dataset}", params)
        rows.extend(j.get("data", []))
        if not j.get("pagination_key"):
            return rows
        params = {"date": day.isoformat(), "pagination_key": j["pagination_key"]}


def download(session: requests.Session, today: date) -> None:
    floor = date(today.year - HISTORY_YEARS, today.month, today.day)
    for dataset, start in DATASETS.items():
        start = max(start, floor)
        out_dir = RAW_DIR / dataset
        out_dir.mkdir(parents=True, exist_ok=True)
        for month in pd.period_range(start, today, freq="M"):
            path = out_dir / f"{month}.jsonl.gz"
            current = month == pd.Period(today, freq="M")
            if path.exists() and not current:
                continue
            days = [d.date() for d in pd.bdate_range(max(month.start_time.date(), start),
                                                     min(month.end_time.date(), today))]
            rows = [r for d in days for r in fetch_day(session, dataset, d)]
            tmp = path.with_suffix(".part")
            with gzip.open(tmp, "wt", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
            tmp.replace(path)
            print(f"{dataset} {month}: {len(days)} days, {len(rows)} reports", flush=True)


def consolidate() -> None:
    for dataset in DATASETS:
        rows = []
        for path in sorted((RAW_DIR / dataset).glob("*.jsonl.gz")):
            with gzip.open(path, "rt", encoding="utf-8") as f:
                rows.extend(json.loads(line) for line in f)
        if not rows:
            print(f"{dataset}: no data")
            continue
        df = pd.DataFrame(rows)
        for col in df.columns:  # nested holder lists / report dicts kept as JSON text
            if df[col].map(lambda v: isinstance(v, (list, dict))).any():
                df[col] = df[col].map(lambda v: json.dumps(v, ensure_ascii=False) if v is not None else None)
        # The same report can be returned again on a later SubDate; keep its first appearance.
        # Joint large-holding filings share a DocId across filers, so dedup on all other fields.
        df = df.sort_values(["SubDate", "SubTime"], kind="stable")
        df = df.drop_duplicates(subset=[c for c in df.columns if c not in ("SubDate", "SubTime")], keep="first")
        out = OUT_DIR / f"edinet_{dataset.replace('-', '_')}.parquet"
        df.to_parquet(out, index=False)
        print(f"{dataset}: {len(df)} reports, SubDate {df['SubDate'].min()} ~ {df['SubDate'].max()} -> {out}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--consolidate-only", action="store_true")
    args = ap.parse_args()
    if not args.consolidate_only:
        load_dotenv(".env")
        session = requests.Session()
        session.headers["x-api-key"] = os.environ["JQUANTS_API_KEY"]
        download(session, date.today())
    consolidate()
    return 0


if __name__ == "__main__":
    sys.exit(main())

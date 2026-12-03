"""Download every J-Quants bulk CSV the subscription allows, then consolidate.

Raw files:   data/jquants_bulk/<bulk key>            (as published, .csv.gz)
Consolidated: data/jquants/<dataset>.parquet          (all files concatenated, de-duplicated)

Re-runnable: files already on disk with the published size are skipped.

    .venv/Scripts/python.exe tools/fetch_jquants_bulk.py
    .venv/Scripts/python.exe tools/fetch_jquants_bulk.py --consolidate-only [--only /indices/bars/daily]
"""

import argparse
import os
import sys
import time
from pathlib import Path

import pandas as pd
import requests
from dotenv import load_dotenv

BASE = "https://api.jquants.com/v2"
ENDPOINTS = [
    "/equities/master",
    "/equities/bars/daily",
    "/equities/valuation",
    "/fins/summary",
    "/fins/earnings-date",
    "/equities/investor-types",
    "/indices/bars/daily/topix",
    "/markets/calendar",
    # Standard plan
    "/indices/bars/daily",
    "/derivatives/bars/daily/options/225",
    "/markets/margin-interest",
    "/markets/short-ratio",
    "/markets/short-sale-report",
    "/markets/margin-alert",
]
RAW_DIR = Path("data/jquants_bulk")
OUT_DIR = Path("data/jquants")
MIN_INTERVAL = 0.6  # bulk/list and bulk/get count toward the plan limit (Standard: 120 req/min)

_last = 0.0


def api_get(session: requests.Session, path: str, params: dict) -> dict:
    global _last
    for attempt in range(5):
        wait = MIN_INTERVAL - (time.time() - _last)
        if wait > 0:
            time.sleep(wait)
        _last = time.time()
        r = session.get(BASE + path, params=params, timeout=60)
        if r.status_code == 429:
            print("  429 rate limited, sleeping 130s", flush=True)
            time.sleep(130)
            continue
        if r.status_code >= 500:
            time.sleep(10 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"giving up on {path} {params}")


def download_all(session: requests.Session) -> list[str]:
    failures = []
    for ep in ENDPOINTS:
        files = api_get(session, "/bulk/list", {"endpoint": ep})["data"]
        todo = [
            f for f in files
            if not ((RAW_DIR / f["Key"]).exists() and (RAW_DIR / f["Key"]).stat().st_size == int(f["Size"]))
        ]
        print(f"{ep}: {len(files)} files, {len(todo)} to download", flush=True)
        for i, f in enumerate(todo, 1):
            dest = RAW_DIR / f["Key"]
            try:
                url = api_get(session, "/bulk/get", {"key": f["Key"]})["url"]
                r = requests.get(url, timeout=300)
                r.raise_for_status()
                if len(r.content) != int(f["Size"]):
                    raise ValueError(f"size {len(r.content)} != listed {int(f['Size'])}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                tmp = dest.with_suffix(dest.suffix + ".part")
                tmp.write_bytes(r.content)
                tmp.replace(dest)
                print(f"  [{i}/{len(todo)}] {f['Key']} {len(r.content) / 1e6:.1f}MB", flush=True)
            except Exception as exc:  # keep going; report at the end
                failures.append(f"{f['Key']}: {exc}")
                print(f"  FAILED {f['Key']}: {exc}", flush=True)
    return failures


def consolidate(only: list[str] | None = None) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for ep in only or ENDPOINTS:
        name = ep.strip("/").replace("/", "_").replace("-", "_")
        # e.g. indices/bars/daily/topix/ lives inside indices/bars/daily/: keep each endpoint's own files
        nested = [RAW_DIR / e.strip("/") for e in ENDPOINTS if e.startswith(ep + "/")]
        files = sorted(f for f in (RAW_DIR / ep.strip("/")).rglob("*.csv.gz")
                       if not any(f.is_relative_to(n) for n in nested))
        if not files:
            print(f"{name}: no files")
            continue
        df = pd.concat(
            [pd.read_csv(f, dtype=str, keep_default_na=False) for f in files],
            ignore_index=True,
        )
        before = len(df)
        df = df.drop_duplicates()
        for col in df.columns:
            if col in ("Code", "Date"):
                continue
            try:
                df[col] = pd.to_numeric(df[col].replace("", None))
            except (ValueError, TypeError):
                pass
        out = OUT_DIR / f"{name}.parquet"
        df.to_parquet(out, index=False)
        date_col = next((c for c in ("Date", "DiscDate", "PubDate") if c in df.columns), None)
        rng = f"{df[date_col].min()} ~ {df[date_col].max()}" if date_col else ""
        print(f"{name}: {len(files)} files, {before} rows -> {len(df)} after exact-dup drop, {rng} -> {out}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--consolidate-only", action="store_true")
    ap.add_argument("--only", nargs="+", metavar="ENDPOINT", help="consolidate just these, e.g. /indices/bars/daily")
    args = ap.parse_args()

    failures = []
    if not args.consolidate_only:
        load_dotenv(".env")
        session = requests.Session()
        session.headers["x-api-key"] = os.environ["JQUANTS_API_KEY"]
        failures = download_all(session)
    consolidate(args.only)
    if failures:
        print(f"\n{len(failures)} downloads failed:\n" + "\n".join(failures))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

from datetime import date
from unittest.mock import MagicMock

import pandas as pd

from src.data import market_sync
from src.data.stock_data_manager import StockDataManager


def _bar(d, code, c, f=1.0, vo=100.0):
    return {"Date": d, "Code": code, "O": c, "H": c, "L": c, "C": c, "UL": 0, "LL": 0,
            "Vo": vo, "Va": c * vo, "AdjFactor": f, "MktCap": 1.0, "ExRT": 1.0}


def _write_store(root, rows):
    path = root / market_sync.BARS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(rows)
    df["Date"] = df["Date"].astype("string")
    df["Code"] = df["Code"].astype("string")
    df.to_parquet(path, index=False)
    return path


def test_to_ticker():
    assert market_sync.to_ticker("72030") == "7203"
    assert market_sync.to_ticker("130A0") == "130A"
    assert market_sync.to_ticker("25935") == "25935"


def test_adjust_bars_applies_later_factors_only():
    g = pd.DataFrame([_bar("2026-01-05", "12340", 1000.0), _bar("2026-01-06", "12340", 505.0, f=0.5),
                      _bar("2026-01-07", "12340", 510.0)])
    out = market_sync.adjust_bars(g)
    assert out["Close"].tolist() == [500.0, 505.0, 510.0]
    assert out["Volume"].tolist() == [200.0, 100.0, 100.0]


def test_rebuild_keeps_and_rescales_older_history(tmp_path):
    _write_store(tmp_path, [_bar("2026-01-06", "12340", 505.0, f=0.5), _bar("2026-01-07", "12340", 510.0)])
    raw = tmp_path / "raw_prices"
    raw.mkdir()
    # old file on the pre-split basis, one row older than the store
    pd.DataFrame({"Date": pd.to_datetime(["2026-01-05", "2026-01-06"]), "Open": [1000.0, 1010.0],
                  "High": [1000.0, 1010.0], "Low": [1000.0, 1010.0], "Close": [1000.0, 1010.0],
                  "Volume": [10.0, 10.0]}).to_parquet(raw / "1234.parquet", index=False)

    res = market_sync.rebuild_raw_prices(tmp_path)

    df = pd.read_parquet(raw / "1234.parquet")
    assert res["written"] == 1 and res["kept_old_rows"] == 1
    assert df["Close"].tolist() == [500.0, 505.0, 510.0]
    # rerun is idempotent
    market_sync.rebuild_raw_prices(tmp_path)
    assert pd.read_parquet(raw / "1234.parquet")["Close"].tolist() == [500.0, 505.0, 510.0]


def test_sync_daily_bars_appends_by_date_and_skips_weekends(tmp_path):
    path = _write_store(tmp_path, [_bar("2026-01-09", "12340", 100.0)])  # Friday
    client = MagicMock()
    client.get_daily_bars_by_date.side_effect = lambda d: [_bar(d, "12340", 101.0)] if d == "2026-01-12" else []

    new_dates = market_sync.sync_daily_bars(client, tmp_path, today=date(2026, 1, 13))

    assert new_dates == ["2026-01-12"]
    assert [c.args[0] for c in client.get_daily_bars_by_date.call_args_list] == ["2026-01-12", "2026-01-13"]
    store = pd.read_parquet(path)
    assert store["Date"].tolist() == ["2026-01-09", "2026-01-12"]
    assert store["UL"].dtype == "int64"


def test_presynced_manager_skips_api_for_existing_prices(tmp_path):
    manager = StockDataManager(api_key="dummy", data_root=str(tmp_path))
    manager.prices_presynced = True
    manager.client = MagicMock()
    pd.DataFrame({"Date": pd.to_datetime(["2026-01-05"]), "Open": [1.0], "High": [1.0], "Low": [1.0],
                  "Close": [1.0], "Volume": [1.0]}).to_parquet(manager.dirs["raw_prices"] / "1234.parquet", index=False)

    df, has_new = manager.fetch_and_update_ohlc("1234")

    assert len(df) == 1 and has_new is False
    manager.client.get_daily_bars.assert_not_called()

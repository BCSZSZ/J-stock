from unittest.mock import MagicMock

import pandas as pd

from src.data.stock_data_manager import StockDataManager


def test_incremental_fetch_readjusts_existing_rows_on_split(tmp_path):
    manager = StockDataManager(api_key="dummy", data_root=str(tmp_path))
    path = manager.dirs["raw_prices"] / "1234.parquet"
    pd.DataFrame(
        {
            "Date": pd.to_datetime(["2026-01-05", "2026-01-06"]),
            "Open": [1000.0, 1010.0],
            "High": [1020.0, 1030.0],
            "Low": [990.0, 1000.0],
            "Close": [1010.0, 1020.0],
            "Volume": [100.0, 200.0],
        }
    ).to_parquet(path, index=False)

    # 1:2 split effective 2026-01-08 (AdjFactor 0.5 on the ex-date)
    bar = lambda d, c, f: {"Date": d, "AdjO": c, "AdjH": c, "AdjL": c, "AdjC": c, "AdjVo": 400.0, "AdjFactor": f}
    manager.client = MagicMock()
    manager.client.get_daily_bars.return_value = [
        bar("2026-01-07", 512.0, 1.0),
        bar("2026-01-08", 515.0, 0.5),
    ]

    df, has_new = manager._fetch_incremental_data("1234", path)

    assert has_new
    assert df["Close"].tolist() == [505.0, 510.0, 512.0, 515.0]
    assert df["Volume"].tolist()[:2] == [200.0, 400.0]
    assert pd.read_parquet(path)["Close"].tolist() == [505.0, 510.0, 512.0, 515.0]


def test_incremental_fetch_leaves_existing_rows_without_split(tmp_path):
    manager = StockDataManager(api_key="dummy", data_root=str(tmp_path))
    path = manager.dirs["raw_prices"] / "1234.parquet"
    pd.DataFrame(
        {"Date": pd.to_datetime(["2026-01-05"]), "Open": [1.0], "High": [1.0], "Low": [1.0], "Close": [1000.0], "Volume": [5.0]}
    ).to_parquet(path, index=False)
    manager.client = MagicMock()
    manager.client.get_daily_bars.return_value = [
        {"Date": "2026-01-06", "AdjO": 1.0, "AdjH": 1.0, "AdjL": 1.0, "AdjC": 1001.0, "AdjVo": 5.0, "AdjFactor": 1.0}
    ]

    df, _ = manager._fetch_incremental_data("1234", path)

    assert df["Close"].tolist() == [1000.0, 1001.0]

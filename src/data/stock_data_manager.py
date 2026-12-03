"""
Stock Data Manager Module
Coordinates data fetching, storage, and analysis for Japanese stocks.
Implements a Data Lake architecture with systematic folder structure.
"""

import json
import logging
import shutil
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd
from ta.momentum import RSIIndicator, StochasticOscillator
from ta.trend import MACD, ADXIndicator, EMAIndicator, IchimokuIndicator
from ta.volatility import AverageTrueRange, BollingerBands
from ta.volume import OnBalanceVolumeIndicator

from src.client.jquants_client import JQuantsV2Client

logger = logging.getLogger(__name__)


SPLIT_RATIO_CANDIDATES = [0.5, 0.3333, 0.25, 0.2, 0.1]
SPLIT_TOLERANCE = 0.05
SPLIT_ADJUSTED_VERSION = 2
FEATURE_SCHEMA_VERSION = 3


REQUIRED_FEATURE_COLUMNS = {
    "Date",
    "Open",
    "High",
    "Low",
    "Close",
    "Volume",
    "EMA_20",
    "EMA_50",
    "EMA_200",
    "SMA_20",
    "SMA_25",
    "ADX_14",
    "Ichi_Tenkan",
    "Ichi_Kijun",
    "Ichi_SpanA",
    "Ichi_SpanB",
    "RSI_9",
    "RSI_14",
    "RSI_22",
    "RSI",
    "MACD",
    "MACD_Signal",
    "MACD_Hist",
    "Stoch_K",
    "Stoch_D",
    "KDJ_K_9",
    "KDJ_D_9",
    "KDJ_J_9",
    "ATR",
    "BB_Upper",
    "BB_Lower",
    "BB_Middle",
    "BB_Width",
    "BB_PctB",
    "Volume_SMA_20",
    "OBV",
    "Turnover",
    "Turnover_Median_20",
    "ATR_Ratio",
    "TrendStrength_200",
    "Return_5d",
    "Return_20d",
    "Volume_Surge_20_120",
    "OBV_Slope_10",
    "OBV_Slope_20",
    "LLV_9",
    "ATR_Z_60",
    "BB_Width_Q20_100",
}


class StockDataManager:
    """
    Manages stock data ingestion, storage, and technical analysis.

    Data Lake Structure:
    - raw_prices/: Daily OHLCV (Incremental updates)
    - raw_financials/: Quarterly financial data
    - raw_trades/: Weekly investor trading data
    - features/: Computed technical indicators
    - metadata/: Earnings dates, sector info (JSON)
    """

    _metadata_file_cache: Dict[str, tuple[float, Dict[str, Any]]] = {}

    def __init__(self, api_key: str = None, data_root: str = "./data"):
        """
        Initialize the Stock Data Manager with Data Lake structure.

        Args:
            api_key: J-Quants API key (optional for read-only mode).
            data_root: Root directory for data lake.
        """
        self.client = JQuantsV2Client(api_key) if api_key else None
        self.data_root = Path(data_root)
        # True once market_sync has refreshed raw_prices for the whole market:
        # existing price files are then used as-is instead of per-ticker API calls.
        self.prices_presynced = False

        # Create Data Lake structure
        self.dirs = {
            "raw_prices": self.data_root / "raw_prices",
            "raw_financials": self.data_root / "raw_financials",
            "raw_trades": self.data_root / "raw_trades",
            "features": self.data_root / "features",
            "metadata": self.data_root / "metadata",
        }

        for dir_path in self.dirs.values():
            dir_path.mkdir(parents=True, exist_ok=True)

        if api_key:
            logger.info(f"Initialized Data Lake at: {self.data_root} (with API access)")
        else:
            logger.info(f"Initialized Data Lake at: {self.data_root} (read-only mode)")

    # ==================== OHLC DATA MANAGEMENT ====================

    def fetch_and_update_ohlc(
        self,
        code: str,
        fix_gaps: bool = False,
        min_history_rows: Optional[int] = None,
        initial_lookback_days: int = 1825,
    ) -> tuple[pd.DataFrame, bool]:
        """
        Fetch and update OHLC data for a stock using incremental strategy.

        Args:
            code: Stock code (e.g., '6758').

            min_history_rows: Optional minimum number of rows to guarantee
                after update. If current data is shorter, fetch older history
                and prepend until threshold is met or no older data exists.
            initial_lookback_days: Lookback window for cold start fetch.

        Returns:
            Tuple of (Updated DataFrame, has_new_data flag)
        """
        file_path = self.dirs["raw_prices"] / f"{code}.parquet"

        if self.prices_presynced and file_path.exists():
            return pd.read_parquet(file_path), False

        if not file_path.exists():
            logger.info(f"[{code}] Cold start: Fetching 5 years of history")
            result_df = self._fetch_initial_data(
                code, file_path, lookback_days=initial_lookback_days
            )
            has_new_data = not result_df.empty
            if min_history_rows and not result_df.empty:
                before_len = len(result_df)
                result_df = self._backfill_history_to_min_rows(
                    code=code,
                    existing_df=result_df,
                    file_path=file_path,
                    min_history_rows=min_history_rows,
                )
                has_new_data = has_new_data or len(result_df) > before_len
            return result_df, has_new_data
        else:
            if fix_gaps:
                logger.info(
                    f"[{code}] Gap-fix mode: merging full lookback window ({initial_lookback_days} days)"
                )
                result_df, has_new_data = self._fetch_full_window_merge(
                    code, file_path, lookback_days=initial_lookback_days
                )
            else:
                logger.info(f"[{code}] Incremental update mode")
                result_df, has_new_data = self._fetch_incremental_data(code, file_path)
            if (
                min_history_rows
                and not result_df.empty
                and len(result_df) < min_history_rows
            ):
                before_len = len(result_df)
                result_df = self._backfill_history_to_min_rows(
                    code=code,
                    existing_df=result_df,
                    file_path=file_path,
                    min_history_rows=min_history_rows,
                )
                has_new_data = has_new_data or len(result_df) > before_len
            return result_df, has_new_data

    def _fetch_full_window_merge(
        self, code: str, file_path: Path, lookback_days: int = 1825
    ) -> tuple[pd.DataFrame, bool]:
        """
        Fetch a full lookback window and merge with existing OHLC data.

        This mode is used to fix historical gaps without dropping existing data.
        """
        existing_df = pd.read_parquet(file_path) if file_path.exists() else pd.DataFrame()
        if not existing_df.empty and "Date" in existing_df.columns:
            existing_df["Date"] = pd.to_datetime(existing_df["Date"])
            existing_df = existing_df.sort_values("Date").reset_index(drop=True)

        end_date = datetime.now()
        start_date = end_date - timedelta(days=lookback_days)

        bars = self.client.get_daily_bars(
            code,
            start_date.strftime("%Y-%m-%d"),
            end_date.strftime("%Y-%m-%d"),
        )

        if not bars:
            logger.info(f"[{code}] Gap-fix fetch returned no data")
            return existing_df, False

        full_df = self._normalize_ohlc_data(bars)
        if full_df.empty:
            return existing_df, False

        if existing_df.empty:
            self._atomic_save(full_df, file_path)
            logger.info(f"[{code}] Gap-fix saved {len(full_df)} rows (initial from full window)")
            return full_df, True

        merged_df = pd.concat([existing_df, full_df], ignore_index=True)
        merged_df = merged_df.drop_duplicates(subset=["Date"], keep="last")
        merged_df = merged_df.sort_values("Date").reset_index(drop=True)

        changed = False
        if len(merged_df) != len(existing_df):
            changed = True
        elif not merged_df.empty and not existing_df.empty:
            changed = (
                merged_df["Date"].min() != existing_df["Date"].min()
                or merged_df["Date"].max() != existing_df["Date"].max()
            )

        if changed:
            self._atomic_save(merged_df, file_path)
            logger.info(
                f"[{code}] Gap-fix merged rows: {len(existing_df)} -> {len(merged_df)}"
            )
        else:
            logger.info(f"[{code}] Gap-fix found no missing OHLC rows")

        return merged_df, changed

    def _fetch_initial_data(
        self, code: str, file_path: Path, lookback_days: int = 1825
    ) -> pd.DataFrame:
        """
        Fetch the last 5 years of daily quotes (cold start).

        Args:
            code: Stock code.
            file_path: Path to save the data.

        Returns:
            DataFrame with OHLC data.
        """
        end_date = datetime.now()
        start_date = end_date - timedelta(days=lookback_days)

        from_str = start_date.strftime("%Y-%m-%d")
        to_str = end_date.strftime("%Y-%m-%d")

        bars = self.client.get_daily_bars(code, from_str, to_str)

        if not bars:
            logger.warning(f"[{code}] No data returned from API")
            return pd.DataFrame()

        df = self._normalize_ohlc_data(bars)
        self._atomic_save(df, file_path)
        logger.info(f"[{code}] Saved {len(df)} rows (initial fetch)")

        return df

    def _backfill_history_to_min_rows(
        self,
        code: str,
        existing_df: pd.DataFrame,
        file_path: Path,
        min_history_rows: int,
    ) -> pd.DataFrame:
        """Backfill older bars so total rows reach at least min_history_rows."""
        if existing_df.empty or len(existing_df) >= min_history_rows:
            return existing_df

        df = self._ensure_sorted_prices(existing_df)
        attempts = 0
        max_attempts = 6
        window_days = 365

        while len(df) < min_history_rows and attempts < max_attempts:
            earliest_date = pd.to_datetime(df["Date"]).min()
            if pd.isna(earliest_date):
                break

            fetch_end = earliest_date - timedelta(days=1)
            fetch_start = fetch_end - timedelta(days=window_days)
            attempts += 1

            bars = self.client.get_daily_bars(
                code,
                fetch_start.strftime("%Y-%m-%d"),
                fetch_end.strftime("%Y-%m-%d"),
            )

            if not bars:
                logger.info(f"[{code}] No older bars returned during backfill")
                break

            older_df = self._normalize_ohlc_data(bars)
            if older_df.empty:
                break

            df = pd.concat([older_df, df], ignore_index=True)
            df = df.drop_duplicates(subset=["Date"], keep="last")
            df = self._ensure_sorted_prices(df)

        self._atomic_save(df, file_path)
        logger.info(
            f"[{code}] Backfill complete: {len(df)} rows (target: {min_history_rows})"
        )
        return df

    def _fetch_incremental_data(
        self, code: str, file_path: Path
    ) -> tuple[pd.DataFrame, bool]:
        """
        Fetch new data from the last available date.

        Args:
            code: Stock code.
            file_path: Path to existing parquet file.

        Returns:
            Tuple of (Updated DataFrame, has_new_data flag)
        """
        # Load existing data
        existing_df = pd.read_parquet(file_path)

        if existing_df.empty:
            result_df = self._fetch_initial_data(code, file_path)
            return result_df, True  # New data fetched

        # Find last date
        existing_df["Date"] = pd.to_datetime(existing_df["Date"])
        last_date = existing_df["Date"].max()
        today = datetime.now().date()

        # Check if already up-to-date
        if last_date.date() >= today:
            logger.info(f"[{code}] Already up-to-date (last: {last_date.date()})")
            return existing_df, False  # No new data

        # Fetch from last_date + 1 to today
        start_date = last_date + timedelta(days=1)
        end_date = datetime.now()

        from_str = start_date.strftime("%Y-%m-%d")
        to_str = end_date.strftime("%Y-%m-%d")

        logger.info(f"[{code}] Fetching updates: {from_str} to {to_str}")
        bars = self.client.get_daily_bars(code, from_str, to_str)

        if not bars:
            logger.info(f"[{code}] No new data available")
            return existing_df, False  # No new data

        # New bars come adjusted to today's basis; move existing rows onto it too
        # when a split/consolidation (AdjFactor != 1) occurred in the new range.
        factor = float(
            pd.to_numeric(pd.Series([b.get("AdjFactor") for b in bars]), errors="coerce")
            .fillna(1.0)
            .prod()
        )
        if factor != 1.0:
            logger.info(f"[{code}] AdjFactor {factor:g} in new bars; re-adjusting existing rows")
            for col in ["Open", "High", "Low", "Close"]:
                existing_df[col] = existing_df[col] * factor
            existing_df["Volume"] = existing_df["Volume"] / factor

        # Normalize and merge
        new_df = self._normalize_ohlc_data(bars)
        merged_df = pd.concat([existing_df, new_df], ignore_index=True)
        merged_df = merged_df.drop_duplicates(subset=["Date"], keep="last")
        merged_df = merged_df.sort_values("Date").reset_index(drop=True)

        # Atomic save
        self._atomic_save(merged_df, file_path)
        logger.info(f"[{code}] Added {len(new_df)} new rows. Total: {len(merged_df)}")

        return merged_df, True  # New data added

    def _atomic_save(self, df: pd.DataFrame, target_path: Path) -> None:
        """
        Save DataFrame using atomic write (temp file + rename).
        Prevents corruption if process is interrupted.

        Args:
            df: DataFrame to save.
            target_path: Final destination path.
        """
        # Write to temp file first
        temp_dir = target_path.parent
        with tempfile.NamedTemporaryFile(
            mode="wb", suffix=".parquet", dir=temp_dir, delete=False
        ) as tmp:
            temp_path = Path(tmp.name)

        try:
            df.to_parquet(temp_path, index=False)
            # Atomic rename (POSIX guarantees atomicity)
            shutil.move(str(temp_path), str(target_path))
        except Exception as e:
            # Cleanup on failure
            if temp_path.exists():
                temp_path.unlink()
            raise e

    def _normalize_ohlc_data(self, bars: List[Dict[str, Any]]) -> pd.DataFrame:
        """
        Convert API response to normalized DataFrame with human-readable columns.

        Args:
            bars: Raw bar data from API (abbreviated column names).

        Returns:
            DataFrame with standard column names.
        """
        df = pd.DataFrame(bars)

        # Use split-adjusted prices from JQuants API
        column_mapping = {
            "Date": "Date",
            "AdjO": "Open",
            "AdjH": "High",
            "AdjL": "Low",
            "AdjC": "Close",
            "AdjVo": "Volume",
        }

        # Only rename columns that exist
        existing_mappings = {k: v for k, v in column_mapping.items() if k in df.columns}
        df = df.rename(columns=existing_mappings)

        # Ensure Date is datetime
        df["Date"] = pd.to_datetime(df["Date"])

        # Select core columns
        core_columns = ["Date", "Open", "High", "Low", "Close", "Volume"]
        available_columns = [col for col in core_columns if col in df.columns]

        return df[available_columns]

    def _load_metadata_file(self, ticker: str) -> Dict[str, Any]:
        metadata_path = self.dirs["metadata"] / f"{ticker}_metadata.json"
        if not metadata_path.exists():
            return {}
        try:
            cache_key = str(metadata_path.resolve())
            file_mtime = metadata_path.stat().st_mtime
            cached = self._metadata_file_cache.get(cache_key)
            if cached is not None and cached[0] == file_mtime:
                return dict(cached[1])

            with open(metadata_path, "r", encoding="utf-8") as f:
                metadata = json.load(f)

            self._metadata_file_cache[cache_key] = (file_mtime, dict(metadata))
            return metadata
        except Exception as e:
            logger.warning(f"[{ticker}] Failed to load metadata: {e}")
            return {}

    def _save_metadata_file(self, ticker: str, metadata: Dict[str, Any]) -> None:
        metadata_path = self.dirs["metadata"] / f"{ticker}_metadata.json"
        try:
            with open(metadata_path, "w", encoding="utf-8") as f:
                json.dump(metadata, f, ensure_ascii=True, indent=2)
            cache_key = str(metadata_path.resolve())
            file_mtime = metadata_path.stat().st_mtime
            self._metadata_file_cache[cache_key] = (file_mtime, dict(metadata))
        except Exception as e:
            logger.warning(f"[{ticker}] Failed to save metadata: {e}")

    def _ensure_sorted_prices(self, df: pd.DataFrame) -> pd.DataFrame:
        if df.empty:
            return df
        if "Date" in df.columns:
            df = df.copy()
            df["Date"] = pd.to_datetime(df["Date"])
            df = df.sort_values("Date").reset_index(drop=True)
        else:
            df = df.sort_index()
        return df

    def _sanitize_ohlcv_for_indicators(self, df: pd.DataFrame, code: str) -> pd.DataFrame:
        """Drop malformed OHLCV rows so technical indicators remain stable."""
        if df.empty:
            return df

        required_cols = ["Date", "Open", "High", "Low", "Close", "Volume"]
        missing = [c for c in required_cols if c not in df.columns]
        if missing:
            logger.warning(f"[{code}] Missing OHLCV columns: {missing}")
            return pd.DataFrame()

        clean = df.copy()
        clean["Date"] = pd.to_datetime(clean["Date"], errors="coerce")
        for col in ["Open", "High", "Low", "Close", "Volume"]:
            clean[col] = pd.to_numeric(clean[col], errors="coerce")

        before = len(clean)
        clean = clean.dropna(subset=required_cols)
        clean = clean[(clean["Open"] > 0) & (clean["High"] > 0) & (clean["Low"] > 0) & (clean["Close"] > 0)]
        clean = clean[clean["Volume"] >= 0]
        clean = clean.drop_duplicates(subset=["Date"], keep="last")
        clean = clean.sort_values("Date").reset_index(drop=True)

        dropped = before - len(clean)
        if dropped > 0:
            logger.warning(f"[{code}] Dropped {dropped} malformed OHLCV rows before indicators")

        return clean

    def _detect_split_events(self, df: pd.DataFrame) -> List[Dict[str, Any]]:
        if df.empty or len(df) < 2:
            return []

        df = self._ensure_sorted_prices(df)
        events: List[Dict[str, Any]] = []

        for i in range(1, len(df)):
            prev = df.iloc[i - 1]
            curr = df.iloc[i]

            prev_close = prev.get("Close")
            curr_close = curr.get("Close")
            if pd.isna(prev_close) or pd.isna(curr_close) or prev_close <= 0:
                continue

            ratio = curr_close / prev_close
            matched_ratio = None
            for candidate in SPLIT_RATIO_CANDIDATES:
                if abs(ratio - candidate) <= candidate * SPLIT_TOLERANCE:
                    matched_ratio = candidate
                    break

            if matched_ratio is None:
                continue

            matches = 0
            fields_checked = 0
            for col in ["Open", "High", "Low", "Close"]:
                if col not in df.columns:
                    continue
                prev_val = prev.get(col)
                curr_val = curr.get(col)
                if pd.isna(prev_val) or pd.isna(curr_val) or prev_val <= 0:
                    continue
                fields_checked += 1
                field_ratio = curr_val / prev_val
                if abs(field_ratio - matched_ratio) <= matched_ratio * SPLIT_TOLERANCE:
                    matches += 1

            volume_match = None
            if "Volume" in df.columns:
                prev_vol = prev.get("Volume")
                curr_vol = curr.get("Volume")
                if pd.notna(prev_vol) and pd.notna(curr_vol) and prev_vol > 0:
                    expected_vol_ratio = 1 / matched_ratio
                    vol_ratio = curr_vol / prev_vol
                    volume_match = (
                        abs(vol_ratio - expected_vol_ratio)
                        <= expected_vol_ratio * SPLIT_TOLERANCE * 2
                    )

            if fields_checked == 0:
                continue

            if matches >= 3:
                confidence = matches / max(fields_checked, 1)
                if volume_match is True:
                    confidence = min(1.0, confidence + 0.1)

                events.append(
                    {
                        "date": str(curr.get("Date"))[:10],
                        "ratio": matched_ratio,
                        "confidence": round(confidence, 3),
                        "matches": matches,
                        "fields_checked": fields_checked,
                        "volume_confirmed": bool(volume_match),
                    }
                )

        return events

    def _apply_split_adjustments(
        self, df: pd.DataFrame, events: List[Dict[str, Any]]
    ) -> pd.DataFrame:
        if df.empty or not events:
            return df

        df = self._ensure_sorted_prices(df)
        df_adj = df.copy()

        for event in sorted(events, key=lambda x: x.get("date", "")):
            event_date = pd.to_datetime(event.get("date"))
            ratio = float(event.get("ratio", 1.0))
            if ratio <= 0:
                continue

            if "Date" in df_adj.columns:
                mask = df_adj["Date"] < event_date
            else:
                mask = df_adj.index < event_date

            for col in ["Open", "High", "Low", "Close"]:
                if col in df_adj.columns:
                    df_adj.loc[mask, col] = df_adj.loc[mask, col] * ratio

            if "Volume" in df_adj.columns:
                df_adj.loc[mask, "Volume"] = df_adj.loc[mask, "Volume"] / ratio

        return df_adj

    # ==================== TECHNICAL INDICATORS (TRANSFORM) ====================

    def compute_features(
        self, code: str, force_recompute: bool = False
    ) -> pd.DataFrame:
        """
        Compute technical indicators and save to features layer.
        Uses the `ta` library for indicator calculations.

        Args:
            code: Stock code.
            force_recompute: If True, always recompute. If False, check if needed.

        Returns:
            DataFrame with computed features.
        """
        # Load raw price data
        raw_path = self.dirs["raw_prices"] / f"{code}.parquet"
        features_path = self.dirs["features"] / f"{code}_features.parquet"
        metadata = self._load_metadata_file(code)

        if not raw_path.exists():
            logger.warning(
                f"[{code}] No raw price data found. Run fetch_and_update_ohlc first."
            )
            return pd.DataFrame()

        # Check if we need to recompute
        if not force_recompute and features_path.exists():
            try:
                existing_features = pd.read_parquet(features_path)
                missing_cols = REQUIRED_FEATURE_COLUMNS - set(existing_features.columns)
                if missing_cols:
                    logger.info(
                        f"[{code}] Features missing {len(missing_cols)} columns, recomputing"
                    )
                else:
                    # Compare raw vs features file timestamps
                    raw_mtime = raw_path.stat().st_mtime
                    features_mtime = features_path.stat().st_mtime

                    split_version = metadata.get("split_adjusted_version")
                    split_adjusted = metadata.get("split_adjusted") is True
                    feature_schema_version = metadata.get("feature_schema_version")

                    if (
                        features_mtime >= raw_mtime
                        and split_version == SPLIT_ADJUSTED_VERSION
                        and split_adjusted
                        and feature_schema_version == FEATURE_SCHEMA_VERSION
                    ):
                        logger.info(f"[{code}] Features up-to-date, skip recompute")
                        return existing_features
            except Exception as e:
                logger.warning(f"[{code}] Failed to load features for check: {e}")

        df = pd.read_parquet(raw_path)
        df = self._ensure_sorted_prices(df)
        df = self._sanitize_ohlcv_for_indicators(df, code)
        if df.empty:
            logger.warning(f"[{code}] No valid OHLCV rows after sanitization")
            return df

        # Split detection skipped: raw_prices now use API-adjusted prices
        # (AdjO/AdjH/AdjL/AdjC/AdjVo) which already account for splits.
        split_events: list = []

        if df.empty or len(df) < 200:
            logger.warning(
                f"[{code}] Insufficient data for indicators (need 200+ rows)"
            )
            return df

        # Add indicators using ta library
        logger.info(f"[{code}] Computing technical indicators...")

        # ==================== TREND INDICATORS ====================
        # EMAs
        ema_20 = EMAIndicator(close=df["Close"], window=20)
        ema_50 = EMAIndicator(close=df["Close"], window=50)
        ema_200 = EMAIndicator(close=df["Close"], window=200)

        df["EMA_20"] = ema_20.ema_indicator()
        df["EMA_50"] = ema_50.ema_indicator()
        df["EMA_200"] = ema_200.ema_indicator()

        # SMA20 (for trend following and early signal detection)
        df["SMA_20"] = df["Close"].rolling(window=20).mean()

        # SMA25 (for mean reversion and bias calculation - Japanese market standard)
        df["SMA_25"] = df["Close"].rolling(window=25).mean()

        # ADX (趋势强度)
        adx = ADXIndicator(high=df["High"], low=df["Low"], close=df["Close"], window=14)
        df["ADX_14"] = adx.adx()

        # Ichimoku (一目均衡表)
        ichimoku = IchimokuIndicator(
            high=df["High"],
            low=df["Low"],
            window1=9,  # Tenkan-sen
            window2=26,  # Kijun-sen
            window3=52,  # Senkou Span B
        )
        df["Ichi_Tenkan"] = ichimoku.ichimoku_conversion_line()
        df["Ichi_Kijun"] = ichimoku.ichimoku_base_line()
        df["Ichi_SpanA"] = ichimoku.ichimoku_a()
        df["Ichi_SpanB"] = ichimoku.ichimoku_b()

        # ==================== MOMENTUM INDICATORS ====================
        # RSI
        rsi_9 = RSIIndicator(close=df["Close"], window=9)
        rsi_14 = RSIIndicator(close=df["Close"], window=14)
        rsi_22 = RSIIndicator(close=df["Close"], window=22)
        df["RSI_9"] = rsi_9.rsi()
        df["RSI_14"] = rsi_14.rsi()
        df["RSI_22"] = rsi_22.rsi()
        # Keep the legacy RSI column mapped to the 14-period line so existing
        # ranking, filters, and reports remain stable.
        df["RSI"] = df["RSI_14"]

        # MACD
        macd = MACD(close=df["Close"], window_fast=12, window_slow=26, window_sign=9)
        df["MACD"] = macd.macd()
        df["MACD_Signal"] = macd.macd_signal()
        df["MACD_Hist"] = macd.macd_diff()

        # Stochastic (KDJ)
        stoch = StochasticOscillator(
            high=df["High"],
            low=df["Low"],
            close=df["Close"],
            window=14,
            smooth_window=3,
        )
        df["Stoch_K"] = stoch.stoch()
        df["Stoch_D"] = stoch.stoch_signal()

        # KDJ (9, 3, 3) for MACD+KDJ strategy
        stoch_9 = StochasticOscillator(
            high=df["High"], low=df["Low"], close=df["Close"], window=9, smooth_window=3
        )
        df["KDJ_K_9"] = stoch_9.stoch()
        df["KDJ_D_9"] = stoch_9.stoch_signal()
        df["KDJ_J_9"] = (3 * df["KDJ_K_9"]) - (2 * df["KDJ_D_9"])

        # ==================== VOLATILITY INDICATORS ====================
        # ATR
        atr = AverageTrueRange(
            high=df["High"], low=df["Low"], close=df["Close"], window=14
        )
        df["ATR"] = atr.average_true_range()

        # Bollinger Bands
        bb = BollingerBands(close=df["Close"], window=20, window_dev=2)
        df["BB_Upper"] = bb.bollinger_hband()
        df["BB_Lower"] = bb.bollinger_lband()
        df["BB_Middle"] = bb.bollinger_mavg()
        df["BB_Width"] = bb.bollinger_wband()  # (Upper - Lower) / Middle
        df["BB_PctB"] = bb.bollinger_pband()  # (Close - Lower) / (Upper - Lower)

        # ==================== VOLUME INDICATORS ====================
        # Volume SMA
        df["Volume_SMA_20"] = df["Volume"].rolling(window=20).mean()

        # OBV (On-Balance Volume, 能量潮)
        obv = OnBalanceVolumeIndicator(close=df["Close"], volume=df["Volume"])
        df["OBV"] = obv.on_balance_volume()

        # ==================== PRECOMPUTED DERIVED FEATURES ====================
        # Turnover and turnover median
        df["Turnover"] = df["Close"] * df["Volume"]
        df["Turnover_Median_20"] = df["Turnover"].rolling(window=20).median()

        # ATR ratio and trend strength
        df["ATR_Ratio"] = df["ATR"] / df["Close"].replace(0, pd.NA)
        df["TrendStrength_200"] = (df["Close"] - df["EMA_200"]) / df["EMA_200"].replace(
            0, pd.NA
        )

        # Returns
        df["Return_5d"] = df["Close"].pct_change(periods=5)
        df["Return_20d"] = df["Close"].pct_change(periods=20)

        # Volume surge: recent 20d avg vs baseline 100d avg (120d total lookback)
        vol_recent_20 = df["Volume"].rolling(window=20).mean()
        vol_baseline_100 = df["Volume"].shift(20).rolling(window=100).mean()
        df["Volume_Surge_20_120"] = vol_recent_20 / vol_baseline_100.replace(0, pd.NA)

        # OBV slopes
        df["OBV_Slope_10"] = (df["OBV"] - df["OBV"].shift(10)) / 10
        df["OBV_Slope_20"] = (df["OBV"] - df["OBV"].shift(20)) / 20

        # LLV for MACD+KDJ strategy
        df["LLV_9"] = df["Low"].rolling(window=9).min()

        # ATR Z-score over 60-day window
        atr_mean_60 = df["ATR"].rolling(window=60).mean()
        atr_std_60 = df["ATR"].rolling(window=60).std()
        df["ATR_Z_60"] = (df["ATR"] - atr_mean_60) / atr_std_60.replace(0, pd.NA)

        # Optional: rolling 20th percentile of BB width over 100-day window
        df["BB_Width_Q20_100"] = df["BB_Width"].rolling(window=100).quantile(0.2)

        # Save to features layer
        self._atomic_save(df, features_path)
        logger.info(
            f"[{code}] Features saved: {len(df)} rows with {len(df.columns)} columns"
        )

        metadata["split_adjusted"] = True
        metadata["split_adjusted_version"] = SPLIT_ADJUSTED_VERSION
        metadata["split_events"] = []
        metadata["split_last_checked"] = datetime.now().strftime("%Y-%m-%d")
        metadata["price_source"] = "jquants_adjusted"
        metadata["feature_schema_version"] = FEATURE_SCHEMA_VERSION
        self._save_metadata_file(code, metadata)

        return df

    # ==================== AUXILIARY DATA (CONTEXT) ====================

    def fetch_and_save_financials(self, code: str) -> Optional[pd.DataFrame]:
        """
        Fetch latest financial summary and save to raw_financials (增量追加).

        Args:
            code: Stock code.

        Returns:
            DataFrame with financial data or None.
        """
        output_path = self.dirs["raw_financials"] / f"{code}_financials.parquet"

        def _pick_dedup_subset(df: pd.DataFrame) -> Optional[List[str]]:
            candidates = [
                ["DiscNo"],
                ["DisclosedUnixTime"],
                ["DisclosedDate", "TypeOfDocument", "CurrentPeriodEndDate"],
                ["DiscDate", "TypeOfDocument", "CurrentPeriodEndDate"],
                ["DiscDate", "Quarter"],
                ["DiscDate"],
            ]
            for cols in candidates:
                if all(col in df.columns for col in cols):
                    return cols
            return None

        # 获取新数据
        financials = self.client.get_financial_summary(code)

        if not financials:
            logger.warning(f"[{code}] No financial data available")
            return None

        new_df = pd.DataFrame(financials)

        # 检查是否有历史数据
        if output_path.exists():
            existing_df = pd.read_parquet(output_path)

            # 确保DiscDate是datetime
            if "DiscDate" in existing_df.columns:
                existing_df["DiscDate"] = pd.to_datetime(existing_df["DiscDate"])
            if "DiscDate" in new_df.columns:
                new_df["DiscDate"] = pd.to_datetime(new_df["DiscDate"])

            # 合并：保留旧数据 + 追加新数据
            merged_df = pd.concat([existing_df, new_df], ignore_index=True)

            # 去重（优先使用稳定主键；若字段不足则回退）
            dedup_subset = _pick_dedup_subset(merged_df)
            if dedup_subset:
                merged_df = merged_df.drop_duplicates(subset=dedup_subset, keep="last")
            else:
                merged_df = merged_df.drop_duplicates(keep="last")

            # 排序
            if "DiscDate" in merged_df.columns:
                merged_df = merged_df.sort_values("DiscDate").reset_index(drop=True)

            # 检查是否有新增
            if len(merged_df) > len(existing_df):
                logger.info(
                    f"[{code}] Added {len(merged_df) - len(existing_df)} new financial records. Total: {len(merged_df)}"
                )
                self._atomic_save(merged_df, output_path)
            else:
                logger.info(
                    f"[{code}] Financials up-to-date, no new records ({len(existing_df)} records)"
                )
                return existing_df

            return merged_df
        else:
            # 首次保存
            self._atomic_save(new_df, output_path)
            logger.info(f"[{code}] Saved {len(new_df)} financial records (initial)")
            return new_df

    def fetch_and_save_investor_trades(self, code: str) -> Optional[pd.DataFrame]:
        """
        Fetch investor type trading data and save to raw_trades (incremental append).

        Args:
            code: Stock code.

        Returns:
            DataFrame with trading data or None.
        """
        output_path = self.dirs["raw_trades"] / f"{code}_trades.parquet"

        # Check for existing data
        if output_path.exists():
            existing_df = pd.read_parquet(output_path)
            existing_df["EnDate"] = pd.to_datetime(existing_df["EnDate"])

            # Find last date
            last_date = existing_df["EnDate"].max()

            # Only fetch after last date (+1 day to today)
            start_date = last_date + timedelta(days=1)
            end_date = datetime.now()

            # If already up-to-date, skip
            if start_date.date() >= end_date.date():
                logger.info(
                    f"[{code}] Investor trades up-to-date (last: {last_date.date()})"
                )
                return existing_df
        else:
            # First fetch: get 90 days
            end_date = datetime.now()
            start_date = end_date - timedelta(days=90)
            existing_df = pd.DataFrame()

        # Fetch new data
        new_records = self.client.get_investor_types(
            code, start_date.strftime("%Y-%m-%d"), end_date.strftime("%Y-%m-%d")
        )

        if not new_records:
            if existing_df.empty:
                logger.warning(f"[{code}] No investor trading data available")
                return None
            else:
                logger.info(f"[{code}] No new investor trades")
                return existing_df

        # Convert to DataFrame
        new_df = pd.DataFrame(new_records)

        if "EnDate" in new_df.columns:
            new_df["EnDate"] = pd.to_datetime(new_df["EnDate"])

        # Merge with existing
        if not existing_df.empty:
            merged_df = pd.concat([existing_df, new_df], ignore_index=True)

            # Deduplicate by (EnDate, Section, InvestorCode)
            available_cols = [
                col
                for col in ["EnDate", "Section", "InvestorCode"]
                if col in merged_df.columns
            ]
            if available_cols:
                merged_df = merged_df.drop_duplicates(
                    subset=available_cols, keep="last"
                )

            # Sort
            merged_df = merged_df.sort_values("EnDate").reset_index(drop=True)

            if len(merged_df) > len(existing_df):
                logger.info(
                    f"[{code}] Added {len(new_df)} new trade records. Total: {len(merged_df)} (was {len(existing_df)})"
                )
            else:
                logger.info(
                    f"[{code}] No new records after dedup. Total: {len(merged_df)}"
                )
        else:
            merged_df = new_df.sort_values("EnDate").reset_index(drop=True)
            logger.info(f"[{code}] Saved {len(merged_df)} trading records (initial)")

        # Save
        self._atomic_save(merged_df, output_path)

        return merged_df

    def fetch_and_save_metadata(self, code: str) -> None:
        """
        Fetch and save metadata (earnings calendar) as JSON (智能更新).

        Args:
            code: Stock code.
        """
        output_path = self.dirs["metadata"] / f"{code}_metadata.json"

        existing_metadata: Dict[str, Any] = {}
        if output_path.exists():
            try:
                with open(output_path, "r", encoding="utf-8") as f:
                    existing_metadata = json.load(f)
            except Exception as e:
                logger.warning(f"[{code}] Failed to load existing metadata: {e}")
                existing_metadata = {}

        # 获取新的元数据（只更新动态字段，保留其他字段）
        merged_metadata = dict(existing_metadata)

        # Earnings calendar
        today = datetime.now()
        future = today + timedelta(days=180)

        earnings = self.client.get_earnings_calendar(
            code, today.strftime("%Y-%m-%d"), future.strftime("%Y-%m-%d")
        )

        if earnings:
            merged_metadata["earnings_calendar"] = earnings
            merged_metadata["earnings_last_updated"] = datetime.now().strftime(
                "%Y-%m-%d"
            )

        # 如果没有新数据，跳过
        if not earnings:
            logger.info(f"[{code}] No metadata to update")
            return

        if existing_metadata == merged_metadata:
            logger.info(f"[{code}] Metadata unchanged, skip save")
            return

        if existing_metadata:
            logger.info(f"[{code}] Metadata updated ({len(earnings)} events)")
        else:
            logger.info(f"[{code}] Saved {len(earnings)} earnings events (initial)")

        # 保存
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(merged_metadata, f, indent=2, ensure_ascii=False)

    # ==================== COMPLETE ETL WORKFLOW ====================

    def run_full_etl(
        self,
        code: str,
        force_recompute: bool = False,
        fix_gaps: bool = False,
        min_history_rows: Optional[int] = None,
        initial_lookback_days: int = 1825,
    ) -> Dict[str, Any]:
        """
        Run complete ETL pipeline for a single stock.

        Args:
            code: Stock code.

        Returns:
            Dictionary with status and metrics.
        """
        result = {"code": code, "success": False, "errors": [], "has_new_data": False}

        try:
            # Step 1: Fetch/Update OHLC (增量)
            df_prices, has_new_data = self.fetch_and_update_ohlc(
                code,
                fix_gaps=fix_gaps,
                min_history_rows=min_history_rows,
                initial_lookback_days=initial_lookback_days,
            )
            result["price_rows"] = len(df_prices)
            result["has_new_data"] = has_new_data

            if df_prices.empty:
                result["errors"].append("No price data fetched")
                return result

            # Step 2: Compute Features (只有新数据才重算)
            # force_recompute=False 会检查文件时间戳，只有raw_prices更新了才重算
            df_features = self.compute_features(code, force_recompute=force_recompute)
            result["feature_cols"] = len(df_features.columns)

            # Step 3: Fetch Auxiliary Data (optional - don't fail on these)
            try:
                self.fetch_and_save_financials(code)
            except Exception as e:
                logger.warning(f"[{code}] Financials fetch failed: {e}")

            try:
                self.fetch_and_save_investor_trades(code)
            except Exception as e:
                logger.warning(f"[{code}] Investor trades fetch failed: {e}")

            try:
                self.fetch_and_save_metadata(code)
            except Exception as e:
                logger.warning(f"[{code}] Metadata fetch failed: {e}")

            result["success"] = True

        except Exception as e:
            logger.error(f"[{code}] ETL failed: {e}", exc_info=True)
            result["errors"].append(str(e))

        return result

    # ==================== DATA LOADING METHODS ====================

    def load_stock_features(self, ticker: str) -> pd.DataFrame:
        """
        Load feature data for a stock (read-only operation).

        Args:
            ticker: Stock code (e.g., '7974')

        Returns:
            DataFrame with features, or empty DataFrame if not found
        """
        features_path = self.dirs["features"] / f"{ticker}_features.parquet"

        if not features_path.exists():
            logger.warning(f"Features file not found for {ticker}: {features_path}")
            return pd.DataFrame()

        try:
            df = pd.read_parquet(features_path)
            metadata = self._load_metadata_file(ticker)
            split_version = metadata.get("split_adjusted_version")
            split_adjusted = metadata.get("split_adjusted") is True
            feature_schema_version = metadata.get("feature_schema_version")

            if split_version != SPLIT_ADJUSTED_VERSION or not split_adjusted:
                logger.info(
                    f"[{ticker}] Features missing split adjustment, recomputing"
                )
                df = self.compute_features(ticker, force_recompute=True)
            elif feature_schema_version != FEATURE_SCHEMA_VERSION:
                logger.info(
                    f"[{ticker}] Features schema version mismatch "
                    f"(have={feature_schema_version}, need={FEATURE_SCHEMA_VERSION}), recomputing"
                )
                df = self.compute_features(ticker, force_recompute=True)
            logger.debug(f"Loaded {len(df)} rows for {ticker}")
            return df
        except Exception as e:
            logger.error(f"Failed to load features for {ticker}: {e}")
            return pd.DataFrame()

    def load_raw_prices(self, ticker: str) -> pd.DataFrame:
        """Load raw price data for a stock."""
        prices_path = self.dirs["raw_prices"] / f"{ticker}.parquet"

        if not prices_path.exists():
            logger.warning(f"Price file not found for {ticker}")
            return pd.DataFrame()

        return pd.read_parquet(prices_path)

    def load_trades(self, ticker: str) -> pd.DataFrame:
        """Load investor trades data for a stock."""
        trades_path = self.dirs["raw_trades"] / f"{ticker}_trades.parquet"

        if not trades_path.exists():
            return pd.DataFrame()

        return pd.read_parquet(trades_path)

    def load_financials(self, ticker: str) -> pd.DataFrame:
        """Load financial data for a stock."""
        financials_path = self.dirs["raw_financials"] / f"{ticker}_financials.parquet"

        if not financials_path.exists():
            return pd.DataFrame()

        return pd.read_parquet(financials_path)

    def load_metadata(self, ticker: str) -> dict:
        """Load metadata for a stock."""
        metadata_path = self.dirs["metadata"] / f"{ticker}_metadata.json"

        if not metadata_path.exists():
            return {}

        try:
            with open(metadata_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.error(f"Failed to load metadata for {ticker}: {e}")
            return {}

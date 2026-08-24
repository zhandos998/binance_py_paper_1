"""Small read-only client for Binance Spot public market data."""

from __future__ import annotations

import re
import time
from typing import Any

import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


BINANCE_DATA_URL = "https://data-api.binance.vision"
MAX_PAGE_SIZE = 1_000
SUPPORTED_INTERVALS = {
    "1m",
    "3m",
    "5m",
    "15m",
    "30m",
    "1h",
    "2h",
    "4h",
    "6h",
    "8h",
    "12h",
    "1d",
    "3d",
    "1w",
}


class BinanceAPIError(RuntimeError):
    """Raised when Binance cannot return valid market data."""


class BinanceClient:
    """Fetch closed Spot candles without an API key.

    The client paginates backwards from the newest candles. It intentionally
    exposes only public, read-only endpoints.
    """

    def __init__(
        self,
        base_url: str = BINANCE_DATA_URL,
        timeout: float = 15.0,
        session: requests.Session | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = session or self._build_session()

    @staticmethod
    def _build_session() -> requests.Session:
        retry = Retry(
            total=3,
            connect=3,
            read=3,
            status=3,
            backoff_factor=0.6,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET"}),
            respect_retry_after_header=True,
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry)
        session = requests.Session()
        session.headers.update({"User-Agent": "binance-forecast-dashboard/1.0"})
        session.mount("https://", adapter)
        return session

    def _get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        url = f"{self.base_url}{path}"
        try:
            response = self.session.get(url, params=params, timeout=self.timeout)
        except requests.RequestException as exc:
            raise BinanceAPIError(f"Не удалось подключиться к Binance: {exc}") from exc

        if response.status_code in (418, 429):
            retry_after = response.headers.get("Retry-After")
            suffix = f" Повторите через {retry_after} сек." if retry_after else ""
            raise BinanceAPIError(
                f"Binance временно ограничил частоту запросов (HTTP {response.status_code}).{suffix}"
            )

        try:
            response.raise_for_status()
        except requests.HTTPError as exc:
            try:
                payload = response.json()
                details = payload.get("msg", str(payload)) if isinstance(payload, dict) else str(payload)
            except ValueError:
                details = response.text[:300]
            raise BinanceAPIError(
                f"Binance вернул HTTP {response.status_code}: {details}"
            ) from exc

        try:
            payload = response.json()
        except ValueError as exc:
            raise BinanceAPIError("Binance вернул ответ не в формате JSON.") from exc

        if isinstance(payload, dict) and "code" in payload and int(payload["code"]) < 0:
            raise BinanceAPIError(f"Ошибка Binance {payload['code']}: {payload.get('msg', '')}")
        return payload

    def get_server_time_ms(self) -> int:
        """Return Binance server time, falling back to the local UTC clock."""

        try:
            payload = self._get_json("/api/v3/time")
            return int(payload["serverTime"])
        except (BinanceAPIError, KeyError, TypeError, ValueError):
            return int(time.time() * 1_000)

    def get_klines(
        self,
        symbol: str,
        interval: str,
        limit: int = 800,
        only_closed: bool = True,
    ) -> pd.DataFrame:
        """Return the latest candles as a UTC-indexed DataFrame.

        ``limit`` may exceed Binance's per-request limit; pagination is handled
        automatically. One extra row is requested when the currently forming
        candle needs to be removed.
        """

        symbol = symbol.strip().upper()
        if not re.fullmatch(r"[A-Z0-9]{5,20}", symbol):
            raise ValueError("Некорректная торговая пара, например BTCUSDT.")
        if interval not in SUPPORTED_INTERVALS:
            raise ValueError(f"Интервал {interval!r} не поддерживается.")
        if not 2 <= int(limit) <= 10_000:
            raise ValueError("Количество свечей должно быть от 2 до 10 000.")

        requested = int(limit) + int(only_closed)
        rows: list[list[Any]] = []
        end_time: int | None = None

        while len(rows) < requested:
            page_size = min(MAX_PAGE_SIZE, requested - len(rows))
            params: dict[str, Any] = {
                "symbol": symbol,
                "interval": interval,
                "limit": page_size,
            }
            if end_time is not None:
                params["endTime"] = end_time

            page = self._get_json("/api/v3/klines", params=params)
            if not isinstance(page, list):
                raise BinanceAPIError("Binance вернул неожиданный формат свечей.")
            if not page:
                break
            if any(not isinstance(row, list) or len(row) < 12 for row in page):
                raise BinanceAPIError("В ответе Binance есть поврежденные строки свечей.")

            rows.extend(page)
            earliest_open = min(int(row[0]) for row in page)
            next_end_time = earliest_open - 1
            if end_time is not None and next_end_time >= end_time:
                break
            end_time = next_end_time
            if len(page) < page_size:
                break

        if not rows:
            raise BinanceAPIError(f"Для {symbol} Binance не вернул свечи.")

        frame = self._rows_to_frame(rows)
        if only_closed:
            server_time = pd.to_datetime(self.get_server_time_ms(), unit="ms", utc=True)
            frame = frame.loc[frame["close_time"] < server_time]

        frame = frame.tail(int(limit)).copy()
        if len(frame) < 2:
            raise BinanceAPIError(f"Для {symbol} недостаточно закрытых свечей.")
        return frame

    @staticmethod
    def _rows_to_frame(rows: list[list[Any]]) -> pd.DataFrame:
        columns = [
            "open_time",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "close_time",
            "quote_volume",
            "trades",
            "taker_buy_base_volume",
            "taker_buy_quote_volume",
            "ignore",
        ]
        frame = pd.DataFrame([row[:12] for row in rows], columns=columns)
        frame = frame.drop_duplicates(subset="open_time", keep="last")
        frame["open_time"] = pd.to_datetime(frame["open_time"], unit="ms", utc=True)
        frame["close_time"] = pd.to_datetime(frame["close_time"], unit="ms", utc=True)

        numeric = [
            "open",
            "high",
            "low",
            "close",
            "volume",
            "quote_volume",
            "taker_buy_base_volume",
            "taker_buy_quote_volume",
        ]
        frame[numeric] = frame[numeric].apply(pd.to_numeric, errors="raise").astype("float64")
        frame["trades"] = pd.to_numeric(frame["trades"], errors="raise").astype("int64")
        frame = frame.drop(columns="ignore").sort_values("open_time")
        return frame.set_index("open_time")

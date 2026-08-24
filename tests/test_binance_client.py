from typing import Any

import pandas as pd
import requests

from binance_client import BinanceAPIError, BinanceClient


class FakeResponse:
    def __init__(self, payload: Any, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code
        self.headers: dict[str, str] = {}
        self.text = str(payload)

    def json(self) -> Any:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class FakeSession:
    def __init__(self, klines: list[list[Any]], server_time: int = 150_000) -> None:
        self.klines = klines
        self.server_time = server_time
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    def get(self, url: str, params: dict[str, Any] | None, timeout: float) -> FakeResponse:
        del timeout
        self.calls.append((url, params))
        if url.endswith("/api/v3/time"):
            return FakeResponse({"serverTime": self.server_time})
        return FakeResponse(self.klines)


def kline(open_time: int, close: str) -> list[Any]:
    return [
        open_time,
        close,
        str(float(close) + 1),
        str(float(close) - 1),
        close,
        "12.5",
        open_time + 59_999,
        "1250",
        20,
        "6.0",
        "600",
        "0",
    ]


def test_client_removes_forming_candle_and_parses_numbers() -> None:
    session = FakeSession([kline(0, "100"), kline(60_000, "101"), kline(120_000, "102")])
    client = BinanceClient(session=session)

    frame = client.get_klines("btcusdt", "1m", limit=2)

    assert list(frame["close"]) == [100.0, 101.0]
    assert isinstance(frame.index, pd.DatetimeIndex)
    assert str(frame.index.tz) == "UTC"
    assert session.calls[0][1]["symbol"] == "BTCUSDT"
    assert session.calls[0][1]["limit"] == 3


def test_client_rejects_bad_symbol_before_network() -> None:
    session = FakeSession([])
    client = BinanceClient(session=session)

    try:
        client.get_klines("BTC/USDT", "1h", limit=10)
    except ValueError as exc:
        assert "Некорректная" in str(exc)
    else:
        raise AssertionError("ValueError was not raised")

    assert session.calls == []


def test_client_paginates_backwards_without_duplicates() -> None:
    all_rows = [kline(position * 60_000, str(100 + position)) for position in range(1_100)]

    class PagedSession:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def get(self, url: str, params: dict[str, Any] | None, timeout: float) -> FakeResponse:
            del url, timeout
            assert params is not None
            self.calls.append(params.copy())
            end_time = params.get("endTime")
            eligible = all_rows
            if end_time is not None:
                eligible = [row for row in eligible if row[0] <= end_time]
            return FakeResponse(eligible[-int(params["limit"]) :])

    session = PagedSession()
    frame = BinanceClient(session=session).get_klines(
        "BTCUSDT", "1m", limit=1_001, only_closed=False
    )

    assert len(frame) == 1_001
    assert frame.index.is_monotonic_increasing
    assert not frame.index.has_duplicates
    assert len(session.calls) == 2
    assert session.calls[0]["limit"] == 1_000
    assert session.calls[1]["limit"] == 1


def test_api_error_contains_binance_message() -> None:
    class ErrorSession:
        def get(self, url: str, params: dict[str, Any] | None, timeout: float) -> FakeResponse:
            del url, params, timeout
            return FakeResponse({"code": -1121, "msg": "Invalid symbol."}, status_code=400)

    client = BinanceClient(session=ErrorSession())
    try:
        client.get_klines("BADUSDT", "1h", limit=10)
    except BinanceAPIError as exc:
        assert "Invalid symbol" in str(exc)
    else:
        raise AssertionError("BinanceAPIError was not raised")

from decimal import Decimal
import hashlib
import hmac
from typing import Any
from urllib.parse import parse_qs

import pandas as pd
import pytest

import futures_client as module
from futures_client import FuturesAPIError, FuturesClient, SymbolRules
from trading_config import PRODUCTION_FUTURES_URL, TESTNET_FUTURES_URL


class FakeResponse:
    def __init__(self, payload: Any, status_code: int = 200) -> None:
        self.payload = payload
        self.status_code = status_code
        self.text = str(payload)

    def json(self) -> Any:
        return self.payload


def _kline(open_time: int, close: str) -> list[Any]:
    value = float(close)
    return [
        open_time,
        close,
        str(value + 1),
        str(value - 1),
        close,
        "12.5",
        open_time + 59_999,
        "1250",
        20,
        "6",
        "600",
        "0",
    ]


def test_symbol_rules_round_down_and_reject_small_notional() -> None:
    rules = SymbolRules(
        symbol="BTCUSDT",
        tick_size=Decimal("0.01"),
        step_size=Decimal("0.001"),
        min_quantity=Decimal("0.010"),
        max_quantity=Decimal("10"),
        min_notional=Decimal("5"),
    )

    assert rules.floor_quantity("0.1239", "100") == Decimal("0.123")
    assert rules.floor_quantity("0.049", "100") == Decimal("0")
    assert rules.floor_quantity("12", "100") == Decimal("10")
    assert rules.floor_price("123.456") == Decimal("123.45")


def test_klines_remove_forming_candle_and_parse_numbers() -> None:
    class Session:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, dict[str, Any]]] = []

        def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
            self.calls.append((method, url, kwargs))
            if url.endswith("/fapi/v1/time"):
                return FakeResponse({"serverTime": 120_000})
            return FakeResponse(
                [_kline(0, "100"), _kline(60_000, "101"), _kline(120_000, "102")]
            )

    session = Session()
    frame = FuturesClient(session=session).klines("btcusdt", "1m", limit=2)

    assert list(frame["close"]) == [100.0, 101.0]
    assert isinstance(frame.index, pd.DatetimeIndex)
    assert str(frame.index.tz) == "UTC"
    assert frame.index.is_monotonic_increasing
    assert not frame.index.has_duplicates

    kline_call = next(call for call in session.calls if call[1].endswith("/klines"))
    assert parse_qs(kline_call[2]["params"]) == {
        "symbol": ["BTCUSDT"],
        "interval": ["1m"],
        "limit": ["3"],
    }


def test_signed_request_uses_exact_hmac_and_encoded_values(monkeypatch) -> None:
    class Session:
        def __init__(self) -> None:
            self.kwargs: dict[str, Any] = {}

        def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
            self.kwargs = kwargs
            return FakeResponse({})

    monkeypatch.setattr(module.time, "time", lambda: 1.234)
    session = Session()
    client = FuturesClient(
        base_url=TESTNET_FUTURES_URL,
        api_key="key",
        api_secret="secret",
        session=session,
    )
    client._time_synced = True
    client._time_offset_ms = 10

    client._request(
        "POST",
        "/signed",
        {"symbol": "BTCUSDT", "quantity": Decimal("0.010"), "reduceOnly": False},
        signed=True,
    )

    unsigned, signature = session.kwargs["data"].rsplit("&signature=", 1)
    assert unsigned == (
        "symbol=BTCUSDT&quantity=0.010&reduceOnly=false"
        "&recvWindow=5000&timestamp=1244"
    )
    assert signature == hmac.new(b"secret", unsigned.encode(), hashlib.sha256).hexdigest()
    assert session.kwargs["headers"]["X-MBX-APIKEY"] == "key"


def test_order_guards_block_everything_except_explicit_demo() -> None:
    with pytest.raises(ValueError):
        FuturesClient(base_url=PRODUCTION_FUTURES_URL, allow_testnet_orders=True)

    class BombSession:
        def request(self, *args: Any, **kwargs: Any) -> FakeResponse:
            raise AssertionError("network must not be reached")

    client = FuturesClient(
        base_url=TESTNET_FUTURES_URL,
        api_key="key",
        api_secret="secret",
        allow_testnet_orders=False,
        session=BombSession(),
    )
    with pytest.raises(FuturesAPIError):
        client.new_market_order("BTCUSDT", "BUY", Decimal("0.01"), "test-order")


def test_unknown_503_is_reconciled_without_second_post() -> None:
    class ReconcilingClient(FuturesClient):
        def __init__(self) -> None:
            super().__init__(
                base_url=TESTNET_FUTURES_URL,
                api_key="key",
                api_secret="secret",
                allow_testnet_orders=True,
                session=object(),
            )
            self.calls: list[tuple[str, str]] = []

        def _request(self, method: str, path: str, params=None, **kwargs):
            self.calls.append((method, path))
            if method == "POST":
                raise FuturesAPIError(
                    "execution unknown", status_code=503, execution_unknown=True
                )
            return {"status": "FILLED", "origClientOrderId": "client-1"}

    client = ReconcilingClient()
    result = client.new_market_order("BTCUSDT", "BUY", Decimal("0.01"), "client-1")

    assert result["status"] == "FILLED"
    assert client.calls == [("POST", "/fapi/v1/order"), ("GET", "/fapi/v1/order")]


def test_protective_algo_order_uses_close_all_without_quantity(monkeypatch) -> None:
    class Session:
        def __init__(self) -> None:
            self.kwargs: dict[str, Any] = {}

        def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
            self.kwargs = kwargs
            return FakeResponse({"algoId": 123, "algoStatus": "NEW"})

    monkeypatch.setattr(module.time, "time", lambda: 2.0)
    session = Session()
    client = FuturesClient(
        base_url=TESTNET_FUTURES_URL,
        api_key="key",
        api_secret="secret",
        allow_testnet_orders=True,
        session=session,
    )
    client._time_synced = True
    response = client.new_protective_algo_order(
        "BTCUSDT", "SELL", "STOP_MARKET", Decimal("60000.1"), "protect-sl"
    )

    unsigned = session.kwargs["data"].split("&signature=", 1)[0]
    params = parse_qs(unsigned)
    assert response["algoStatus"] == "NEW"
    assert params["algoType"] == ["CONDITIONAL"]
    assert params["type"] == ["STOP_MARKET"]
    assert params["triggerPrice"] == ["60000.1"]
    assert params["closePosition"] == ["true"]
    assert params["workingType"] == ["MARK_PRICE"]
    assert "quantity" not in params
    assert "reduceOnly" not in params

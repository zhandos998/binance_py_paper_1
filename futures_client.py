"""Minimal Binance USDⓈ-M Futures REST client with a testnet-only order guard."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN
import hashlib
import hmac
import time
from typing import Any
from urllib.parse import urlencode

import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from trading_config import PRODUCTION_FUTURES_URL, TESTNET_FUTURES_URL


class FuturesAPIError(RuntimeError):
    """Binance REST failure with enough context for safe order reconciliation."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: int | None = None,
        execution_unknown: bool = False,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.execution_unknown = execution_unknown
        self.retryable = retryable


@dataclass(frozen=True)
class SymbolRules:
    symbol: str
    tick_size: Decimal
    step_size: Decimal
    min_quantity: Decimal
    max_quantity: Decimal
    min_notional: Decimal

    def floor_quantity(
        self,
        quantity: float | Decimal,
        reference_price: float | Decimal,
        *,
        enforce_min_notional: bool = True,
    ) -> Decimal:
        value = Decimal(str(quantity))
        if self.step_size > 0:
            value = (value / self.step_size).to_integral_value(rounding=ROUND_DOWN) * self.step_size
        value = min(value, self.max_quantity)
        if value < self.min_quantity:
            return Decimal("0")
        if enforce_min_notional and value * Decimal(str(reference_price)) < self.min_notional:
            return Decimal("0")
        return value.normalize()

    def floor_price(self, price: float | Decimal) -> Decimal:
        value = Decimal(str(price))
        if self.tick_size > 0:
            value = (value / self.tick_size).to_integral_value(rounding=ROUND_DOWN) * self.tick_size
        return value.normalize()


class FuturesClient:
    """Public market-data client and optional signed Demo/Testnet client.

    ``new_order`` is physically blocked unless the exact official Demo REST URL
    is used and ``allow_testnet_orders`` was explicitly enabled.
    """

    def __init__(
        self,
        base_url: str = PRODUCTION_FUTURES_URL,
        api_key: str = "",
        api_secret: str = "",
        *,
        allow_testnet_orders: bool = False,
        timeout: float = 15.0,
        session: requests.Session | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.api_secret = api_secret
        self.allow_testnet_orders = allow_testnet_orders
        self.timeout = timeout
        self.session = session or self._build_session()
        self._time_offset_ms = 0
        self._time_synced = False
        self._time_synced_at = 0.0
        self._rules_cache: dict[str, SymbolRules] = {}

        if allow_testnet_orders and self.base_url != TESTNET_FUTURES_URL:
            raise ValueError("Отправка ордеров разрешена только на официальном Binance Demo endpoint.")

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
        session = requests.Session()
        adapter = HTTPAdapter(max_retries=retry)
        session.mount("https://", adapter)
        session.headers.update({"User-Agent": "binance-futures-research-bot/1.0"})
        return session

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        signed: bool = False,
        order_operation: bool = False,
        _timestamp_retry: bool = True,
    ) -> Any:
        method = method.upper()
        payload = {key: self._encode_value(value) for key, value in (params or {}).items() if value is not None}
        headers: dict[str, str] = {}

        if signed:
            if not self.api_key or not self.api_secret:
                raise FuturesAPIError("Для signed-запроса нужны Demo/Testnet API key и secret.")
            if not self._time_synced or (
                self._time_synced_at > 0
                and time.monotonic() - self._time_synced_at >= 300
            ):
                self.sync_time()
            payload.setdefault("recvWindow", 5_000)
            payload["timestamp"] = int(time.time() * 1_000) + self._time_offset_ms
            query = urlencode(payload)
            signature = hmac.new(
                self.api_secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256
            ).hexdigest()
            encoded = f"{query}&signature={signature}"
            headers["X-MBX-APIKEY"] = self.api_key
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            encoded = urlencode(payload)

        url = f"{self.base_url}{path}"
        request_kwargs: dict[str, Any] = {
            "headers": headers,
            "timeout": self.timeout,
        }
        if method in {"POST", "PUT"}:
            request_kwargs["data"] = encoded
        else:
            request_kwargs["params"] = encoded

        try:
            response = self.session.request(method, url, **request_kwargs)
        except requests.RequestException as exc:
            raise FuturesAPIError(
                f"Не удалось подключиться к Binance Futures: {exc}",
                execution_unknown=order_operation,
                retryable=not order_operation,
            ) from exc

        try:
            body = response.json()
        except ValueError:
            body = None

        body_code = body.get("code") if isinstance(body, dict) else None
        try:
            numeric_code = int(body_code) if body_code is not None else None
        except (TypeError, ValueError):
            numeric_code = None
        if signed and numeric_code == -1021 and _timestamp_retry:
            # Binance rejects an invalid timestamp before forwarding the request
            # to the matching engine, so one freshly signed retry is unambiguous.
            self._time_synced = False
            self.sync_time()
            return self._request(
                method,
                path,
                params,
                signed=signed,
                order_operation=order_operation,
                _timestamp_retry=False,
            )

        if response.status_code >= 400:
            code = body_code
            message = body.get("msg") if isinstance(body, dict) else response.text[:300]
            unknown = bool(
                order_operation
                and response.status_code == 503
                and "unknown" in str(message).lower()
            )
            raise FuturesAPIError(
                f"Binance Futures HTTP {response.status_code}: {message}",
                status_code=response.status_code,
                code=int(code) if code is not None else None,
                execution_unknown=unknown,
                retryable=(
                    not order_operation
                    and (
                        numeric_code == -1021
                        or response.status_code in {429, 500, 502, 503, 504}
                    )
                ),
            )
        if isinstance(body, dict) and int(body.get("code", 0)) < 0:
            raise FuturesAPIError(
                f"Ошибка Binance Futures {body['code']}: {body.get('msg', '')}",
                status_code=response.status_code,
                code=int(body["code"]),
            )
        return body

    @staticmethod
    def _encode_value(value: Any) -> str | int | float:
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, Decimal):
            return format(value, "f")
        return value

    def server_time_ms(self) -> int:
        payload = self._request("GET", "/fapi/v1/time")
        return int(payload["serverTime"])

    def sync_time(self) -> int:
        before = int(time.time() * 1_000)
        server = self.server_time_ms()
        after = int(time.time() * 1_000)
        self._time_offset_ms = server - ((before + after) // 2)
        self._time_synced = True
        self._time_synced_at = time.monotonic()
        return self._time_offset_ms

    def exchange_info(self) -> dict[str, Any]:
        payload = self._request("GET", "/fapi/v1/exchangeInfo")
        if not isinstance(payload, dict) or "symbols" not in payload:
            raise FuturesAPIError("Binance Futures вернул некорректный exchangeInfo.")
        return payload

    def ticker_24h(self) -> list[dict[str, Any]]:
        payload = self._request("GET", "/fapi/v1/ticker/24hr")
        if not isinstance(payload, list):
            raise FuturesAPIError("Binance Futures вернул некорректную статистику 24h.")
        return payload

    def book_tickers(self) -> list[dict[str, Any]]:
        payload = self._request("GET", "/fapi/v1/ticker/bookTicker")
        if not isinstance(payload, list):
            raise FuturesAPIError("Binance Futures вернул некорректный book ticker.")
        return payload

    def klines(
        self,
        symbol: str,
        interval: str,
        limit: int = 300,
        *,
        only_closed: bool = True,
    ) -> pd.DataFrame:
        symbol = symbol.strip().upper()
        if not 2 <= int(limit) <= 1_000:
            raise ValueError("Для Futures klines limit должен быть от 2 до 1000.")
        requested = int(limit) + int(only_closed)
        payload = self._request(
            "GET",
            "/fapi/v1/klines",
            {"symbol": symbol, "interval": interval, "limit": requested},
        )
        if not isinstance(payload, list) or not payload:
            raise FuturesAPIError(f"Для {symbol} нет Futures-свечей.")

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
        frame = pd.DataFrame([row[:12] for row in payload], columns=columns)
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
        frame = frame.drop(columns="ignore").drop_duplicates("open_time").sort_values("open_time")
        if only_closed:
            server_time = pd.to_datetime(self.server_time_ms(), unit="ms", utc=True)
            frame = frame.loc[frame["close_time"] < server_time]
        frame = frame.tail(int(limit)).set_index("open_time")
        if len(frame) < 2:
            raise FuturesAPIError(f"Для {symbol} недостаточно закрытых Futures-свечей.")
        return frame

    def symbol_rules(self, symbol: str, *, refresh: bool = False) -> SymbolRules:
        symbol = symbol.upper()
        if symbol in self._rules_cache and not refresh:
            return self._rules_cache[symbol]
        info = self.exchange_info()
        item = next((row for row in info["symbols"] if row["symbol"] == symbol), None)
        if item is None:
            raise FuturesAPIError(f"Символ {symbol} отсутствует в exchangeInfo.")
        filters = {entry["filterType"]: entry for entry in item.get("filters", [])}
        lot = filters.get("MARKET_LOT_SIZE") or filters.get("LOT_SIZE") or {}
        price_filter = filters.get("PRICE_FILTER", {})
        notional_filter = filters.get("MIN_NOTIONAL", {})
        rules = SymbolRules(
            symbol=symbol,
            tick_size=Decimal(str(price_filter.get("tickSize", "0"))),
            step_size=Decimal(str(lot.get("stepSize", "0"))),
            min_quantity=Decimal(str(lot.get("minQty", "0"))),
            max_quantity=Decimal(str(lot.get("maxQty", "999999999"))),
            min_notional=Decimal(str(notional_filter.get("notional", "5"))),
        )
        self._rules_cache[symbol] = rules
        return rules

    def account_balances(self) -> list[dict[str, Any]]:
        payload = self._request("GET", "/fapi/v3/balance", signed=True)
        if not isinstance(payload, list):
            raise FuturesAPIError("Некорректный ответ Futures balance.")
        return payload

    def account_info(self) -> dict[str, Any]:
        payload = self._request("GET", "/fapi/v3/account", signed=True)
        if not isinstance(payload, dict):
            raise FuturesAPIError("Некорректный ответ Futures account.")
        return payload

    def usdt_balance(self) -> dict[str, Any]:
        balances = self.account_balances()
        result = next((row for row in balances if row.get("asset") == "USDT"), None)
        if result is None:
            raise FuturesAPIError("В Demo/Testnet аккаунте не найден USDT balance.")
        return result

    def positions(self, symbol: str | None = None) -> list[dict[str, Any]]:
        params = {"symbol": symbol.upper()} if symbol else None
        payload = self._request("GET", "/fapi/v3/positionRisk", params, signed=True)
        if not isinstance(payload, list):
            raise FuturesAPIError("Некорректный ответ positionRisk.")
        return payload

    def open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        """Return currently open standard Futures orders."""

        params = {"symbol": symbol.upper()} if symbol else None
        payload = self._request("GET", "/fapi/v1/openOrders", params, signed=True)
        if not isinstance(payload, list):
            raise FuturesAPIError("Некорректный ответ openOrders.")
        return payload

    def open_algo_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        """Return currently open conditional Algo orders."""

        params = {"symbol": symbol.upper()} if symbol else None
        payload = self._request("GET", "/fapi/v1/openAlgoOrders", params, signed=True)
        if not isinstance(payload, list):
            raise FuturesAPIError("Некорректный ответ openAlgoOrders.")
        return payload

    def position_mode(self) -> bool:
        """Return True when Hedge Mode is enabled."""

        payload = self._request("GET", "/fapi/v1/positionSide/dual", signed=True)
        return bool(payload.get("dualSidePosition"))

    def multi_assets_mode(self) -> bool:
        payload = self._request("GET", "/fapi/v1/multiAssetsMargin", signed=True)
        return bool(payload.get("multiAssetsMargin"))

    def query_order(self, symbol: str, client_order_id: str) -> dict[str, Any]:
        payload = self._request(
            "GET",
            "/fapi/v1/order",
            {"symbol": symbol.upper(), "origClientOrderId": client_order_id},
            signed=True,
        )
        if not isinstance(payload, dict):
            raise FuturesAPIError("Некорректный ответ query order.")
        return payload

    def query_algo_order(self, client_algo_id: str) -> dict[str, Any]:
        payload = self._request(
            "GET",
            "/fapi/v1/algoOrder",
            {"clientAlgoId": client_algo_id},
            signed=True,
        )
        if not isinstance(payload, dict):
            raise FuturesAPIError("Некорректный ответ query algo order.")
        return payload

    def cancel_algo_order(self, client_algo_id: str) -> dict[str, Any]:
        self._require_order_access()
        payload = self._request(
            "DELETE",
            "/fapi/v1/algoOrder",
            {"clientAlgoId": client_algo_id},
            signed=True,
            order_operation=True,
        )
        if not isinstance(payload, dict):
            raise FuturesAPIError("Некорректный ответ cancel algo order.")
        return payload

    def new_protective_algo_order(
        self,
        symbol: str,
        side: str,
        order_type: str,
        trigger_price: Decimal,
        client_algo_id: str,
    ) -> dict[str, Any]:
        """Create a Demo close-all STOP_MARKET or TAKE_PROFIT_MARKET order."""

        self._require_order_access()
        order_type = order_type.upper()
        if order_type not in {"STOP_MARKET", "TAKE_PROFIT_MARKET"}:
            raise ValueError("Защитный Algo-ордер может быть только STOP_MARKET или TAKE_PROFIT_MARKET.")
        params = {
            "algoType": "CONDITIONAL",
            "symbol": symbol.upper(),
            "side": side.upper(),
            "positionSide": "BOTH",
            "type": order_type,
            "triggerPrice": trigger_price,
            "closePosition": True,
            "workingType": "MARK_PRICE",
            "priceProtect": False,
            "clientAlgoId": client_algo_id,
            "newOrderRespType": "ACK",
        }
        try:
            payload = self._request(
                "POST",
                "/fapi/v1/algoOrder",
                params,
                signed=True,
                order_operation=True,
            )
        except FuturesAPIError as exc:
            if not exc.execution_unknown:
                raise
            for delay in (0.0, 0.25, 0.75, 1.5):
                if delay:
                    time.sleep(delay)
                try:
                    return self.query_algo_order(client_algo_id)
                except FuturesAPIError:
                    continue
            raise exc
        if not isinstance(payload, dict):
            raise FuturesAPIError("Binance Demo вернул некорректный Algo order response.")
        return payload

    def test_market_order(
        self,
        symbol: str,
        side: str,
        quantity: Decimal,
        *,
        reduce_only: bool = False,
    ) -> dict[str, Any]:
        self._require_demo_credentials()
        last_error: FuturesAPIError | None = None
        for delay in (0.0, 0.5, 1.5):
            if delay:
                time.sleep(delay)
            try:
                payload = self._request(
                    "POST",
                    "/fapi/v1/order/test",
                    {
                        "symbol": symbol.upper(),
                        "side": side.upper(),
                        "type": "MARKET",
                        "quantity": quantity,
                        "reduceOnly": reduce_only,
                    },
                    signed=True,
                    # The official test endpoint never reaches the matching engine.
                    order_operation=False,
                )
                return payload if isinstance(payload, dict) else {}
            except FuturesAPIError as exc:
                last_error = exc
                if not exc.retryable:
                    raise
        assert last_error is not None
        raise last_error

    def verify_trade_permission(self, symbol: str = "BTCUSDT") -> dict[str, Any]:
        """Validate Demo TRADE permission without submitting an order."""

        symbol = symbol.upper()
        rules = self.symbol_rules(symbol)
        ticker = next(
            (row for row in self.ticker_24h() if row.get("symbol") == symbol),
            None,
        )
        if ticker is None:
            raise FuturesAPIError(f"Нет ticker для проверки разрешения {symbol}.")
        reference_price = Decimal(str(ticker.get("lastPrice", "0")))
        if reference_price <= 0:
            raise FuturesAPIError(f"Некорректная цена {symbol} для проверки разрешения.")

        target_notional = max(rules.min_notional * Decimal("2"), Decimal("20"))
        raw_quantity = max(target_notional / reference_price, rules.min_quantity)
        quantity = rules.floor_quantity(raw_quantity, reference_price)
        if quantity <= 0:
            raise FuturesAPIError(
                f"Не удалось подобрать тестовое количество {symbol} по биржевым фильтрам."
            )
        return self.test_market_order(symbol, "BUY", quantity)

    def change_leverage(self, symbol: str, leverage: int) -> dict[str, Any]:
        self._require_order_access()
        return self._request(
            "POST",
            "/fapi/v1/leverage",
            {"symbol": symbol.upper(), "leverage": int(leverage)},
            signed=True,
        )

    def change_margin_type(self, symbol: str, margin_type: str = "ISOLATED") -> dict[str, Any]:
        self._require_order_access()
        return self._request(
            "POST",
            "/fapi/v1/marginType",
            {"symbol": symbol.upper(), "marginType": margin_type.upper()},
            signed=True,
        )

    def new_market_order(
        self,
        symbol: str,
        side: str,
        quantity: Decimal,
        client_order_id: str,
        *,
        reduce_only: bool = False,
    ) -> dict[str, Any]:
        self._require_order_access()
        params = {
            "symbol": symbol.upper(),
            "side": side.upper(),
            "type": "MARKET",
            "quantity": quantity,
            "newClientOrderId": client_order_id,
            "newOrderRespType": "RESULT",
            "reduceOnly": reduce_only,
        }
        try:
            payload = self._request(
                "POST", "/fapi/v1/order", params, signed=True, order_operation=True
            )
        except FuturesAPIError as exc:
            if not exc.execution_unknown:
                raise
            # Never resend an order whose 503 response has unknown execution state.
            for delay in (0.0, 0.25, 0.75, 1.5):
                if delay:
                    time.sleep(delay)
                try:
                    return self.query_order(symbol, client_order_id)
                except FuturesAPIError:
                    continue
            raise exc
        if not isinstance(payload, dict):
            raise FuturesAPIError("Binance Demo вернул некорректный order response.")
        return payload

    def _require_demo_credentials(self) -> None:
        if self.base_url != TESTNET_FUTURES_URL:
            raise FuturesAPIError("Signed trading methods доступны только на Binance Demo/Testnet.")
        if not self.api_key or not self.api_secret:
            raise FuturesAPIError("Не заданы Demo/Testnet API key и secret.")

    def _require_order_access(self) -> None:
        self._require_demo_credentials()
        if not self.allow_testnet_orders:
            raise FuturesAPIError("Отправка тестовых ордеров выключена конфигурацией.")

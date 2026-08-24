from decimal import Decimal

import pytest

from futures_client import SymbolRules
from paper_broker import BrokerEvent
from testnet_executor import TestnetExecutor as DemoExecutor
from trading_config import TradingConfig
from trading_database import TradingDatabase


class StubStrategy:
    strategy_id = "stub"
    name = "Stub"
    version = "1.0"
    minimum_bars = 1


class FakeDemoClient:
    def __init__(self) -> None:
        self.amount = Decimal("0")
        self.market_orders: list[dict] = []
        self.algo_orders: list[dict] = []
        self.standard_open_orders: list[dict] = []
        self.external_algo_orders: list[dict] = []

    def sync_time(self):
        return 0

    def account_info(self):
        return {
            "canTrade": False,
            "totalWalletBalance": "5000",
            "totalUnrealizedProfit": "0",
            "totalMarginBalance": "5000",
            "availableBalance": "5000",
        }

    def position_mode(self):
        return False

    def multi_assets_mode(self):
        return False

    def usdt_balance(self):
        return {"asset": "USDT", "balance": "5000", "availableBalance": "5000"}

    def positions(self, symbol=None):
        if self.amount == 0:
            return []
        return [
            {
                "symbol": symbol or "BTCUSDT",
                "positionAmt": str(self.amount),
                "markPrice": "100",
                "entryPrice": "100",
            }
        ]

    def open_orders(self, symbol=None):
        del symbol
        return self.standard_open_orders

    def open_algo_orders(self, symbol=None):
        del symbol
        return self.external_algo_orders

    def symbol_rules(self, symbol):
        return SymbolRules(
            symbol=symbol,
            tick_size=Decimal("0.1"),
            step_size=Decimal("0.001"),
            min_quantity=Decimal("0.001"),
            max_quantity=Decimal("100"),
            min_notional=Decimal("5"),
        )

    def change_margin_type(self, symbol, margin_type):
        return {"code": 200}

    def change_leverage(self, symbol, leverage):
        return {"leverage": leverage}

    def test_market_order(self, symbol, side, quantity, *, reduce_only=False):
        return {}

    def verify_trade_permission(self, symbol="BTCUSDT"):
        return {}

    def new_market_order(
        self, symbol, side, quantity, client_order_id, *, reduce_only=False
    ):
        self.market_orders.append(
            {"symbol": symbol, "side": side, "quantity": quantity, "reduce_only": reduce_only}
        )
        self.amount = Decimal("0") if reduce_only else quantity * (1 if side == "BUY" else -1)
        return {"orderId": len(self.market_orders), "status": "FILLED"}

    def new_protective_algo_order(
        self, symbol, side, order_type, trigger_price, client_algo_id
    ):
        self.algo_orders.append(
            {"type": order_type, "side": side, "trigger": trigger_price, "id": client_algo_id}
        )
        response = {
            "algoId": len(self.algo_orders),
            "algoStatus": "NEW",
            "clientAlgoId": client_algo_id,
            "symbol": symbol,
            "side": side,
            "orderType": order_type,
            "triggerPrice": str(trigger_price),
            "positionSide": "BOTH",
            "workingType": "MARK_PRICE",
            "closePosition": True,
        }
        self.external_algo_orders.append(response)
        return response

    def query_order(self, symbol, client_order_id):
        return {"orderId": 1, "status": "FILLED"}

    def query_algo_order(self, client_algo_id):
        return next(
            row for row in self.external_algo_orders if row["clientAlgoId"] == client_algo_id
        )

    def cancel_algo_order(self, client_algo_id):
        self.external_algo_orders = [
            row for row in self.external_algo_orders if row["clientAlgoId"] != client_algo_id
        ]
        return {"code": "200", "msg": "success"}


def _config() -> TradingConfig:
    return TradingConfig(
        mode="testnet",
        api_key="key",
        api_secret="secret",
        enable_testnet_orders=True,
        testnet_confirmation="I_UNDERSTAND_TESTNET_ONLY",
        execution_strategy="stub",
    )


def _seed_open_demo_state(
    database: TradingDatabase,
    client: FakeDemoClient,
    *,
    quantity: str = "0.100",
) -> None:
    database.open_position(
        strategy_id="stub",
        symbol="BTCUSDT",
        signal_id=None,  # type: ignore[arg-type]
        side="LONG",
        quantity=0.1,
        leverage=2,
        entry_price=100,
        entry_fee=0.004,
        margin=5,
        stop_price=98,
        take_profit_price=104,
        opened_at="2026-01-01T00:00:00+00:00",
        opened_bar_time="2026-01-01T00:00:00+00:00",
    )
    database.record_testnet_order(
        strategy_id="stub",
        symbol="BTCUSDT",
        client_order_id="entry-1",
        action="OPEN",
        side="BUY",
        quantity="0.100",
        reduce_only=False,
        response={"orderId": 1, "status": "FILLED", "executedQty": "0.100"},
    )
    for protection_type, trigger, suffix in (
        ("STOP_MARKET", "98.0", "sl"),
        ("TAKE_PROFIT_MARKET", "104.0", "tp"),
    ):
        response = {
            "algoId": len(client.external_algo_orders) + 1,
            "algoStatus": "NEW",
            "clientAlgoId": f"protect-{suffix}",
            "symbol": "BTCUSDT",
            "side": "SELL",
            "orderType": protection_type,
            "triggerPrice": trigger,
            "positionSide": "BOTH",
            "workingType": "MARK_PRICE",
            "closePosition": True,
        }
        client.external_algo_orders.append(response)
        database.record_testnet_algo_order(
            strategy_id="stub",
            symbol="BTCUSDT",
            client_algo_id=f"protect-{suffix}",
            protection_type=protection_type,
            side="SELL",
            trigger_price=trigger,
            response=response,
        )
    client.amount = Decimal(quantity)


def test_demo_open_is_immediately_protected_by_exchange_algo_orders() -> None:
    database = TradingDatabase(":memory:")
    database.ensure_strategies([StubStrategy()], 5_000)
    config = _config()
    client = FakeDemoClient()
    executor = DemoExecutor(client, database, config)
    executor.preflight()
    event = BrokerEvent(
        kind="OPEN",
        strategy_id="stub",
        symbol="BTCUSDT",
        side="LONG",
        exchange_side="BUY",
        quantity=0.1,
        price=100,
        reason="test",
        trade_id=1,
        stop_price=98.04,
        take_profit_price=104.09,
    )

    executor.handle(event)

    assert len(client.market_orders) == 1
    assert {row["type"] for row in client.algo_orders} == {
        "STOP_MARKET",
        "TAKE_PROFIT_MARKET",
    }
    assert all(row["side"] == "SELL" for row in client.algo_orders)
    records = database.testnet_algo_orders("BTCUSDT", active_only=True)
    assert {row["protection_type"] for row in records} == {
        "STOP_MARKET",
        "TAKE_PROFIT_MARKET",
    }


def test_preflight_rejects_unknown_standard_order() -> None:
    database = TradingDatabase(":memory:")
    database.ensure_strategies([StubStrategy()], 5_000)
    config = _config()
    client = FakeDemoClient()
    client.standard_open_orders = [{"symbol": "BTCUSDT", "status": "NEW"}]

    with pytest.raises(Exception, match="открытые обычные ордера"):
        DemoExecutor(client, database, config).preflight()


def test_preflight_rejects_unknown_algo_order() -> None:
    database = TradingDatabase(":memory:")
    database.ensure_strategies([StubStrategy()], 5_000)
    config = _config()
    client = FakeDemoClient()
    client.external_algo_orders = [{"symbol": "BTCUSDT", "clientAlgoId": "foreign"}]

    with pytest.raises(Exception, match="не совпадает с локальной базой"):
        DemoExecutor(client, database, config).preflight()


def test_preflight_rejects_same_side_quantity_mismatch() -> None:
    database = TradingDatabase(":memory:")
    database.ensure_strategies([StubStrategy()], 5_000)
    client = FakeDemoClient()
    _seed_open_demo_state(database, client, quantity="0.200")

    with pytest.raises(Exception, match="Количество Demo-позиции"):
        DemoExecutor(client, database, _config()).preflight()


def test_preflight_rejects_wrong_exchange_protection_semantics() -> None:
    database = TradingDatabase(":memory:")
    database.ensure_strategies([StubStrategy()], 5_000)
    client = FakeDemoClient()
    _seed_open_demo_state(database, client)
    client.external_algo_orders[0]["closePosition"] = False

    with pytest.raises(Exception, match="неожиданные биржевые параметры"):
        DemoExecutor(client, database, _config()).preflight()

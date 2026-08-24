from decimal import Decimal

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

    def sync_time(self):
        return 0

    def account_info(self):
        return {
            "canTrade": True,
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
        return {"algoId": len(self.algo_orders), "algoStatus": "NEW"}

    def query_order(self, symbol, client_order_id):
        return {"orderId": 1, "status": "FILLED"}

    def query_algo_order(self, client_algo_id):
        return {"algoId": 1, "algoStatus": "NEW"}

    def cancel_algo_order(self, client_algo_id):
        return {"code": "200", "msg": "success"}


def test_demo_open_is_immediately_protected_by_exchange_algo_orders() -> None:
    database = TradingDatabase(":memory:")
    database.ensure_strategies([StubStrategy()], 5_000)
    config = TradingConfig(
        mode="testnet",
        api_key="key",
        api_secret="secret",
        enable_testnet_orders=True,
        testnet_confirmation="I_UNDERSTAND_TESTNET_ONLY",
        execution_strategy="stub",
    )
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

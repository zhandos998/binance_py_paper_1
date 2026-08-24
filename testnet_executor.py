"""Optional mirror of one paper strategy to Binance Demo/Testnet market orders."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
import time
import uuid

from futures_client import FuturesAPIError, FuturesClient
from paper_broker import BrokerEvent
from trading_config import TradingConfig
from trading_database import TradingDatabase


class TestnetExecutor:
    """Mirror exactly one strategy; production hosts are rejected by the client."""

    def __init__(
        self,
        client: FuturesClient,
        database: TradingDatabase,
        config: TradingConfig,
    ) -> None:
        if not config.testnet_execution_active:
            raise ValueError("TestnetExecutor нельзя создать при выключенных тестовых ордерах.")
        self.client = client
        self.database = database
        self.config = config
        self._preflight_complete = False
        self._configured_symbols: set[str] = set()

    def preflight(self) -> dict[str, object]:
        if self._preflight_complete:
            balance = self.client.usdt_balance()
            return {
                "asset": balance.get("asset"),
                "balance": float(balance.get("balance", 0)),
                "available_balance": float(balance.get("availableBalance", 0)),
            }
        self.client.sync_time()
        account = self.client.account_info()
        if self.client.position_mode():
            raise FuturesAPIError(
                "Demo/Testnet аккаунт находится в Hedge Mode. Переключите его в One-way вручную; "
                "программа не меняет глобальный режим автоматически."
            )
        if self.client.multi_assets_mode():
            raise FuturesAPIError(
                "Demo/Testnet аккаунт находится в Multi-Assets Mode. "
                "Для этого проекта нужен Single-Asset Mode."
            )
        self.client.verify_trade_permission()
        if not bool(account.get("canTrade")):
            self.database.event(
                "WARNING",
                "DEMO_ACCOUNT_FLAG",
                "Binance Demo вернул canTrade=false, но /order/test подтвердил TRADE-разрешение.",
            )
        balance = self.client.usdt_balance()
        self._reconcile_pending_market_orders()
        self._reconcile_algo_orders()
        self._reconcile_triggered_demo_closures()
        self._assert_position_alignment()
        self._assert_exchange_order_alignment()
        self._preflight_complete = True
        return {
            "asset": balance.get("asset"),
            "balance": float(balance.get("balance", 0)),
            "available_balance": float(balance.get("availableBalance", 0)),
        }

    def handle(self, event: BrokerEvent) -> dict[str, object] | None:
        if event.strategy_id != self.config.execution_strategy:
            return None
        if not self._preflight_complete:
            self.preflight()

        rules = self.client.symbol_rules(event.symbol)
        if event.kind == "OPEN":
            if self.database.testnet_algo_orders(event.symbol, active_only=True):
                self._cancel_protection(event.symbol)
            if self.database.testnet_algo_orders(event.symbol, active_only=True):
                raise FuturesAPIError(
                    f"Перед новым входом {event.symbol} остались активные protective Algo-ордера."
                )
            positions = self.client.positions(event.symbol)
            if any(abs(float(row.get("positionAmt", 0))) > 0 for row in positions):
                raise FuturesAPIError(
                    f"На Demo уже есть позиция {event.symbol}; новый зеркальный вход заблокирован."
                )
            self._configure_symbol(event.symbol)
            quantity = rules.floor_quantity(event.quantity, event.price)
            reduce_only = False
        elif event.kind == "CLOSE":
            positions = self.client.positions(event.symbol)
            active = next(
                (row for row in positions if abs(float(row.get("positionAmt", 0))) > 0),
                None,
            )
            if active is None:
                self.database.event(
                    "WARNING",
                    "TESTNET_RECONCILE",
                    "Paper закрыл позицию, но открытой Demo-позиции уже нет",
                    strategy_id=event.strategy_id,
                    symbol=event.symbol,
                )
                return None
            actual_side = "SELL" if float(active["positionAmt"]) > 0 else "BUY"
            if actual_side != event.exchange_side:
                raise FuturesAPIError(
                    f"Направление Demo-позиции {event.symbol} не совпало с paper-ledger; "
                    "автоматическое закрытие заблокировано для ручной сверки."
                )
            quantity = rules.floor_quantity(
                abs(Decimal(str(active["positionAmt"]))),
                event.price,
                enforce_min_notional=False,
            )
            reduce_only = True
        else:
            return None

        if quantity <= 0:
            raise FuturesAPIError(f"Количество {event.symbol} не прошло биржевые фильтры.")
        client_order_id = self._client_order_id(event)
        pending_response = {"status": "PENDING", "source": "local intent"}
        self.database.record_testnet_order(
            strategy_id=event.strategy_id,
            symbol=event.symbol,
            client_order_id=client_order_id,
            action=event.kind,
            side=event.exchange_side,
            quantity=format(quantity, "f"),
            reduce_only=reduce_only,
            response=pending_response,
        )

        try:
            self.client.test_market_order(
                event.symbol,
                event.exchange_side,
                quantity,
                reduce_only=reduce_only,
            )
        except Exception as exc:
            self.database.update_testnet_order_response(
                client_order_id,
                {"status": "TEST_REJECTED", "error": str(exc)},
            )
            raise
        try:
            response = self.client.new_market_order(
                event.symbol,
                event.exchange_side,
                quantity,
                client_order_id,
                reduce_only=reduce_only,
            )
        except FuturesAPIError as exc:
            if not exc.execution_unknown:
                self.database.update_testnet_order_response(
                    client_order_id,
                    {"status": "REJECTED", "error": str(exc)},
                )
            raise
        self.database.record_testnet_order(
            strategy_id=event.strategy_id,
            symbol=event.symbol,
            client_order_id=client_order_id,
            action=event.kind,
            side=event.exchange_side,
            quantity=format(quantity, "f"),
            reduce_only=reduce_only,
            response=response,
        )
        self.database.event(
            "INFO",
            "TESTNET_ORDER",
            f"Demo {event.kind} order: {response.get('status', 'UNKNOWN')}",
            strategy_id=event.strategy_id,
            symbol=event.symbol,
            details={"client_order_id": client_order_id, "order_id": response.get("orderId")},
        )
        if event.kind == "OPEN":
            try:
                self._create_protection(event, client_order_id)
            except Exception:
                self._emergency_flatten(event.symbol)
                self._cancel_protection(event.symbol)
                raise
        else:
            self._cancel_protection(event.symbol)
        return response

    def account_snapshot(self) -> dict[str, float]:
        if not self._preflight_complete:
            self.preflight()
        account = self.client.account_info()
        self._reconcile_algo_orders()
        self._reconcile_triggered_demo_closures()
        self._assert_position_alignment()
        self._assert_exchange_order_alignment()
        values = {
            "wallet_balance": float(account.get("totalWalletBalance", 0)),
            "unrealized_pnl": float(account.get("totalUnrealizedProfit", 0)),
            "margin_balance": float(account.get("totalMarginBalance", 0)),
            "available_balance": float(account.get("availableBalance", 0)),
        }
        self.database.record_account_snapshot(**values)
        return values

    def _reconcile_pending_market_orders(self) -> None:
        unresolved: list[str] = []
        for row in self.database.pending_testnet_orders():
            client_order_id = str(row["client_order_id"])
            try:
                response = self.client.query_order(str(row["symbol"]), client_order_id)
            except FuturesAPIError:
                unresolved.append(client_order_id)
                continue
            self.database.update_testnet_order_response(client_order_id, response)
        if unresolved:
            joined = ", ".join(unresolved[:5])
            raise FuturesAPIError(
                "Не удалось однозначно сверить незавершённые Demo-ордера: "
                f"{joined}. Проверьте Demo UI перед повторным запуском."
            )

    def _reconcile_algo_orders(self) -> None:
        unresolved: list[str] = []
        for row in self.database.testnet_algo_orders(active_only=True):
            client_algo_id = str(row["client_algo_id"])
            try:
                response = self.client.query_algo_order(client_algo_id)
            except FuturesAPIError as exc:
                unresolved.append(client_algo_id)
                self.database.event(
                    "ERROR",
                    "TESTNET_ALGO_RECONCILE",
                    str(exc),
                    strategy_id=str(row["strategy_id"]),
                    symbol=str(row["symbol"]),
                    details={"client_algo_id": client_algo_id},
                )
                continue
            self.database.record_testnet_algo_order(
                strategy_id=str(row["strategy_id"]),
                symbol=str(row["symbol"]),
                client_algo_id=client_algo_id,
                protection_type=str(row["protection_type"]),
                side=str(row["side"]),
                trigger_price=str(row["trigger_price"]),
                response=response,
            )

        if unresolved:
            joined = ", ".join(unresolved[:5])
            raise FuturesAPIError(
                "Не удалось однозначно сверить protective Demo Algo-ордера: "
                f"{joined}. Новые ордера заблокированы."
            )

        active_symbols = {
            str(row["symbol"])
            for row in self.database.testnet_algo_orders(active_only=True)
        }
        for symbol in active_symbols:
            positions = self.client.positions(symbol)
            if not any(abs(float(row.get("positionAmt", 0))) > 0 for row in positions):
                self._cancel_protection(symbol)

    def _assert_position_alignment(self) -> None:
        paper = {
            str(row["symbol"]): row
            for row in self.database.positions(self.config.execution_strategy)
        }
        demo_rows = self.client.positions()
        demo = {
            str(row["symbol"]): row
            for row in demo_rows
            if abs(float(row.get("positionAmt", 0))) > 0
        }
        if set(paper) != set(demo):
            raise FuturesAPIError(
                "Demo-позиции не совпадают с локальным портфелем выбранной стратегии. "
                "Используйте отдельную БД для Demo и вручную закройте лишние позиции в Demo UI."
            )
        for symbol, paper_row in paper.items():
            demo_long = float(demo[symbol]["positionAmt"]) > 0
            paper_long = str(paper_row["side"]) == "LONG"
            if demo_long != paper_long:
                raise FuturesAPIError(
                    f"Направление Demo-позиции {symbol} не совпадает с paper-ledger."
                )
            latest_open = self.database.latest_testnet_order(
                self.config.execution_strategy,
                symbol,
                action="OPEN",
            )
            if latest_open is None or str(latest_open["status"]) != "FILLED":
                raise FuturesAPIError(
                    f"Для открытой Demo-позиции {symbol} нет подтверждённого FILLED входа."
                )
            try:
                raw = json.loads(str(latest_open["raw_json"]))
            except (TypeError, ValueError):
                raw = {}
            expected_quantity = Decimal(str(raw.get("executedQty") or "0"))
            if expected_quantity <= 0:
                expected_quantity = Decimal(str(latest_open["quantity"]))
            actual_quantity = abs(Decimal(str(demo[symbol]["positionAmt"])))
            step_size = self.client.symbol_rules(symbol).step_size
            tolerance = step_size / Decimal("2") if step_size > 0 else Decimal("0")
            if abs(actual_quantity - expected_quantity) > tolerance:
                raise FuturesAPIError(
                    f"Количество Demo-позиции {symbol} не совпадает с последним FILLED входом "
                    f"(биржа {actual_quantity}, локально {expected_quantity})."
                )
            active = self.database.testnet_algo_orders(symbol, active_only=True)
            kinds = {str(row["protection_type"]) for row in active}
            if len(active) != 2 or kinds != {"STOP_MARKET", "TAKE_PROFIT_MARKET"}:
                raise FuturesAPIError(
                    f"У открытой Demo-позиции {symbol} нет полного комплекта биржевых SL/TP. "
                    "Закройте её вручную перед запуском."
                )
            uncertain = [
                str(row["client_algo_id"])
                for row in active
                if str(row["status"]) in {"PENDING", "UNKNOWN"}
            ]
            if uncertain:
                raise FuturesAPIError(
                    f"Не удалось подтвердить protective Algo-ордера {symbol}: {', '.join(uncertain)}."
                )

    def _assert_exchange_order_alignment(self) -> None:
        standard_orders = self.client.open_orders()
        if standard_orders:
            symbols = sorted({str(row.get("symbol", "?")) for row in standard_orders})
            raise FuturesAPIError(
                "На Demo обнаружены открытые обычные ордера, которые эта программа не создаёт: "
                f"{', '.join(symbols[:10])}. Новые ордера заблокированы."
            )

        local_rows = self.database.testnet_algo_orders(active_only=True)
        local_ids = {str(row["client_algo_id"]) for row in local_rows}
        exchange_rows = self.client.open_algo_orders()
        exchange_ids = {
            str(row.get("clientAlgoId", ""))
            for row in exchange_rows
            if row.get("clientAlgoId")
        }
        if local_ids != exchange_ids:
            local_only = len(local_ids - exchange_ids)
            exchange_only = len(exchange_ids - local_ids)
            raise FuturesAPIError(
                "Список protective Demo Algo-ордеров не совпадает с локальной базой "
                f"(только локально: {local_only}, только на бирже: {exchange_only}). "
                "Новые ордера заблокированы."
            )

        exchange_by_id = {
            str(row["clientAlgoId"]): row
            for row in exchange_rows
            if row.get("clientAlgoId")
        }
        for local in local_rows:
            client_algo_id = str(local["client_algo_id"])
            exchange = exchange_by_id[client_algo_id]
            symbol = str(local["symbol"])
            expected_type = str(local["protection_type"])
            expected_side = str(local["side"])
            actual_type = str(exchange.get("orderType", exchange.get("type", "")))
            actual_status = str(exchange.get("algoStatus", exchange.get("status", "")))
            close_position = exchange.get("closePosition")
            close_all = close_position is True or str(close_position).lower() == "true"
            if (
                str(exchange.get("symbol", "")) != symbol
                or str(exchange.get("side", "")) != expected_side
                or actual_type != expected_type
                or actual_status not in {"NEW", "TRIGGERING"}
                or str(exchange.get("positionSide", "")) != "BOTH"
                or str(exchange.get("workingType", "")) != "MARK_PRICE"
                or not close_all
            ):
                raise FuturesAPIError(
                    f"Protective Demo Algo-ордер {symbol}/{expected_type} имеет "
                    "неожиданные биржевые параметры. Новые ордера заблокированы."
                )
            expected_trigger = Decimal(str(local["trigger_price"]))
            actual_trigger = Decimal(str(exchange.get("triggerPrice", "0")))
            tick_size = self.client.symbol_rules(symbol).tick_size
            tolerance = tick_size / Decimal("2") if tick_size > 0 else Decimal("0")
            if abs(actual_trigger - expected_trigger) > tolerance:
                raise FuturesAPIError(
                    f"Trigger price protective Demo Algo-ордера {symbol}/{expected_type} "
                    "не совпадает с локальной базой."
                )

    def _reconcile_triggered_demo_closures(self) -> None:
        demo_symbols = {
            str(row["symbol"])
            for row in self.client.positions()
            if abs(float(row.get("positionAmt", 0))) > 0
        }
        for position in self.database.positions(self.config.execution_strategy):
            symbol = str(position["symbol"])
            if symbol in demo_symbols:
                continue
            executed: tuple[dict, dict] | None = None
            for row in reversed(self.database.testnet_algo_orders(symbol)):
                try:
                    payload = json.loads(str(row["raw_json"]))
                except (TypeError, ValueError):
                    continue
                actual_qty = float(payload.get("actualQty") or 0)
                actual_order_id = str(payload.get("actualOrderId") or "")
                if actual_qty > 0 or actual_order_id:
                    executed = (row, payload)
                    break
            if executed is None:
                continue
            row, payload = executed
            exit_price = float(payload.get("actualPrice") or 0)
            if exit_price <= 0:
                exit_price = float(row["trigger_price"])
            quantity = float(position["quantity"])
            exit_fee = exit_price * quantity * self.config.taker_fee_rate
            result = self.database.close_position(
                self.config.execution_strategy,
                symbol,
                exit_price=exit_price,
                exit_fee=exit_fee,
                closed_at=datetime.now(timezone.utc).isoformat(),
                reason=f"Demo protective {row['protection_type']} reconciled after restart",
            )
            self.database.event(
                "WARNING",
                "TESTNET_RECONCILE",
                "Локальная позиция закрыта по исполненному биржевому protective Algo-ордеру.",
                strategy_id=self.config.execution_strategy,
                symbol=symbol,
                details={"client_algo_id": row["client_algo_id"], **result},
            )

    def _create_protection(self, event: BrokerEvent, market_client_order_id: str) -> None:
        if event.stop_price is None or event.take_profit_price is None:
            raise FuturesAPIError("Paper OPEN event не содержит уровни SL/TP.")
        rules = self.client.symbol_rules(event.symbol)
        side = "SELL" if event.side == "LONG" else "BUY"
        levels = (
            ("STOP_MARKET", rules.floor_price(event.stop_price), "sl"),
            ("TAKE_PROFIT_MARKET", rules.floor_price(event.take_profit_price), "tp"),
        )
        for protection_type, trigger_price, suffix in levels:
            client_algo_id = f"{market_client_order_id[:32]}-{suffix}"[:36]
            pending = {"algoStatus": "PENDING", "source": "local protective intent"}
            self.database.record_testnet_algo_order(
                strategy_id=event.strategy_id,
                symbol=event.symbol,
                client_algo_id=client_algo_id,
                protection_type=protection_type,
                side=side,
                trigger_price=format(trigger_price, "f"),
                response=pending,
            )
            try:
                response = self.client.new_protective_algo_order(
                    event.symbol,
                    side,
                    protection_type,
                    trigger_price,
                    client_algo_id,
                )
            except FuturesAPIError as exc:
                if not exc.execution_unknown:
                    self.database.record_testnet_algo_order(
                        strategy_id=event.strategy_id,
                        symbol=event.symbol,
                        client_algo_id=client_algo_id,
                        protection_type=protection_type,
                        side=side,
                        trigger_price=format(trigger_price, "f"),
                        response={"algoStatus": "REJECTED", "error": str(exc)},
                    )
                raise
            self.database.record_testnet_algo_order(
                strategy_id=event.strategy_id,
                symbol=event.symbol,
                client_algo_id=client_algo_id,
                protection_type=protection_type,
                side=side,
                trigger_price=format(trigger_price, "f"),
                response=response,
            )

    def _cancel_protection(self, symbol: str) -> None:
        for row in self.database.testnet_algo_orders(symbol, active_only=True):
            client_algo_id = str(row["client_algo_id"])
            try:
                response = self.client.cancel_algo_order(client_algo_id)
            except FuturesAPIError as exc:
                # It may already have triggered; query once before surfacing the error.
                try:
                    response = self.client.query_algo_order(client_algo_id)
                except FuturesAPIError:
                    raise exc
                if str(response.get("algoStatus", "UNKNOWN")) in {
                    "PENDING",
                    "NEW",
                    "TRIGGERING",
                    "UNKNOWN",
                }:
                    raise exc
            if "algoStatus" not in response:
                response = {**response, "algoStatus": "CANCELED"}
            self.database.record_testnet_algo_order(
                strategy_id=str(row["strategy_id"]),
                symbol=str(row["symbol"]),
                client_algo_id=client_algo_id,
                protection_type=str(row["protection_type"]),
                side=str(row["side"]),
                trigger_price=str(row["trigger_price"]),
                response=response,
            )

    def _emergency_flatten(self, symbol: str) -> None:
        positions = self.client.positions(symbol)
        active = next(
            (row for row in positions if abs(float(row.get("positionAmt", 0))) > 0),
            None,
        )
        if active is None:
            return
        amount = Decimal(str(active["positionAmt"]))
        side = "SELL" if amount > 0 else "BUY"
        reference_price = Decimal(str(active.get("markPrice") or active.get("entryPrice") or "0"))
        rules = self.client.symbol_rules(symbol)
        quantity = rules.floor_quantity(
            abs(amount), reference_price, enforce_min_notional=False
        )
        if quantity <= 0:
            raise FuturesAPIError(f"Не удалось аварийно закрыть Demo-позицию {symbol}: dust quantity.")
        event = BrokerEvent(
            kind="CLOSE",
            strategy_id=self.config.execution_strategy,
            symbol=symbol,
            side="LONG" if amount > 0 else "SHORT",
            exchange_side=side,
            quantity=float(quantity),
            price=float(reference_price),
            reason="emergency protective-order failure",
        )
        client_order_id = self._client_order_id(event)
        self.database.record_testnet_order(
            strategy_id=event.strategy_id,
            symbol=symbol,
            client_order_id=client_order_id,
            action="EMERGENCY_CLOSE",
            side=side,
            quantity=format(quantity, "f"),
            reduce_only=True,
            response={"status": "PENDING", "source": "emergency local intent"},
        )
        try:
            response = self.client.new_market_order(
                symbol,
                side,
                quantity,
                client_order_id,
                reduce_only=True,
            )
        except FuturesAPIError as exc:
            if not exc.execution_unknown:
                self.database.update_testnet_order_response(
                    client_order_id,
                    {"status": "REJECTED", "error": str(exc)},
                )
            raise
        self.database.update_testnet_order_response(client_order_id, response)

    def _configure_symbol(self, symbol: str) -> None:
        if symbol in self._configured_symbols:
            return
        try:
            self.client.change_margin_type(symbol, "ISOLATED")
        except FuturesAPIError as exc:
            # -4046 means the symbol already has the requested margin type.
            if exc.code != -4046:
                raise
        self.client.change_leverage(symbol, self.config.leverage)
        self._configured_symbols.add(symbol)

    @staticmethod
    def _client_order_id(event: BrokerEvent) -> str:
        strategy = event.strategy_id.replace("_", "")[:8]
        stamp = str(int(time.time() * 1_000))[-10:]
        suffix = uuid.uuid4().hex[:6]
        return f"bfl-{strategy}-{event.kind[0].lower()}-{stamp}-{suffix}"[:36]

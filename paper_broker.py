"""Conservative paper execution, risk sizing and per-strategy ledgers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timezone
import math
from typing import Any

import pandas as pd

from trading_config import TradingConfig
from trading_database import TradingDatabase


@dataclass(frozen=True)
class BrokerEvent:
    kind: str
    strategy_id: str
    symbol: str
    side: str
    exchange_side: str
    quantity: float
    price: float
    reason: str
    trade_id: int | None = None
    stop_price: float | None = None
    take_profit_price: float | None = None


class PaperBroker:
    def __init__(self, database: TradingDatabase, config: TradingConfig) -> None:
        self.database = database
        self.config = config

    def process_closed_bar(
        self,
        strategy_id: str,
        symbol: str,
        bar_open_time: pd.Timestamp,
        candle: pd.Series,
    ) -> list[BrokerEvent]:
        """Apply stop/TP to a position that existed before this closed bar."""

        position = self.database.position(strategy_id, symbol)
        if position is None:
            return []
        current_open = pd.Timestamp(bar_open_time)
        opened_bar = pd.Timestamp(position["opened_bar_time"])
        last_processed = pd.Timestamp(
            position.get("last_processed_bar_time") or position["opened_bar_time"]
        )
        close_price = float(candle["close"])

        # A position opened after this candle closed must not see its earlier high/low.
        if current_open <= opened_bar or current_open <= last_processed:
            return []

        exit_result = self._stop_or_take_profit(position, candle)
        if exit_result is None:
            self.database.mark_position(
                strategy_id,
                symbol,
                close_price,
                current_open.isoformat(),
            )
            return []

        raw_exit_price, reason = exit_result
        event = self._close_position(
            position,
            raw_exit_price=raw_exit_price,
            closed_at=pd.Timestamp(candle["close_time"]).isoformat(),
            reason=reason,
        )
        return [event]

    def execute_pending(
        self,
        strategy_id: str,
        symbol: str,
        bar_open_time: pd.Timestamp,
        execution_time: pd.Timestamp,
        execution_price: float | None = None,
        min_notional: float = 5.0,
        allow_open: bool = True,
    ) -> list[BrokerEvent]:
        """Execute a freshly persisted intent at the closed-bar price plus slippage."""

        pending = self.database.ready_action(strategy_id, symbol, bar_open_time)
        if pending is None:
            return []
        events: list[BrokerEvent] = []
        action = str(pending["action"])
        position = self.database.position(strategy_id, symbol)
        raw_price = float(
            execution_price if execution_price is not None else pending["signal_price"]
        )
        timestamp = pd.Timestamp(execution_time).isoformat()

        if position is not None and (action == "FLAT" or action != position["side"]):
            events.append(
                self._close_position(
                    position,
                    raw_exit_price=raw_price,
                    closed_at=timestamp,
                    reason=f"сигнал {action}: {pending['reason']}",
                )
            )
            position = None

        if action in {"LONG", "SHORT"} and position is None and allow_open:
            opened = self._open_position(
                pending,
                side=action,
                raw_entry_price=raw_price,
                opened_at=timestamp,
                opened_bar_time=pd.Timestamp(bar_open_time).isoformat(),
                min_notional=min_notional,
            )
            if opened is not None:
                events.append(opened)

        self.database.delete_action(strategy_id, symbol)
        return events

    def _open_position(
        self,
        pending: dict[str, Any],
        *,
        side: str,
        raw_entry_price: float,
        opened_at: str,
        opened_bar_time: str,
        min_notional: float,
    ) -> BrokerEvent | None:
        strategy_id = str(pending["strategy_id"])
        symbol = str(pending["symbol"])
        finances = self.database.financials(strategy_id)
        initial = finances["initial_balance"]
        equity = finances["equity"]
        day_start = self.database.day_start_equity(strategy_id)

        block_reason: str | None = None
        if equity <= initial * (1 - self.config.max_total_drawdown_pct):
            block_reason = "kill-switch общей просадки"
        elif equity <= day_start * (1 - self.config.max_daily_loss_pct):
            block_reason = "дневной лимит убытка"
        elif len(self.database.positions(strategy_id)) >= self.config.max_positions_per_strategy:
            block_reason = "достигнут лимит открытых позиций"
        elif finances["available_balance"] <= 0:
            block_reason = "нет доступной виртуальной маржи"

        if block_reason:
            self.database.event(
                "WARNING",
                "RISK_BLOCK",
                block_reason,
                strategy_id=strategy_id,
                symbol=symbol,
                details={"equity": equity, "day_start": day_start},
            )
            return None

        entry_price = self._adverse_price(raw_entry_price, "BUY" if side == "LONG" else "SELL")
        stop_fraction = float(pending["stop_distance_pct"])
        take_fraction = float(pending["take_profit_distance_pct"])
        risk_budget = equity * self.config.risk_per_trade
        risk_notional = risk_budget / max(stop_fraction, 1e-9)
        margin_budget = min(
            equity * self.config.max_margin_fraction,
            max(finances["available_balance"], 0.0),
        )
        max_notional = margin_budget * self.config.leverage
        notional = min(risk_notional, max_notional)
        quantity = notional / entry_price

        if notional < max(float(min_notional), 5.0) or quantity <= 0 or not math.isfinite(quantity):
            self.database.event(
                "WARNING",
                "RISK_BLOCK",
                "рассчитанный размер ниже MIN_NOTIONAL",
                strategy_id=strategy_id,
                symbol=symbol,
                details={"notional": notional, "min_notional": min_notional},
            )
            return None

        margin = notional / self.config.leverage
        entry_fee = notional * self.config.taker_fee_rate
        if side == "LONG":
            stop_price = entry_price * (1 - stop_fraction)
            take_profit = entry_price * (1 + take_fraction)
            exchange_side = "BUY"
        else:
            stop_price = entry_price * (1 + stop_fraction)
            take_profit = entry_price * (1 - take_fraction)
            exchange_side = "SELL"

        trade_id = self.database.open_position(
            strategy_id=strategy_id,
            symbol=symbol,
            signal_id=int(pending["signal_id"]),
            side=side,
            quantity=quantity,
            leverage=self.config.leverage,
            entry_price=entry_price,
            entry_fee=entry_fee,
            margin=margin,
            stop_price=stop_price,
            take_profit_price=take_profit,
            opened_at=opened_at,
            opened_bar_time=opened_bar_time,
        )
        self.database.event(
            "INFO",
            "PAPER_OPEN",
            f"Открыта {side} позиция",
            strategy_id=strategy_id,
            symbol=symbol,
            details={"quantity": quantity, "entry_price": entry_price, "trade_id": trade_id},
        )
        return BrokerEvent(
            kind="OPEN",
            strategy_id=strategy_id,
            symbol=symbol,
            side=side,
            exchange_side=exchange_side,
            quantity=quantity,
            price=entry_price,
            reason=str(pending["reason"]),
            trade_id=trade_id,
            stop_price=stop_price,
            take_profit_price=take_profit,
        )

    def _close_position(
        self,
        position: dict[str, Any],
        *,
        raw_exit_price: float,
        closed_at: str,
        reason: str,
    ) -> BrokerEvent:
        side = str(position["side"])
        exchange_side = "SELL" if side == "LONG" else "BUY"
        exit_price = self._adverse_price(raw_exit_price, exchange_side)
        quantity = float(position["quantity"])
        exit_fee = exit_price * quantity * self.config.taker_fee_rate
        result = self.database.close_position(
            str(position["strategy_id"]),
            str(position["symbol"]),
            exit_price=exit_price,
            exit_fee=exit_fee,
            closed_at=closed_at,
            reason=reason,
        )
        self.database.event(
            "INFO",
            "PAPER_CLOSE",
            f"Закрыта {side} позиция: {reason}",
            strategy_id=str(position["strategy_id"]),
            symbol=str(position["symbol"]),
            details={**result, "exit_fee": exit_fee},
        )
        return BrokerEvent(
            kind="CLOSE",
            strategy_id=str(position["strategy_id"]),
            symbol=str(position["symbol"]),
            side=side,
            exchange_side=exchange_side,
            quantity=quantity,
            price=exit_price,
            reason=reason,
            trade_id=int(position["trade_id"]),
        )

    def _stop_or_take_profit(
        self, position: dict[str, Any], candle: pd.Series
    ) -> tuple[float, str] | None:
        side = str(position["side"])
        stop = float(position["stop_price"])
        take = float(position["take_profit_price"])
        bar_open = float(candle["open"])
        high = float(candle["high"])
        low = float(candle["low"])

        if side == "LONG":
            stop_hit = low <= stop
            take_hit = high >= take
            if stop_hit:
                return min(stop, bar_open), "stop-loss" if not take_hit else "stop-loss (SL и TP в одной свече)"
            if take_hit:
                return take, "take-profit"
        else:
            stop_hit = high >= stop
            take_hit = low <= take
            if stop_hit:
                return max(stop, bar_open), "stop-loss" if not take_hit else "stop-loss (SL и TP в одной свече)"
            if take_hit:
                return take, "take-profit"
        return None

    def _adverse_price(self, price: float, exchange_side: str) -> float:
        fraction = self.config.slippage_bps / 10_000
        return price * (1 + fraction) if exchange_side == "BUY" else price * (1 - fraction)

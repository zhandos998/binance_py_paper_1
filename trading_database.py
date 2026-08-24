"""SQLite persistence for independent paper strategies and audit history."""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
from threading import RLock
from typing import Any, Iterable, Iterator

import pandas as pd

from strategies import Strategy, TradingSignal
from universe import UniverseMember


SCHEMA = """
CREATE TABLE IF NOT EXISTS strategies (
    strategy_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    version TEXT NOT NULL,
    initial_balance REAL NOT NULL,
    balance REAL NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS universe_snapshots (
    snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    environment TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS universe_members (
    snapshot_id INTEGER NOT NULL REFERENCES universe_snapshots(snapshot_id) ON DELETE CASCADE,
    symbol TEXT NOT NULL,
    base_asset TEXT NOT NULL,
    quote_volume REAL NOT NULL,
    last_price REAL NOT NULL,
    price_change_percent REAL NOT NULL,
    spread_bps REAL NOT NULL,
    onboard_date_ms INTEGER NOT NULL,
    min_notional REAL NOT NULL,
    score REAL NOT NULL,
    eligible INTEGER NOT NULL,
    selected INTEGER NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (snapshot_id, symbol)
);

CREATE TABLE IF NOT EXISTS signals (
    signal_id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_id TEXT NOT NULL REFERENCES strategies(strategy_id),
    symbol TEXT NOT NULL,
    action TEXT NOT NULL,
    strength REAL NOT NULL,
    price REAL NOT NULL,
    stop_distance_pct REAL NOT NULL,
    take_profit_distance_pct REAL NOT NULL,
    bar_open_time TEXT NOT NULL,
    bar_close_time TEXT NOT NULL,
    reason TEXT NOT NULL,
    indicators_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (strategy_id, symbol, bar_open_time)
);

CREATE TABLE IF NOT EXISTS pending_actions (
    strategy_id TEXT NOT NULL REFERENCES strategies(strategy_id),
    symbol TEXT NOT NULL,
    signal_id INTEGER NOT NULL REFERENCES signals(signal_id),
    action TEXT NOT NULL,
    strength REAL NOT NULL,
    signal_price REAL NOT NULL,
    stop_distance_pct REAL NOT NULL,
    take_profit_distance_pct REAL NOT NULL,
    signal_bar_open_time TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (strategy_id, symbol)
);

CREATE TABLE IF NOT EXISTS paper_trades (
    trade_id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_id TEXT NOT NULL REFERENCES strategies(strategy_id),
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity REAL NOT NULL,
    leverage INTEGER NOT NULL,
    entry_price REAL NOT NULL,
    entry_fee REAL NOT NULL,
    opened_at TEXT NOT NULL,
    signal_id INTEGER REFERENCES signals(signal_id),
    exit_price REAL,
    exit_fee REAL,
    gross_pnl REAL,
    net_pnl REAL,
    return_pct REAL,
    closed_at TEXT,
    exit_reason TEXT,
    status TEXT NOT NULL DEFAULT 'OPEN'
);

CREATE TABLE IF NOT EXISTS paper_positions (
    strategy_id TEXT NOT NULL REFERENCES strategies(strategy_id),
    symbol TEXT NOT NULL,
    trade_id INTEGER NOT NULL UNIQUE REFERENCES paper_trades(trade_id),
    side TEXT NOT NULL,
    quantity REAL NOT NULL,
    leverage INTEGER NOT NULL,
    entry_price REAL NOT NULL,
    mark_price REAL NOT NULL,
    margin REAL NOT NULL,
    stop_price REAL NOT NULL,
    take_profit_price REAL NOT NULL,
    opened_at TEXT NOT NULL,
    opened_bar_time TEXT NOT NULL,
    last_processed_bar_time TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (strategy_id, symbol)
);

CREATE TABLE IF NOT EXISTS equity_snapshots (
    snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_id TEXT NOT NULL REFERENCES strategies(strategy_id),
    snapshot_time TEXT NOT NULL,
    balance REAL NOT NULL,
    unrealized_pnl REAL NOT NULL,
    equity REAL NOT NULL,
    used_margin REAL NOT NULL,
    drawdown_pct REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS bot_runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    symbols_count INTEGER NOT NULL DEFAULT 0,
    signals_count INTEGER NOT NULL DEFAULT 0,
    actions_count INTEGER NOT NULL DEFAULT 0,
    error TEXT
);

CREATE TABLE IF NOT EXISTS events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    level TEXT NOT NULL,
    category TEXT NOT NULL,
    strategy_id TEXT,
    symbol TEXT,
    message TEXT NOT NULL,
    details_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS testnet_orders (
    local_order_id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    client_order_id TEXT NOT NULL UNIQUE,
    exchange_order_id TEXT,
    action TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity TEXT NOT NULL,
    reduce_only INTEGER NOT NULL,
    status TEXT NOT NULL,
    raw_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS testnet_algo_orders (
    local_algo_id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    client_algo_id TEXT NOT NULL UNIQUE,
    exchange_algo_id TEXT,
    protection_type TEXT NOT NULL,
    side TEXT NOT NULL,
    trigger_price TEXT NOT NULL,
    status TEXT NOT NULL,
    raw_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS account_snapshots (
    snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_time TEXT NOT NULL,
    wallet_balance REAL NOT NULL,
    unrealized_pnl REAL NOT NULL,
    margin_balance REAL NOT NULL,
    available_balance REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS worker_locks (
    lock_name TEXT PRIMARY KEY,
    worker_id TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_signals_created ON signals(created_at);
CREATE INDEX IF NOT EXISTS idx_trades_strategy_closed ON paper_trades(strategy_id, closed_at);
CREATE INDEX IF NOT EXISTS idx_equity_strategy_time ON equity_snapshots(strategy_id, snapshot_time);
CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at);
CREATE INDEX IF NOT EXISTS idx_testnet_algo_symbol ON testnet_algo_orders(symbol, status);
"""


class TradingDatabase:
    def __init__(self, path: str | Path, *, read_only: bool = False) -> None:
        self.path = str(path)
        self.read_only = read_only
        if read_only and self.path == ":memory:":
            raise ValueError("Read-only режим недоступен для in-memory SQLite.")
        if read_only and not Path(self.path).is_file():
            raise FileNotFoundError(self.path)
        if self.path != ":memory:" and not read_only:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        connect_target = (
            f"{Path(self.path).resolve().as_uri()}?mode=ro" if read_only else self.path
        )
        self.connection = sqlite3.connect(
            connect_target,
            timeout=30,
            check_same_thread=False,
            uri=read_only,
        )
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("PRAGMA busy_timeout=30000")
        if read_only:
            self.connection.execute("PRAGMA query_only=ON")
        elif self.path != ":memory:":
            self.connection.execute("PRAGMA journal_mode=WAL")
        if not read_only:
            self.initialize()

    def close(self) -> None:
        with self._lock:
            self.connection.close()

    def initialize(self) -> None:
        with self._lock, self.connection:
            self.connection.executescript(SCHEMA)
            columns = {
                str(row[1])
                for row in self.connection.execute("PRAGMA table_info(paper_positions)").fetchall()
            }
            if "last_processed_bar_time" not in columns:
                self.connection.execute(
                    "ALTER TABLE paper_positions ADD COLUMN last_processed_bar_time TEXT"
                )
            self.connection.execute(
                """
                UPDATE paper_positions
                SET last_processed_bar_time=opened_bar_time
                WHERE last_processed_bar_time IS NULL
                """
            )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                yield self.connection
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise

    def ensure_strategies(self, strategies: Iterable[Strategy], total_capital: float) -> None:
        items = list(strategies)
        if not items:
            raise ValueError("Нужна хотя бы одна стратегия.")
        allocation = float(total_capital) / len(items)
        now = _utc_now()
        with self.transaction() as connection:
            existing = {
                str(row["strategy_id"]): row
                for row in connection.execute("SELECT * FROM strategies").fetchall()
            }
            requested_ids = {strategy.strategy_id for strategy in items}
            if existing and set(existing) != requested_ids:
                raise ValueError(
                    "Набор стратегий в существующей БД отличается от конфигурации. "
                    "Чтобы не исказить общий капитал, используйте новую TRADING_DATABASE."
                )
            for strategy in items:
                previous = existing.get(strategy.strategy_id)
                if previous is not None and str(previous["version"]) != strategy.version:
                    history = connection.execute(
                        """
                        SELECT
                            (SELECT COUNT(*) FROM signals WHERE strategy_id=?) +
                            (SELECT COUNT(*) FROM paper_trades WHERE strategy_id=?) AS count
                        """,
                        (strategy.strategy_id, strategy.strategy_id),
                    ).fetchone()["count"]
                    if int(history) > 0:
                        raise ValueError(
                            f"Версия стратегии {strategy.strategy_id} изменилась. "
                            "Используйте новую БД, чтобы не смешивать статистику версий."
                        )
                connection.execute(
                    """
                    INSERT OR IGNORE INTO strategies
                        (strategy_id, name, version, initial_balance, balance, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        strategy.strategy_id,
                        strategy.name,
                        strategy.version,
                        allocation,
                        allocation,
                        now,
                        now,
                    ),
                )
                connection.execute(
                    """
                    UPDATE strategies SET name=?, version=?, enabled=1, updated_at=?
                    WHERE strategy_id=?
                    """,
                    (strategy.name, strategy.version, now, strategy.strategy_id),
                )

    def strategies(self) -> list[dict[str, Any]]:
        return self._rows("SELECT * FROM strategies ORDER BY strategy_id")

    def strategy(self, strategy_id: str) -> dict[str, Any]:
        row = self._row("SELECT * FROM strategies WHERE strategy_id=?", (strategy_id,))
        if row is None:
            raise KeyError(f"Стратегия {strategy_id} не найдена.")
        return row

    def record_universe(self, members: list[UniverseMember], environment: str) -> int:
        with self.transaction() as connection:
            cursor = connection.execute(
                "INSERT INTO universe_snapshots(created_at, environment) VALUES (?, ?)",
                (_utc_now(), environment),
            )
            snapshot_id = int(cursor.lastrowid)
            connection.executemany(
                """
                INSERT INTO universe_members (
                    snapshot_id, symbol, base_asset, quote_volume, last_price,
                    price_change_percent, spread_bps, onboard_date_ms, min_notional,
                    score, eligible, selected, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        snapshot_id,
                        item.symbol,
                        item.base_asset,
                        item.quote_volume,
                        item.last_price,
                        item.price_change_percent,
                        item.spread_bps,
                        item.onboard_date_ms,
                        item.min_notional,
                        item.score,
                        int(item.eligible),
                        int(item.selected),
                        item.reason,
                    )
                    for item in members
                ],
            )
        return snapshot_id

    def latest_selected_symbols(
        self,
        max_age_minutes: int | None = None,
        environment: str | None = None,
    ) -> list[str]:
        snapshot = self._row(
            """
            SELECT snapshot_id, created_at FROM universe_snapshots
            WHERE (? IS NULL OR environment=?)
            ORDER BY snapshot_id DESC LIMIT 1
            """,
            (environment, environment),
        )
        if snapshot is None:
            return []
        if max_age_minutes is not None:
            created = datetime.fromisoformat(snapshot["created_at"])
            if datetime.now(timezone.utc) - created > timedelta(minutes=max_age_minutes):
                return []
        rows = self._rows(
            """
            SELECT symbol FROM universe_members
            WHERE snapshot_id=? AND selected=1
            ORDER BY score DESC
            """,
            (snapshot["snapshot_id"],),
        )
        return [str(row["symbol"]) for row in rows]

    def latest_universe_members(self, environment: str | None = None) -> list[dict[str, Any]]:
        snapshot = self._row(
            """
            SELECT snapshot_id FROM universe_snapshots
            WHERE (? IS NULL OR environment=?)
            ORDER BY snapshot_id DESC LIMIT 1
            """,
            (environment, environment),
        )
        if snapshot is None:
            return []
        return self._rows(
            "SELECT * FROM universe_members WHERE snapshot_id=? ORDER BY selected DESC, score DESC",
            (snapshot["snapshot_id"],),
        )

    def record_signal(self, signal: TradingSignal) -> tuple[int, bool]:
        with self.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO signals (
                    strategy_id, symbol, action, strength, price,
                    stop_distance_pct, take_profit_distance_pct,
                    bar_open_time, bar_close_time, reason, indicators_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    signal.strategy_id,
                    signal.symbol,
                    signal.action,
                    signal.strength,
                    signal.price,
                    signal.stop_distance_pct,
                    signal.take_profit_distance_pct,
                    signal.bar_open_time.isoformat(),
                    signal.bar_close_time.isoformat(),
                    signal.reason,
                    json.dumps(signal.indicators, ensure_ascii=False, sort_keys=True),
                    _utc_now(),
                ),
            )
            inserted = cursor.rowcount == 1
            if inserted:
                signal_id = int(cursor.lastrowid)
            else:
                row = connection.execute(
                    """
                    SELECT signal_id FROM signals
                    WHERE strategy_id=? AND symbol=? AND bar_open_time=?
                    """,
                    (signal.strategy_id, signal.symbol, signal.bar_open_time.isoformat()),
                ).fetchone()
                signal_id = int(row["signal_id"])
        return signal_id, inserted

    def queue_action(self, signal_id: int, signal: TradingSignal) -> None:
        if signal.action == "HOLD":
            return
        with self.transaction() as connection:
            connection.execute(
                """
                INSERT INTO pending_actions (
                    strategy_id, symbol, signal_id, action, strength, signal_price,
                    stop_distance_pct, take_profit_distance_pct,
                    signal_bar_open_time, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(strategy_id, symbol) DO UPDATE SET
                    signal_id=excluded.signal_id,
                    action=excluded.action,
                    strength=excluded.strength,
                    signal_price=excluded.signal_price,
                    stop_distance_pct=excluded.stop_distance_pct,
                    take_profit_distance_pct=excluded.take_profit_distance_pct,
                    signal_bar_open_time=excluded.signal_bar_open_time,
                    reason=excluded.reason,
                    created_at=excluded.created_at
                """,
                (
                    signal.strategy_id,
                    signal.symbol,
                    signal_id,
                    signal.action,
                    signal.strength,
                    signal.price,
                    signal.stop_distance_pct,
                    signal.take_profit_distance_pct,
                    signal.bar_open_time.isoformat(),
                    signal.reason,
                    _utc_now(),
                ),
            )

    def ready_action(
        self, strategy_id: str, symbol: str, current_bar_open_time: pd.Timestamp
    ) -> dict[str, Any] | None:
        return self._row(
            """
            SELECT * FROM pending_actions
            WHERE strategy_id=? AND symbol=? AND signal_bar_open_time <= ?
            """,
            (strategy_id, symbol, current_bar_open_time.isoformat()),
        )

    def delete_action(self, strategy_id: str, symbol: str) -> None:
        with self.transaction() as connection:
            connection.execute(
                "DELETE FROM pending_actions WHERE strategy_id=? AND symbol=?",
                (strategy_id, symbol),
            )

    def position(self, strategy_id: str, symbol: str) -> dict[str, Any] | None:
        return self._row(
            "SELECT * FROM paper_positions WHERE strategy_id=? AND symbol=?",
            (strategy_id, symbol),
        )

    def positions(self, strategy_id: str | None = None) -> list[dict[str, Any]]:
        if strategy_id:
            return self._rows(
                "SELECT * FROM paper_positions WHERE strategy_id=? ORDER BY symbol",
                (strategy_id,),
            )
        return self._rows("SELECT * FROM paper_positions ORDER BY strategy_id, symbol")

    def active_symbols(self) -> list[str]:
        rows = self._rows(
            """
            SELECT symbol FROM paper_positions
            UNION
            SELECT symbol FROM pending_actions
            ORDER BY symbol
            """
        )
        return [str(row["symbol"]) for row in rows]

    def open_position(
        self,
        *,
        strategy_id: str,
        symbol: str,
        signal_id: int,
        side: str,
        quantity: float,
        leverage: int,
        entry_price: float,
        entry_fee: float,
        margin: float,
        stop_price: float,
        take_profit_price: float,
        opened_at: str,
        opened_bar_time: str,
    ) -> int:
        with self.transaction() as connection:
            existing = connection.execute(
                "SELECT 1 FROM paper_positions WHERE strategy_id=? AND symbol=?",
                (strategy_id, symbol),
            ).fetchone()
            if existing:
                raise ValueError(f"У {strategy_id} уже есть позиция {symbol}.")
            cursor = connection.execute(
                """
                INSERT INTO paper_trades (
                    strategy_id, symbol, side, quantity, leverage, entry_price,
                    entry_fee, opened_at, signal_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    strategy_id,
                    symbol,
                    side,
                    quantity,
                    leverage,
                    entry_price,
                    entry_fee,
                    opened_at,
                    signal_id,
                ),
            )
            trade_id = int(cursor.lastrowid)
            connection.execute(
                """
                INSERT INTO paper_positions (
                    strategy_id, symbol, trade_id, side, quantity, leverage,
                    entry_price, mark_price, margin, stop_price, take_profit_price,
                    opened_at, opened_bar_time, last_processed_bar_time, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    strategy_id,
                    symbol,
                    trade_id,
                    side,
                    quantity,
                    leverage,
                    entry_price,
                    entry_price,
                    margin,
                    stop_price,
                    take_profit_price,
                    opened_at,
                    opened_bar_time,
                    opened_bar_time,
                    _utc_now(),
                ),
            )
            connection.execute(
                "UPDATE strategies SET balance=balance-?, updated_at=? WHERE strategy_id=?",
                (entry_fee, _utc_now(), strategy_id),
            )
        return trade_id

    def mark_position(
        self,
        strategy_id: str,
        symbol: str,
        mark_price: float,
        bar_open_time: str | None = None,
    ) -> None:
        with self.transaction() as connection:
            connection.execute(
                """
                UPDATE paper_positions SET
                    mark_price=?,
                    last_processed_bar_time=COALESCE(?, last_processed_bar_time),
                    updated_at=?
                WHERE strategy_id=? AND symbol=?
                """,
                (mark_price, bar_open_time, _utc_now(), strategy_id, symbol),
            )

    def close_position(
        self,
        strategy_id: str,
        symbol: str,
        *,
        exit_price: float,
        exit_fee: float,
        closed_at: str,
        reason: str,
    ) -> dict[str, Any]:
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM paper_positions WHERE strategy_id=? AND symbol=?",
                (strategy_id, symbol),
            ).fetchone()
            if row is None:
                raise ValueError(f"Позиция {strategy_id}/{symbol} не найдена.")
            direction = 1.0 if row["side"] == "LONG" else -1.0
            gross = direction * float(row["quantity"]) * (exit_price - float(row["entry_price"]))
            trade = connection.execute(
                "SELECT entry_fee FROM paper_trades WHERE trade_id=?",
                (row["trade_id"],),
            ).fetchone()
            entry_fee = float(trade["entry_fee"])
            net = gross - entry_fee - exit_fee
            return_pct = net / max(float(row["margin"]), 1e-12) * 100
            connection.execute(
                """
                UPDATE paper_trades SET
                    exit_price=?, exit_fee=?, gross_pnl=?, net_pnl=?, return_pct=?,
                    closed_at=?, exit_reason=?, status='CLOSED'
                WHERE trade_id=?
                """,
                (
                    exit_price,
                    exit_fee,
                    gross,
                    net,
                    return_pct,
                    closed_at,
                    reason,
                    row["trade_id"],
                ),
            )
            connection.execute(
                "UPDATE strategies SET balance=balance+?-?, updated_at=? WHERE strategy_id=?",
                (gross, exit_fee, _utc_now(), strategy_id),
            )
            connection.execute(
                "DELETE FROM paper_positions WHERE strategy_id=? AND symbol=?",
                (strategy_id, symbol),
            )
        return {
            "trade_id": int(row["trade_id"]),
            "gross_pnl": gross,
            "net_pnl": net,
            "return_pct": return_pct,
            "side": row["side"],
            "quantity": float(row["quantity"]),
            "exit_price": exit_price,
        }

    def financials(self, strategy_id: str) -> dict[str, float]:
        strategy = self.strategy(strategy_id)
        positions = self.positions(strategy_id)
        unrealized = 0.0
        used_margin = 0.0
        for position in positions:
            direction = 1.0 if position["side"] == "LONG" else -1.0
            unrealized += direction * float(position["quantity"]) * (
                float(position["mark_price"]) - float(position["entry_price"])
            )
            used_margin += float(position["margin"])
        balance = float(strategy["balance"])
        initial = float(strategy["initial_balance"])
        equity = balance + unrealized
        return {
            "initial_balance": initial,
            "balance": balance,
            "unrealized_pnl": unrealized,
            "used_margin": used_margin,
            "available_balance": balance - used_margin,
            "equity": equity,
            "net_pnl": equity - initial,
            "return_pct": (equity / initial - 1) * 100 if initial else 0.0,
        }

    def snapshot_equity(self, strategy_id: str) -> dict[str, float]:
        values = self.financials(strategy_id)
        peak_row = self._row(
            "SELECT MAX(equity) AS peak FROM equity_snapshots WHERE strategy_id=?",
            (strategy_id,),
        )
        peak = max(float(peak_row["peak"] or values["initial_balance"]), values["equity"])
        drawdown = (values["equity"] / peak - 1) * 100 if peak > 0 else 0.0
        with self.transaction() as connection:
            connection.execute(
                """
                INSERT INTO equity_snapshots (
                    strategy_id, snapshot_time, balance, unrealized_pnl,
                    equity, used_margin, drawdown_pct
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    strategy_id,
                    _utc_now(),
                    values["balance"],
                    values["unrealized_pnl"],
                    values["equity"],
                    values["used_margin"],
                    drawdown,
                ),
            )
        return {**values, "drawdown_pct": drawdown}

    def day_start_equity(self, strategy_id: str) -> float:
        start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        row = self._row(
            """
            SELECT equity FROM equity_snapshots
            WHERE strategy_id=? AND snapshot_time>=?
            ORDER BY snapshot_time ASC LIMIT 1
            """,
            (strategy_id, start.isoformat()),
        )
        if row is not None:
            return float(row["equity"])
        previous = self._row(
            """
            SELECT equity FROM equity_snapshots
            WHERE strategy_id=? AND snapshot_time<?
            ORDER BY snapshot_time DESC LIMIT 1
            """,
            (strategy_id, start.isoformat()),
        )
        if previous is not None:
            return float(previous["equity"])
        return float(self.strategy(strategy_id)["initial_balance"])

    def strategy_summary(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for strategy in self.strategies():
            stats = self._row(
                """
                SELECT
                    COUNT(*) AS trades,
                    SUM(CASE WHEN net_pnl > 0 THEN 1 ELSE 0 END) AS wins,
                    SUM(CASE WHEN net_pnl > 0 THEN net_pnl ELSE 0 END) AS gross_profit,
                    ABS(SUM(CASE WHEN net_pnl < 0 THEN net_pnl ELSE 0 END)) AS gross_loss,
                    COALESCE(SUM(net_pnl), 0) AS realized_net
                FROM paper_trades
                WHERE strategy_id=? AND status='CLOSED'
                """,
                (strategy["strategy_id"],),
            )
            finances = self.financials(str(strategy["strategy_id"]))
            trades = int(stats["trades"] or 0)
            wins = int(stats["wins"] or 0)
            gross_loss = float(stats["gross_loss"] or 0)
            result.append(
                {
                    "strategy_id": strategy["strategy_id"],
                    "name": strategy["name"],
                    **finances,
                    "open_positions": len(self.positions(str(strategy["strategy_id"]))),
                    "trades": trades,
                    "win_rate_pct": wins / trades * 100 if trades else 0.0,
                    "profit_factor": (
                        float(stats["gross_profit"] or 0) / gross_loss if gross_loss > 0 else None
                    ),
                }
            )
        return result

    def start_run(self, mode: str) -> int:
        with self.transaction() as connection:
            cursor = connection.execute(
                "INSERT INTO bot_runs(started_at, mode, status) VALUES (?, ?, 'RUNNING')",
                (_utc_now(), mode),
            )
            return int(cursor.lastrowid)

    def finish_run(
        self,
        run_id: int,
        *,
        status: str,
        symbols_count: int = 0,
        signals_count: int = 0,
        actions_count: int = 0,
        error: str | None = None,
    ) -> None:
        with self.transaction() as connection:
            connection.execute(
                """
                UPDATE bot_runs SET finished_at=?, status=?, symbols_count=?,
                    signals_count=?, actions_count=?, error=?
                WHERE run_id=?
                """,
                (
                    _utc_now(),
                    status,
                    symbols_count,
                    signals_count,
                    actions_count,
                    error,
                    run_id,
                ),
            )

    def event(
        self,
        level: str,
        category: str,
        message: str,
        *,
        strategy_id: str | None = None,
        symbol: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        with self.transaction() as connection:
            connection.execute(
                """
                INSERT INTO events (
                    created_at, level, category, strategy_id, symbol, message, details_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _utc_now(),
                    level,
                    category,
                    strategy_id,
                    symbol,
                    message,
                    json.dumps(details or {}, ensure_ascii=False, default=str),
                ),
            )

    def record_testnet_order(
        self,
        *,
        strategy_id: str,
        symbol: str,
        client_order_id: str,
        action: str,
        side: str,
        quantity: str,
        reduce_only: bool,
        response: dict[str, Any],
    ) -> None:
        now = _utc_now()
        with self.transaction() as connection:
            connection.execute(
                """
                INSERT INTO testnet_orders (
                    strategy_id, symbol, client_order_id, exchange_order_id,
                    action, side, quantity, reduce_only, status, raw_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(client_order_id) DO UPDATE SET
                    exchange_order_id=excluded.exchange_order_id,
                    status=excluded.status,
                    raw_json=excluded.raw_json,
                    updated_at=excluded.updated_at
                """,
                (
                    strategy_id,
                    symbol,
                    client_order_id,
                    str(response.get("orderId", "")),
                    action,
                    side,
                    quantity,
                    int(reduce_only),
                    str(response.get("status", "UNKNOWN")),
                    json.dumps(response, ensure_ascii=False, default=str),
                    now,
                    now,
                ),
            )

    def pending_testnet_orders(self) -> list[dict[str, Any]]:
        return self._rows(
            "SELECT * FROM testnet_orders WHERE status='PENDING' ORDER BY local_order_id"
        )

    def update_testnet_order_response(
        self,
        client_order_id: str,
        response: dict[str, Any],
        *,
        fallback_status: str = "UNKNOWN",
    ) -> None:
        with self.transaction() as connection:
            connection.execute(
                """
                UPDATE testnet_orders SET
                    exchange_order_id=?, status=?, raw_json=?, updated_at=?
                WHERE client_order_id=?
                """,
                (
                    str(response.get("orderId", "")),
                    str(response.get("status", fallback_status)),
                    json.dumps(response, ensure_ascii=False, default=str),
                    _utc_now(),
                    client_order_id,
                ),
            )

    def record_testnet_algo_order(
        self,
        *,
        strategy_id: str,
        symbol: str,
        client_algo_id: str,
        protection_type: str,
        side: str,
        trigger_price: str,
        response: dict[str, Any],
    ) -> None:
        now = _utc_now()
        status = str(response.get("algoStatus", response.get("status", "UNKNOWN")))
        exchange_id = response.get("algoId", "")
        with self.transaction() as connection:
            connection.execute(
                """
                INSERT INTO testnet_algo_orders (
                    strategy_id, symbol, client_algo_id, exchange_algo_id,
                    protection_type, side, trigger_price, status, raw_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(client_algo_id) DO UPDATE SET
                    exchange_algo_id=excluded.exchange_algo_id,
                    status=excluded.status,
                    raw_json=excluded.raw_json,
                    updated_at=excluded.updated_at
                """,
                (
                    strategy_id,
                    symbol,
                    client_algo_id,
                    str(exchange_id),
                    protection_type,
                    side,
                    trigger_price,
                    status,
                    json.dumps(response, ensure_ascii=False, default=str),
                    now,
                    now,
                ),
            )

    def testnet_algo_orders(
        self,
        symbol: str | None = None,
        *,
        active_only: bool = False,
    ) -> list[dict[str, Any]]:
        conditions: list[str] = []
        params: list[Any] = []
        if symbol:
            conditions.append("symbol=?")
            params.append(symbol.upper())
        if active_only:
            conditions.append("status IN ('PENDING', 'NEW', 'TRIGGERING', 'UNKNOWN')")
        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        return self._rows(
            f"SELECT * FROM testnet_algo_orders{where} ORDER BY local_algo_id",
            tuple(params),
        )

    def record_account_snapshot(
        self,
        *,
        wallet_balance: float,
        unrealized_pnl: float,
        margin_balance: float,
        available_balance: float,
    ) -> None:
        with self.transaction() as connection:
            connection.execute(
                """
                INSERT INTO account_snapshots (
                    snapshot_time, wallet_balance, unrealized_pnl,
                    margin_balance, available_balance
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    _utc_now(),
                    wallet_balance,
                    unrealized_pnl,
                    margin_balance,
                    available_balance,
                ),
            )

    def acquire_worker_lock(self, worker_id: str, stale_seconds: int) -> bool:
        now = datetime.now(timezone.utc)
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT worker_id, heartbeat_at FROM worker_locks WHERE lock_name='trading_worker'"
            ).fetchone()
            if row is not None:
                heartbeat = datetime.fromisoformat(row["heartbeat_at"])
                owner_alive = _worker_owner_alive(str(row["worker_id"]))
                if (
                    row["worker_id"] != worker_id
                    and owner_alive
                    and now - heartbeat < timedelta(seconds=stale_seconds)
                ):
                    return False
            connection.execute(
                """
                INSERT INTO worker_locks(lock_name, worker_id, heartbeat_at)
                VALUES ('trading_worker', ?, ?)
                ON CONFLICT(lock_name) DO UPDATE SET
                    worker_id=excluded.worker_id,
                    heartbeat_at=excluded.heartbeat_at
                """,
                (worker_id, now.isoformat()),
            )
        return True

    def heartbeat(self, worker_id: str) -> bool:
        with self.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE worker_locks SET heartbeat_at=?
                WHERE lock_name='trading_worker' AND worker_id=?
                """,
                (_utc_now(), worker_id),
            )
            return cursor.rowcount == 1

    def release_worker_lock(self, worker_id: str) -> None:
        with self.transaction() as connection:
            connection.execute(
                "DELETE FROM worker_locks WHERE lock_name='trading_worker' AND worker_id=?",
                (worker_id,),
            )

    def frame(self, query: str, params: tuple[Any, ...] = ()) -> pd.DataFrame:
        with self._lock:
            return pd.read_sql_query(query, self.connection, params=params)

    def _row(self, query: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self._lock:
            row = self.connection.execute(query, params).fetchone()
        return dict(row) if row is not None else None

    def _rows(self, query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.connection.execute(query, params).fetchall()
        return [dict(row) for row in rows]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _worker_owner_alive(worker_id: str) -> bool:
    """Best-effort local PID check; unknown identifiers fail closed."""

    match = re.search(r"(?:^launcher-|.*-)(\d+)-[0-9a-fA-F]{8}$", worker_id)
    if match is None:
        return True
    process_id = int(match.group(1))
    if process_id == os.getpid():
        return True
    if os.name != "nt":
        try:
            os.kill(process_id, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    process_query_limited_information = 0x1000
    still_active = 259
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    handle = kernel32.OpenProcess(process_query_limited_information, False, process_id)
    if not handle:
        # Access denied means the process may exist; other failures normally mean no process.
        return ctypes.get_last_error() == 5
    try:
        exit_code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return True
        return exit_code.value == still_active
    finally:
        kernel32.CloseHandle(handle)

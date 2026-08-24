"""Single-writer worker for independent futures paper strategies."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import signal
import socket
from threading import Event, Thread
import time
import uuid
from typing import Callable, Iterable

import pandas as pd

from futures_client import FuturesAPIError, FuturesClient
from paper_broker import BrokerEvent, PaperBroker
from strategies import Strategy, default_strategies
from testnet_executor import TestnetExecutor
from trading_config import PROJECT_ROOT, TESTNET_FUTURES_URL, TradingConfig
from trading_database import TradingDatabase
from universe import UniverseMember, select_usdt_perpetuals, selected_symbols


LOGGER = logging.getLogger("trading_bot")
TESTNET_TRANSIENT_EXIT_CODE = 75
TESTNET_SAFETY_EXIT_CODE = 78
SAFETY_HALT_FILE = PROJECT_ROOT / "data" / "testnet_safety_halt.json"
UPDATE_GATE_FILE = PROJECT_ROOT / "data" / "auto_update_gate.json"


class TestnetSafetyHalt(RuntimeError):
    """Stop the Demo worker after any execution-state uncertainty."""


class TestnetTransientError(RuntimeError):
    """Restart the worker later after a read-only transient API failure."""


class WorkerAlreadyRunning(RuntimeError):
    """A second worker was rejected before engine initialization."""


class WorkerLease:
    """Own and heartbeat the SQLite single-writer lease immediately."""

    def __init__(
        self,
        database: TradingDatabase,
        worker_id: str,
        stale_seconds: int,
        *,
        heartbeat_interval: float | None = None,
    ) -> None:
        self.database = database
        self.worker_id = worker_id
        self.stale_seconds = stale_seconds
        self.heartbeat_interval = heartbeat_interval or max(
            10.0, min(stale_seconds / 6, 60.0)
        )
        self.lost = Event()
        self._stop = Event()
        self._thread: Thread | None = None
        self._acquired = False

    def acquire(self) -> bool:
        if not self.database.acquire_worker_lock(
            self.worker_id, self.stale_seconds
        ):
            return False
        self._acquired = True
        self._thread = Thread(
            target=self._keep_alive,
            name="trading-heartbeat",
            daemon=True,
        )
        self._thread.start()
        return True

    def _keep_alive(self) -> None:
        while not self._stop.wait(self.heartbeat_interval):
            try:
                if not self.database.heartbeat(self.worker_id):
                    self.lost.set()
                    return
            except Exception:
                LOGGER.exception("Не удалось обновить heartbeat worker")
                self.lost.set()
                return

    def release(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
        if self._acquired:
            self.database.release_worker_lock(self.worker_id)
            self._acquired = False


def _is_retryable_api_error(exc: BaseException) -> bool:
    current: BaseException | None = exc
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        if isinstance(current, FuturesAPIError):
            return current.retryable
        current = current.__cause__ or current.__context__
    return False


def _persist_safety_halt(reason: str) -> bool:
    try:
        SAFETY_HALT_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary = SAFETY_HALT_FILE.with_name(
            f"{SAFETY_HALT_FILE.name}.{os.getpid()}.tmp"
        )
        temporary.write_text(
            json.dumps(
                {
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "exit_code": TESTNET_SAFETY_EXIT_CODE,
                    "reason": reason[:1_000],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        os.replace(temporary, SAFETY_HALT_FILE)
        return True
    except OSError:
        LOGGER.critical(
            "Не удалось записать постоянную safety-блокировку; процесс всё равно остановлен",
            exc_info=True,
        )
        return False


class TradingEngine:
    def __init__(
        self,
        config: TradingConfig,
        *,
        database: TradingDatabase | None = None,
        market_client: FuturesClient | None = None,
        strategies: Iterable[Strategy] | None = None,
        testnet_executor: TestnetExecutor | None = None,
    ) -> None:
        config.validate()
        self.config = config
        self.database = database or TradingDatabase(config.database_path)
        self.strategies = list(strategies or default_strategies())
        self.database.ensure_strategies(self.strategies, config.initial_capital_usdt)

        market_base_url = (
            config.testnet_base_url if config.mode == "testnet" else config.market_base_url
        )
        self.market_client = market_client or FuturesClient(base_url=market_base_url)
        self.paper_broker = PaperBroker(self.database, config)

        if testnet_executor is not None:
            self.testnet_executor = testnet_executor
        elif config.testnet_execution_active:
            signed_client = FuturesClient(
                base_url=config.testnet_base_url,
                api_key=config.api_key,
                api_secret=config.api_secret,
                allow_testnet_orders=True,
            )
            self.testnet_executor = TestnetExecutor(signed_client, self.database, config)
        else:
            self.testnet_executor = None

        if self.testnet_executor is not None:
            known_ids = {strategy.strategy_id for strategy in self.strategies}
            if config.execution_strategy not in known_ids:
                raise ValueError(
                    f"EXECUTION_STRATEGY={config.execution_strategy!r} отсутствует среди активных стратегий."
                )
            # Fail before paper state can change when credentials/account mode are wrong.
            self.testnet_executor.preflight()
            # The first Demo snapshot is the PnL baseline and precedes every order.
            self.testnet_executor.account_snapshot()

    def run_cycle(
        self,
        stop_requested: Callable[[], bool] | None = None,
    ) -> dict[str, object]:
        run_id = self.database.start_run(self.config.mode)
        signals_count = 0
        actions_count = 0
        errors: list[str] = []
        symbols: list[str] = []
        stopping = False
        try:
            # Reconcile exchange state before this cycle can change the paper ledger
            # or submit another Demo order.
            if self.testnet_executor is not None:
                self.testnet_executor.account_snapshot()
            # Creates a pre-trade UTC-day baseline for daily risk limits.
            for strategy in self.strategies:
                self.database.snapshot_equity(strategy.strategy_id)
            members, symbols = self._universe()
            member_map = {member.symbol: member for member in members}
            active = sorted(set(symbols).union(self.database.active_symbols()))

            for symbol in active:
                if stop_requested is not None and stop_requested():
                    stopping = True
                    break
                try:
                    candles = self.market_client.klines(
                        symbol,
                        self.config.timeframe,
                        self.config.candle_limit,
                    )
                    latest_open = candles.index[-1]
                    latest = candles.iloc[-1]
                    is_selected = symbol in symbols
                    min_notional = member_map.get(symbol).min_notional if symbol in member_map else 5.0

                    for strategy in self.strategies:
                        if stop_requested is not None and stop_requested():
                            stopping = True
                            break
                        try:
                            actions_count += self._process_existing_bars(
                                strategy,
                                symbol,
                                candles,
                                stop_requested=stop_requested,
                            )
                            if stop_requested is not None and stop_requested():
                                stopping = True
                                break

                            # Recover an intent left by an interrupted cycle at the current price.
                            recovered = self.paper_broker.execute_pending(
                                strategy.strategy_id,
                                symbol,
                                latest_open,
                                latest["close_time"],
                                execution_price=float(latest["close"]),
                                min_notional=min_notional,
                                allow_open=is_selected,
                            )
                            actions_count += self._handle_events(recovered)

                            # A contract that left the universe may still close an existing
                            # position by strategy signal, but it can never open/reverse one.
                            if not is_selected and self.database.position(
                                strategy.strategy_id, symbol
                            ) is None:
                                continue
                            signal_value = strategy.generate(symbol, candles)
                            signal_id, inserted = self.database.record_signal(signal_value)
                            if not inserted:
                                continue
                            signals_count += 1
                            self.database.queue_action(signal_id, signal_value)
                            new_events = self.paper_broker.execute_pending(
                                strategy.strategy_id,
                                symbol,
                                latest_open,
                                signal_value.bar_close_time,
                                execution_price=float(latest["close"]),
                                min_notional=min_notional,
                                allow_open=is_selected,
                            )
                            actions_count += self._handle_events(new_events)
                        except (TestnetSafetyHalt, TestnetTransientError):
                            raise
                        except Exception as exc:
                            message = f"{symbol}/{strategy.strategy_id}: {exc}"
                            errors.append(message)
                            LOGGER.exception(
                                "Ошибка стратегии %s для %s", strategy.strategy_id, symbol
                            )
                            self.database.event(
                                "ERROR",
                                "STRATEGY_CYCLE",
                                str(exc),
                                strategy_id=strategy.strategy_id,
                                symbol=symbol,
                            )
                            if (
                                self.testnet_executor is not None
                                and strategy.strategy_id == self.config.execution_strategy
                            ):
                                if _is_retryable_api_error(exc):
                                    raise TestnetTransientError(
                                        "Временная read-only ошибка Binance; цикл будет повторён позже."
                                    ) from exc
                                raise TestnetSafetyHalt(
                                    "Ошибка выбранной Demo-стратегии; новые ордера остановлены."
                                ) from exc
                    if stopping:
                        break
                except (TestnetSafetyHalt, TestnetTransientError):
                    raise
                except Exception as exc:
                    message = f"{symbol}: {exc}"
                    errors.append(message)
                    LOGGER.exception("Ошибка обработки %s", symbol)
                    self.database.event(
                        "ERROR",
                        "SYMBOL_CYCLE",
                        str(exc),
                        symbol=symbol,
                    )

            for strategy in self.strategies:
                self.database.snapshot_equity(strategy.strategy_id)
            if self.testnet_executor is not None and not stopping:
                self.testnet_executor.account_snapshot()

            status = "STOPPED" if stopping else ("PARTIAL" if errors else "SUCCESS")
            self.database.finish_run(
                run_id,
                status=status,
                symbols_count=len(symbols),
                signals_count=signals_count,
                actions_count=actions_count,
                error=" | ".join(errors)[:2_000] or None,
            )
            return {
                "run_id": run_id,
                "status": status,
                "symbols": symbols,
                "signals": signals_count,
                "actions": actions_count,
                "errors": errors,
            }
        except TestnetTransientError as exc:
            self.database.finish_run(
                run_id,
                status="FAILED",
                symbols_count=len(symbols),
                signals_count=signals_count,
                actions_count=actions_count,
                error=str(exc)[:2_000],
            )
            self.database.event("WARNING", "DEMO_API_TRANSIENT", str(exc))
            raise
        except Exception as exc:
            self.database.finish_run(
                run_id,
                status="FAILED",
                symbols_count=len(symbols),
                signals_count=signals_count,
                actions_count=actions_count,
                error=str(exc)[:2_000],
            )
            self.database.event("CRITICAL", "BOT_CYCLE", str(exc))
            raise

    def _process_existing_bars(
        self,
        strategy: Strategy,
        symbol: str,
        candles: pd.DataFrame,
        *,
        stop_requested: Callable[[], bool] | None = None,
    ) -> int:
        position = self.database.position(strategy.strategy_id, symbol)
        if position is None:
            return 0
        last_processed = pd.Timestamp(
            position.get("last_processed_bar_time") or position["opened_bar_time"]
        )
        if last_processed < candles.index[0]:
            self.database.event(
                "WARNING",
                "CANDLE_GAP",
                "История свечей не покрывает весь простой worker; часть внутрисвечных стопов неизвестна.",
                strategy_id=strategy.strategy_id,
                symbol=symbol,
                details={
                    "last_processed": last_processed.isoformat(),
                    "first_available": candles.index[0].isoformat(),
                },
            )
        count = 0
        for bar_open, candle in candles.loc[candles.index > last_processed].iterrows():
            if stop_requested is not None and stop_requested():
                break
            events = self.paper_broker.process_closed_bar(
                strategy.strategy_id,
                symbol,
                bar_open,
                candle,
            )
            count += self._handle_events(events)
            if self.database.position(strategy.strategy_id, symbol) is None:
                break
        return count

    def _universe(self) -> tuple[list[UniverseMember], list[str]]:
        environment_name = (
            "demo" if self.market_client.base_url == TESTNET_FUTURES_URL else "production-public"
        )
        criteria = "|".join(
            [
                environment_name,
                str(self.config.universe_size),
                str(self.config.min_quote_volume_usdt),
                str(self.config.max_spread_bps),
                str(self.config.min_listing_days),
                ",".join(self.config.core_base_assets),
            ]
        )
        environment = f"{environment_name}:{hashlib.sha256(criteria.encode()).hexdigest()[:12]}"
        cached_symbols = self.database.latest_selected_symbols(
            max_age_minutes=self.config.universe_refresh_minutes,
            environment=environment,
        )
        if cached_symbols:
            records = self.database.latest_universe_members(environment=environment)
            members = [
                UniverseMember(
                    symbol=str(row["symbol"]),
                    base_asset=str(row["base_asset"]),
                    quote_volume=float(row["quote_volume"]),
                    last_price=float(row["last_price"]),
                    price_change_percent=float(row["price_change_percent"]),
                    spread_bps=float(row["spread_bps"]),
                    onboard_date_ms=int(row["onboard_date_ms"]),
                    min_notional=float(row["min_notional"]),
                    score=float(row["score"]),
                    eligible=bool(row["eligible"]),
                    selected=bool(row["selected"]),
                    reason=str(row["reason"]),
                )
                for row in records
            ]
            return members, cached_symbols

        members = select_usdt_perpetuals(
            self.market_client,
            size=self.config.universe_size,
            min_quote_volume=self.config.min_quote_volume_usdt,
            max_spread_bps=self.config.max_spread_bps,
            min_listing_days=self.config.min_listing_days,
            allowed_base_assets=set(self.config.core_base_assets),
        )
        symbols = selected_symbols(members)
        if not symbols and self.config.mode == "testnet":
            # Demo liquidity is synthetic. Structural filters remain, volume is relaxed visibly.
            members = select_usdt_perpetuals(
                self.market_client,
                size=self.config.universe_size,
                min_quote_volume=0,
                max_spread_bps=max(self.config.max_spread_bps, 50),
                min_listing_days=self.config.min_listing_days,
                allowed_base_assets=set(self.config.core_base_assets),
            )
            symbols = selected_symbols(members)
            self.database.event(
                "WARNING",
                "UNIVERSE",
                "Для Demo были ослаблены фильтры объёма/спреда из-за синтетической ликвидности.",
            )
        if not symbols:
            raise RuntimeError("После фильтрации не осталось подходящих USDT perpetual контрактов.")
        self.database.record_universe(members, environment)
        return members, symbols

    def _handle_events(self, events: list[BrokerEvent]) -> int:
        for event in events:
            if self.testnet_executor is None:
                continue
            try:
                self.testnet_executor.handle(event)
            except Exception as exc:
                self.database.event(
                    "CRITICAL",
                    "TESTNET_EXECUTION",
                    str(exc),
                    strategy_id=event.strategy_id,
                    symbol=event.symbol,
                    details={"kind": event.kind, "trade_id": event.trade_id},
                )
                raise TestnetSafetyHalt(
                    f"Demo-исполнение {event.kind} для {event.symbol} стало неопределённым; "
                    "новые ордера остановлены."
                ) from exc
        return len(events)


def run_forever(
    engine: TradingEngine,
    *,
    worker_lease: WorkerLease | None = None,
) -> None:
    owns_lease = worker_lease is None
    if worker_lease is None:
        worker_id = os.getenv("TRADING_WORKER_ID") or (
            f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        )
        worker_lease = WorkerLease(
            engine.database,
            worker_id,
            max(engine.config.cycle_seconds * 3, 180),
        )
        if not worker_lease.acquire():
            raise WorkerAlreadyRunning(
                "Уже запущен другой trading worker. Второй экземпляр остановлен."
            )
    worker_id = worker_lease.worker_id

    stop_event = Event()
    raw_stop_file = os.getenv("TRADING_STOP_FILE", "").strip()
    stop_file = Path(raw_stop_file) if raw_stop_file else None

    def should_stop_cycle() -> bool:
        if stop_event.is_set() or worker_lease.lost.is_set():
            stop_event.set()
            return True
        if stop_file is not None and stop_file.is_file():
            stop_event.set()
            return True
        return False

    def request_stop(signum: int, frame: object) -> None:
        del signum, frame
        stop_event.set()

    signal.signal(signal.SIGINT, request_stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, request_stop)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, request_stop)

    LOGGER.info("Worker %s запущен в режиме %s", worker_id, engine.config.mode)
    try:
        while not stop_event.is_set():
            if stop_file is not None and stop_file.is_file():
                stop_event.set()
                break
            if worker_lease.lost.is_set():
                raise RuntimeError("Worker потерял эксклюзивную блокировку и остановлен.")
            started = time.monotonic()
            try:
                result = engine.run_cycle(stop_requested=should_stop_cycle)
                LOGGER.info("Цикл завершён: %s", result)
            except TestnetTransientError:
                LOGGER.warning("Временная ошибка Demo API; worker будет перезапущен позже")
                raise
            except TestnetSafetyHalt:
                LOGGER.critical("Demo worker остановлен защитой исполнения", exc_info=True)
                raise
            except Exception as exc:
                if engine.testnet_executor is not None:
                    if _is_retryable_api_error(exc):
                        raise TestnetTransientError(
                            "Временная read-only ошибка Demo API; безопасный повтор будет позже."
                        ) from exc
                    raise TestnetSafetyHalt(
                        "Торговый цикл Demo завершился необработанной ошибкой; "
                        "автоматический повтор заблокирован."
                    ) from exc
                LOGGER.exception("Торговый цикл завершился ошибкой")
            elapsed = time.monotonic() - started
            remaining = max(engine.config.cycle_seconds - elapsed, 1.0)
            deadline = time.monotonic() + remaining
            while not stop_event.is_set() and time.monotonic() < deadline:
                if stop_file is not None and stop_file.is_file():
                    stop_event.set()
                    break
                if worker_lease.lost.is_set():
                    stop_event.set()
                    break
                stop_event.wait(min(1.0, max(deadline - time.monotonic(), 0.0)))
        if worker_lease.lost.is_set():
            if engine.testnet_executor is not None:
                raise TestnetSafetyHalt(
                    "Worker потерял эксклюзивную DB-блокировку; требуется ручная сверка Demo."
                )
            raise RuntimeError("Worker потерял эксклюзивную DB-блокировку.")
    finally:
        if owns_lease:
            worker_lease.release()
        LOGGER.info("Worker остановлен")


def main() -> int:
    parser = argparse.ArgumentParser(description="Binance Futures paper/testnet worker")
    parser.add_argument("--once", action="store_true", help="выполнить один цикл и завершиться")
    parser.add_argument("--loop", action="store_true", help="работать непрерывно")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
    )
    config: TradingConfig | None = None
    database: TradingDatabase | None = None
    worker_lease: WorkerLease | None = None
    try:
        config = TradingConfig.from_env()
        if UPDATE_GATE_FILE.is_file():
            LOGGER.error("Worker заблокирован незавершённым Git update")
            return TESTNET_TRANSIENT_EXIT_CODE
        if config.testnet_execution_active and SAFETY_HALT_FILE.is_file():
            LOGGER.critical(
                "Постоянная Demo safety-блокировка активна; ручной и фоновый запуск запрещены"
            )
            return TESTNET_SAFETY_EXIT_CODE

        # Demo reconciliation runs while TradingEngine is constructed, so the
        # database lease must be owned before both manual and loop startup.
        database = TradingDatabase(config.database_path)
        worker_id = os.getenv("TRADING_WORKER_ID") or (
            f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        )
        stale_seconds = max(config.cycle_seconds * 3, 180)
        worker_lease = WorkerLease(database, worker_id, stale_seconds)
        if not worker_lease.acquire():
            raise WorkerAlreadyRunning(
                "Уже запущен другой trading worker. Второй экземпляр остановлен."
            )

        engine = TradingEngine(config, database=database)
        if worker_lease.lost.is_set():
            if config.testnet_execution_active:
                raise TestnetSafetyHalt(
                    "DB-блокировка потеряна во время предпроверки Demo."
                )
            raise RuntimeError("DB-блокировка потеряна во время предпроверки.")
        if args.once or not args.loop:
            print(engine.run_cycle(stop_requested=worker_lease.lost.is_set))
            if worker_lease.lost.is_set():
                if config.testnet_execution_active:
                    raise TestnetSafetyHalt(
                        "DB-блокировка потеряна во время торгового цикла Demo."
                    )
                raise RuntimeError("DB-блокировка потеряна во время торгового цикла.")
        else:
            run_forever(engine, worker_lease=worker_lease)
    except WorkerAlreadyRunning as exc:
        LOGGER.error("%s", exc)
        return TESTNET_TRANSIENT_EXIT_CODE
    except TestnetTransientError:
        LOGGER.warning("Временная ошибка Demo API; автоматический повтор разрешён")
        return TESTNET_TRANSIENT_EXIT_CODE
    except TestnetSafetyHalt as exc:
        _persist_safety_halt(str(exc))
        LOGGER.exception("Demo worker аварийно остановлен без автоматического повтора")
        return TESTNET_SAFETY_EXIT_CODE
    except FuturesAPIError as exc:
        if config is not None and config.testnet_execution_active:
            if exc.retryable:
                LOGGER.warning("Binance Demo временно недоступен; повтор будет позже: %s", exc)
                return TESTNET_TRANSIENT_EXIT_CODE
            _persist_safety_halt(str(exc))
            LOGGER.exception("Предпроверка Demo не пройдена; требуется ручная проверка")
            return TESTNET_SAFETY_EXIT_CODE
        raise
    except Exception:
        if config is not None and config.testnet_execution_active:
            _persist_safety_halt("Необработанная ошибка предпроверки Demo")
            LOGGER.exception("Предпроверка Demo не пройдена; автоматический повтор остановлен")
            return TESTNET_SAFETY_EXIT_CODE
        raise
    finally:
        if database is not None:
            if worker_lease is not None:
                worker_lease.release()
            database.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

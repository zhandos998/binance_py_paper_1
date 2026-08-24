import pandas as pd
import pytest

from paper_broker import PaperBroker
from strategies import TradingSignal
from trading_config import TradingConfig
from trading_database import TradingDatabase


class StubStrategy:
    strategy_id = "stub"
    name = "Stub"
    version = "1.0"
    minimum_bars = 1


@pytest.fixture
def broker_system():
    database = TradingDatabase(":memory:")
    database.ensure_strategies([StubStrategy()], total_capital=1_000)
    config = TradingConfig(
        leverage=2,
        risk_per_trade=0.01,
        max_margin_fraction=0.25,
        taker_fee_rate=0.001,
        slippage_bps=0,
    )
    try:
        yield database, PaperBroker(database, config)
    finally:
        database.close()


def _signal(
    bar_time: pd.Timestamp,
    *,
    action: str = "LONG",
    price: float = 100,
    symbol: str = "BTCUSDT",
) -> TradingSignal:
    return TradingSignal(
        strategy_id="stub",
        strategy_name="Stub",
        symbol=symbol,
        action=action,
        strength=0.8,
        price=price,
        stop_distance_pct=0.01,
        take_profit_distance_pct=0.02,
        bar_open_time=bar_time,
        bar_close_time=bar_time + pd.Timedelta(hours=1),
        reason="test",
        indicators={},
    )


def _enqueue(database: TradingDatabase, item: TradingSignal) -> None:
    signal_id, inserted = database.record_signal(item)
    assert inserted
    database.queue_action(signal_id, item)


def test_open_has_no_retroactive_stop_and_both_sl_tp_choose_stop(broker_system) -> None:
    database, broker = broker_system
    t0 = pd.Timestamp("2025-01-01 00:00:00+00:00")
    _enqueue(database, _signal(t0))
    opened = broker.execute_pending("stub", "BTCUSDT", t0, t0 + pd.Timedelta(hours=1))

    assert [event.kind for event in opened] == ["OPEN"]
    position = database.position("stub", "BTCUSDT")
    assert position["quantity"] == pytest.approx(5)
    assert position["margin"] == pytest.approx(250)
    assert position["stop_price"] == pytest.approx(99)
    assert position["take_profit_price"] == pytest.approx(102)

    same_bar = pd.Series(
        {"open": 100, "high": 120, "low": 80, "close": 100, "close_time": t0 + pd.Timedelta(hours=1)}
    )
    assert broker.process_closed_bar("stub", "BTCUSDT", t0, same_bar) == []
    assert database.position("stub", "BTCUSDT") is not None

    t1 = t0 + pd.Timedelta(hours=1)
    next_bar = pd.Series(
        {"open": 100, "high": 103, "low": 98, "close": 100, "close_time": t1 + pd.Timedelta(hours=1)}
    )
    closed = broker.process_closed_bar("stub", "BTCUSDT", t1, next_bar)

    assert [event.kind for event in closed] == ["CLOSE"]
    assert closed[0].price == pytest.approx(99)
    assert "stop-loss" in closed[0].reason
    trade = database.frame("SELECT * FROM paper_trades").iloc[0]
    assert trade["status"] == "CLOSED"
    assert trade["entry_fee"] == pytest.approx(0.5)
    assert trade["exit_fee"] == pytest.approx(0.495)
    assert trade["gross_pnl"] == pytest.approx(-5)
    assert trade["net_pnl"] == pytest.approx(-5.995)
    assert database.financials("stub")["balance"] == pytest.approx(994.005)


def test_opposite_signal_closes_then_opens_reverse_position(broker_system) -> None:
    database, broker = broker_system
    t0 = pd.Timestamp("2025-01-01 00:00:00+00:00")
    _enqueue(database, _signal(t0, action="LONG", price=100))
    broker.execute_pending("stub", "BTCUSDT", t0, t0 + pd.Timedelta(hours=1))

    t1 = t0 + pd.Timedelta(hours=1)
    _enqueue(database, _signal(t1, action="SHORT", price=110))
    events = broker.execute_pending("stub", "BTCUSDT", t1, t1 + pd.Timedelta(hours=1))

    assert [event.kind for event in events] == ["CLOSE", "OPEN"]
    assert database.position("stub", "BTCUSDT")["side"] == "SHORT"
    assert len(database.frame("SELECT * FROM paper_trades")) == 2


def test_min_notional_blocks_trade_and_consumes_pending_intent(broker_system) -> None:
    database, broker = broker_system
    t0 = pd.Timestamp("2025-01-01 00:00:00+00:00")
    _enqueue(database, _signal(t0))
    events = broker.execute_pending(
        "stub", "BTCUSDT", t0, t0 + pd.Timedelta(hours=1), min_notional=600
    )

    assert events == []
    assert database.position("stub", "BTCUSDT") is None
    assert database.ready_action("stub", "BTCUSDT", t0) is None
    assert database.frame("SELECT category FROM events").iloc[-1]["category"] == "RISK_BLOCK"


def test_removed_universe_symbol_cannot_open_a_new_position(broker_system) -> None:
    database, broker = broker_system
    t0 = pd.Timestamp("2025-01-01 00:00:00+00:00")
    _enqueue(database, _signal(t0, action="LONG"))

    events = broker.execute_pending(
        "stub",
        "BTCUSDT",
        t0,
        t0 + pd.Timedelta(hours=1),
        allow_open=False,
    )

    assert events == []
    assert database.position("stub", "BTCUSDT") is None
    assert database.ready_action("stub", "BTCUSDT", t0) is None

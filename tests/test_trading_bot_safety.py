from __future__ import annotations

import sys
from threading import Event

from futures_client import FuturesAPIError
import trading_bot
from trading_config import TradingConfig


def test_retryable_api_error_is_detected_through_exception_chain() -> None:
    api_error = FuturesAPIError("temporary", retryable=True)
    try:
        raise api_error
    except FuturesAPIError as exc:
        wrapped = trading_bot.TestnetTransientError("later")
        wrapped.__cause__ = exc

    assert trading_bot._is_retryable_api_error(wrapped)


def test_safety_halt_is_persisted_for_direct_once_run(tmp_path, monkeypatch) -> None:
    safety_file = tmp_path / "safety.json"
    monkeypatch.setattr(trading_bot, "SAFETY_HALT_FILE", safety_file)

    assert trading_bot._persist_safety_halt("manual reconciliation required")
    payload = safety_file.read_text(encoding="utf-8")

    assert '"exit_code": 78' in payload
    assert "manual reconciliation required" in payload


def test_direct_once_cannot_bypass_existing_demo_safety_halt(
    tmp_path, monkeypatch
) -> None:
    safety_file = tmp_path / "safety.json"
    safety_file.write_text("{}", encoding="utf-8")
    config = TradingConfig(
        mode="testnet",
        database_path=tmp_path / "testnet.db",
        api_key="demo-key",
        api_secret="demo-secret",
        enable_testnet_orders=True,
        testnet_confirmation="I_UNDERSTAND_TESTNET_ONLY",
        execution_strategy="ema_trend",
    )
    monkeypatch.setattr(trading_bot, "SAFETY_HALT_FILE", safety_file)
    monkeypatch.setattr(trading_bot.TradingConfig, "from_env", lambda: config)
    monkeypatch.setattr(
        trading_bot,
        "TradingEngine",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("TradingEngine must not be constructed")
        ),
    )
    monkeypatch.setattr(sys, "argv", ["trading_bot.py", "--once"])

    assert trading_bot.main() == trading_bot.TESTNET_SAFETY_EXIT_CODE


def test_duplicate_direct_once_does_not_create_demo_safety_halt(
    tmp_path, monkeypatch
) -> None:
    safety_file = tmp_path / "safety.json"
    update_gate = tmp_path / "update-gate.json"
    config = TradingConfig(
        mode="testnet",
        database_path=tmp_path / "testnet.db",
        api_key="demo-key",
        api_secret="demo-secret",
        enable_testnet_orders=True,
        testnet_confirmation="I_UNDERSTAND_TESTNET_ONLY",
        execution_strategy="ema_trend",
    )

    class BusyDatabase:
        def __init__(self, path) -> None:
            del path

        def acquire_worker_lock(self, worker_id, stale_seconds) -> bool:
            del worker_id, stale_seconds
            return False

        def release_worker_lock(self, worker_id) -> None:
            del worker_id

        def close(self) -> None:
            return None

    monkeypatch.setattr(trading_bot, "SAFETY_HALT_FILE", safety_file)
    monkeypatch.setattr(trading_bot, "UPDATE_GATE_FILE", update_gate)
    monkeypatch.setattr(trading_bot.TradingConfig, "from_env", lambda: config)
    monkeypatch.setattr(trading_bot, "TradingDatabase", BusyDatabase)
    monkeypatch.setattr(
        trading_bot,
        "TradingEngine",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("TradingEngine must not be constructed")
        ),
    )
    monkeypatch.setattr(sys, "argv", ["trading_bot.py", "--once"])

    assert trading_bot.main() == trading_bot.TESTNET_TRANSIENT_EXIT_CODE
    assert not safety_file.exists()


def test_worker_lease_heartbeats_immediately_after_acquisition() -> None:
    heartbeat_seen = Event()

    class FakeDatabase:
        def acquire_worker_lock(self, worker_id, stale_seconds) -> bool:
            del worker_id, stale_seconds
            return True

        def heartbeat(self, worker_id) -> bool:
            del worker_id
            heartbeat_seen.set()
            return True

        def release_worker_lock(self, worker_id) -> None:
            del worker_id

    lease = trading_bot.WorkerLease(  # type: ignore[arg-type]
        FakeDatabase(),
        "worker-1-deadbeef",
        180,
        heartbeat_interval=0.01,
    )
    try:
        assert lease.acquire()
        assert heartbeat_seen.wait(0.5)
        assert not lease.lost.is_set()
    finally:
        lease.release()

from trading_database import TradingDatabase


def test_database_can_be_reopened_read_only(tmp_path) -> None:
    path = tmp_path / "trading.db"
    writable = TradingDatabase(path)
    writable.close()

    readonly = TradingDatabase(path, read_only=True)
    try:
        assert readonly.frame("SELECT COUNT(*) AS count FROM strategies").iloc[0]["count"] == 0
    finally:
        readonly.close()


def test_fresh_heartbeat_cannot_be_stolen_when_recorded_pid_is_dead(tmp_path) -> None:
    path = tmp_path / "trading.db"
    first = TradingDatabase(path)
    second = TradingDatabase(path)
    try:
        assert first.acquire_worker_lock("launcher-999999-deadbeef", 180)
        assert not second.acquire_worker_lock("second-888888-cafebabe", 180)
    finally:
        first.release_worker_lock("launcher-999999-deadbeef")
        first.close()
        second.close()

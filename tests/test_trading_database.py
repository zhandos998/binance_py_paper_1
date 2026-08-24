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

from pathlib import Path

import pytest

from trading_config import TESTNET_FUTURES_URL, TradingConfig


def test_live_mode_and_short_history_are_rejected() -> None:
    with pytest.raises(ValueError):
        TradingConfig(mode="live").validate()
    with pytest.raises(ValueError):
        TradingConfig(candle_limit=179).validate()


def test_testnet_execution_requires_a_known_strategy() -> None:
    config = TradingConfig(
        mode="testnet",
        database_path=Path("testnet.db"),
        testnet_base_url=TESTNET_FUTURES_URL,
        api_key="key",
        api_secret="secret",
        enable_testnet_orders=True,
        testnet_confirmation="I_UNDERSTAND_TESTNET_ONLY",
        execution_strategy="typo",
    )
    with pytest.raises(ValueError):
        config.validate()

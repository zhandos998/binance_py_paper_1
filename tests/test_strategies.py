import numpy as np
import pandas as pd
import pytest

from strategies import DonchianBreakoutStrategy, EMATrendStrategy, VALID_ACTIONS, default_strategies


def _candles(close, volume=None) -> pd.DataFrame:
    close = np.asarray(close, dtype=float)
    if volume is None:
        volume = np.full(len(close), 100.0)
    index = pd.date_range("2025-01-01", periods=len(close), freq="h", tz="UTC")
    return pd.DataFrame(
        {
            "open": close,
            "high": close * 1.002,
            "low": close * 0.998,
            "close": close,
            "volume": np.asarray(volume, dtype=float),
            "close_time": index + pd.Timedelta(hours=1) - pd.Timedelta(milliseconds=1),
        },
        index=index,
    )


def test_all_strategies_return_valid_bounded_signals() -> None:
    x = np.arange(220)
    close = 100 * np.exp(np.cumsum(0.0002 + 0.002 * np.sin(x / 9)))
    frame = _candles(close)

    for strategy in default_strategies():
        signal = strategy.generate("BTCUSDT", frame)
        assert signal.strategy_id == strategy.strategy_id
        assert signal.symbol == "BTCUSDT"
        assert signal.action in VALID_ACTIONS
        assert signal.price == pytest.approx(close[-1])
        assert signal.bar_open_time == frame.index[-1]
        assert signal.bar_close_time == frame["close_time"].iloc[-1]
        assert 0 <= signal.strength <= 1
        assert 0.006 <= signal.stop_distance_pct <= 0.04
        assert signal.take_profit_distance_pct == pytest.approx(
            min(signal.stop_distance_pct * 2, 0.08)
        )
        assert all(np.isfinite(value) for value in signal.indicators.values())


@pytest.mark.parametrize(
    ("close", "expected"),
    [(np.linspace(100, 140, 140), "LONG"), (np.linspace(140, 100, 140), "SHORT")],
)
def test_ema_detects_clear_trend(close, expected) -> None:
    assert EMATrendStrategy().generate("BTCUSDT", _candles(close)).action == expected


def test_donchian_uses_previous_bars_not_current_high() -> None:
    close = np.full(100, 100.0)
    volume = np.full(100, 100.0)
    close[-1] = 105.0
    volume[-1] = 120.0
    signal = DonchianBreakoutStrategy().generate("BTCUSDT", _candles(close, volume))

    assert signal.action == "LONG"
    assert signal.indicators["donchian_high"] == pytest.approx(100.2)
    assert signal.indicators["volume_ratio"] == pytest.approx(1.2)


def test_strategy_rejects_short_duplicate_and_invalid_frames() -> None:
    strategy = EMATrendStrategy()
    frame = _candles(np.linspace(100, 120, 120))
    with pytest.raises(ValueError):
        strategy.generate("BTCUSDT", frame.iloc[:-1])
    with pytest.raises(ValueError):
        strategy.generate("BTCUSDT", pd.concat([frame, frame.iloc[[-1]]]))
    invalid = frame.copy()
    invalid.loc[invalid.index[-1], "close"] = -1
    with pytest.raises(ValueError):
        strategy.generate("BTCUSDT", invalid)

import numpy as np
import pandas as pd

from forecasting import (
    ForecastSettings,
    MODEL_LABELS,
    calculate_metrics,
    count_missing_candles,
    make_future_index,
    run_forecast,
)


def synthetic_close(size: int = 260) -> pd.Series:
    rng = np.random.default_rng(7)
    returns = rng.normal(0.0006, 0.008, size=size)
    values = 100 * np.exp(np.cumsum(returns))
    index = pd.date_range("2025-01-01", periods=size, freq="h", tz="UTC")
    return pd.Series(values, index=index, name="close")


def test_metrics_are_zero_for_perfect_forecast() -> None:
    actual = np.array([100.0, 102.0, 101.0])
    metrics = calculate_metrics(actual, actual.copy(), anchor=99.0)

    assert metrics["MAE"] == 0.0
    assert metrics["RMSE"] == 0.0
    assert metrics["MAPE, %"] == 0.0
    assert metrics["Направление, %"] == 100.0


def test_run_forecast_has_aligned_holdout_and_future() -> None:
    close = synthetic_close()
    settings = ForecastSettings(
        horizon=8,
        validation_size=36,
        lags=12,
        moving_average_window=10,
    )

    result = run_forecast(
        close,
        interval="1h",
        selected_models=tuple(MODEL_LABELS),
        settings=settings,
    )

    assert len(result.validation_actual) == 36
    assert result.validation_predictions.shape == (36, len(MODEL_LABELS))
    assert result.future_predictions.shape == (8, len(MODEL_LABELS))
    assert result.failures == {}
    assert result.future_predictions.index[0] == close.index[-1] + pd.Timedelta(hours=1)
    assert result.best_model in result.metrics.index
    assert np.isfinite(result.future_predictions.to_numpy()).all()
    assert (result.future_predictions.to_numpy() > 0).all()


def test_future_index_and_gap_counter() -> None:
    index = pd.DatetimeIndex(
        [
            "2025-01-01 00:00:00+00:00",
            "2025-01-01 01:00:00+00:00",
            "2025-01-01 03:00:00+00:00",
        ]
    )

    assert count_missing_candles(index, "1h") == 1
    future = make_future_index(index[-1], "1h", 2)
    assert list(future) == [
        pd.Timestamp("2025-01-01 04:00:00+00:00"),
        pd.Timestamp("2025-01-01 05:00:00+00:00"),
    ]

"""Forecasting models and honest holdout evaluation for crypto candles."""

from __future__ import annotations

from dataclasses import dataclass
import math
import warnings
from typing import Callable, Iterable

import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestRegressor
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from statsmodels.tsa.arima.model import ARIMA
from statsmodels.tsa.holtwinters import ExponentialSmoothing


MODEL_LABELS: dict[str, str] = {
    "naive": "Наивный (последняя цена)",
    "moving_average": "Скользящее среднее",
    "holt": "Holt: тренд",
    "arima": "ARIMA",
    "ridge": "Ridge по лагам доходности",
    "random_forest": "Random Forest",
}

INTERVAL_TO_DELTA: dict[str, pd.Timedelta] = {
    "1m": pd.Timedelta(minutes=1),
    "3m": pd.Timedelta(minutes=3),
    "5m": pd.Timedelta(minutes=5),
    "15m": pd.Timedelta(minutes=15),
    "30m": pd.Timedelta(minutes=30),
    "1h": pd.Timedelta(hours=1),
    "2h": pd.Timedelta(hours=2),
    "4h": pd.Timedelta(hours=4),
    "6h": pd.Timedelta(hours=6),
    "8h": pd.Timedelta(hours=8),
    "12h": pd.Timedelta(hours=12),
    "1d": pd.Timedelta(days=1),
    "3d": pd.Timedelta(days=3),
    "1w": pd.Timedelta(weeks=1),
}


@dataclass(frozen=True)
class ForecastSettings:
    """Parameters shared by the forecasting pipeline."""

    horizon: int = 12
    validation_size: int = 72
    lags: int = 24
    moving_average_window: int = 12
    random_state: int = 42
    max_statistical_points: int = 1_200

    def validate(self, observations: int) -> None:
        if not 1 <= self.horizon <= 500:
            raise ValueError("Горизонт должен быть от 1 до 500 свечей.")
        if not 5 <= self.validation_size < observations:
            raise ValueError("Контрольный отрезок должен содержать минимум 5 свечей.")
        if not 3 <= self.lags <= 200:
            raise ValueError("Количество лагов должно быть от 3 до 200.")
        if not 2 <= self.moving_average_window <= 500:
            raise ValueError("Окно среднего должно быть от 2 до 500.")
        minimum_train = max(60, self.lags + 25, self.moving_average_window + 10)
        if observations - self.validation_size < minimum_train:
            raise ValueError(
                f"Недостаточно истории: до контрольного отрезка нужно минимум {minimum_train} свечей."
            )


@dataclass
class ForecastRun:
    """All artifacts required by the dashboard."""

    metrics: pd.DataFrame
    validation_actual: pd.Series
    validation_predictions: pd.DataFrame
    future_predictions: pd.DataFrame
    future_interval: pd.DataFrame
    best_model: str
    failures: dict[str, str]


def run_forecast(
    close: pd.Series,
    interval: str,
    selected_models: Iterable[str],
    settings: ForecastSettings,
) -> ForecastRun:
    """Evaluate each model on a final holdout, then refit on all observations."""

    series = _validate_close(close)
    if interval not in INTERVAL_TO_DELTA:
        raise ValueError(f"Неизвестный интервал {interval!r}.")
    settings.validate(len(series))

    model_keys = list(dict.fromkeys(selected_models))
    unknown = [key for key in model_keys if key not in MODEL_LABELS]
    if unknown:
        raise ValueError(f"Неизвестные модели: {', '.join(unknown)}")
    if not model_keys:
        raise ValueError("Выберите хотя бы одну модель.")

    train = series.iloc[: -settings.validation_size]
    actual = series.iloc[-settings.validation_size :]
    future_index = make_future_index(series.index[-1], interval, settings.horizon)

    validation_predictions: dict[str, np.ndarray] = {}
    future_predictions: dict[str, np.ndarray] = {}
    metric_rows: list[dict[str, float | str]] = []
    failures: dict[str, str] = {}

    for key in model_keys:
        label = MODEL_LABELS[key]
        try:
            predicted_holdout = _forecast_model(
                key, train.to_numpy(dtype=float), settings.validation_size, settings
            )
            predicted_future = _forecast_model(
                key, series.to_numpy(dtype=float), settings.horizon, settings
            )
            predicted_holdout = _ensure_forecast(predicted_holdout, settings.validation_size)
            predicted_future = _ensure_forecast(predicted_future, settings.horizon)

            validation_predictions[label] = predicted_holdout
            future_predictions[label] = predicted_future
            metric_rows.append(
                {
                    "Метод": label,
                    **calculate_metrics(
                        actual.to_numpy(dtype=float),
                        predicted_holdout,
                        anchor=float(train.iloc[-1]),
                    ),
                }
            )
        except Exception as exc:  # one unstable model must not break the dashboard
            failures[label] = _compact_error(exc)

    if not metric_rows:
        details = "; ".join(f"{name}: {error}" for name, error in failures.items())
        raise RuntimeError(f"Ни одна модель не смогла построить прогноз. {details}")

    metrics = pd.DataFrame(metric_rows).set_index("Метод").sort_values("RMSE")
    best_model = str(metrics.index[0])
    validation_frame = pd.DataFrame(validation_predictions, index=actual.index)
    future_frame = pd.DataFrame(future_predictions, index=future_index)

    residuals = actual.to_numpy(dtype=float) - validation_frame[best_model].to_numpy(dtype=float)
    lower_error, upper_error = np.quantile(residuals, [0.05, 0.95])
    best_future = future_frame[best_model].to_numpy(dtype=float)
    future_interval = pd.DataFrame(
        {
            "Нижняя граница": np.maximum(best_future + lower_error, np.finfo(float).tiny),
            "Верхняя граница": np.maximum(best_future + upper_error, np.finfo(float).tiny),
        },
        index=future_index,
    )

    # Quantiles can cross when the validation sample is pathological.
    future_interval = pd.DataFrame(
        {
            "Нижняя граница": future_interval.min(axis=1),
            "Верхняя граница": future_interval.max(axis=1),
        },
        index=future_index,
    )
    return ForecastRun(
        metrics=metrics,
        validation_actual=actual,
        validation_predictions=validation_frame,
        future_predictions=future_frame,
        future_interval=future_interval,
        best_model=best_model,
        failures=failures,
    )


def calculate_metrics(actual: np.ndarray, predicted: np.ndarray, anchor: float) -> dict[str, float]:
    """Calculate scale-dependent, percentage and directional metrics."""

    actual = np.asarray(actual, dtype=float)
    predicted = np.asarray(predicted, dtype=float)
    if actual.shape != predicted.shape or actual.ndim != 1:
        raise ValueError("Фактический и прогнозный ряды должны иметь одинаковую длину.")

    errors = actual - predicted
    mae = float(np.mean(np.abs(errors)))
    rmse = float(math.sqrt(np.mean(np.square(errors))))
    denominator = np.maximum(np.abs(actual), np.finfo(float).eps)
    mape = float(np.mean(np.abs(errors) / denominator) * 100)
    smape_denominator = np.maximum(np.abs(actual) + np.abs(predicted), np.finfo(float).eps)
    smape = float(np.mean(2 * np.abs(errors) / smape_denominator) * 100)
    nrmse = float(rmse / max(float(np.mean(np.abs(actual))), np.finfo(float).eps) * 100)

    actual_moves = np.sign(np.diff(np.r_[anchor, actual]))
    predicted_moves = np.sign(np.diff(np.r_[anchor, predicted]))
    directional_accuracy = float(np.mean(actual_moves == predicted_moves) * 100)
    return {
        "MAE": mae,
        "RMSE": rmse,
        "RMSE, %": nrmse,
        "MAPE, %": mape,
        "sMAPE, %": smape,
        "Направление, %": directional_accuracy,
    }


def make_future_index(last_timestamp: pd.Timestamp, interval: str, periods: int) -> pd.DatetimeIndex:
    """Build timestamps immediately following the last candle open time."""

    if interval not in INTERVAL_TO_DELTA:
        raise ValueError(f"Неизвестный интервал {interval!r}.")
    delta = INTERVAL_TO_DELTA[interval]
    start = pd.Timestamp(last_timestamp) + delta
    return pd.date_range(start=start, periods=periods, freq=delta)


def count_missing_candles(index: pd.DatetimeIndex, interval: str) -> int:
    """Estimate missing grid points without fabricating market data."""

    if len(index) < 2:
        return 0
    expected_ns = INTERVAL_TO_DELTA[interval].value
    diffs = np.diff(pd.DatetimeIndex(index).asi8)
    missing = np.maximum(np.rint(diffs / expected_ns).astype(int) - 1, 0)
    return int(missing.sum())


def _validate_close(close: pd.Series) -> pd.Series:
    if not isinstance(close, pd.Series):
        close = pd.Series(close)
    series = pd.to_numeric(close, errors="coerce").astype(float)
    if series.isna().any() or not np.isfinite(series.to_numpy()).all():
        raise ValueError("В ценах закрытия есть пропуски или бесконечные значения.")
    if (series <= 0).any():
        raise ValueError("Цены закрытия должны быть положительными.")
    if not isinstance(series.index, pd.DatetimeIndex):
        raise ValueError("Для прогноза нужен временной DatetimeIndex.")
    if series.index.has_duplicates or not series.index.is_monotonic_increasing:
        raise ValueError("Временной индекс должен быть отсортирован и не содержать дубликатов.")
    return series


def _forecast_model(
    key: str,
    values: np.ndarray,
    horizon: int,
    settings: ForecastSettings,
) -> np.ndarray:
    forecasters: dict[str, Callable[[np.ndarray, int, ForecastSettings], np.ndarray]] = {
        "naive": _forecast_naive,
        "moving_average": _forecast_moving_average,
        "holt": _forecast_holt,
        "arima": _forecast_arima,
        "ridge": _forecast_ridge,
        "random_forest": _forecast_random_forest,
    }
    return forecasters[key](np.asarray(values, dtype=float), horizon, settings)


def _forecast_naive(
    values: np.ndarray, horizon: int, settings: ForecastSettings
) -> np.ndarray:
    del settings
    return np.repeat(values[-1], horizon).astype(float)


def _forecast_moving_average(
    values: np.ndarray, horizon: int, settings: ForecastSettings
) -> np.ndarray:
    history = list(values.astype(float))
    window = min(settings.moving_average_window, len(history))
    predictions: list[float] = []
    for _ in range(horizon):
        prediction = float(np.mean(history[-window:]))
        predictions.append(prediction)
        history.append(prediction)
    return np.asarray(predictions)


def _forecast_holt(
    values: np.ndarray, horizon: int, settings: ForecastSettings
) -> np.ndarray:
    sample = values[-settings.max_statistical_points :]
    if len(sample) < 10:
        raise ValueError("Holt требует минимум 10 наблюдений.")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        fitted = ExponentialSmoothing(
            sample,
            trend="add",
            damped_trend=True,
            initialization_method="estimated",
        ).fit(optimized=True)
    return np.maximum(np.asarray(fitted.forecast(horizon), dtype=float), np.finfo(float).tiny)


def _forecast_arima(
    values: np.ndarray, horizon: int, settings: ForecastSettings
) -> np.ndarray:
    sample = np.log(values[-settings.max_statistical_points :])
    if len(sample) < 30:
        raise ValueError("ARIMA требует минимум 30 наблюдений.")

    best_fit = None
    best_aic = math.inf
    candidate_orders = ((1, 1, 0), (0, 1, 1), (1, 1, 1), (2, 1, 1))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for order in candidate_orders:
            try:
                fitted = ARIMA(
                    sample,
                    order=order,
                    enforce_stationarity=False,
                    enforce_invertibility=False,
                ).fit()
            except Exception:
                continue
            if np.isfinite(fitted.aic) and fitted.aic < best_aic:
                best_aic = float(fitted.aic)
                best_fit = fitted
    if best_fit is None:
        raise RuntimeError("ARIMA не сошлась ни для одного порядка.")

    log_forecast = np.asarray(best_fit.forecast(steps=horizon), dtype=float)
    return np.exp(np.clip(log_forecast, -700, 700))


def _forecast_ridge(
    values: np.ndarray, horizon: int, settings: ForecastSettings
) -> np.ndarray:
    model = make_pipeline(StandardScaler(), Ridge(alpha=2.0))
    return _forecast_returns_model(model, values, horizon, settings.lags)


def _forecast_random_forest(
    values: np.ndarray, horizon: int, settings: ForecastSettings
) -> np.ndarray:
    model = RandomForestRegressor(
        n_estimators=240,
        max_depth=8,
        min_samples_leaf=3,
        max_features=0.8,
        random_state=settings.random_state,
        n_jobs=-1,
    )
    return _forecast_returns_model(model, values, horizon, settings.lags)


def _forecast_returns_model(model: object, values: np.ndarray, horizon: int, lags: int) -> np.ndarray:
    log_values = np.log(values)
    returns = np.diff(log_values)
    if len(returns) <= lags + 10:
        raise ValueError(f"Модели по лагам нужно больше {lags + 11} наблюдений.")

    features = np.vstack([_return_features(returns[:position], lags) for position in range(lags, len(returns))])
    targets = returns[lags:]
    model.fit(features, targets)  # type: ignore[attr-defined]

    lower, upper = _reasonable_return_bounds(returns)
    history = list(returns.astype(float))
    last_log_price = float(log_values[-1])
    predictions: list[float] = []
    for _ in range(horizon):
        row = _return_features(np.asarray(history), lags).reshape(1, -1)
        next_return = float(model.predict(row)[0])  # type: ignore[attr-defined]
        next_return = float(np.clip(next_return, lower, upper))
        last_log_price += next_return
        predictions.append(float(np.exp(np.clip(last_log_price, -700, 700))))
        history.append(next_return)
    return np.asarray(predictions)


def _return_features(history: np.ndarray, lags: int) -> np.ndarray:
    recent = np.asarray(history[-lags:], dtype=float)
    short = recent[-min(5, len(recent)) :]
    return np.r_[
        recent,
        np.mean(short),
        np.std(short),
        np.sum(short),
        np.mean(recent),
        np.std(recent),
        np.sum(recent),
    ]


def _reasonable_return_bounds(returns: np.ndarray) -> tuple[float, float]:
    lower, upper = np.quantile(returns, [0.005, 0.995])
    lower = max(min(float(lower) * 1.5, -0.01), -0.50)
    upper = min(max(float(upper) * 1.5, 0.01), 0.50)
    return lower, upper


def _ensure_forecast(values: np.ndarray, horizon: int) -> np.ndarray:
    result = np.asarray(values, dtype=float).reshape(-1)
    if len(result) != horizon:
        raise RuntimeError(f"Модель вернула {len(result)} точек вместо {horizon}.")
    if not np.isfinite(result).all() or (result <= 0).any():
        raise RuntimeError("Модель вернула некорректные цены.")
    return result


def _compact_error(exc: Exception) -> str:
    message = " ".join(str(exc).split())
    return message[:220] or exc.__class__.__name__

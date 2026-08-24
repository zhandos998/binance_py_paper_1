"""Independent strategies that only consume already closed Futures candles."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Protocol

import numpy as np
import pandas as pd
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler


VALID_ACTIONS = {"LONG", "SHORT", "FLAT", "HOLD"}


@dataclass(frozen=True)
class TradingSignal:
    strategy_id: str
    strategy_name: str
    symbol: str
    action: str
    strength: float
    price: float
    stop_distance_pct: float
    take_profit_distance_pct: float
    bar_open_time: pd.Timestamp
    bar_close_time: pd.Timestamp
    reason: str
    indicators: dict[str, float]

    def __post_init__(self) -> None:
        if self.action not in VALID_ACTIONS:
            raise ValueError(f"Некорректное действие стратегии: {self.action}")
        if not 0 <= self.strength <= 1:
            raise ValueError("Сила сигнала должна быть от 0 до 1.")


class Strategy(Protocol):
    strategy_id: str
    name: str
    version: str
    minimum_bars: int

    def generate(self, symbol: str, candles: pd.DataFrame) -> TradingSignal:
        ...


class EMATrendStrategy:
    strategy_id = "ema_trend"
    name = "EMA Trend 24/96"
    version = "1.0.0"
    minimum_bars = 120

    def generate(self, symbol: str, candles: pd.DataFrame) -> TradingSignal:
        frame = _validated_frame(candles, self.minimum_bars)
        close = frame["close"]
        fast = float(close.ewm(span=24, adjust=False).mean().iloc[-1])
        slow = float(close.ewm(span=96, adjust=False).mean().iloc[-1])
        price = float(close.iloc[-1])
        atr = _atr(frame, 14)
        gap_in_atr = (fast - slow) / max(atr, np.finfo(float).eps)

        if gap_in_atr > 0.15 and price > fast:
            action = "LONG"
            reason = "EMA24 выше EMA96, закрытие выше быстрой EMA"
        elif gap_in_atr < -0.15 and price < fast:
            action = "SHORT"
            reason = "EMA24 ниже EMA96, закрытие ниже быстрой EMA"
        else:
            action = "HOLD"
            reason = "устойчивого EMA-тренда нет"
        return _signal(
            self,
            symbol,
            frame,
            action,
            min(abs(gap_in_atr) / 2, 1.0),
            atr,
            reason,
            {"ema_fast": fast, "ema_slow": slow, "atr": atr},
        )


class BollingerReversionStrategy:
    strategy_id = "bollinger_reversion"
    name = "Bollinger Mean Reversion"
    version = "1.0.0"
    minimum_bars = 120

    def generate(self, symbol: str, candles: pd.DataFrame) -> TradingSignal:
        frame = _validated_frame(candles, self.minimum_bars)
        close = frame["close"]
        mean = close.rolling(24).mean()
        std = close.rolling(24).std(ddof=0)
        price = float(close.iloc[-1])
        mean_last = float(mean.iloc[-1])
        std_last = float(std.iloc[-1])
        z_score = (price - mean_last) / max(std_last, np.finfo(float).eps)
        ema_fast = float(close.ewm(span=24, adjust=False).mean().iloc[-1])
        ema_slow = float(close.ewm(span=96, adjust=False).mean().iloc[-1])
        trend_fraction = abs(ema_fast - ema_slow) / price
        atr = _atr(frame, 14)

        if trend_fraction > 0.035:
            action = "HOLD"
            reason = "сильный тренд: mean-reversion вход заблокирован"
        elif z_score <= -2.0:
            action = "LONG"
            reason = "закрытие ниже нижней полосы Bollinger"
        elif z_score >= 2.0:
            action = "SHORT"
            reason = "закрытие выше верхней полосы Bollinger"
        elif abs(z_score) <= 0.25:
            action = "FLAT"
            reason = "цена вернулась к средней Bollinger"
        else:
            action = "HOLD"
            reason = "ожидание возврата к средней"
        return _signal(
            self,
            symbol,
            frame,
            action,
            min(abs(z_score) / 3, 1.0),
            atr,
            reason,
            {"z_score": z_score, "mean": mean_last, "atr": atr},
        )


class DonchianBreakoutStrategy:
    strategy_id = "donchian_breakout"
    name = "Donchian Breakout 48"
    version = "1.0.0"
    minimum_bars = 100

    def generate(self, symbol: str, candles: pd.DataFrame) -> TradingSignal:
        frame = _validated_frame(candles, self.minimum_bars)
        previous_upper = float(frame["high"].shift(1).rolling(48).max().iloc[-1])
        previous_lower = float(frame["low"].shift(1).rolling(48).min().iloc[-1])
        volume_reference = float(frame["volume"].shift(1).rolling(24).median().iloc[-1])
        volume_ratio = float(frame["volume"].iloc[-1]) / max(volume_reference, np.finfo(float).eps)
        price = float(frame["close"].iloc[-1])
        atr = _atr(frame, 14)

        if price > previous_upper and volume_ratio >= 1.10:
            action = "LONG"
            reason = "закрытие выше предыдущего Donchian high с подтверждением объёма"
            breakout = (price - previous_upper) / max(atr, np.finfo(float).eps)
        elif price < previous_lower and volume_ratio >= 1.10:
            action = "SHORT"
            reason = "закрытие ниже предыдущего Donchian low с подтверждением объёма"
            breakout = (previous_lower - price) / max(atr, np.finfo(float).eps)
        else:
            action = "HOLD"
            reason = "подтверждённого пробоя Donchian нет"
            breakout = 0.0
        return _signal(
            self,
            symbol,
            frame,
            action,
            min(max(breakout, 0.0), 1.0),
            atr,
            reason,
            {
                "donchian_high": previous_upper,
                "donchian_low": previous_lower,
                "volume_ratio": volume_ratio,
                "atr": atr,
            },
        )


class RidgeForecastStrategy:
    strategy_id = "ridge_forecast"
    name = "Ridge Return Forecast"
    version = "1.0.0"
    minimum_bars = 180
    lags = 24

    def generate(self, symbol: str, candles: pd.DataFrame) -> TradingSignal:
        frame = _validated_frame(candles, self.minimum_bars)
        prices = frame["close"].to_numpy(dtype=float)
        returns = np.diff(np.log(prices))
        features = np.vstack(
            [_return_features(returns[:position], self.lags) for position in range(self.lags, len(returns))]
        )
        targets = returns[self.lags :]
        model = make_pipeline(StandardScaler(), Ridge(alpha=2.0))
        model.fit(features, targets)
        predicted_return = float(
            model.predict(_return_features(returns, self.lags).reshape(1, -1))[0]
        )
        recent_volatility = float(np.std(returns[-96:]))
        threshold = max(0.0008, recent_volatility * 0.20)
        atr = _atr(frame, 14)

        if predicted_return > threshold:
            action = "LONG"
            reason = "Ridge ожидает положительную доходность выше порога"
        elif predicted_return < -threshold:
            action = "SHORT"
            reason = "Ridge ожидает отрицательную доходность ниже порога"
        else:
            action = "FLAT"
            reason = "прогноз Ridge не покрывает порог шума"
        return _signal(
            self,
            symbol,
            frame,
            action,
            min(abs(predicted_return) / max(threshold * 3, np.finfo(float).eps), 1.0),
            atr,
            reason,
            {
                "predicted_return": predicted_return,
                "threshold": threshold,
                "recent_volatility": recent_volatility,
                "atr": atr,
            },
        )


def default_strategies() -> list[Strategy]:
    return [
        EMATrendStrategy(),
        BollingerReversionStrategy(),
        DonchianBreakoutStrategy(),
        RidgeForecastStrategy(),
    ]


def _signal(
    strategy: Any,
    symbol: str,
    frame: pd.DataFrame,
    action: str,
    strength: float,
    atr: float,
    reason: str,
    indicators: dict[str, float],
) -> TradingSignal:
    price = float(frame["close"].iloc[-1])
    atr_fraction = atr / price
    stop_distance = float(np.clip(atr_fraction * 1.5, 0.006, 0.04))
    return TradingSignal(
        strategy_id=strategy.strategy_id,
        strategy_name=strategy.name,
        symbol=symbol,
        action=action,
        strength=float(np.clip(strength, 0.0, 1.0)),
        price=price,
        stop_distance_pct=stop_distance,
        take_profit_distance_pct=min(stop_distance * 2.0, 0.08),
        bar_open_time=frame.index[-1],
        bar_close_time=pd.Timestamp(frame["close_time"].iloc[-1]),
        reason=reason,
        indicators={key: float(value) for key, value in indicators.items() if math.isfinite(value)},
    )


def _validated_frame(candles: pd.DataFrame, minimum_bars: int) -> pd.DataFrame:
    required = {"open", "high", "low", "close", "volume", "close_time"}
    missing = required.difference(candles.columns)
    if missing:
        raise ValueError(f"В свечах отсутствуют колонки: {', '.join(sorted(missing))}")
    if len(candles) < minimum_bars:
        raise ValueError(f"Стратегии нужно минимум {minimum_bars} закрытых свечей.")
    frame = candles.sort_index().copy()
    numeric = frame[["open", "high", "low", "close", "volume"]].to_numpy(dtype=float)
    if not np.isfinite(numeric).all() or (frame[["open", "high", "low", "close"]] <= 0).any().any():
        raise ValueError("Свечи содержат некорректные OHLCV значения.")
    if frame.index.has_duplicates:
        raise ValueError("Свечи содержат дубликаты времени.")
    return frame


def _atr(frame: pd.DataFrame, period: int) -> float:
    previous_close = frame["close"].shift(1)
    true_range = pd.concat(
        [
            frame["high"] - frame["low"],
            (frame["high"] - previous_close).abs(),
            (frame["low"] - previous_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    value = float(true_range.ewm(alpha=1 / period, adjust=False).mean().iloc[-1])
    if not math.isfinite(value) or value <= 0:
        raise ValueError("Не удалось рассчитать ATR.")
    return value


def _return_features(history: np.ndarray, lags: int) -> np.ndarray:
    recent = np.asarray(history[-lags:], dtype=float)
    short = recent[-6:]
    return np.r_[
        recent,
        np.mean(short),
        np.std(short),
        np.sum(short),
        np.mean(recent),
        np.std(recent),
        np.sum(recent),
    ]

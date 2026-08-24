"""Streamlit dashboard for comparing Binance price forecasts."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

from binance_client import BinanceAPIError, BinanceClient, SUPPORTED_INTERVALS
from forecasting import (
    ForecastRun,
    ForecastSettings,
    MODEL_LABELS,
    count_missing_candles,
    run_forecast,
)


INTERVAL_LABELS = {
    "1m": "1 минута",
    "3m": "3 минуты",
    "5m": "5 минут",
    "15m": "15 минут",
    "30m": "30 минут",
    "1h": "1 час",
    "2h": "2 часа",
    "4h": "4 часа",
    "6h": "6 часов",
    "8h": "8 часов",
    "12h": "12 часов",
    "1d": "1 день",
    "3d": "3 дня",
    "1w": "1 неделя",
}


@dataclass
class DashboardBundle:
    symbol: str
    interval: str
    candles: pd.DataFrame
    forecast: ForecastRun
    settings: ForecastSettings
    missing_candles: int


@st.cache_data(ttl=60, show_spinner=False)
def load_candles(symbol: str, interval: str, limit: int) -> pd.DataFrame:
    """Cache public candles briefly to reduce Binance request weight."""

    return BinanceClient().get_klines(symbol=symbol, interval=interval, limit=limit)


@st.cache_data(ttl=900, show_spinner=False)
def calculate_forecast(
    close: pd.Series,
    interval: str,
    selected_models: tuple[str, ...],
    settings: ForecastSettings,
) -> ForecastRun:
    return run_forecast(close, interval, selected_models, settings)


def main() -> None:
    st.set_page_config(
        page_title="Binance Forecast Lab",
        page_icon="📈",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    _inject_styles()

    st.title("Binance Forecast Lab")
    st.caption(
        "Сравнение моделей на закрытых свечах Binance Spot. "
        "Все времена указаны в UTC; API-ключ не нужен."
    )

    request = _render_sidebar()
    if request["submitted"]:
        _run_request(request)

    bundle: DashboardBundle | None = st.session_state.get("dashboard_bundle")
    if bundle is None:
        _render_welcome()
        return
    _render_dashboard(bundle)


def _render_sidebar() -> dict[str, object]:
    st.sidebar.header("Параметры")
    symbol = st.sidebar.text_input(
        "Торговая пара",
        value="BTCUSDT",
        help="Spot-символ Binance без разделителя, например ETHUSDT.",
    ).strip().upper()

    interval_options = [key for key in INTERVAL_LABELS if key in SUPPORTED_INTERVALS]
    interval = st.sidebar.selectbox(
        "Интервал свечи",
        options=interval_options,
        index=interval_options.index("1h"),
        format_func=lambda key: f"{INTERVAL_LABELS[key]} ({key})",
    )
    history_limit = st.sidebar.slider(
        "Глубина истории, свечей", min_value=300, max_value=3_000, value=900, step=100
    )
    horizon = st.sidebar.slider(
        "Горизонт прогноза, свечей", min_value=1, max_value=96, value=12, step=1
    )
    validation_size = st.sidebar.slider(
        "Контрольный отрезок, свечей", min_value=24, max_value=240, value=72, step=12
    )

    st.sidebar.subheader("Модели")
    selected_models = st.sidebar.multiselect(
        "Сравнить методы",
        options=list(MODEL_LABELS),
        default=list(MODEL_LABELS),
        format_func=lambda key: MODEL_LABELS[key],
        label_visibility="collapsed",
    )

    with st.sidebar.expander("Настройки моделей"):
        lags = st.slider(
            "Лаги для Ridge / Random Forest", min_value=5, max_value=60, value=24, step=1
        )
        moving_average_window = st.slider(
            "Окно скользящего среднего", min_value=3, max_value=60, value=12, step=1
        )
        st.caption("ARIMA автоматически выбирает лучший из четырёх небольших порядков по AIC.")

    submitted = st.sidebar.button("Загрузить и рассчитать", type="primary", width="stretch")
    st.sidebar.caption(
        "Расчёт ARIMA и Random Forest может занять несколько секунд. "
        "Приложение только читает публичные рыночные данные."
    )
    return {
        "submitted": submitted,
        "symbol": symbol,
        "interval": interval,
        "history_limit": history_limit,
        "horizon": horizon,
        "validation_size": validation_size,
        "selected_models": tuple(selected_models),
        "lags": lags,
        "moving_average_window": moving_average_window,
    }


def _run_request(request: dict[str, object]) -> None:
    selected_models = tuple(request["selected_models"])
    if not selected_models:
        st.sidebar.error("Выберите хотя бы одну модель.")
        return

    settings = ForecastSettings(
        horizon=int(request["horizon"]),
        validation_size=int(request["validation_size"]),
        lags=int(request["lags"]),
        moving_average_window=int(request["moving_average_window"]),
    )
    symbol = str(request["symbol"])
    interval = str(request["interval"])
    try:
        with st.spinner(f"Загружаю {symbol} и обучаю {len(selected_models)} моделей…"):
            candles = load_candles(symbol, interval, int(request["history_limit"]))
            missing = count_missing_candles(candles.index, interval)
            result = calculate_forecast(candles["close"], interval, selected_models, settings)
        st.session_state["dashboard_bundle"] = DashboardBundle(
            symbol=symbol,
            interval=interval,
            candles=candles,
            forecast=result,
            settings=settings,
            missing_candles=missing,
        )
    except (BinanceAPIError, ValueError, RuntimeError) as exc:
        st.error(str(exc))
    except Exception as exc:
        st.error(f"Непредвиденная ошибка расчёта: {exc}")


def _render_welcome() -> None:
    st.info("Выберите параметры слева и нажмите «Загрузить и рассчитать».")
    col1, col2, col3 = st.columns(3)
    with col1:
        st.subheader("1. Закрытые свечи")
        st.write("OHLCV загружается из публичного Binance Spot Data API; незакрытая свеча удаляется.")
    with col2:
        st.subheader("2. Честная проверка")
        st.write("Последний участок истории скрывается от моделей и используется только для метрик.")
    with col3:
        st.subheader("3. Будущий горизонт")
        st.write("Победитель выбирается по RMSE, затем каждая модель переобучается на всей истории.")


def _render_dashboard(bundle: DashboardBundle) -> None:
    data = bundle.candles
    forecast = bundle.forecast
    close = data["close"]
    last_price = float(close.iloc[-1])
    candle_change = (last_price / float(close.iloc[-2]) - 1) * 100
    history_change = (last_price / float(close.iloc[0]) - 1) * 100
    best_rmse = float(forecast.metrics.loc[forecast.best_model, "RMSE, %"])

    st.subheader(f"{bundle.symbol} · {bundle.interval}")
    metric_columns = st.columns(4)
    metric_columns[0].metric("Последнее закрытие", _format_price(last_price), f"{candle_change:+.2f}%")
    metric_columns[1].metric("Изменение за выборку", f"{history_change:+.2f}%")
    metric_columns[2].metric("Лучшая модель", forecast.best_model)
    metric_columns[3].metric("RMSE победителя", f"{best_rmse:.3f}%")
    st.caption(
        f"Последняя закрытая свеча: {data['close_time'].iloc[-1]:%Y-%m-%d %H:%M:%S} UTC · "
        f"История: {len(data):,} свечей"
    )

    if bundle.missing_candles:
        st.warning(
            f"В выбранной истории обнаружено примерно {bundle.missing_candles} пропущенных свечей. "
            "Модели не заполняют их искусственными ценами; интерпретируйте метрики осторожно."
        )
    if forecast.failures:
        with st.expander(f"Не рассчитано моделей: {len(forecast.failures)}"):
            for model, error in forecast.failures.items():
                st.write(f"• {model}: {error}")

    forecast_tab, validation_tab, market_tab, method_tab = st.tabs(
        ["Прогноз", "Проверка моделей", "Рынок и данные", "Как это устроено"]
    )
    with forecast_tab:
        _render_forecast_tab(bundle)
    with validation_tab:
        _render_validation_tab(bundle)
    with market_tab:
        _render_market_tab(bundle)
    with method_tab:
        _render_methodology(bundle)


def _render_forecast_tab(bundle: DashboardBundle) -> None:
    run = bundle.forecast
    last_close = float(bundle.candles["close"].iloc[-1])
    best_end = float(run.future_predictions[run.best_model].iloc[-1])
    projected_change = (best_end / last_close - 1) * 100

    st.plotly_chart(_forecast_figure(bundle), width="stretch", config={"displaylogo": False})
    st.caption(
        f"По победителю контрольной проверки цена в конце горизонта: {_format_price(best_end)} "
        f"({projected_change:+.2f}% к последнему закрытию). Это модельная оценка, не обещание результата."
    )

    table = run.future_predictions.copy()
    table.index.name = "Время открытия, UTC"
    st.dataframe(table.style.format(_format_price), width="stretch")
    st.download_button(
        "Скачать прогноз CSV",
        data=table.to_csv().encode("utf-8-sig"),
        file_name=f"{bundle.symbol}_{bundle.interval}_forecast.csv",
        mime="text/csv",
    )


def _render_validation_tab(bundle: DashboardBundle) -> None:
    run = bundle.forecast
    st.write(
        f"Модели обучены на первых {len(bundle.candles) - bundle.settings.validation_size} свечах "
        f"и одним многошаговым прогнозом восстановили последние {bundle.settings.validation_size}. "
        "Ни одна контрольная цена не попадала в обучение."
    )
    st.dataframe(
        run.metrics.style.format(
            {
                "MAE": _format_price,
                "RMSE": _format_price,
                "RMSE, %": "{:.3f}",
                "MAPE, %": "{:.3f}",
                "sMAPE, %": "{:.3f}",
                "Направление, %": "{:.1f}",
            }
        ),
        width="stretch",
    )
    st.plotly_chart(_validation_figure(bundle), width="stretch", config={"displaylogo": False})
    st.caption(
        "RMSE сильнее штрафует крупные ошибки; MAE показывает среднюю ошибку в единицах цены; "
        "MAPE и sMAPE — процентные ошибки; направление — доля правильно угаданных знаков изменения."
    )


def _render_market_tab(bundle: DashboardBundle) -> None:
    st.plotly_chart(_candlestick_figure(bundle), width="stretch", config={"displaylogo": False})
    display = bundle.candles.copy()
    display.index.name = "Открытие, UTC"
    st.dataframe(display.tail(300).sort_index(ascending=False), width="stretch")
    st.download_button(
        "Скачать свечи CSV",
        data=display.to_csv().encode("utf-8-sig"),
        file_name=f"{bundle.symbol}_{bundle.interval}_candles.csv",
        mime="text/csv",
    )


def _render_methodology(bundle: DashboardBundle) -> None:
    st.markdown(
        f"""
**Что прогнозируется.** Цена закрытия {bundle.symbol} на следующие
{bundle.settings.horizon} свечей интервала {bundle.interval}. Модели не видят стакан,
новости, комиссии, проскальзывание и ваши позиции.

**Методы.** Наивная модель повторяет последнюю цену; скользящее среднее рекурсивно
усредняет последние значения; Holt продолжает затухающий тренд; ARIMA моделирует
логарифм цены; Ridge и Random Forest прогнозируют лог-доходность по
{bundle.settings.lags} лагам и агрегатам доходности.

**Выбор победителя.** Последние {bundle.settings.validation_size} свечей являются
единым отложенным многошаговым тестом. Сортировка идёт по RMSE. После проверки модели
переобучаются на всех доступных закрытых свечах и строят будущий прогноз.

**Коридор.** Полупрозрачная область вокруг победителя — эмпирический 90%-коридор:
к будущему прогнозу добавлены 5-й и 95-й процентили ошибок на контрольном отрезке.
Это не строгий вероятностный доверительный интервал.

> Криптовалюты высоковолатильны. Этот дашборд предназначен для исследования данных,
> а не для автоматической торговли или персональной инвестиционной рекомендации.
"""
    )


def _forecast_figure(bundle: DashboardBundle) -> go.Figure:
    run = bundle.forecast
    history = bundle.candles["close"].tail(max(120, bundle.settings.horizon * 4))
    figure = go.Figure()
    figure.add_trace(
        go.Scatter(
            x=history.index,
            y=history,
            mode="lines",
            name="История",
            line={"color": "#94a3b8", "width": 2},
        )
    )
    figure.add_trace(
        go.Scatter(
            x=run.future_interval.index,
            y=run.future_interval["Верхняя граница"],
            mode="lines",
            line={"width": 0},
            hoverinfo="skip",
            showlegend=False,
        )
    )
    figure.add_trace(
        go.Scatter(
            x=run.future_interval.index,
            y=run.future_interval["Нижняя граница"],
            mode="lines",
            line={"width": 0},
            fill="tonexty",
            fillcolor="rgba(56, 189, 248, 0.16)",
            name="90% эмпирический коридор",
            hoverinfo="skip",
        )
    )
    palette = ["#38bdf8", "#f97316", "#a78bfa", "#22c55e", "#f43f5e", "#eab308"]
    for color, column in zip(palette, run.future_predictions.columns):
        is_best = column == run.best_model
        figure.add_trace(
            go.Scatter(
                x=run.future_predictions.index,
                y=run.future_predictions[column],
                mode="lines+markers" if is_best else "lines",
                name=f"{column}{' · лучший' if is_best else ''}",
                line={"color": color, "width": 3.5 if is_best else 1.6},
                opacity=1.0 if is_best else 0.76,
                hovertemplate="%{x|%Y-%m-%d %H:%M}<br>%{y:.8g}<extra>%{fullData.name}</extra>",
            )
        )
    figure.add_vline(x=history.index[-1], line_dash="dot", line_color="#64748b")
    return _base_layout(figure, "История и будущий прогноз", "Цена закрытия")


def _validation_figure(bundle: DashboardBundle) -> go.Figure:
    run = bundle.forecast
    figure = go.Figure()
    figure.add_trace(
        go.Scatter(
            x=run.validation_actual.index,
            y=run.validation_actual,
            mode="lines",
            name="Факт",
            line={"color": "#e2e8f0", "width": 3},
        )
    )
    palette = ["#38bdf8", "#f97316", "#a78bfa", "#22c55e", "#f43f5e", "#eab308"]
    for color, column in zip(palette, run.validation_predictions.columns):
        is_best = column == run.best_model
        figure.add_trace(
            go.Scatter(
                x=run.validation_predictions.index,
                y=run.validation_predictions[column],
                mode="lines",
                name=column,
                line={"color": color, "width": 3 if is_best else 1.5, "dash": "dash"},
                opacity=1.0 if is_best else 0.72,
            )
        )
    return _base_layout(figure, "Прогноз на отложенном участке", "Цена закрытия")


def _candlestick_figure(bundle: DashboardBundle) -> go.Figure:
    data = bundle.candles
    colors = np.where(data["close"] >= data["open"], "#22c55e", "#ef4444")
    figure = make_subplots(
        rows=2,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.04,
        row_heights=[0.76, 0.24],
    )
    figure.add_trace(
        go.Candlestick(
            x=data.index,
            open=data["open"],
            high=data["high"],
            low=data["low"],
            close=data["close"],
            name=bundle.symbol,
            increasing_line_color="#22c55e",
            decreasing_line_color="#ef4444",
        ),
        row=1,
        col=1,
    )
    figure.add_trace(
        go.Bar(x=data.index, y=data["volume"], marker_color=colors, name="Объём", opacity=0.65),
        row=2,
        col=1,
    )
    figure.update_layout(
        title="Свечи и объём",
        height=650,
        margin={"l": 10, "r": 10, "t": 55, "b": 10},
        hovermode="x unified",
        legend={"orientation": "h", "y": 1.03, "x": 0},
        xaxis_rangeslider_visible=False,
    )
    figure.update_yaxes(title_text="Цена", row=1, col=1)
    figure.update_yaxes(title_text="Объём", row=2, col=1)
    return figure


def _base_layout(figure: go.Figure, title: str, y_title: str) -> go.Figure:
    figure.update_layout(
        title=title,
        height=570,
        margin={"l": 10, "r": 10, "t": 55, "b": 10},
        hovermode="x unified",
        legend={"orientation": "h", "y": 1.03, "x": 0},
        xaxis={"title": "UTC"},
        yaxis={"title": y_title, "fixedrange": False},
    )
    return figure


def _format_price(value: float) -> str:
    value = float(value)
    absolute = abs(value)
    if absolute >= 1_000:
        return f"{value:,.2f}"
    if absolute >= 1:
        return f"{value:,.4f}"
    if absolute >= 0.01:
        return f"{value:.6f}"
    return f"{value:.8g}"


def _inject_styles() -> None:
    st.markdown(
        """
<style>
    .block-container {padding-top: 1.6rem; padding-bottom: 3rem;}
    [data-testid="stMetric"] {
        border: 1px solid rgba(148, 163, 184, 0.22);
        border-radius: 0.75rem;
        padding: 0.8rem 1rem;
        background: rgba(15, 23, 42, 0.16);
    }
</style>
""",
        unsafe_allow_html=True,
    )


if __name__ == "__main__":
    main()

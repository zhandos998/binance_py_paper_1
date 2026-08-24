"""Read-only Streamlit dashboard for paper and Binance Demo results."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from trading_config import TradingConfig
from trading_database import TradingDatabase


LOCAL_TIMEZONE = timezone(timedelta(hours=5))
DISPLAY_DATETIME_FORMAT = "%d.%m.%Y %H:%M:%S"
DATETIME_COLUMNS = frozenset(
    {
        "created_at",
        "updated_at",
        "started_at",
        "finished_at",
        "opened_at",
        "closed_at",
        "snapshot_time",
        "heartbeat_at",
        "bar_open_time",
        "bar_close_time",
        "opened_bar_time",
        "last_processed_bar_time",
        "signal_bar_open_time",
    }
)


@st.cache_resource
def _open_database(path: str) -> TradingDatabase:
    return TradingDatabase(path, read_only=True)


def main() -> None:
    st.set_page_config(
        page_title="Futures Strategy Monitor",
        page_icon="🧪",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    _styles()
    try:
        config = TradingConfig.from_env()
    except Exception as exc:
        st.error(f"Ошибка конфигурации: {exc}")
        st.stop()

    if not config.database_path.is_file():
        st.info("База ещё не создана. Сначала запустите run_trading_once.cmd.")
        st.stop()
    try:
        database = _open_database(str(config.database_path.resolve()))
    except Exception as exc:
        st.error(f"Не удалось открыть SQLite только для чтения: {exc}")
        st.stop()
    mode_label = "BINANCE DEMO" if config.mode == "testnet" else "PAPER"
    st.title(f"Futures Strategy Monitor · {mode_label}")
    st.caption(
        "USDⓈ-M perpetual · только USDT · независимые виртуальные портфели стратегий · "
        f"местное время {_local_timezone_label()}"
    )

    with st.sidebar:
        st.header("Управление")
        if st.button("Обновить данные", type="primary", width="stretch"):
            st.rerun()
        st.code(".venv\\Scripts\\python.exe trading_bot.py --loop", language="cmd")
        st.caption("Worker запускается отдельным процессом и записывает результаты в SQLite.")
        st.divider()
        st.subheader("Безопасность")
        if config.testnet_execution_active:
            st.warning(f"Demo-ордера включает только стратегия: {config.execution_strategy}")
            st.caption("Это тестовые средства. Для входа создаются биржевые STOP_MARKET и TAKE_PROFIT_MARKET.")
        elif config.mode == "testnet":
            st.info("Demo-данные включены, отправка ордеров выключена.")
        else:
            st.success("Только paper: API-ключи и ордера не используются.")
        st.caption(f"База: {config.database_path}")

    _live_dashboard(config, database)


@st.fragment(run_every="60s")
def _live_dashboard(config: TradingConfig, database: TradingDatabase) -> None:
    """Refresh live read-only metrics without restarting the whole app."""

    summaries = database.strategy_summary()
    if not summaries:
        st.info("Стратегии ещё не инициализированы. Запустите worker один раз.")
        return

    _summary_cards(config, database, summaries)
    overview, positions, universe, journal, settings = st.tabs(
        ["Результат", "Позиции и сделки", "Монеты", "Журнал", "Настройки"]
    )
    with overview:
        _overview(database, summaries)
    with positions:
        _positions_and_trades(database)
    with universe:
        _universe(database)
    with journal:
        _journal(database)
    with settings:
        _settings(config, database)


def _summary_cards(
    config: TradingConfig,
    database: TradingDatabase,
    summaries: list[dict[str, object]],
) -> None:
    initial = sum(float(row["initial_balance"]) for row in summaries)
    equity = sum(float(row["equity"]) for row in summaries)
    unrealized = sum(float(row["unrealized_pnl"]) for row in summaries)
    pnl = equity - initial
    return_pct = pnl / initial * 100 if initial else 0.0
    trades = sum(int(row["trades"]) for row in summaries)

    columns = st.columns(5)
    columns[0].metric("Начальный капитал", _usdt(initial))
    columns[1].metric("Текущая equity", _usdt(equity), f"{return_pct:+.2f}%")
    columns[2].metric("Итог", _usdt(pnl), delta_color="normal")
    columns[3].metric("Нереализованный PnL", _usdt(unrealized))
    columns[4].metric("Закрытых сделок", f"{trades}")

    last_run = database.frame("SELECT * FROM bot_runs ORDER BY run_id DESC LIMIT 1")
    lock = database.frame("SELECT * FROM worker_locks WHERE lock_name='trading_worker'")
    if not lock.empty:
        heartbeat = pd.to_datetime(lock.iloc[0]["heartbeat_at"], utc=True)
        age = (pd.Timestamp.now(tz="UTC") - heartbeat).total_seconds()
        stale_seconds = max(config.cycle_seconds * 3, 180)
        worker_state = (
            "работает"
            if age < stale_seconds
            else f"heartbeat устарел ({age:.0f} сек.)"
        )
    else:
        worker_state = "не запущен"
    if last_run.empty:
        st.caption(f"Worker: {worker_state} · торговых циклов ещё нет")
    else:
        row = last_run.iloc[0]
        st.caption(
            f"Worker: {worker_state} · последний цикл #{int(row['run_id'])}: {row['status']} · "
            f"сигналов {int(row['signals_count'])}, действий {int(row['actions_count'])} · "
            f"завершён {_format_datetime(row['finished_at'])}"
        )


def _overview(database: TradingDatabase, summaries: list[dict[str, object]]) -> None:
    leaderboard = pd.DataFrame(summaries)
    leaderboard = leaderboard.sort_values("return_pct", ascending=False)
    display = leaderboard.rename(
        columns={
            "name": "Стратегия",
            "initial_balance": "Старт, USDT",
            "balance": "Баланс, USDT",
            "equity": "Equity, USDT",
            "net_pnl": "PnL, USDT",
            "return_pct": "Доходность, %",
            "unrealized_pnl": "Unrealized, USDT",
            "open_positions": "Позиций",
            "trades": "Сделок",
            "win_rate_pct": "Win rate, %",
            "profit_factor": "Profit factor",
        }
    )
    keep = [
        "Стратегия",
        "Старт, USDT",
        "Equity, USDT",
        "PnL, USDT",
        "Доходность, %",
        "Позиций",
        "Сделок",
        "Win rate, %",
        "Profit factor",
    ]
    st.subheader("Стратегии")
    st.dataframe(
        display[keep].style.format(
            {
                "Старт, USDT": "{:,.2f}",
                "Equity, USDT": "{:,.2f}",
                "PnL, USDT": "{:+,.2f}",
                "Доходность, %": "{:+.2f}",
                "Win rate, %": "{:.1f}",
                "Profit factor": lambda value: "—" if pd.isna(value) else f"{value:.2f}",
            }
        ),
        width="stretch",
        hide_index=True,
    )

    equity = database.frame(
        """
        SELECT e.snapshot_time, e.strategy_id, e.equity, e.drawdown_pct, s.name
        FROM equity_snapshots e
        JOIN strategies s USING(strategy_id)
        ORDER BY e.snapshot_time
        """
    )
    if equity.empty:
        st.info("Кривые equity появятся после первого цикла worker.")
    else:
        equity["snapshot_time"] = pd.to_datetime(
            equity["snapshot_time"], utc=True, errors="coerce"
        ).dt.tz_convert(LOCAL_TIMEZONE)
        equity = equity.dropna(subset=["snapshot_time"])
        figure = go.Figure()
        for name, group in equity.groupby("name"):
            figure.add_trace(
                go.Scatter(
                    x=group["snapshot_time"],
                    y=group["equity"],
                    mode="lines",
                    name=str(name),
                )
            )
        figure.update_layout(
            title="Equity каждой стратегии",
            xaxis_title=f"Местное время ({_local_timezone_label()})",
            yaxis_title="USDT",
            hovermode="x unified",
            height=480,
            margin={"l": 10, "r": 10, "t": 55, "b": 10},
            legend={"orientation": "h", "y": 1.05},
        )
        figure.update_xaxes(
            tickformat="%d.%m.%Y\n%H:%M",
            hoverformat=DISPLAY_DATETIME_FORMAT,
        )
        st.plotly_chart(figure, width="stretch", config={"displaylogo": False})

    account = database.frame("SELECT * FROM account_snapshots ORDER BY snapshot_id")
    if not account.empty:
        first = float(account.iloc[0]["margin_balance"])
        latest = float(account.iloc[-1]["margin_balance"])
        col1, col2, col3 = st.columns(3)
        col1.metric("Demo account: стартовая equity", _usdt(first))
        col2.metric("Demo account: текущая equity", _usdt(latest))
        col3.metric("Demo account: результат", _usdt(latest - first))
        st.caption(
            "Фактический Demo account и виртуальные результаты стратегий показаны отдельно: "
            "позиции одного Binance-аккаунта физически не изолированы по алгоритмам."
        )


def _positions_and_trades(database: TradingDatabase) -> None:
    open_positions = database.frame(
        """
        SELECT p.*, s.name,
            CASE WHEN p.side='LONG'
                THEN p.quantity*(p.mark_price-p.entry_price)
                ELSE p.quantity*(p.entry_price-p.mark_price)
            END AS unrealized_pnl
        FROM paper_positions p
        JOIN strategies s USING(strategy_id)
        ORDER BY p.strategy_id, p.symbol
        """
    )
    st.subheader("Открытые позиции")
    if open_positions.empty:
        st.info("Открытых paper-позиций нет.")
    else:
        display_positions, position_columns = _prepare_datetime_columns(open_positions)
        st.dataframe(
            display_positions,
            column_config=position_columns,
            width="stretch",
            hide_index=True,
        )

    trades = database.frame(
        """
        SELECT t.*, s.name
        FROM paper_trades t JOIN strategies s USING(strategy_id)
        ORDER BY trade_id DESC LIMIT 500
        """
    )
    st.subheader("Сделки (последние 500)")
    if trades.empty:
        st.info("Сделок пока нет.")
    else:
        display_trades, trade_columns = _prepare_datetime_columns(trades)
        st.dataframe(
            display_trades,
            column_config=trade_columns,
            width="stretch",
            hide_index=True,
        )
        st.download_button(
            "Скачать сделки CSV",
            data=trades.to_csv(index=False).encode("utf-8-sig"),
            file_name="paper_trades.csv",
            mime="text/csv",
        )


def _universe(database: TradingDatabase) -> None:
    members = database.frame(
        """
        SELECT u.*, s.created_at, s.environment
        FROM universe_members u
        JOIN universe_snapshots s USING(snapshot_id)
        WHERE u.snapshot_id=(SELECT MAX(snapshot_id) FROM universe_snapshots)
        ORDER BY u.selected DESC, u.score DESC
        """
    )
    if members.empty:
        st.info("Список монет появится после первого цикла worker.")
        return
    selected = members[members["selected"] == 1]
    st.subheader("Выбранные ликвидные USDT perpetual")
    st.dataframe(
        selected[
            [
                "symbol",
                "quote_volume",
                "spread_bps",
                "price_change_percent",
                "last_price",
                "score",
            ]
        ],
        width="stretch",
        hide_index=True,
    )
    with st.expander("Почему остальные контракты исключены"):
        rejected = members[members["selected"] == 0]
        st.dataframe(
            rejected[["symbol", "eligible", "quote_volume", "spread_bps", "reason"]],
            width="stretch",
            hide_index=True,
        )
    st.caption(
        f"Снимок: {_format_datetime(members.iloc[0]['created_at'])} · "
        f"среда данных: {members.iloc[0]['environment']}"
    )


def _journal(database: TradingDatabase) -> None:
    runs = database.frame("SELECT * FROM bot_runs ORDER BY run_id DESC LIMIT 100")
    events = database.frame("SELECT * FROM events ORDER BY event_id DESC LIMIT 500")
    orders = database.frame("SELECT * FROM testnet_orders ORDER BY local_order_id DESC LIMIT 200")
    algo_orders = database.frame(
        "SELECT * FROM testnet_algo_orders ORDER BY local_algo_id DESC LIMIT 200"
    )
    st.subheader("Циклы worker")
    display_runs, run_columns = _prepare_datetime_columns(runs)
    st.dataframe(
        display_runs,
        column_config=run_columns,
        width="stretch",
        hide_index=True,
    )
    st.subheader("События и риск-блокировки")
    display_events, event_columns = _prepare_datetime_columns(events)
    st.dataframe(
        display_events,
        column_config=event_columns,
        width="stretch",
        hide_index=True,
    )
    if not orders.empty:
        st.subheader("Demo/Testnet ордера")
        safe_orders, order_columns = _prepare_datetime_columns(
            orders.drop(columns=["raw_json"], errors="ignore")
        )
        st.dataframe(
            safe_orders,
            column_config=order_columns,
            width="stretch",
            hide_index=True,
        )
    if not algo_orders.empty:
        st.subheader("Demo защитные Algo-ордера")
        safe_algo, algo_columns = _prepare_datetime_columns(
            algo_orders.drop(columns=["raw_json"], errors="ignore")
        )
        st.dataframe(
            safe_algo,
            column_config=algo_columns,
            width="stretch",
            hide_index=True,
        )


def _settings(config: TradingConfig, database: TradingDatabase) -> None:
    st.subheader("Активная конфигурация")
    safe = pd.DataFrame(
        [
            {"Параметр": key, "Значение": str(value)}
            for key, value in config.safe_summary().items()
        ]
    )
    st.dataframe(safe, width="stretch", hide_index=True)
    st.markdown(
        """
**Как считается результат.** 5000 USDT делятся поровну между четырьмя виртуальными
портфелями. Поэтому общий PnL можно суммировать, а стратегии сравниваются по процентной
доходности. Комиссия и adverse slippage учитываются; funding и ликвидационная цена в
текущем paper-MVP не моделируются.

**Исполнение.** Сигнал строится только после закрытия свечи. Paper-вход использует её
финальную цену как приближение открытия следующей непрерывной свечи и добавляет
неблагоприятное проскальзывание. Если SL и TP пересечены одной OHLC-свечой, первым
считается stop-loss.

**Важно.** Demo/Testnet проверяет код и дисциплину риска, но искусственная ликвидность
не доказывает будущую прибыль на реальном рынке. Production-ордера кодом запрещены.
"""
    )
    counts = database.frame(
        """
        SELECT
            (SELECT COUNT(*) FROM signals) AS signals,
            (SELECT COUNT(*) FROM paper_trades) AS trades,
            (SELECT COUNT(*) FROM equity_snapshots) AS equity_points,
            (SELECT COUNT(*) FROM events) AS events
        """
    )
    st.dataframe(counts, width="stretch", hide_index=True)


def _format_datetime(value: object) -> str:
    if value is None or pd.isna(value):
        return "—"
    timestamp = pd.to_datetime(value, utc=True, errors="coerce")
    if pd.isna(timestamp):
        return "—"
    return timestamp.tz_convert(LOCAL_TIMEZONE).strftime(DISPLAY_DATETIME_FORMAT)


def _prepare_datetime_columns(
    frame: pd.DataFrame,
) -> tuple[pd.DataFrame, dict[str, object]]:
    display = frame.copy()
    column_config: dict[str, object] = {}
    for column in DATETIME_COLUMNS.intersection(display.columns):
        display[column] = pd.to_datetime(
            display[column],
            utc=True,
            errors="coerce",
        ).dt.tz_convert(LOCAL_TIMEZONE)
        column_config[column] = st.column_config.DatetimeColumn(
            format="DD.MM.YYYY HH:mm:ss",
        )
    return display, column_config


def _local_timezone_label() -> str:
    offset = datetime.now(LOCAL_TIMEZONE).utcoffset()
    total_minutes = int((offset.total_seconds() if offset is not None else 0) / 60)
    sign = "+" if total_minutes >= 0 else "-"
    hours, minutes = divmod(abs(total_minutes), 60)
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


def _usdt(value: float) -> str:
    return f"{float(value):+,.2f} USDT" if value < 0 else f"{float(value):,.2f} USDT"


def _styles() -> None:
    st.markdown(
        """
<style>
    .block-container {padding-top: 1.5rem; padding-bottom: 3rem;}
    [data-testid="stMetric"] {
        border: 1px solid rgba(148, 163, 184, 0.22);
        border-radius: 0.75rem;
        padding: 0.75rem 1rem;
    }
</style>
""",
        unsafe_allow_html=True,
    )


if __name__ == "__main__":
    main()

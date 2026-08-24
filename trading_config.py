"""Configuration and hard safety rails for the futures test project."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path

from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parent
PRODUCTION_FUTURES_URL = "https://fapi.binance.com"
TESTNET_FUTURES_URL = "https://demo-fapi.binance.com"
VALID_EXECUTION_STRATEGIES = {
    "ema_trend",
    "bollinger_reversion",
    "donchian_breakout",
    "ridge_forecast",
}
DEFAULT_CORE_BASE_ASSETS = (
    "BTC",
    "ETH",
    "BNB",
    "SOL",
    "XRP",
    "DOGE",
    "ADA",
    "LINK",
    "LTC",
    "BCH",
    "TRX",
    "DOT",
    "AVAX",
    "ZEC",
    "ETC",
    "NEAR",
    "APT",
    "ARB",
    "OP",
    "SUI",
)


def _as_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on", "да"}


def _as_int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)).strip())


def _as_float(name: str, default: float) -> float:
    return float(os.getenv(name, str(default)).strip())


def _as_assets(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = os.getenv(name)
    if raw is None:
        return default
    return tuple(dict.fromkeys(part.strip().upper() for part in raw.split(",") if part.strip()))


@dataclass(frozen=True)
class TradingConfig:
    """Runtime settings loaded from a local, ignored ``.env`` file."""

    mode: str = "paper"
    database_path: Path = PROJECT_ROOT / "data" / "trading.db"
    market_base_url: str = PRODUCTION_FUTURES_URL
    testnet_base_url: str = TESTNET_FUTURES_URL
    api_key: str = ""
    api_secret: str = ""
    enable_testnet_orders: bool = False
    testnet_confirmation: str = ""
    execution_strategy: str = ""

    initial_capital_usdt: float = 5_000.0
    timeframe: str = "1h"
    candle_limit: int = 300
    cycle_seconds: int = 60
    universe_refresh_minutes: int = 240
    universe_size: int = 10
    min_quote_volume_usdt: float = 50_000_000.0
    max_spread_bps: float = 12.0
    min_listing_days: int = 30
    core_base_assets: tuple[str, ...] = DEFAULT_CORE_BASE_ASSETS

    leverage: int = 2
    risk_per_trade: float = 0.0025
    max_margin_fraction: float = 0.15
    max_positions_per_strategy: int = 3
    taker_fee_rate: float = 0.0004
    slippage_bps: float = 2.0
    max_daily_loss_pct: float = 0.02
    max_total_drawdown_pct: float = 0.05

    @classmethod
    def from_env(cls, env_path: str | Path | None = None) -> "TradingConfig":
        path = Path(env_path) if env_path else PROJECT_ROOT / ".env"
        load_dotenv(path, override=False)
        raw_db_path = Path(os.getenv("TRADING_DATABASE", "data/trading.db"))
        if not raw_db_path.is_absolute():
            raw_db_path = PROJECT_ROOT / raw_db_path

        config = cls(
            mode=os.getenv("TRADING_MODE", "paper").strip().lower(),
            database_path=raw_db_path,
            market_base_url=os.getenv("FUTURES_MARKET_BASE_URL", PRODUCTION_FUTURES_URL).rstrip("/"),
            testnet_base_url=os.getenv("BINANCE_TESTNET_BASE_URL", TESTNET_FUTURES_URL).rstrip("/"),
            api_key=os.getenv("BINANCE_TESTNET_API_KEY", "").strip(),
            api_secret=os.getenv("BINANCE_TESTNET_API_SECRET", "").strip(),
            enable_testnet_orders=_as_bool("ENABLE_TESTNET_ORDERS", False),
            testnet_confirmation=os.getenv("TESTNET_ORDER_CONFIRMATION", "").strip(),
            execution_strategy=os.getenv("EXECUTION_STRATEGY", "").strip(),
            initial_capital_usdt=_as_float("INITIAL_CAPITAL_USDT", 5_000.0),
            timeframe=os.getenv("TRADING_TIMEFRAME", "1h").strip(),
            candle_limit=_as_int("TRADING_CANDLE_LIMIT", 300),
            cycle_seconds=_as_int("TRADING_CYCLE_SECONDS", 60),
            universe_refresh_minutes=_as_int("UNIVERSE_REFRESH_MINUTES", 240),
            universe_size=_as_int("UNIVERSE_SIZE", 10),
            min_quote_volume_usdt=_as_float("MIN_QUOTE_VOLUME_USDT", 50_000_000.0),
            max_spread_bps=_as_float("MAX_SPREAD_BPS", 12.0),
            min_listing_days=_as_int("MIN_LISTING_DAYS", 30),
            core_base_assets=_as_assets("CORE_BASE_ASSETS", DEFAULT_CORE_BASE_ASSETS),
            leverage=_as_int("LEVERAGE", 2),
            risk_per_trade=_as_float("RISK_PER_TRADE", 0.0025),
            max_margin_fraction=_as_float("MAX_MARGIN_FRACTION", 0.15),
            max_positions_per_strategy=_as_int("MAX_POSITIONS_PER_STRATEGY", 3),
            taker_fee_rate=_as_float("TAKER_FEE_RATE", 0.0004),
            slippage_bps=_as_float("SLIPPAGE_BPS", 2.0),
            max_daily_loss_pct=_as_float("MAX_DAILY_LOSS_PCT", 0.02),
            max_total_drawdown_pct=_as_float("MAX_TOTAL_DRAWDOWN_PCT", 0.05),
        )
        config.validate()
        return config

    @property
    def credentials_present(self) -> bool:
        return bool(self.api_key and self.api_secret)

    @property
    def testnet_execution_active(self) -> bool:
        return (
            self.mode == "testnet"
            and self.enable_testnet_orders
            and self.credentials_present
            and self.testnet_confirmation == "I_UNDERSTAND_TESTNET_ONLY"
            and bool(self.execution_strategy)
        )

    def validate(self) -> None:
        if self.mode not in {"paper", "testnet"}:
            raise ValueError("TRADING_MODE может быть только paper или testnet; live намеренно запрещён.")
        if self.testnet_base_url != TESTNET_FUTURES_URL:
            raise ValueError(
                f"BINANCE_TESTNET_BASE_URL должен быть строго {TESTNET_FUTURES_URL}; "
                "боевой торговый endpoint запрещён."
            )
        if self.enable_testnet_orders and self.mode != "testnet":
            raise ValueError("ENABLE_TESTNET_ORDERS разрешён только при TRADING_MODE=testnet.")
        if self.enable_testnet_orders and not self.credentials_present:
            raise ValueError("Для тестовых ордеров нужны оба BINANCE_TESTNET_API_* значения.")
        if self.enable_testnet_orders and self.testnet_confirmation != "I_UNDERSTAND_TESTNET_ONLY":
            raise ValueError(
                "Для тестовых ордеров задайте TESTNET_ORDER_CONFIRMATION=I_UNDERSTAND_TESTNET_ONLY."
            )
        if self.enable_testnet_orders and not self.execution_strategy:
            raise ValueError("Для тестовых ордеров укажите ровно одну EXECUTION_STRATEGY.")
        if self.enable_testnet_orders and self.execution_strategy not in VALID_EXECUTION_STRATEGIES:
            allowed = ", ".join(sorted(VALID_EXECUTION_STRATEGIES))
            raise ValueError(f"Неизвестная EXECUTION_STRATEGY. Допустимо: {allowed}.")
        if self.initial_capital_usdt <= 0:
            raise ValueError("INITIAL_CAPITAL_USDT должен быть положительным.")
        if self.timeframe not in {"1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "1d"}:
            raise ValueError("Неподдерживаемый TRADING_TIMEFRAME.")
        if not 180 <= self.candle_limit <= 1_000:
            raise ValueError("TRADING_CANDLE_LIMIT должен быть от 180 до 1000 для всех стратегий.")
        if not 30 <= self.cycle_seconds <= 3_600:
            raise ValueError("TRADING_CYCLE_SECONDS должен быть от 30 до 3600.")
        if not 1 <= self.universe_size <= 30:
            raise ValueError("UNIVERSE_SIZE должен быть от 1 до 30.")
        if not self.core_base_assets:
            raise ValueError("CORE_BASE_ASSETS не может быть пустым.")
        if not 1 <= self.leverage <= 3:
            raise ValueError("В этом проекте LEVERAGE ограничен диапазоном 1–3.")
        if not 0 < self.risk_per_trade <= 0.02:
            raise ValueError("RISK_PER_TRADE должен быть больше 0 и не выше 0.02.")
        if not 0 < self.max_margin_fraction <= 0.25:
            raise ValueError("MAX_MARGIN_FRACTION должен быть больше 0 и не выше 0.25.")
        if not 1 <= self.max_positions_per_strategy <= 5:
            raise ValueError("MAX_POSITIONS_PER_STRATEGY должен быть от 1 до 5.")
        if not 0 <= self.taker_fee_rate <= 0.002:
            raise ValueError("Некорректный TAKER_FEE_RATE.")
        if not 0 <= self.slippage_bps <= 20:
            raise ValueError("SLIPPAGE_BPS должен быть от 0 до 20.")
        if not 0 < self.max_daily_loss_pct <= 0.10:
            raise ValueError("MAX_DAILY_LOSS_PCT должен быть больше 0 и не выше 0.10.")
        if not 0 < self.max_total_drawdown_pct <= 0.30:
            raise ValueError("MAX_TOTAL_DRAWDOWN_PCT должен быть больше 0 и не выше 0.30.")

    def safe_summary(self) -> dict[str, object]:
        """Return dashboard-safe settings without credentials."""

        return {
            "Режим": self.mode,
            "Тестовые ордера": self.testnet_execution_active,
            "Стратегия исполнения": self.execution_strategy or "не выбрана",
            "Начальный капитал": self.initial_capital_usdt,
            "Таймфрейм": self.timeframe,
            "Монет в списке": self.universe_size,
            "Core-активов разрешено": len(self.core_base_assets),
            "Плечо": self.leverage,
            "Риск на сделку": self.risk_per_trade,
        }

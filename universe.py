"""Transparent selection of liquid USDT-margined perpetual contracts."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import math
from typing import Any

from futures_client import FuturesClient


STABLE_BASE_ASSETS = {
    "USDC",
    "FDUSD",
    "BUSD",
    "TUSD",
    "USDP",
    "DAI",
    "EUR",
    "EURI",
}


@dataclass(frozen=True)
class UniverseMember:
    symbol: str
    base_asset: str
    quote_volume: float
    last_price: float
    price_change_percent: float
    spread_bps: float
    onboard_date_ms: int
    min_notional: float
    score: float
    eligible: bool
    selected: bool
    reason: str

    def as_record(self) -> dict[str, Any]:
        return asdict(self)


def select_usdt_perpetuals(
    client: FuturesClient,
    *,
    size: int = 10,
    min_quote_volume: float = 50_000_000.0,
    max_spread_bps: float = 12.0,
    min_listing_days: int = 30,
    max_abs_change_percent: float = 35.0,
    allowed_base_assets: set[str] | None = None,
) -> list[UniverseMember]:
    """Rank transparent, liquid USDT perpetuals and mark the selected top N."""

    exchange = client.exchange_info()
    tickers = {row.get("symbol"): row for row in client.ticker_24h()}
    books = {row.get("symbol"): row for row in client.book_tickers()}
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1_000)
    minimum_age_ms = min_listing_days * 86_400_000
    candidates: list[UniverseMember] = []

    for item in exchange.get("symbols", []):
        if item.get("quoteAsset") != "USDT" or item.get("marginAsset") != "USDT":
            continue
        if item.get("contractType") != "PERPETUAL":
            continue
        if item.get("underlyingType") not in {None, "COIN"}:
            continue

        symbol = str(item.get("symbol", ""))
        base_asset = str(item.get("baseAsset", ""))
        ticker = tickers.get(symbol, {})
        book = books.get(symbol, {})
        quote_volume = _number(ticker.get("quoteVolume"))
        last_price = _number(ticker.get("lastPrice"))
        change = _number(ticker.get("priceChangePercent"))
        bid = _number(book.get("bidPrice"))
        ask = _number(book.get("askPrice"))
        spread_bps = _spread_bps(bid, ask)
        onboard_date = int(item.get("onboardDate") or 0)
        min_notional = _minimum_notional(item)

        reasons: list[str] = []
        if item.get("status") != "TRADING":
            reasons.append("контракт не торгуется")
        if base_asset in STABLE_BASE_ASSETS:
            reasons.append("base asset — стейблкоин")
        if allowed_base_assets is not None and base_asset not in allowed_base_assets:
            reasons.append("не входит в настроенный core-список")
        if onboard_date <= 0 or now_ms - onboard_date < minimum_age_ms:
            reasons.append(f"листинг моложе {min_listing_days} дней")
        if quote_volume < min_quote_volume:
            reasons.append("недостаточный объём 24h")
        if not math.isfinite(spread_bps) or spread_bps > max_spread_bps:
            reasons.append("широкий/неизвестный спред")
        if last_price <= 0:
            reasons.append("нет корректной цены")
        if abs(change) > max_abs_change_percent:
            reasons.append("аномальное изменение 24h")

        score = (
            math.log10(max(quote_volume, 1.0))
            - min(spread_bps, 100.0) / 25.0
            - abs(change) / 100.0
        )
        candidates.append(
            UniverseMember(
                symbol=symbol,
                base_asset=base_asset,
                quote_volume=quote_volume,
                last_price=last_price,
                price_change_percent=change,
                spread_bps=spread_bps,
                onboard_date_ms=onboard_date,
                min_notional=min_notional,
                score=score,
                eligible=not reasons,
                selected=False,
                reason="; ".join(reasons) if reasons else "прошёл фильтры",
            )
        )

    eligible = sorted(
        (member for member in candidates if member.eligible),
        key=lambda member: (member.score, member.quote_volume),
        reverse=True,
    )
    selected_symbols = {member.symbol for member in eligible[:size]}
    result = [
        UniverseMember(**{**member.as_record(), "selected": member.symbol in selected_symbols})
        for member in candidates
    ]
    return sorted(
        result,
        key=lambda member: (member.selected, member.eligible, member.score),
        reverse=True,
    )


def selected_symbols(members: list[UniverseMember]) -> list[str]:
    return [member.symbol for member in members if member.selected]


def _minimum_notional(symbol_info: dict[str, Any]) -> float:
    for item in symbol_info.get("filters", []):
        if item.get("filterType") == "MIN_NOTIONAL":
            return _number(item.get("notional"))
    return 0.0


def _spread_bps(bid: float, ask: float) -> float:
    if bid <= 0 or ask <= 0 or ask < bid:
        return math.inf
    midpoint = (bid + ask) / 2
    return (ask - bid) / midpoint * 10_000


def _number(value: Any) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return 0.0
    return result if math.isfinite(result) else 0.0

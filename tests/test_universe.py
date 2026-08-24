import math

from universe import select_usdt_perpetuals, selected_symbols


def _symbol(
    name: str,
    base: str,
    *,
    status: str = "TRADING",
    contract_type: str = "PERPETUAL",
    quote: str = "USDT",
    margin: str = "USDT",
    onboard: int = 1,
) -> dict:
    return {
        "symbol": name,
        "baseAsset": base,
        "quoteAsset": quote,
        "marginAsset": margin,
        "status": status,
        "contractType": contract_type,
        "onboardDate": onboard,
        "filters": [{"filterType": "MIN_NOTIONAL", "notional": "5"}],
    }


class FakeClient:
    def exchange_info(self) -> dict:
        return {
            "symbols": [
                _symbol("BTCUSDT", "BTC"),
                _symbol("ETHUSDT", "ETH"),
                _symbol("USDCUSDT", "USDC"),
                _symbol("NEWUSDT", "NEW", onboard=10**16),
                _symbol("PAUSEDUSDT", "PAUSED", status="BREAK"),
                _symbol("BADBOOKUSDT", "BADBOOK"),
                _symbol("BTCUSDT_QUARTER", "BTC", contract_type="CURRENT_QUARTER"),
                _symbol("BTCUSD_PERP", "BTC", quote="USD", margin="BTC"),
            ]
        }

    def ticker_24h(self) -> list[dict]:
        rows = []
        for symbol, volume, price in [
            ("BTCUSDT", "500000000", "100"),
            ("ETHUSDT", "400000000", "50"),
            ("USDCUSDT", "900000000", "1"),
            ("NEWUSDT", "900000000", "10"),
            ("PAUSEDUSDT", "900000000", "10"),
            ("BADBOOKUSDT", "900000000", "10"),
        ]:
            rows.append(
                {
                    "symbol": symbol,
                    "quoteVolume": volume,
                    "lastPrice": price,
                    "priceChangePercent": "1",
                }
            )
        return rows

    def book_tickers(self) -> list[dict]:
        return [
            {"symbol": "BTCUSDT", "bidPrice": "99.99", "askPrice": "100.01"},
            {"symbol": "ETHUSDT", "bidPrice": "49.99", "askPrice": "50.01"},
            {"symbol": "USDCUSDT", "bidPrice": "0.9999", "askPrice": "1.0001"},
            {"symbol": "NEWUSDT", "bidPrice": "9.999", "askPrice": "10.001"},
            {"symbol": "PAUSEDUSDT", "bidPrice": "9.999", "askPrice": "10.001"},
        ]


def test_universe_filters_and_ranks_only_liquid_usdt_perpetuals() -> None:
    members = select_usdt_perpetuals(
        FakeClient(),
        size=1,
        min_quote_volume=50_000_000,
        max_spread_bps=12,
        min_listing_days=30,
    )
    by_symbol = {member.symbol: member for member in members}

    assert selected_symbols(members) == ["BTCUSDT"]
    assert by_symbol["BTCUSDT"].eligible
    assert by_symbol["ETHUSDT"].eligible
    assert by_symbol["BTCUSDT"].min_notional == 5
    assert not by_symbol["USDCUSDT"].eligible
    assert not by_symbol["NEWUSDT"].eligible
    assert not by_symbol["PAUSEDUSDT"].eligible
    assert not by_symbol["BADBOOKUSDT"].eligible
    assert math.isinf(by_symbol["BADBOOKUSDT"].spread_bps)
    assert "BTCUSDT_QUARTER" not in by_symbol
    assert "BTCUSD_PERP" not in by_symbol
    assert members[0].symbol == "BTCUSDT"

"""Read-only validation of local Binance Futures Demo credentials and account mode."""

from __future__ import annotations

from futures_client import FuturesAPIError, FuturesClient
from trading_config import TradingConfig


def main() -> None:
    config = TradingConfig.from_env()
    if config.mode != "testnet":
        raise ValueError("В .env задайте TRADING_MODE=testnet.")
    if not config.credentials_present:
        raise ValueError("В .env отсутствуют BINANCE_TESTNET_API_KEY/API_SECRET.")

    client = FuturesClient(
        base_url=config.testnet_base_url,
        api_key=config.api_key,
        api_secret=config.api_secret,
        allow_testnet_orders=False,
    )
    offset = client.sync_time()
    account = client.account_info()
    if not bool(account.get("canTrade")):
        raise FuturesAPIError("Demo API key не имеет разрешения Futures trade.")
    if client.position_mode():
        raise FuturesAPIError("Нужен One-way Mode; сейчас включён Hedge Mode.")
    if client.multi_assets_mode():
        raise FuturesAPIError("Нужен Single-Asset Mode; сейчас включён Multi-Assets Mode.")
    balance = client.usdt_balance()
    open_positions = sum(
        abs(float(row.get("positionAmt", 0))) > 0 for row in client.positions()
    )
    print("Demo preflight: OK")
    print(f"USDT wallet balance: {float(balance.get('balance', 0)):.2f}")
    print(f"USDT available: {float(balance.get('availableBalance', 0)):.2f}")
    print(f"Open positions: {open_positions}")
    print(f"Clock offset: {offset} ms")
    print("No orders were sent.")


if __name__ == "__main__":
    main()

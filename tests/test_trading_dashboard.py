from __future__ import annotations

from datetime import timedelta, timezone

import pandas as pd

import trading_dashboard


def test_datetime_is_shown_in_local_human_format(monkeypatch) -> None:
    monkeypatch.setattr(trading_dashboard, "LOCAL_TIMEZONE", timezone(timedelta(hours=5)))

    assert (
        trading_dashboard._format_datetime("2026-08-23T20:07:07.956199+00:00")
        == "24.08.2026 01:07:07"
    )
    assert trading_dashboard._format_datetime(None) == "—"
    assert trading_dashboard._format_datetime("not-a-date") == "—"
    assert trading_dashboard._local_timezone_label() == "UTC+05:00"


def test_only_datetime_columns_are_formatted(monkeypatch) -> None:
    monkeypatch.setattr(trading_dashboard, "LOCAL_TIMEZONE", timezone(timedelta(hours=5)))
    source = pd.DataFrame(
        [
            {
                "created_at": "2026-08-23T20:07:07+00:00",
                "closed_at": None,
                "symbol": "BTCUSDT",
            }
        ]
    )

    display, column_config = trading_dashboard._prepare_datetime_columns(source)

    assert display.iloc[0]["created_at"].strftime("%d.%m.%Y %H:%M:%S") == (
        "24.08.2026 01:07:07"
    )
    assert pd.isna(display.iloc[0]["closed_at"])
    assert display.iloc[0]["symbol"] == "BTCUSDT"
    assert set(column_config) == {"created_at", "closed_at"}
    assert source.iloc[0]["created_at"] == "2026-08-23T20:07:07+00:00"

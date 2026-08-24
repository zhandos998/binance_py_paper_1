from __future__ import annotations

import hashlib
import json
import sqlite3

import pytest

import import_demo_state
from trading_config import TradingConfig
import verify_demo_state


def test_migration_manifest_binds_database_and_demo_key(tmp_path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    database = data_dir / "testnet.db"
    database.write_bytes(b"consistent-demo-state")
    manifest_path = data_dir / "migration_manifest.json"
    key = "demo-api-key"
    manifest_path.write_text(
        json.dumps(
            {
                "database_target": "data/testnet.db",
                "database_sha256": hashlib.sha256(database.read_bytes()).hexdigest(),
                "demo_api_key_sha256": hashlib.sha256(key.encode()).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    config = TradingConfig(database_path=database, api_key=key)
    monkeypatch.setattr(verify_demo_state, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(
        verify_demo_state, "MIGRATION_MANIFEST_FILE", manifest_path
    )

    verify_demo_state._verify_migration_manifest(config)

    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert payload["source_hash_verified_at"].endswith("+00:00")


def test_migration_manifest_rejects_different_demo_key(tmp_path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    database = data_dir / "testnet.db"
    database.write_bytes(b"state")
    manifest_path = data_dir / "migration_manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "database_target": "data/testnet.db",
                "database_sha256": hashlib.sha256(database.read_bytes()).hexdigest(),
                "demo_api_key_sha256": hashlib.sha256(b"original-key").hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(verify_demo_state, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(
        verify_demo_state, "MIGRATION_MANIFEST_FILE", manifest_path
    )

    with pytest.raises(RuntimeError, match="API key"):
        verify_demo_state._verify_migration_manifest(
            TradingConfig(database_path=database, api_key="other-key")
        )


def test_migration_sqlite_integrity_check(tmp_path) -> None:
    database = tmp_path / "migration.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE sample(value INTEGER)")
        connection.execute("INSERT INTO sample VALUES (1)")

    assert import_demo_state._sqlite_ok(database)

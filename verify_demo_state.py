"""Strictly reconcile local state with Binance Demo without a real order."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import socket
import uuid

from auto_update import UpdateLease
from background_control import _dashboard_online, _runtime
from trading_bot import (
    SAFETY_HALT_FILE,
    TradingEngine,
    WorkerLease,
    _persist_safety_halt,
)
from trading_config import PROJECT_ROOT, TradingConfig
from trading_database import TradingDatabase


MIGRATION_MANIFEST_FILE = PROJECT_ROOT / "data" / "migration_manifest.json"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _verify_migration_manifest(config: TradingConfig) -> None:
    if not MIGRATION_MANIFEST_FILE.is_file():
        return
    manifest = json.loads(MIGRATION_MANIFEST_FILE.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise RuntimeError("Повреждён migration_manifest.json.")
    target = (PROJECT_ROOT / str(manifest.get("database_target", ""))).resolve()
    if target != config.database_path.resolve():
        raise RuntimeError("Путь Demo-базы не совпадает с migration manifest.")
    key_hash = hashlib.sha256(config.api_key.encode("utf-8")).hexdigest()
    if key_hash != str(manifest.get("demo_api_key_sha256", "")):
        raise RuntimeError("Demo API key не совпадает с migration manifest.")
    if not manifest.get("source_hash_verified_at"):
        expected_hash = str(manifest.get("database_sha256", ""))
        if _sha256(config.database_path) != expected_hash:
            raise RuntimeError("Импортированная Demo-база изменилась до первой сверки.")
        manifest["source_hash_verified_at"] = datetime.now(timezone.utc).isoformat()
        temporary = MIGRATION_MANIFEST_FILE.with_name(
            f"{MIGRATION_MANIFEST_FILE.name}.{os.getpid()}.tmp"
        )
        temporary.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(temporary, MIGRATION_MANIFEST_FILE)


def main() -> int:
    config = TradingConfig.from_env()
    if not config.testnet_execution_active:
        raise RuntimeError("В .env должна быть полностью включена Binance Demo-конфигурация.")

    updater_lease = UpdateLease()
    if not updater_lease.acquire():
        raise RuntimeError("Сначала остановите auto-update.")
    database: TradingDatabase | None = None
    worker_lease: WorkerLease | None = None
    try:
        # Establish the persistent gate before checking runtime state, closing
        # the check/start race with the supervisor and manual --once commands.
        if not SAFETY_HALT_FILE.is_file():
            if not _persist_safety_halt(
                "Выполняется ручная строгая сверка Binance Demo."
            ):
                raise RuntimeError("Не удалось создать обязательный Demo safety-marker.")

        database = TradingDatabase(config.database_path)
        worker_id = f"verify-{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        worker_lease = WorkerLease(
            database,
            worker_id,
            max(config.cycle_seconds * 3, 180),
        )
        if not worker_lease.acquire():
            raise RuntimeError("Другой trading worker использует эту базу.")

        _, supervisor_running = _runtime()
        if supervisor_running or _dashboard_online():
            raise RuntimeError(
                "Для строгой сверки supervisor и dashboard должны быть остановлены."
            )

        _verify_migration_manifest(config)
        engine = TradingEngine(config, database=database)
        if worker_lease.lost.is_set():
            raise RuntimeError("DB lease потеряна во время строгой сверки.")
        if engine.testnet_executor is None:
            raise RuntimeError("Demo executor не активирован.")
        balance = engine.testnet_executor.preflight()
        snapshot = engine.testnet_executor.account_snapshot()
        positions = database.positions(config.execution_strategy)
        protections = database.testnet_algo_orders(active_only=True)
        if not _persist_safety_halt(
            "Строгая сверка Demo пройдена; перед запуском требуется явное подтверждение."
        ):
            raise RuntimeError("Не удалось сохранить обязательный Demo safety-marker.")

        print("Строгая сверка Demo: OK")
        print(f"USDT wallet: {snapshot['wallet_balance']:.2f}")
        print(f"USDT available: {balance['available_balance']:.2f}")
        print(f"Локальных/Demo позиций: {len(positions)}")
        print(f"Активных защитных Algo-ордеров: {len(protections)}")
        for row in positions:
            print(f"- {row['symbol']} {row['side']}")
        print("Реальный ордер не отправлялся; /order/test не попадает в matching engine.")
        print("Теперь запустите acknowledge_safety_halt.cmd, затем install_autostart.cmd.")
        return 0
    except Exception as exc:
        _persist_safety_halt(f"Строгая сверка Demo не пройдена: {exc}")
        raise
    finally:
        if database is not None:
            if worker_lease is not None:
                worker_lease.release()
            database.close()
        updater_lease.release()


if __name__ == "__main__":
    raise SystemExit(main())

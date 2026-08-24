"""Create a secret-free, SQLite-consistent Demo migration package."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import socket
import uuid

from auto_update import UpdateLease
from background_control import _dashboard_online, _runtime
from trading_bot import SAFETY_HALT_FILE, WorkerLease, _persist_safety_halt
from trading_config import PROJECT_ROOT, TradingConfig
from trading_database import TradingDatabase


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def main() -> int:
    config = TradingConfig.from_env()
    if config.mode != "testnet" or not config.testnet_execution_active:
        raise RuntimeError("Экспорт разрешён только для активной Binance Demo-конфигурации.")
    if not config.database_path.is_file():
        raise RuntimeError(f"Не найдена база: {config.database_path}")

    updater_lease = UpdateLease()
    if not updater_lease.acquire():
        raise RuntimeError("Сначала остановите auto-update через uninstall_autostart.cmd.")
    database: TradingDatabase | None = None
    worker_lease: WorkerLease | None = None
    try:
        # Freeze this PC before any runtime observation. The supervisor watches
        # this marker dynamically, and all direct workers check it at startup.
        if not SAFETY_HALT_FILE.is_file():
            if not _persist_safety_halt(
                "Demo-сессия экспортирована для переноса; этот ПК нельзя запускать "
                "одновременно с рабочим ПК."
            ):
                raise RuntimeError("Не удалось создать обязательный migration safety-marker.")

        database = TradingDatabase(config.database_path)
        worker_id = f"export-{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        worker_lease = WorkerLease(
            database,
            worker_id,
            max(config.cycle_seconds * 3, 180),
        )
        if not worker_lease.acquire():
            raise RuntimeError(
                "Другой worker ещё использует базу. Дождитесь полной остановки и повторите."
            )

        _, supervisor_running = _runtime()
        if supervisor_running or _dashboard_online():
            raise RuntimeError(
                "Сначала полностью остановите фон через uninstall_autostart.cmd."
            )

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        destination_dir = PROJECT_ROOT / "data" / "migration_exports" / stamp
        destination_dir.mkdir(parents=True, exist_ok=False)
        destination_db = destination_dir / config.database_path.name
        source_uri = f"{config.database_path.resolve().as_uri()}?mode=ro"

        def ensure_lease(status: int, remaining: int, total: int) -> None:
            del status, remaining, total
            if worker_lease is not None and worker_lease.lost.is_set():
                raise RuntimeError("DB lease потеряна во время экспорта.")

        with sqlite3.connect(source_uri, uri=True) as source, sqlite3.connect(
            destination_db
        ) as destination:
            source.backup(
                destination,
                pages=256,
                progress=ensure_lease,
            )
            # The lease protected the snapshot on the old PC, but it must not
            # look active after the database is copied to a different machine.
            destination.execute(
                "DELETE FROM worker_locks WHERE lock_name='trading_worker'"
            )
            destination.commit()
            result = destination.execute("PRAGMA integrity_check").fetchone()
            if not result or str(result[0]).lower() != "ok":
                raise RuntimeError("Проверка экспортированной SQLite-базы не пройдена.")

        shutil.copy2(SAFETY_HALT_FILE, destination_dir / SAFETY_HALT_FILE.name)
        try:
            relative_database = config.database_path.resolve().relative_to(
                PROJECT_ROOT.resolve()
            )
        except ValueError:
            relative_database = Path("data") / config.database_path.name
        manifest = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "database_target": str(relative_database).replace("\\", "/"),
            "database_file": destination_db.name,
            "database_sha256": _sha256(destination_db),
            "demo_api_key_sha256": hashlib.sha256(
                config.api_key.encode("utf-8")
            ).hexdigest(),
            "safety_marker": SAFETY_HALT_FILE.name,
            "contains_secrets": False,
        }
        (destination_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print("Пакет переноса создан:")
        print(destination_dir)
        print("В нём нет API key/secret и .env.")
        print("Скопируйте всю эту папку на рабочий компьютер.")
        return 0
    finally:
        if database is not None:
            if worker_lease is not None:
                worker_lease.release()
            database.close()
        updater_lease.release()


if __name__ == "__main__":
    raise SystemExit(main())

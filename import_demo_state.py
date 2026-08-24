"""Verify and import a secret-free Demo migration package."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys

from auto_update import UpdateLease
from background_control import _dashboard_online, _runtime, _worker_lock_active
from trading_bot import SAFETY_HALT_FILE, _persist_safety_halt
from trading_config import PROJECT_ROOT, TradingConfig


MIGRATION_MANIFEST_FILE = PROJECT_ROOT / "data" / "migration_manifest.json"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _sqlite_ok(path: Path) -> bool:
    uri = f"{path.resolve().as_uri()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as connection:
        result = connection.execute("PRAGMA integrity_check").fetchone()
    return bool(result and str(result[0]).lower() == "ok")


def main(package_argument: str) -> int:
    package = Path(package_argument.strip().strip('"')).expanduser().resolve()
    manifest_path = package / "manifest.json"
    if not package.is_dir() or not manifest_path.is_file():
        raise RuntimeError("В выбранной папке не найден manifest.json.")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("contains_secrets") is not False:
        raise RuntimeError("Некорректный migration manifest.")

    database_name = str(manifest.get("database_file", ""))
    source_database = (package / database_name).resolve()
    if source_database.parent != package or not source_database.is_file():
        raise RuntimeError("Файл базы из manifest отсутствует или имеет опасный путь.")
    expected_hash = str(manifest.get("database_sha256", ""))
    if len(expected_hash) != 64 or _sha256(source_database) != expected_hash:
        raise RuntimeError("SHA-256 базы не совпал с manifest.")
    if not _sqlite_ok(source_database):
        raise RuntimeError("SQLite integrity_check пакета не пройден.")

    config = TradingConfig.from_env()
    expected_key_hash = str(manifest.get("demo_api_key_sha256", ""))
    actual_key_hash = hashlib.sha256(config.api_key.encode("utf-8")).hexdigest()
    if not expected_key_hash or actual_key_hash != expected_key_hash:
        raise RuntimeError("В .env указан не тот Demo API key, с которого сделан экспорт.")

    raw_target = Path(str(manifest.get("database_target", "")))
    if raw_target.is_absolute() or not raw_target.parts:
        raise RuntimeError("Некорректный database_target в manifest.")
    destination = (PROJECT_ROOT / raw_target).resolve()
    data_root = (PROJECT_ROOT / "data").resolve()
    if destination.parent != data_root:
        raise RuntimeError("База миграции должна находиться непосредственно в папке data.")
    if config.database_path.resolve() != destination:
        raise RuntimeError(
            "TRADING_DATABASE в .env не совпадает с database_target из manifest."
        )

    updater_lease = UpdateLease()
    if not updater_lease.acquire():
        raise RuntimeError("Сначала остановите auto-update.")
    try:
        if not SAFETY_HALT_FILE.is_file():
            if not _persist_safety_halt(
                "Импортируется перенесённая Binance Demo-сессия."
            ):
                raise RuntimeError("Не удалось создать обязательный Demo safety-marker.")
        _, supervisor_running = _runtime()
        if supervisor_running or _dashboard_online() or _worker_lock_active():
            raise RuntimeError(
                "Перед импортом supervisor, dashboard и worker должны быть остановлены."
            )

        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            if _sha256(destination) != expected_hash:
                raise RuntimeError(
                    f"Файл {destination} уже существует и отличается. "
                    "Переместите его вручную, затем повторите импорт."
                )
        else:
            temporary = destination.with_name(
                f"{destination.name}.{os.getpid()}.migration.tmp"
            )
            shutil.copyfile(source_database, temporary)
            if _sha256(temporary) != expected_hash or not _sqlite_ok(temporary):
                temporary.unlink(missing_ok=True)
                raise RuntimeError("Проверка скопированной базы не пройдена.")
            os.replace(temporary, destination)

        marker_name = str(manifest.get("safety_marker", ""))
        source_marker = (package / marker_name).resolve()
        if source_marker.parent != package or not source_marker.is_file():
            raise RuntimeError("В пакете отсутствует обязательный safety-marker.")
        marker_payload = json.loads(source_marker.read_text(encoding="utf-8"))
        if (
            not isinstance(marker_payload, dict)
            or int(marker_payload.get("exit_code", 0)) != 78
        ):
            raise RuntimeError("Некорректный safety-marker в пакете.")
        marker_temporary = SAFETY_HALT_FILE.with_name(
            f"{SAFETY_HALT_FILE.name}.{os.getpid()}.tmp"
        )
        marker_temporary.write_text(
            json.dumps(marker_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(marker_temporary, SAFETY_HALT_FILE)

        imported_manifest = dict(manifest)
        imported_manifest["imported_at"] = datetime.now(timezone.utc).isoformat()
        manifest_temporary = MIGRATION_MANIFEST_FILE.with_name(
            f"{MIGRATION_MANIFEST_FILE.name}.{os.getpid()}.tmp"
        )
        manifest_temporary.write_text(
            json.dumps(imported_manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(manifest_temporary, MIGRATION_MANIFEST_FILE)
        print("Demo-сессия импортирована и оставлена под safety-блокировкой.")
        print("Теперь выполните check_testnet.cmd, затем verify_demo_state.cmd.")
        return 0
    finally:
        updater_lease.release()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Укажите папку migration package.")
    raise SystemExit(main(sys.argv[1]))

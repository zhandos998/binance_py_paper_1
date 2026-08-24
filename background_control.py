"""Console controls for the hidden background trading supervisor."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import urlopen
import webbrowser

from background_launcher import (
    DASHBOARD_URL,
    LOG_FILE,
    PROJECT_ROOT,
    STATUS_FILE,
    STOP_REQUEST_FILE,
    WORKER_STOP_FILE,
    pid_is_alive,
    read_json,
)
from trading_config import TradingConfig
from trading_database import TradingDatabase


STATUS_MAX_AGE_SECONDS = 20.0


def _console_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _dashboard_online() -> bool:
    try:
        with urlopen(f"{DASHBOARD_URL}/_stcore/health", timeout=1.5) as response:
            return response.status == 200 and response.read().strip() == b"ok"
    except (OSError, URLError):
        return False


def _runtime() -> tuple[dict | None, bool]:
    status = read_json(STATUS_FILE)
    if not status:
        return status, False
    try:
        process_id = int(status.get("supervisor_pid") or 0)
        updated_at = datetime.fromisoformat(str(status.get("updated_at", "")))
        if updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - updated_at).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return status, False
    fresh = -300.0 <= age <= STATUS_MAX_AGE_SECONDS
    return status, fresh and pid_is_alive(process_id)


def _write_stop_request(run_id: str) -> None:
    STOP_REQUEST_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = STOP_REQUEST_FILE.with_name(
        f"{STOP_REQUEST_FILE.name}.{os.getpid()}.tmp"
    )
    temporary.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "requested_at": datetime.now(timezone.utc).isoformat(),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    os.replace(temporary, STOP_REQUEST_FILE)


def start_background() -> int:
    status, running = _runtime()
    if running:
        print(f"Фоновая программа уже работает (PID {status['supervisor_pid']}).")
        print(f"Дашборд: {DASHBOARD_URL}")
        return 0
    if _dashboard_online():
        print("Уже работает обычный start_trading.cmd.")
        print("Сначала нажмите Ctrl+C в его окне, затем повторите start_background.cmd.")
        return 1

    venv_pythonw = PROJECT_ROOT / ".venv" / "Scripts" / "pythonw.exe"
    if os.name == "nt":
        pythonw = Path(getattr(sys, "_base_executable", sys.executable)).resolve().with_name(
            "pythonw.exe"
        )
    else:
        pythonw = Path(sys.executable).resolve()
    launcher = PROJECT_ROOT / "background_launcher.py"
    if not venv_pythonw.is_file() or not pythonw.is_file():
        print("Не найден .venv\\Scripts\\pythonw.exe. Сначала запустите setup.cmd.")
        return 1
    STOP_REQUEST_FILE.unlink(missing_ok=True)
    WORKER_STOP_FILE.unlink(missing_ok=True)
    previous_run_id = str(status.get("run_id", "")) if status else ""
    flags = 0
    kwargs: dict = {}
    if os.name == "nt":
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(
        [str(pythonw), str(launcher)],
        cwd=PROJECT_ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        close_fds=True,
        **kwargs,
    )

    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        current, current_running = _runtime()
        if (
            current_running
            and current
            and str(current.get("run_id", "")) != previous_run_id
        ):
            print(f"Фоновая программа запущена (PID {current['supervisor_pid']}).")
            print(f"Дашборд: {DASHBOARD_URL}")
            return 0
        time.sleep(0.4)
    print(f"Не удалось подтвердить запуск. Проверьте журнал: {LOG_FILE}")
    return 1


def stop_background() -> int:
    status, running = _runtime()
    if not running or not status:
        print("Фоновая программа уже остановлена.")
        return 0
    run_id = str(status.get("run_id", ""))
    if not run_id:
        print("Файл состояния повреждён; безопасная адресная остановка невозможна.")
        return 1
    _write_stop_request(run_id)
    print("Останавливаю worker и дашборд. Текущий цикл будет корректно завершён...")
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        _, still_running = _runtime()
        if not still_running:
            print("Фоновая программа остановлена.")
            return 0
        time.sleep(1)
    print(f"Остановка занимает слишком долго. Проверьте журнал: {LOG_FILE}")
    return 1


def _database_status() -> list[str]:
    result: list[str] = []
    try:
        config = TradingConfig.from_env()
        result.append(f"Режим: {config.mode.upper()}")
        if not config.database_path.is_file():
            result.append("База: ещё не создана")
            return result
        database = TradingDatabase(config.database_path, read_only=True)
        try:
            lock = database.frame(
                "SELECT worker_id, heartbeat_at FROM worker_locks WHERE lock_name='trading_worker'"
            )
            latest = database.frame(
                "SELECT run_id, status, finished_at, error FROM bot_runs ORDER BY run_id DESC LIMIT 1"
            )
        finally:
            database.close()
        if lock.empty:
            result.append("Worker heartbeat: отсутствует")
        else:
            heartbeat = datetime.fromisoformat(str(lock.iloc[0]["heartbeat_at"]))
            age = (datetime.now(timezone.utc) - heartbeat).total_seconds()
            result.append(f"Worker heartbeat: {age:.0f} сек. назад")
        if latest.empty:
            result.append("Последний цикл: ещё не выполнялся")
        else:
            row = latest.iloc[0]
            result.append(
                f"Последний цикл: #{int(row['run_id'])} {row['status']} ({row['finished_at']})"
            )
            if row.get("error"):
                result.append(f"Ошибка цикла: {str(row['error'])[:300]}")
    except Exception as exc:
        result.append(f"Не удалось прочитать состояние БД: {exc}")
    return result


def show_status() -> int:
    status, running = _runtime()
    if running and status:
        print(f"Supervisor: РАБОТАЕТ (PID {status['supervisor_pid']})")
        children = status.get("children", {})
        for name in ("worker", "dashboard"):
            child = children.get(name, {})
            state = "работает" if child.get("running") else "не работает"
            print(
                f"{name}: {state}; PID={child.get('pid')}; "
                f"перезапусков={child.get('restarts', 0)}"
            )
    elif status:
        print("Supervisor: ОСТАНОВЛЕН (файл состояния остался от прошлого запуска)")
    else:
        print("Supervisor: ОСТАНОВЛЕН")
    print(f"Dashboard: {'ONLINE' if _dashboard_online() else 'OFFLINE'} — {DASHBOARD_URL}")
    for line in _database_status():
        print(line)
    print(f"Журнал: {LOG_FILE}")
    return 0


def open_dashboard() -> int:
    if not _dashboard_online():
        print("Дашборд пока недоступен. Выполните status_background.cmd.")
        return 1
    webbrowser.open(DASHBOARD_URL)
    print(f"Открыт {DASHBOARD_URL}")
    return 0


def main() -> int:
    _console_utf8()
    parser = argparse.ArgumentParser(description="Background trading controls")
    parser.add_argument("command", choices={"start", "stop", "status", "open"})
    args = parser.parse_args()
    if args.command == "start":
        return start_background()
    if args.command == "stop":
        return stop_background()
    if args.command == "open":
        return open_dashboard()
    return show_status()


if __name__ == "__main__":
    raise SystemExit(main())

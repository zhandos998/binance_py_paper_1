"""Start the trading worker and local dashboard as one supervised application."""

from __future__ import annotations

import signal
import socket
import subprocess
import sys
import time
import os
import uuid
import webbrowser

from trading_config import TradingConfig
from trading_database import TradingDatabase


HOST = "127.0.0.1"
PORT = 8502


def _wait_for_dashboard(process: subprocess.Popen[bytes], timeout: float = 25.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and process.poll() is None:
        try:
            with socket.create_connection((HOST, PORT), timeout=0.4):
                return True
        except OSError:
            time.sleep(0.25)
    return False


def _stop(process: subprocess.Popen[bytes], graceful_timeout: float = 8.0) -> None:
    if process.poll() is not None:
        return
    try:
        if sys.platform == "win32":
            process.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            process.terminate()
        process.wait(timeout=graceful_timeout)
    except (OSError, subprocess.TimeoutExpired):
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()


def main() -> int:
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    worker_id = f"launcher-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    worker_environment = {**os.environ, "TRADING_WORKER_ID": worker_id}
    worker = subprocess.Popen(
        [sys.executable, "trading_bot.py", "--loop"],
        creationflags=flags,
        env=worker_environment,
    )
    dashboard = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "streamlit",
            "run",
            "trading_dashboard.py",
            f"--server.address={HOST}",
            f"--server.port={PORT}",
            "--server.headless=true",
            "--browser.gatherUsageStats=false",
        ],
        creationflags=flags,
    )
    try:
        if _wait_for_dashboard(dashboard):
            print(f"Dashboard: http://{HOST}:{PORT}", flush=True)
            webbrowser.open(f"http://{HOST}:{PORT}")
        else:
            print("Dashboard не запустился. Проверьте сообщения выше.", file=sys.stderr)
        while worker.poll() is None and dashboard.poll() is None:
            time.sleep(0.5)
        return worker.returncode or dashboard.returncode or 1
    except KeyboardInterrupt:
        print("\nОстановка worker и dashboard...")
        return 0
    finally:
        _stop(worker, graceful_timeout=30)
        _stop(dashboard)
        try:
            config = TradingConfig.from_env()
            database = TradingDatabase(config.database_path)
            database.release_worker_lock(worker_id)
            database.close()
        except Exception as exc:
            print(f"Не удалось проверить очистку worker lock: {exc}", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())

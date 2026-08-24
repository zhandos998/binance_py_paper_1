"""Hidden Windows supervisor for the trading worker and local dashboard."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import ctypes
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import Event, Thread
import time
from typing import Any, Callable
import uuid


PROJECT_ROOT = Path(__file__).resolve().parent
TESTNET_SAFETY_EXIT_CODE = 78
DATA_DIR = PROJECT_ROOT / "data"
LOG_DIR = PROJECT_ROOT / "logs"
STATUS_FILE = DATA_DIR / "background_status.json"
STOP_REQUEST_FILE = DATA_DIR / "background_stop.json"
WORKER_STOP_FILE = DATA_DIR / "background_worker.stop"
SAFETY_HALT_FILE = DATA_DIR / "testnet_safety_halt.json"
UPDATE_GATE_FILE = DATA_DIR / "auto_update_gate.json"
LOG_FILE = LOG_DIR / "background.log"
DASHBOARD_HOST = "127.0.0.1"
DASHBOARD_PORT = 8502
DASHBOARD_URL = f"http://{DASHBOARD_HOST}:{DASHBOARD_PORT}"


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JobBasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", ctypes.c_ulong),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_ulong),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_ulong),
        ("SchedulingClass", ctypes.c_ulong),
    ]


class _JobExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobBasicLimitInformation),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class WindowsJob:
    """Kill all supervised children if this supervisor disappears unexpectedly."""

    def __init__(self) -> None:
        self._handle: int | None = None
        if os.name != "nt":
            return
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        kernel32.SetInformationJobObject.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_ulong,
        ]
        kernel32.SetInformationJobObject.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int

        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
        limits = _JobExtendedLimitInformation()
        limits.BasicLimitInformation.LimitFlags = 0x00002000
        if not kernel32.SetInformationJobObject(
            handle,
            9,
            ctypes.byref(limits),
            ctypes.sizeof(limits),
        ):
            error = ctypes.get_last_error()
            kernel32.CloseHandle(handle)
            raise OSError(error, "SetInformationJobObject failed")
        self._handle = int(handle)

    def assign(self, process: subprocess.Popen[str]) -> None:
        if self._handle is None:
            return
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        kernel32.AssignProcessToJobObject.restype = ctypes.c_int
        process_handle = int(getattr(process, "_handle"))
        if not kernel32.AssignProcessToJobObject(
            ctypes.c_void_p(self._handle),
            ctypes.c_void_p(process_handle),
        ):
            raise OSError(ctypes.get_last_error(), "AssignProcessToJobObject failed")

    def close(self) -> None:
        if self._handle is None:
            return
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        kernel32.CloseHandle(ctypes.c_void_p(self._handle))
        self._handle = None


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _python_executable() -> Path:
    if os.name != "nt":
        return Path(sys.executable).resolve()
    executable = Path(getattr(sys, "_base_executable", sys.executable)).resolve()
    return executable.with_name("python.exe")


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    os.replace(temporary, path)


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


def pid_is_alive(process_id: int) -> bool:
    if process_id <= 0:
        return False
    if process_id == os.getpid():
        return True
    if os.name != "nt":
        try:
            os.kill(process_id, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    handle = kernel32.OpenProcess(0x1000, False, process_id)
    if not handle:
        return ctypes.get_last_error() == 5
    try:
        exit_code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return True
        return exit_code.value == 259
    finally:
        kernel32.CloseHandle(handle)


class InstanceLease:
    """Windows named mutex, with an atomic-file fallback for other platforms."""

    def __init__(self) -> None:
        digest = hashlib.sha256(str(PROJECT_ROOT).lower().encode("utf-8")).hexdigest()[:20]
        self.name = f"Local\\BinanceFuturesMonitor_{digest}"
        self._handle: int | None = None
        self._fallback_path = DATA_DIR / "background.lock"
        self._fallback_fd: int | None = None

    def acquire(self) -> bool:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
            kernel32.CreateMutexW.restype = ctypes.c_void_p
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            handle = kernel32.CreateMutexW(None, False, self.name)
            if not handle:
                raise OSError(ctypes.get_last_error(), "CreateMutexW failed")
            if ctypes.get_last_error() == 183:
                kernel32.CloseHandle(handle)
                return False
            self._handle = int(handle)
            return True

        import fcntl

        descriptor = os.open(self._fallback_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(descriptor)
            return False
        self._fallback_fd = descriptor
        os.ftruncate(descriptor, 0)
        os.write(descriptor, str(os.getpid()).encode("ascii"))
        return True

    def release(self) -> None:
        if self._handle is not None and os.name == "nt":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            kernel32.CloseHandle(ctypes.c_void_p(self._handle))
            self._handle = None
        if self._fallback_fd is not None:
            import fcntl

            fcntl.flock(self._fallback_fd, fcntl.LOCK_UN)
            os.close(self._fallback_fd)
            self._fallback_fd = None


@dataclass
class ManagedChild:
    name: str
    command: list[str]
    environment: dict[str, str]
    process: subprocess.Popen[str] | None = None
    started_monotonic: float = 0.0
    next_start_monotonic: float = 0.0
    failures: int = 0
    restarts: int = 0
    last_exit_code: int | None = None
    halted: bool = False
    halt_reason: str = ""
    output_thread: Thread | None = field(default=None, repr=False)

    def as_status(self) -> dict[str, Any]:
        running = self.process is not None and self.process.poll() is None
        return {
            "pid": self.process.pid if running else None,
            "running": running,
            "restarts": self.restarts,
            "last_exit_code": self.last_exit_code,
            "halted": self.halted,
            "halt_reason": self.halt_reason,
        }


def _configure_logging() -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("background_supervisor")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    handler = RotatingFileHandler(
        LOG_FILE,
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
    logger.addHandler(handler)
    return logger


def _capture_output(
    child_name: str,
    process: subprocess.Popen[str],
    logger: logging.Logger,
) -> None:
    if process.stdout is None:
        return
    for line in process.stdout:
        clean = line.rstrip()
        if clean:
            logger.info("[%s] %s", child_name, clean)


def _launch(child: ManagedChild, logger: logging.Logger, job: WindowsJob | None = None) -> None:
    flags = 0
    if os.name == "nt":
        flags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    child.process = subprocess.Popen(
        child.command,
        cwd=PROJECT_ROOT,
        env=child.environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=flags,
        start_new_session=os.name != "nt",
    )
    try:
        if job is not None:
            job.assign(child.process)
    except Exception:
        child.process.terminate()
        try:
            child.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.process.kill()
            child.process.wait(timeout=5)
        child.process = None
        raise
    child.started_monotonic = time.monotonic()
    child.output_thread = Thread(
        target=_capture_output,
        args=(child.name, child.process, logger),
        name=f"log-{child.name}",
        daemon=True,
    )
    child.output_thread.start()
    logger.info("%s started, pid=%s", child.name, child.process.pid)


def _maintain(
    child: ManagedChild,
    logger: logging.Logger,
    now: float,
    job: WindowsJob | None = None,
) -> None:
    if child.process is not None:
        exit_code = child.process.poll()
        if exit_code is None:
            return
        uptime = now - child.started_monotonic
        child.last_exit_code = int(exit_code)
        child.process = None
        if child.name == "worker" and exit_code == TESTNET_SAFETY_EXIT_CODE:
            child.halted = True
            child.halt_reason = "SAFETY"
            try:
                # trading_bot persists the precise cause first. Preserve it so
                # the operator knows what must be reconciled manually.
                if not SAFETY_HALT_FILE.is_file():
                    _atomic_json(
                        SAFETY_HALT_FILE,
                        {
                            "created_at": _utc_now(),
                            "exit_code": int(exit_code),
                            "reason": "Demo execution safety guard",
                        },
                    )
            except OSError:
                logger.exception(
                    "Could not persist Demo safety halt; in-memory restart remains disabled"
                )
            logger.critical(
                "worker stopped by Demo safety guard (exit %s); automatic restart disabled",
                exit_code,
            )
            return
        if uptime >= 300:
            child.failures = 0
        child.failures += 1
        child.restarts += 1
        delay = min(300.0, 5.0 * (2 ** min(child.failures - 1, 6)))
        child.next_start_monotonic = now + delay
        logger.error("%s exited with code %s; restart in %.0f sec", child.name, exit_code, delay)
    if child.process is None and not child.halted and now >= child.next_start_monotonic:
        try:
            _launch(child, logger, job)
        except Exception:
            child.failures += 1
            delay = min(300.0, 5.0 * (2 ** min(child.failures - 1, 6)))
            child.next_start_monotonic = now + delay
            logger.exception("%s launch failed; retry in %.0f sec", child.name, delay)


def _active_worker_gate_reason() -> str:
    if SAFETY_HALT_FILE.is_file():
        return "SAFETY"
    if UPDATE_GATE_FILE.is_file():
        return "UPDATE_GATE"
    return ""


def _synchronize_worker_gate(
    child: ManagedChild,
    logger: logging.Logger,
    run_id: str,
    heartbeat: Callable[[], None] | None = None,
) -> None:
    """Apply persistent gates to an already-running supervisor immediately."""

    gate_reason = _active_worker_gate_reason()
    if gate_reason:
        if child.halt_reason != "SAFETY":
            child.halted = True
            child.halt_reason = gate_reason
        process = child.process
        if process is not None and process.poll() is None:
            logger.critical(
                "Persistent %s gate appeared; stopping worker before more cycles",
                gate_reason,
            )
            WORKER_STOP_FILE.write_text(run_id, encoding="utf-8")
            _terminate(child, logger, timeout=90, heartbeat=heartbeat)
            exit_code = process.poll()
            child.last_exit_code = int(exit_code) if exit_code is not None else 0
            child.process = None
            WORKER_STOP_FILE.unlink(missing_ok=True)
        return

    # An update/integrity gate can be cleared automatically after the checkout
    # is revalidated. A true Demo safety halt always requires stopped-supervisor
    # acknowledgement and is never auto-cleared in memory.
    if child.halted and child.halt_reason == "UPDATE_GATE":
        child.halted = False
        child.halt_reason = ""
        child.next_start_monotonic = 0.0
        logger.info("Update gate cleared; worker may start again")


def _targeted_stop_requested(run_id: str) -> bool:
    request = read_json(STOP_REQUEST_FILE)
    return bool(request and request.get("run_id") == run_id)


def _write_status(
    run_id: str,
    started_at: str,
    children: list[ManagedChild],
    *,
    stopping: bool = False,
) -> None:
    _atomic_json(
        STATUS_FILE,
        {
            "run_id": run_id,
            "supervisor_pid": os.getpid(),
            "started_at": started_at,
            "updated_at": _utc_now(),
            "stopping": stopping,
            "dashboard_url": DASHBOARD_URL,
            "children": {child.name: child.as_status() for child in children},
        },
    )


def _terminate(
    child: ManagedChild,
    logger: logging.Logger,
    timeout: float,
    heartbeat: Callable[[], None] | None = None,
) -> None:
    process = child.process
    if process is None or process.poll() is not None:
        return
    deadline = time.monotonic() + timeout
    while process.poll() is None and time.monotonic() < deadline:
        try:
            process.wait(timeout=min(5.0, max(deadline - time.monotonic(), 0.1)))
            return
        except subprocess.TimeoutExpired:
            if heartbeat is not None:
                heartbeat()
    logger.warning("%s did not stop in %.0f sec; terminating pid=%s", child.name, timeout, process.pid)
    process.terminate()
    try:
        process.wait(timeout=8)
    except subprocess.TimeoutExpired:
        logger.error("%s did not terminate; killing pid=%s", child.name, process.pid)
        process.kill()
        process.wait(timeout=5)


def run_supervisor() -> int:
    logger = _configure_logging()
    lease = InstanceLease()
    try:
        acquired = lease.acquire()
    except Exception:
        logger.exception("Could not acquire the supervisor instance lease")
        return 1
    if not acquired:
        logger.info("Another background supervisor is already running")
        return 0

    run_id = uuid.uuid4().hex
    started_at = _utc_now()
    shutdown_event = Event()
    python = str(_python_executable())
    try:
        job = WindowsJob()
    except Exception:
        logger.exception("Could not create the Windows child-process job")
        lease.release()
        return 1
    child_environment = {
        **os.environ,
        "PYTHONUTF8": "1",
        "PYTHONUNBUFFERED": "1",
        "TRADING_STOP_FILE": str(WORKER_STOP_FILE),
    }
    if os.name == "nt":
        # Run the real interpreter process while preserving .venv sys.path.  The
        # regular Windows venv launcher otherwise adds a proxy PID between the
        # supervisor and the process that actually owns the worker/dashboard.
        child_environment["__PYVENV_LAUNCHER__"] = str(
            PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
        )
    initial_halt_reason = _active_worker_gate_reason()
    worker_halted = bool(initial_halt_reason)
    if worker_halted:
        logger.critical(
            "Persistent safety/update gate is active; worker will not start"
        )
    children = [
        ManagedChild(
            "worker",
            [python, str(PROJECT_ROOT / "trading_bot.py"), "--loop"],
            child_environment,
            halted=worker_halted,
            halt_reason=initial_halt_reason,
        ),
        ManagedChild(
            "dashboard",
            [
                python,
                "-m",
                "streamlit",
                "run",
                str(PROJECT_ROOT / "trading_dashboard.py"),
                f"--server.address={DASHBOARD_HOST}",
                f"--server.port={DASHBOARD_PORT}",
                "--server.headless=true",
                "--browser.gatherUsageStats=false",
            ],
            child_environment,
        ),
    ]

    def request_shutdown(signum: int, frame: object) -> None:
        del signum, frame
        shutdown_event.set()

    for signal_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        value = getattr(signal, signal_name, None)
        if value is not None:
            try:
                signal.signal(value, request_shutdown)
            except (OSError, ValueError):
                pass

    try:
        WORKER_STOP_FILE.unlink(missing_ok=True)
        stale_request = read_json(STOP_REQUEST_FILE)
        if stale_request and stale_request.get("run_id") != run_id:
            STOP_REQUEST_FILE.unlink(missing_ok=True)
        logger.info("Background supervisor started, run_id=%s", run_id)
        next_status_write = 0.0
        while not shutdown_event.is_set():
            if _targeted_stop_requested(run_id):
                logger.info("Targeted stop request received")
                shutdown_event.set()
                break
            now = time.monotonic()
            _synchronize_worker_gate(
                children[0],
                logger,
                run_id,
                heartbeat=lambda: _write_status(run_id, started_at, children),
            )
            for child in children:
                _maintain(child, logger, now, job)
            if now >= next_status_write:
                _write_status(run_id, started_at, children)
                next_status_write = now + 5.0
            shutdown_event.wait(1.0)
        _write_status(run_id, started_at, children, stopping=True)
        WORKER_STOP_FILE.write_text(run_id, encoding="utf-8")
        status_heartbeat = lambda: _write_status(
            run_id,
            started_at,
            children,
            stopping=True,
        )
        _terminate(children[0], logger, timeout=90, heartbeat=status_heartbeat)
        _terminate(children[1], logger, timeout=5, heartbeat=status_heartbeat)
        return 0
    except Exception:
        logger.exception("Background supervisor crashed")
        WORKER_STOP_FILE.write_text(run_id, encoding="utf-8")
        for child in children:
            _terminate(child, logger, timeout=10)
        return 1
    finally:
        WORKER_STOP_FILE.unlink(missing_ok=True)
        request = read_json(STOP_REQUEST_FILE)
        if request and request.get("run_id") == run_id:
            STOP_REQUEST_FILE.unlink(missing_ok=True)
        try:
            _write_status(run_id, started_at, children, stopping=True)
        except Exception:
            logger.exception("Could not write final status")
        job.close()
        lease.release()
        logger.info("Background supervisor stopped")


if __name__ == "__main__":
    raise SystemExit(run_supervisor())

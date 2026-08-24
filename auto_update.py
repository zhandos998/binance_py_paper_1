"""Safe user-level Git auto-updater for the Windows trading workstation."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib.error import URLError
from urllib.request import urlopen


PROJECT_ROOT = Path(__file__).resolve().parent
DATA_DIR = PROJECT_ROOT / "data"
LOG_DIR = PROJECT_ROOT / "logs"
STATUS_FILE = DATA_DIR / "auto_update_status.json"
STOP_FILE = DATA_DIR / "auto_update.stop"
CHECK_NOW_FILE = DATA_DIR / "auto_update.check"
LOCK_FILE = DATA_DIR / "auto_update.lock"
SAFETY_HALT_FILE = DATA_DIR / "testnet_safety_halt.json"
UPDATE_GATE_FILE = DATA_DIR / "auto_update_gate.json"
TRUSTED_RELEASE_FILE = DATA_DIR / "auto_update_trusted.json"
BACKGROUND_STATUS_FILE = DATA_DIR / "background_status.json"
LOG_FILE = LOG_DIR / "auto_update.log"
DEFAULT_INTERVAL_SECONDS = 300
CRITICAL_RELEASE_FILES = (
    "auto_update.py",
    "background_launcher.py",
    "background_control.py",
    "trading_bot.py",
    "trading_dashboard.py",
    "testnet_executor.py",
    "futures_client.py",
    "export_demo_state.py",
    "import_demo_state.py",
    "verify_demo_state.py",
    "requirements-lock.txt",
    "install_autostart.ps1",
    "export_demo_state.cmd",
    "import_demo_state.cmd",
    "verify_demo_state.cmd",
)


class UpdateError(RuntimeError):
    """A safe update step failed."""


class RepositoryIntegrityError(UpdateError):
    """The local checkout is not a known clean release and must not run."""


@dataclass(frozen=True)
class UpdateCandidate:
    current: str
    target: str
    remote: str
    branch: str


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _console_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _configure_logging() -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("auto_update")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    handler = RotatingFileHandler(
        LOG_FILE,
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
    logger.addHandler(handler)
    return logger


def _base_python() -> Path:
    executable = Path(getattr(sys, "_base_executable", sys.executable)).resolve()
    if os.name == "nt":
        executable = executable.with_name("python.exe")
    return executable


def _runtime_python(*, windowless: bool = False) -> Path:
    name = "pythonw.exe" if windowless and os.name == "nt" else "python.exe"
    candidate = PROJECT_ROOT / ".venv" / "Scripts" / name
    if not candidate.is_file():
        raise UpdateError("Не найдено .venv. Сначала выполните setup.cmd.")
    return candidate


def _run(
    args: list[str],
    *,
    cwd: Path = PROJECT_ROOT,
    timeout: float = 300,
    environment: dict[str, str] | None = None,
    label: str,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            args,
            cwd=cwd,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=flags,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpdateError(f"{label}: {exc}") from exc
    if check and result.returncode != 0:
        tail = (result.stdout or "").strip()[-2_000:]
        detail = f"\n{tail}" if tail else ""
        raise UpdateError(f"{label}: код {result.returncode}{detail}")
    return result


def _git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    environment = _environment_without_secrets()
    environment["GIT_TERMINAL_PROMPT"] = "0"
    return _run(
        ["git", *args],
        environment=environment,
        timeout=180,
        label=f"Git {' '.join(args[:2])}",
        check=check,
    )


def _git_text(*args: str) -> str:
    return _git(*args).stdout.strip()


def _short(commit: str) -> str:
    return commit[:12] if commit else "-"


def _local_setting(name: str, default: str) -> str:
    environment_value = os.getenv(name)
    if environment_value is not None and environment_value.strip():
        return environment_value.strip()
    env_file = PROJECT_ROOT / ".env"
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return default
    prefix = f"{name}="
    for raw_line in lines:
        line = raw_line.strip()
        if line.startswith(prefix):
            value = line[len(prefix) :].strip().strip('"').strip("'")
            return value or default
    return default


def _configured_database_path() -> Path:
    raw = Path(_local_setting("TRADING_DATABASE", "data/trading.db"))
    return raw if raw.is_absolute() else PROJECT_ROOT / raw


def _environment_without_secrets() -> dict[str, str]:
    environment = dict(os.environ)
    for name in list(environment):
        upper = name.upper()
        if (
            upper.startswith("BINANCE_")
            or upper.startswith("TESTNET_")
            or any(marker in upper for marker in ("TOKEN", "SECRET", "PASSWORD", "API_KEY"))
        ):
            environment.pop(name, None)
    return environment


def _validation_environment(database_path: Path) -> dict[str, str]:
    environment = _environment_without_secrets()
    environment.update(
        {
            "PYTHONUTF8": "1",
            "TRADING_MODE": "paper",
            "TRADING_DATABASE": str(database_path),
            "ENABLE_TESTNET_ORDERS": "false",
            "TESTNET_ORDER_CONFIRMATION": "",
            "EXECUTION_STRATEGY": "",
            "BINANCE_TESTNET_API_KEY": "",
            "BINANCE_TESTNET_API_SECRET": "",
        }
    )
    return environment


class UpdateLease:
    """One updater process per project directory, without administrator rights."""

    def __init__(self) -> None:
        self._handle: Any = None

    def acquire(self) -> bool:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self._handle = open(LOCK_FILE, "a+b")
        self._handle.seek(0)
        if self._handle.read(1) == b"":
            self._handle.seek(0)
            self._handle.write(b"0")
            self._handle.flush()
        self._handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self._handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._handle.close()
            self._handle = None
            return False
        return True

    def release(self) -> None:
        if self._handle is None:
            return
        try:
            self._handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        finally:
            self._handle.close()
            self._handle = None


class AutoUpdater:
    def __init__(self, logger: logging.Logger) -> None:
        self.logger = logger
        self.status = _read_json(STATUS_FILE)
        self.status.update({"pid": os.getpid(), "running": True})
        self._write_status(state="STARTING", message="Обновлятор запущен")

    def _write_status(self, **changes: Any) -> None:
        self.status.update(changes)
        self.status["updated_at"] = _utc_now()
        _atomic_json(STATUS_FILE, self.status)

    def _repository_clean(self) -> bool:
        return not _git_text("status", "--porcelain", "--untracked-files=normal")

    def _assert_repository_state(
        self,
        candidate: UpdateCandidate,
        *,
        expected_head: str,
    ) -> None:
        if not self._repository_clean():
            raise RepositoryIntegrityError(
                "Git worktree изменился во время проверки; установка отменена."
            )
        actual_branch = _git_text("branch", "--show-current")
        if actual_branch != candidate.branch:
            raise RepositoryIntegrityError(
                f"Ожидалась ветка {candidate.branch}, но активна {actual_branch or 'detached HEAD'}."
            )
        if _git_text("rev-parse", "HEAD") != expected_head:
            raise RepositoryIntegrityError(
                "HEAD изменился во время проверки; установка отменена."
            )

    def _write_update_gate(
        self,
        state: str,
        candidate: UpdateCandidate,
        message: str,
    ) -> None:
        _atomic_json(
            UPDATE_GATE_FILE,
            {
                "state": state,
                "created_at": _utc_now(),
                "current_commit": candidate.current,
                "target_commit": candidate.target,
                "branch": candidate.branch,
                "message": message[:1_000],
            },
        )

    @staticmethod
    def _clear_update_gate() -> None:
        UPDATE_GATE_FILE.unlink(missing_ok=True)

    def _write_integrity_gate(self, message: str) -> None:
        _atomic_json(
            UPDATE_GATE_FILE,
            {
                "state": "INTEGRITY_FAILED",
                "created_at": _utc_now(),
                "message": message[:1_000],
            },
        )

    def _write_untrusted_gate(self, message: str) -> None:
        _atomic_json(
            UPDATE_GATE_FILE,
            {
                "state": "UNTRUSTED_LOCAL",
                "created_at": _utc_now(),
                "message": message[:1_000],
            },
        )

    @staticmethod
    def _mark_trusted(commit: str) -> None:
        _atomic_json(
            TRUSTED_RELEASE_FILE,
            {"commit": commit, "validated_at": _utc_now()},
        )

    @staticmethod
    def _trusted_commit() -> str:
        return str(_read_json(TRUSTED_RELEASE_FILE).get("commit", ""))

    def _local_release_trusted(self) -> bool:
        trusted = self._trusted_commit()
        if not trusted:
            return False
        try:
            if not self._repository_clean():
                return False
            actual_branch = _git_text("branch", "--show-current")
            configured_branch = _local_setting("AUTO_UPDATE_BRANCH", "")
            if not actual_branch or (
                configured_branch and actual_branch != configured_branch
            ):
                return False
            return _git_text("rev-parse", "HEAD") == trusted
        except UpdateError:
            return False

    def discover(self) -> UpdateCandidate:
        if not (PROJECT_ROOT / ".git").exists():
            raise RepositoryIntegrityError(
                "Папка проекта не является обычным Git clone."
            )
        try:
            if not self._repository_clean():
                raise RepositoryIntegrityError(
                    "На рабочем компьютере изменены отслеживаемые файлы. "
                    "Автообновление ничего не перезаписало."
                )
            actual_branch = _git_text("branch", "--show-current")
            configured_branch = _local_setting("AUTO_UPDATE_BRANCH", "")
            branch = configured_branch or actual_branch
            remote = _local_setting("AUTO_UPDATE_REMOTE", "origin")
            if not actual_branch:
                raise RepositoryIntegrityError(
                    "Git находится в detached HEAD; нужна обычная ветка main."
                )
            if actual_branch != branch:
                raise RepositoryIntegrityError(
                    f"Настроена ветка {branch}, но сейчас активна {actual_branch}."
                )
        except RepositoryIntegrityError:
            raise
        except UpdateError as exc:
            raise RepositoryIntegrityError(
                f"Не удалось проверить локальное состояние Git: {exc}"
            ) from exc

        # A fetch/auth/network failure leaves the already verified clean local
        # release usable. It is intentionally not an integrity failure.
        _git("fetch", "--prune", remote, branch)
        try:
            current = _git_text("rev-parse", "HEAD")
            target = _git_text("rev-parse", "FETCH_HEAD")
            if current != target:
                ancestry = _git(
                    "merge-base", "--is-ancestor", current, target, check=False
                )
                if ancestry.returncode == 1:
                    raise RepositoryIntegrityError(
                        "Локальная ветка разошлась с удалённой; разрешён только fast-forward."
                    )
                if ancestry.returncode != 0:
                    raise RepositoryIntegrityError(
                        "Git не смог проверить fast-forward обновление."
                    )
        except RepositoryIntegrityError:
            raise
        except UpdateError as exc:
            raise RepositoryIntegrityError(
                f"Git fetch завершился, но commit-ы проверить не удалось: {exc}"
            ) from exc
        return UpdateCandidate(current=current, target=target, remote=remote, branch=branch)

    def validate(self, candidate: UpdateCandidate) -> None:
        temporary_root = Path(tempfile.mkdtemp(prefix="binance-update-"))
        staging = temporary_root / "source"
        validation_venv = temporary_root / "venv"
        worktree_created = False
        self._write_status(
            state="VALIDATING",
            message=f"Проверяется коммит {_short(candidate.target)}",
            target_commit=candidate.target,
        )
        try:
            _git("worktree", "add", "--detach", str(staging), candidate.target)
            worktree_created = True
            missing = [name for name in CRITICAL_RELEASE_FILES if not (staging / name).is_file()]
            if missing:
                raise UpdateError(
                    "В новом коммите отсутствуют обязательные файлы: "
                    + ", ".join(missing)
                )
            requirements = staging / "requirements-lock.txt"
            _run(
                [str(_base_python()), "-m", "venv", str(validation_venv)],
                timeout=180,
                label="Создание проверочного окружения",
            )
            validation_python = (
                validation_venv / "Scripts" / "python.exe"
                if os.name == "nt"
                else validation_venv / "bin" / "python"
            )
            clean_environment = _validation_environment(temporary_root / "validation.db")
            _run(
                [
                    str(validation_python),
                    "-m",
                    "pip",
                    "install",
                    "--disable-pip-version-check",
                    "--progress-bar",
                    "off",
                    "-r",
                    str(requirements),
                ],
                cwd=staging,
                timeout=1_800,
                environment=clean_environment,
                label="Установка зависимостей проверочного коммита",
            )
            _run(
                [str(validation_python), "-m", "compileall", "-q", str(staging)],
                cwd=staging,
                timeout=180,
                environment=clean_environment,
                label="Проверка синтаксиса",
            )
            _run(
                [str(validation_python), "-m", "pytest", "-q"],
                cwd=staging,
                timeout=1_200,
                environment=clean_environment,
                label="Тесты входящего коммита",
            )
        finally:
            if worktree_created:
                _git("worktree", "remove", "--force", str(staging), check=False)
                _git("worktree", "prune", check=False)
            shutil.rmtree(temporary_root, ignore_errors=True)

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        if os.name != "nt":
            try:
                os.kill(pid, 0)
            except OSError:
                return False
            return True
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        kernel32.CloseHandle(handle)
        return True

    @classmethod
    def _background_running(cls) -> bool:
        payload = _read_json(BACKGROUND_STATUS_FILE)
        try:
            updated = datetime.fromisoformat(str(payload.get("updated_at", "")))
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            fresh = abs((datetime.now(timezone.utc) - updated).total_seconds()) <= 20
            pid = int(payload.get("supervisor_pid") or 0)
        except (TypeError, ValueError, OverflowError):
            return False
        return fresh and cls._pid_alive(pid)

    @staticmethod
    def _dashboard_online() -> bool:
        try:
            with urlopen("http://127.0.0.1:8502/_stcore/health", timeout=2) as response:
                return response.status == 200 and response.read().strip() == b"ok"
        except (OSError, URLError):
            return False

    @classmethod
    def _worker_lock_active(cls) -> bool:
        try:
            database_path = _configured_database_path()
            if not database_path.is_file():
                return False
            uri = f"{database_path.resolve().as_uri()}?mode=ro"
            with sqlite3.connect(uri, uri=True) as connection:
                row = connection.execute(
                    "SELECT worker_id, heartbeat_at FROM worker_locks "
                    "WHERE lock_name='trading_worker'"
                ).fetchone()
            if row is None:
                return False
            try:
                heartbeat = datetime.fromisoformat(str(row[1]))
                if heartbeat.tzinfo is None:
                    heartbeat = heartbeat.replace(tzinfo=timezone.utc)
                stale_seconds = max(
                    int(_local_setting("TRADING_CYCLE_SECONDS", "60")) * 3,
                    180,
                )
                age = (datetime.now(timezone.utc) - heartbeat).total_seconds()
                if -300.0 <= age <= stale_seconds:
                    return True
            except (TypeError, ValueError, OverflowError):
                return True
            match = re.search(r"(?:^launcher-|.*-)(\d+)-[0-9a-fA-F]{8}$", str(row[0]))
            if match is None:
                return True
            return cls._pid_alive(int(match.group(1)))
        except Exception:
            return True

    def _background_command(self, command: str, *, timeout: float) -> None:
        _run(
            [str(_runtime_python()), str(PROJECT_ROOT / "background_control.py"), command],
            timeout=timeout,
            environment=_environment_without_secrets(),
            label=f"Background {command}",
        )

    def _backup_database(self) -> Path | None:
        database_path = _configured_database_path()
        if not database_path.is_file():
            return None
        backup_dir = DATA_DIR / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        destination = backup_dir / f"{database_path.stem}-{stamp}.db"
        source_uri = f"{database_path.resolve().as_uri()}?mode=ro"
        with sqlite3.connect(source_uri, uri=True) as source, sqlite3.connect(
            destination
        ) as target:
            source.backup(target)
            result = target.execute("PRAGMA integrity_check").fetchone()
            if not result or str(result[0]).lower() != "ok":
                raise UpdateError("Проверка резервной копии SQLite не пройдена.")
        return destination

    def _compile_installed_code(self) -> None:
        python_files = sorted(PROJECT_ROOT.glob("*.py")) + sorted(
            (PROJECT_ROOT / "tests").glob("*.py")
        )
        _run(
            [
                str(_runtime_python()),
                "-m",
                "py_compile",
                *(str(path) for path in python_files),
            ],
            timeout=180,
            environment=_validation_environment(DATA_DIR / "compile-check.db"),
            label="Проверка установленного кода",
        )

    def _install_current_release(self) -> None:
        missing = [
            name for name in CRITICAL_RELEASE_FILES if not (PROJECT_ROOT / name).is_file()
        ]
        if missing:
            raise UpdateError(
                "После Git update отсутствуют обязательные файлы: " + ", ".join(missing)
            )
        _run(
            [
                str(_runtime_python()),
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--progress-bar",
                "off",
                "-r",
                str(PROJECT_ROOT / "requirements-lock.txt"),
            ],
            timeout=1_800,
            environment=_environment_without_secrets(),
            label="Обновление рабочих зависимостей",
        )
        self._compile_installed_code()

    def _wait_for_background(self, *, safety_was_active: bool) -> str:
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            payload = _read_json(BACKGROUND_STATUS_FILE)
            children = payload.get("children", {}) if isinstance(payload, dict) else {}
            worker = children.get("worker", {}) if isinstance(children, dict) else {}
            dashboard = children.get("dashboard", {}) if isinstance(children, dict) else {}
            if safety_was_active and worker.get("halted") and dashboard.get("running"):
                return "SAFETY_HALTED"
            if worker.get("halted"):
                return "SAFETY_HALTED"
            if worker.get("running") and dashboard.get("running"):
                try:
                    with urlopen(
                        "http://127.0.0.1:8502/_stcore/health", timeout=2
                    ) as response:
                        if response.status == 200 and response.read().strip() == b"ok":
                            return "HEALTHY"
                except (OSError, URLError):
                    pass
            time.sleep(2)
        raise UpdateError("После обновления background не подтвердил здоровый запуск.")

    def ensure_background_started(self) -> str:
        if self._background_running():
            return "ALREADY_RUNNING"
        self._background_command("start", timeout=45)
        health = self._wait_for_background(
            safety_was_active=(
                SAFETY_HALT_FILE.is_file() or UPDATE_GATE_FILE.is_file()
            )
        )
        self.logger.info("Startup background state: %s", health)
        return health

    def deploy(self, candidate: UpdateCandidate) -> str:
        self._assert_repository_state(candidate, expected_head=candidate.current)
        was_running = self._background_running()
        safety_was_active = SAFETY_HALT_FILE.is_file()
        stop_requested = False
        merged = False
        self._write_status(
            state="DEPLOYING",
            message=f"Устанавливается коммит {_short(candidate.target)}",
        )
        try:
            self._write_update_gate(
                "DEPLOYING",
                candidate,
                f"Устанавливается {_short(candidate.target)}",
            )
            # Re-check after the persistent gate exists: a concurrent manual start
            # can no longer enter trading with this release.
            was_running = was_running or self._background_running()
            if not was_running and (self._dashboard_online() or self._worker_lock_active()):
                raise UpdateError(
                    "Обнаружен worker/start_trading.cmd вне фонового supervisor; "
                    "автообновление отменено."
                )
            if was_running:
                stop_requested = True
                self._background_command("stop", timeout=160)
                if self._background_running():
                    raise UpdateError("Supervisor не подтвердил остановку; обновление отменено.")
                if self._dashboard_online() or self._worker_lock_active():
                    raise UpdateError(
                        "Worker или дашборд остался активен после stop; обновление отменено."
                    )
            self._assert_repository_state(candidate, expected_head=candidate.current)
            backup = self._backup_database()
            if backup is not None:
                self.logger.info("SQLite backup created: %s", backup.name)
            self._assert_repository_state(candidate, expected_head=candidate.current)
            _git("merge", "--ff-only", candidate.target)
            merged = True
            self._install_current_release()
            self._assert_repository_state(candidate, expected_head=candidate.target)
            self._mark_trusted(candidate.target)
            self._clear_update_gate()
            health = "STOPPED_BY_USER"
            if was_running and not STOP_FILE.is_file():
                self._background_command("start", timeout=45)
                health = self._wait_for_background(safety_was_active=safety_was_active)
            self._write_status(
                state=health,
                message=(
                    "Код обновлён; worker остаётся под ручной safety-блокировкой"
                    if health == "SAFETY_HALTED"
                    else f"Установлен коммит {_short(candidate.target)}"
                ),
                current_commit=candidate.target,
                last_success_at=_utc_now(),
                rejected_commit="",
                failed_commit="",
            )
            return health
        except RepositoryIntegrityError as exc:
            self._write_integrity_gate(str(exc))
            self._write_status(
                state="INTEGRITY_FAILED",
                message=str(exc)[:1_000],
            )
            # Do not restore a worker after the checkout changed underneath
            # validation. It is no longer the release that was tested.
            raise
        except Exception as exc:
            if merged:
                self._write_update_gate(
                    "FAILED",
                    candidate,
                    str(exc),
                )
                self._write_status(
                    state="DEPLOY_FAILED",
                    message=str(exc)[:1_000],
                    failed_commit=candidate.target,
                )
            else:
                try:
                    self._assert_repository_state(
                        candidate, expected_head=candidate.current
                    )
                except RepositoryIntegrityError as integrity_exc:
                    self._write_integrity_gate(str(integrity_exc))
                    self._write_status(
                        state="INTEGRITY_FAILED",
                        message=str(integrity_exc)[:1_000],
                    )
                    raise integrity_exc from exc
                self._clear_update_gate()
            if (
                not STOP_FILE.is_file()
                and (was_running or stop_requested)
                and not self._background_running()
            ):
                try:
                    self._background_command("start", timeout=45)
                except Exception:
                    self.logger.exception("Could not restore background supervisor")
            raise UpdateError(str(exc)) from exc

    def resume_interrupted_deploy(self, candidate: UpdateCandidate) -> str:
        gate = _read_json(UPDATE_GATE_FILE)
        if str(gate.get("target_commit", "")) != candidate.current:
            raise UpdateError("Update gate не совпадает с текущим HEAD; нужна ручная проверка.")
        self._assert_repository_state(candidate, expected_head=candidate.current)
        was_running = self._background_running()
        safety_was_active = SAFETY_HALT_FILE.is_file()
        stop_requested = False
        try:
            if was_running:
                stop_requested = True
                self._background_command("stop", timeout=160)
            if self._background_running() or self._dashboard_online() or self._worker_lock_active():
                raise UpdateError("Не удалось освободить runtime для завершения Git update.")
            self._install_current_release()
            self._assert_repository_state(candidate, expected_head=candidate.current)
            self._mark_trusted(candidate.current)
            self._clear_update_gate()
            health = "STOPPED_BY_USER"
            if was_running and not STOP_FILE.is_file():
                self._background_command("start", timeout=45)
                health = self._wait_for_background(safety_was_active=safety_was_active)
            self._write_status(
                state=health,
                message=f"Завершена установка коммита {_short(candidate.current)}",
                current_commit=candidate.current,
                last_success_at=_utc_now(),
                failed_commit="",
            )
            return health
        except Exception as exc:
            self._write_update_gate("FAILED", candidate, str(exc))
            self._write_status(
                state="DEPLOY_FAILED",
                message=str(exc)[:1_000],
                failed_commit=candidate.current,
            )
            if (
                not STOP_FILE.is_file()
                and (was_running or stop_requested)
                and not self._background_running()
            ):
                try:
                    self._background_command("start", timeout=45)
                except Exception:
                    self.logger.exception("Could not restore gated background supervisor")
            raise UpdateError(str(exc)) from exc

    def check_once(self, *, force: bool = False) -> bool:
        self._write_status(state="CHECKING", message="Проверяется origin")
        candidate = self.discover()
        self._write_status(
            current_commit=candidate.current,
            target_commit=candidate.target,
            branch=candidate.branch,
            remote=candidate.remote,
            last_check_at=_utc_now(),
        )
        gate = _read_json(UPDATE_GATE_FILE)
        gate_state = str(gate.get("state", ""))
        if (
            self._trusted_commit() != candidate.current
            and gate_state not in {"DEPLOYING", "FAILED"}
        ):
            self._write_untrusted_gate(
                f"Локальный HEAD {_short(candidate.current)} ещё не проверен"
            )
            gate = _read_json(UPDATE_GATE_FILE)
            gate_state = str(gate.get("state", ""))
        if gate_state == "INTEGRITY_FAILED":
            # discover() has just re-established a clean normal branch and a
            # valid fast-forward relationship, so the local-integrity gate can
            # now be removed. Incoming code still has to pass validate().
            self._clear_update_gate()
            gate = {}
            gate_state = ""
        elif gate_state == "UNTRUSTED_LOCAL":
            # Keep the physical gate until validation/deploy marks this exact
            # HEAD trusted. Ignore its intentionally empty commit fields here.
            gate = {}
            gate_state = ""
        gate_current = str(gate.get("current_commit", ""))
        gate_target = str(gate.get("target_commit", ""))
        if gate and candidate.current not in {gate_current, gate_target}:
            raise UpdateError("Git HEAD не совпадает с update gate; worker остаётся заблокирован.")
        if gate and candidate.current == gate_target and candidate.target == candidate.current:
            if gate_state == "FAILED" and not force:
                self._write_status(
                    state="DEPLOY_FAILED",
                    message=(
                        f"Установка {_short(candidate.current)} требует исправляющий commit "
                        "или ручной update_now"
                    ),
                )
                return False
            health = self.resume_interrupted_deploy(candidate)
            self.logger.info("Resumed interrupted update %s (%s)", _short(candidate.current), health)
            return True
        if candidate.current == candidate.target:
            if self._trusted_commit() != candidate.current:
                if (
                    not force
                    and self.status.get("rejected_commit") == candidate.current
                ):
                    self._write_status(
                        state="REJECTED",
                        message=(
                            f"Первичная проверка {_short(candidate.current)} уже завершилась "
                            "ошибкой; используйте update_now после исправления"
                        ),
                    )
                    return False
                self._write_untrusted_gate(
                    f"Первичная проверка коммита {_short(candidate.current)}"
                )
                try:
                    self.validate(candidate)
                except Exception as exc:
                    self._write_status(
                        state="REJECTED",
                        message=str(exc)[:1_000],
                        rejected_commit=candidate.current,
                    )
                    raise
                health = self.deploy(candidate)
                self.logger.info(
                    "Bootstrap-validated %s (%s)",
                    _short(candidate.current),
                    health,
                )
                return False
            if self.status.get("failed_commit") == candidate.current:
                self._write_status(
                    state="DEPLOY_FAILED",
                    message=(
                        f"Коммит {_short(candidate.current)} установлен с ошибкой; "
                        "worker остаётся заблокирован до следующего исправления или ручной проверки"
                    ),
                )
                return False
            self._write_status(state="IDLE", message="Новых коммитов нет")
            return False
        if not force and self.status.get("rejected_commit") == candidate.target:
            self._write_status(
                state="REJECTED",
                message=f"Коммит {_short(candidate.target)} уже не прошёл проверку",
            )
            return False
        try:
            self.validate(candidate)
        except Exception as exc:
            self._write_status(
                state="REJECTED",
                message=str(exc)[:1_000],
                rejected_commit=candidate.target,
            )
            raise
        if STOP_FILE.is_file():
            self._write_status(state="STOPPING", message="Установка отменена по запросу")
            return False
        health = self.deploy(candidate)
        self.logger.info(
            "Updated %s -> %s (%s)",
            _short(candidate.current),
            _short(candidate.target),
            health,
        )
        return True


def _interval_seconds() -> int:
    try:
        value = int(
            _local_setting(
                "AUTO_UPDATE_INTERVAL_SECONDS", str(DEFAULT_INTERVAL_SECONDS)
            )
        )
    except ValueError:
        value = DEFAULT_INTERVAL_SECONDS
    return max(60, min(value, 86_400))


def _restart_updated_watcher(logger: logging.Logger) -> None:
    try:
        pythonw = _runtime_python(windowless=True)
        flags = 0
        if os.name == "nt":
            flags = (
                getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
        subprocess.Popen(
            [
                str(pythonw),
                str(PROJECT_ROOT / "auto_update.py"),
                "watch",
                "--preserve-stop",
            ],
            cwd=PROJECT_ROOT,
            env=_environment_without_secrets(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
            start_new_session=os.name != "nt",
        )
    except Exception:
        logger.exception("Could not restart updated auto-updater")


def run_watcher(
    *,
    once: bool = False,
    force: bool = False,
    preserve_stop: bool = False,
) -> int:
    logger = _configure_logging()
    lease = UpdateLease()
    if not lease.acquire():
        print("Auto-update уже работает в другом процессе.")
        return 0
    restart = False
    had_error = False
    updater: AutoUpdater | None = None
    startup_pending = not once
    try:
        if preserve_stop and STOP_FILE.is_file():
            return 0
        if not preserve_stop:
            STOP_FILE.unlink(missing_ok=True)
        updater = AutoUpdater(logger)
        while True:
            force_this_check = force or CHECK_NOW_FILE.is_file()
            CHECK_NOW_FILE.unlink(missing_ok=True)
            integrity_failed = False
            try:
                restart = updater.check_once(force=force_this_check)
            except RepositoryIntegrityError as exc:
                had_error = True
                integrity_failed = True
                updater._write_integrity_gate(str(exc))
                updater._write_status(
                    state="INTEGRITY_FAILED",
                    message=str(exc)[:1_000],
                )
                logger.exception("Local Git integrity check failed")
            except Exception as exc:
                had_error = True
                logger.exception("Auto-update check failed")
                if updater.status.get("state") not in {"REJECTED", "DEPLOY_FAILED"}:
                    updater._write_status(state="ERROR", message=str(exc)[:1_000])
            if (
                startup_pending
                and not integrity_failed
                and not updater._local_release_trusted()
            ):
                integrity_failed = True
                message = (
                    "Локальный commit ещё не прошёл bootstrap-проверку; worker не запущен."
                )
                existing_gate_state = str(
                    _read_json(UPDATE_GATE_FILE).get("state", "")
                )
                if existing_gate_state not in {"DEPLOYING", "FAILED"}:
                    updater._write_untrusted_gate(message)
                    updater._write_status(state="UNTRUSTED_LOCAL", message=message)
            if (
                startup_pending
                and not integrity_failed
                and not STOP_FILE.is_file()
            ):
                try:
                    background_state = updater.ensure_background_started()
                    startup_pending = False
                    status_update: dict[str, Any] = {
                        "background_state": background_state
                    }
                    if updater.status.get("state") == "STOPPED_BY_USER":
                        status_update.update(
                            state=background_state,
                            message="Первичная Git-проверка завершена; состояние фона подтверждено",
                        )
                    updater._write_status(**status_update)
                except Exception as exc:
                    had_error = True
                    logger.exception("Could not start background after update check")
                    updater._write_status(
                        state="BACKGROUND_ERROR", message=str(exc)[:1_000]
                    )
            if once or restart or STOP_FILE.is_file():
                break
            deadline = time.monotonic() + _interval_seconds()
            while time.monotonic() < deadline:
                if STOP_FILE.is_file() or CHECK_NOW_FILE.is_file():
                    break
                time.sleep(1)
            if STOP_FILE.is_file():
                break
        if once:
            updater._write_status(running=False)
        else:
            updater._write_status(
                running=False, state="STOPPED", message="Обновлятор остановлен"
            )
        return 1 if once and had_error else 0
    finally:
        lease.release()
        if restart and not once and not STOP_FILE.is_file():
            _restart_updated_watcher(logger)


def request_check() -> int:
    status = _read_json(STATUS_FILE)
    try:
        updater_alive = bool(status.get("running")) and AutoUpdater._pid_alive(
            int(status.get("pid") or 0)
        )
    except (TypeError, ValueError):
        updater_alive = False
    if not updater_alive:
        print("Фоновый updater не работает; выполняется одна проверка сейчас.")
        return run_watcher(once=True, force=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CHECK_NOW_FILE.write_text(f"force {_utc_now()}", encoding="utf-8")
    print("Запрос на проверку Git отправлен. Результат смотрите в status_update.cmd.")
    return 0


def stop_watcher() -> int:
    status = _read_json(STATUS_FILE)
    try:
        updater_alive = bool(status.get("running")) and AutoUpdater._pid_alive(
            int(status.get("pid") or 0)
        )
    except (TypeError, ValueError):
        updater_alive = False
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    STOP_FILE.write_text(_utc_now(), encoding="utf-8")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        status = _read_json(STATUS_FILE)
        lease_confirmation = UpdateLease()
        if lease_confirmation.acquire():
            try:
                status.update(
                    {
                        "running": False,
                        "state": "STOPPED",
                        "message": "Обновлятор остановлен",
                        "updated_at": _utc_now(),
                    }
                )
                _atomic_json(STATUS_FILE, status)
            finally:
                lease_confirmation.release()
            print(
                "Auto-update уже остановлен."
                if not updater_alive
                else "Auto-update остановлен."
            )
            return 0
        time.sleep(1)
    print(f"Auto-update не подтвердил остановку. Проверьте {LOG_FILE}.")
    return 1


def show_status() -> int:
    status = _read_json(STATUS_FILE)
    if not status:
        print("Auto-update ещё не запускался.")
        return 0
    try:
        alive = bool(status.get("running")) and AutoUpdater._pid_alive(
            int(status.get("pid") or 0)
        )
    except (TypeError, ValueError):
        alive = False
    print(f"Auto-update process: {'РАБОТАЕТ' if alive else 'НЕ РАБОТАЕТ'}")
    print(f"Состояние: {status.get('state', 'UNKNOWN')}")
    print(f"Сообщение: {status.get('message', '-')}")
    print(f"Торговый фон: {status.get('background_state', '-')}")
    print(f"Ветка: {status.get('remote', 'origin')}/{status.get('branch', 'main')}")
    print(f"Текущий commit: {_short(str(status.get('current_commit', '')))}")
    print(f"Последняя проверка UTC: {status.get('last_check_at', '-')}")
    print(f"Журнал: {LOG_FILE}")
    return 0


def main() -> int:
    _console_utf8()
    parser = argparse.ArgumentParser(description="Safe Git auto-update controls")
    parser.add_argument(
        "command",
        choices={"watch", "once", "request", "status", "stop"},
    )
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--preserve-stop", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.command == "watch":
        return run_watcher(force=args.force, preserve_stop=args.preserve_stop)
    if args.command == "once":
        return run_watcher(once=True, force=args.force)
    if args.command == "request":
        return request_check()
    if args.command == "stop":
        return stop_watcher()
    return show_status()


if __name__ == "__main__":
    raise SystemExit(main())

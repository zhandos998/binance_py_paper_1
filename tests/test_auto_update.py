from __future__ import annotations

from pathlib import Path
import json
import logging
import subprocess

import pytest

import auto_update
import background_control


def _completed(returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["git"], returncode, stdout="")


def _updater() -> auto_update.AutoUpdater:
    updater = object.__new__(auto_update.AutoUpdater)
    updater.logger = logging.getLogger("test-auto-updater")
    updater.status = {}
    updater._write_status = lambda **changes: updater.status.update(changes)  # type: ignore[method-assign]
    return updater


def test_validation_environment_physically_disables_orders(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("BINANCE_TESTNET_API_KEY", "secret-key")
    monkeypatch.setenv("BINANCE_TESTNET_API_SECRET", "secret-value")
    monkeypatch.setenv("ENABLE_TESTNET_ORDERS", "true")
    monkeypatch.setenv("TESTNET_ORDER_CONFIRMATION", "I_UNDERSTAND_TESTNET_ONLY")
    monkeypatch.setenv("EXECUTION_STRATEGY", "ema_trend")

    environment = auto_update._validation_environment(tmp_path / "validation.db")

    assert environment["TRADING_MODE"] == "paper"
    assert environment["ENABLE_TESTNET_ORDERS"] == "false"
    assert environment["BINANCE_TESTNET_API_KEY"] == ""
    assert environment["BINANCE_TESTNET_API_SECRET"] == ""
    assert environment["EXECUTION_STRATEGY"] == ""


def test_discover_refuses_dirty_worktree_before_fetch(monkeypatch) -> None:
    updater = object.__new__(auto_update.AutoUpdater)
    monkeypatch.setattr(auto_update, "PROJECT_ROOT", Path.cwd())
    monkeypatch.setattr(
        auto_update,
        "_git_text",
        lambda *args: " M trading_bot.py" if args[0] == "status" else "",
    )
    monkeypatch.setattr(
        auto_update,
        "_git",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("fetch is forbidden")),
    )

    with pytest.raises(auto_update.UpdateError, match="изменены отслеживаемые файлы"):
        updater.discover()


def test_discover_accepts_only_fast_forward(monkeypatch) -> None:
    updater = object.__new__(auto_update.AutoUpdater)
    monkeypatch.setattr(auto_update, "PROJECT_ROOT", Path.cwd())

    def fake_text(*args: str) -> str:
        mapping = {
            ("status", "--porcelain", "--untracked-files=normal"): "",
            ("branch", "--show-current"): "main",
            ("rev-parse", "HEAD"): "a" * 40,
            ("rev-parse", "FETCH_HEAD"): "b" * 40,
        }
        return mapping[args]

    monkeypatch.setattr(auto_update, "_git_text", fake_text)
    monkeypatch.setattr(auto_update, "_git", lambda *args, **kwargs: _completed())

    candidate = updater.discover()

    assert candidate.current == "a" * 40
    assert candidate.target == "b" * 40
    assert candidate.remote == "origin"
    assert candidate.branch == "main"


def test_discover_rejects_diverged_branch(monkeypatch) -> None:
    updater = object.__new__(auto_update.AutoUpdater)
    monkeypatch.setattr(auto_update, "PROJECT_ROOT", Path.cwd())

    def fake_text(*args: str) -> str:
        if args[0] == "status":
            return ""
        if args[0] == "branch":
            return "main"
        return "a" * 40 if args[-1] == "HEAD" else "b" * 40

    def fake_git(*args: str, **kwargs) -> subprocess.CompletedProcess[str]:
        if args[0] == "merge-base":
            return _completed(1)
        return _completed()

    monkeypatch.setattr(auto_update, "_git_text", fake_text)
    monkeypatch.setattr(auto_update, "_git", fake_git)

    with pytest.raises(auto_update.UpdateError, match="разошлась"):
        updater.discover()


def test_safety_halt_can_only_be_acknowledged_while_stopped(tmp_path, monkeypatch) -> None:
    safety_file = tmp_path / "safety.json"
    safety_file.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(background_control, "SAFETY_HALT_FILE", safety_file)
    monkeypatch.setattr(background_control, "_dashboard_online", lambda: False)
    monkeypatch.setattr(background_control, "_worker_lock_active", lambda: False)
    monkeypatch.setattr(background_control, "_runtime", lambda: ({}, True))

    assert background_control.acknowledge_safety_halt() == 1
    assert safety_file.is_file()

    monkeypatch.setattr(background_control, "_runtime", lambda: ({}, False))
    assert background_control.acknowledge_safety_halt() == 0
    assert not safety_file.exists()


def test_deploy_writes_persistent_gate_before_git_merge(tmp_path, monkeypatch) -> None:
    updater = _updater()
    gate = tmp_path / "update-gate.json"
    monkeypatch.setattr(auto_update, "UPDATE_GATE_FILE", gate)
    monkeypatch.setattr(auto_update, "TRUSTED_RELEASE_FILE", tmp_path / "trusted.json")
    monkeypatch.setattr(updater, "_assert_repository_state", lambda *args, **kwargs: None)
    monkeypatch.setattr(updater, "_background_running", lambda: False)
    monkeypatch.setattr(updater, "_dashboard_online", lambda: False)
    monkeypatch.setattr(updater, "_worker_lock_active", lambda: False)
    monkeypatch.setattr(updater, "_backup_database", lambda: None)
    monkeypatch.setattr(updater, "_install_current_release", lambda: None)

    def fake_git(*args: str, **kwargs):
        del kwargs
        if args[0] == "merge":
            assert json.loads(gate.read_text(encoding="utf-8"))["state"] == "DEPLOYING"
        return _completed()

    monkeypatch.setattr(auto_update, "_git", fake_git)
    candidate = auto_update.UpdateCandidate("a" * 40, "b" * 40, "origin", "main")

    assert updater.deploy(candidate) == "STOPPED_BY_USER"
    assert not gate.exists()


def test_failed_deploy_keeps_separate_update_gate(tmp_path, monkeypatch) -> None:
    updater = _updater()
    gate = tmp_path / "update-gate.json"
    demo_safety = tmp_path / "demo-safety.json"
    monkeypatch.setattr(auto_update, "UPDATE_GATE_FILE", gate)
    monkeypatch.setattr(auto_update, "TRUSTED_RELEASE_FILE", tmp_path / "trusted.json")
    monkeypatch.setattr(auto_update, "SAFETY_HALT_FILE", demo_safety)
    monkeypatch.setattr(updater, "_assert_repository_state", lambda *args, **kwargs: None)
    monkeypatch.setattr(updater, "_background_running", lambda: False)
    monkeypatch.setattr(updater, "_dashboard_online", lambda: False)
    monkeypatch.setattr(updater, "_worker_lock_active", lambda: False)
    monkeypatch.setattr(updater, "_backup_database", lambda: None)
    monkeypatch.setattr(auto_update, "_git", lambda *args, **kwargs: _completed())
    monkeypatch.setattr(
        updater,
        "_install_current_release",
        lambda: (_ for _ in ()).throw(auto_update.UpdateError("broken dependency")),
    )
    candidate = auto_update.UpdateCandidate("a" * 40, "b" * 40, "origin", "main")

    with pytest.raises(auto_update.UpdateError, match="broken dependency"):
        updater.deploy(candidate)

    assert json.loads(gate.read_text(encoding="utf-8"))["state"] == "FAILED"
    assert not demo_safety.exists()


def test_dirty_boot_sets_integrity_gate_and_does_not_start_background(
    tmp_path, monkeypatch
) -> None:
    started: list[bool] = []
    stop_file = tmp_path / "stop"
    gate_file = tmp_path / "gate.json"
    monkeypatch.setattr(auto_update, "DATA_DIR", tmp_path)
    monkeypatch.setattr(auto_update, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(auto_update, "LOG_FILE", tmp_path / "logs" / "update.log")
    monkeypatch.setattr(auto_update, "LOCK_FILE", tmp_path / "update.lock")
    monkeypatch.setattr(auto_update, "STOP_FILE", stop_file)
    monkeypatch.setattr(auto_update, "CHECK_NOW_FILE", tmp_path / "check")
    monkeypatch.setattr(auto_update, "UPDATE_GATE_FILE", gate_file)

    class IntegrityFailingUpdater:
        def __init__(self, logger) -> None:
            del logger
            self.status = {}

        def check_once(self, *, force: bool = False) -> bool:
            del force
            stop_file.write_text("stop", encoding="utf-8")
            raise auto_update.RepositoryIntegrityError("dirty worktree")

        def _write_integrity_gate(self, message: str) -> None:
            auto_update._atomic_json(
                gate_file,
                {"state": "INTEGRITY_FAILED", "message": message},
            )

        def _write_status(self, **changes) -> None:
            self.status.update(changes)

        def ensure_background_started(self) -> str:
            started.append(True)
            return "HEALTHY"

    monkeypatch.setattr(auto_update, "AutoUpdater", IntegrityFailingUpdater)

    assert auto_update.run_watcher() == 0
    assert not started
    assert json.loads(gate_file.read_text(encoding="utf-8"))["state"] == "INTEGRITY_FAILED"


def test_clean_discovery_clears_previous_integrity_gate(tmp_path, monkeypatch) -> None:
    updater = _updater()
    gate = tmp_path / "gate.json"
    trusted = tmp_path / "trusted.json"
    gate.write_text(json.dumps({"state": "INTEGRITY_FAILED"}), encoding="utf-8")
    trusted.write_text(json.dumps({"commit": "a" * 40}), encoding="utf-8")
    monkeypatch.setattr(auto_update, "UPDATE_GATE_FILE", gate)
    monkeypatch.setattr(auto_update, "TRUSTED_RELEASE_FILE", trusted)
    candidate = auto_update.UpdateCandidate("a" * 40, "a" * 40, "origin", "main")
    monkeypatch.setattr(updater, "discover", lambda: candidate)

    assert not updater.check_once()
    assert not gate.exists()


def test_equal_bootstrap_commit_is_validated_before_first_start(
    tmp_path, monkeypatch
) -> None:
    updater = _updater()
    trusted = tmp_path / "trusted.json"
    gate = tmp_path / "gate.json"
    monkeypatch.setattr(auto_update, "TRUSTED_RELEASE_FILE", trusted)
    monkeypatch.setattr(auto_update, "UPDATE_GATE_FILE", gate)
    candidate = auto_update.UpdateCandidate("a" * 40, "a" * 40, "origin", "main")
    validated: list[str] = []
    deployed: list[str] = []
    monkeypatch.setattr(updater, "discover", lambda: candidate)
    monkeypatch.setattr(updater, "validate", lambda item: validated.append(item.target))
    monkeypatch.setattr(
        updater,
        "deploy",
        lambda item: deployed.append(item.target) or "STOPPED_BY_USER",
    )

    assert not updater.check_once()
    assert validated == [candidate.current]
    assert deployed == [candidate.current]


def test_checkout_change_during_deploy_keeps_integrity_gate(
    tmp_path, monkeypatch
) -> None:
    updater = _updater()
    gate = tmp_path / "gate.json"
    monkeypatch.setattr(auto_update, "UPDATE_GATE_FILE", gate)
    monkeypatch.setattr(auto_update, "TRUSTED_RELEASE_FILE", tmp_path / "trusted.json")
    calls = 0

    def changing_checkout(*args, **kwargs) -> None:
        nonlocal calls
        del args, kwargs
        calls += 1
        if calls == 2:
            raise auto_update.RepositoryIntegrityError("HEAD changed")

    starts: list[str] = []
    monkeypatch.setattr(updater, "_assert_repository_state", changing_checkout)
    monkeypatch.setattr(updater, "_background_running", lambda: False)
    monkeypatch.setattr(updater, "_dashboard_online", lambda: False)
    monkeypatch.setattr(updater, "_worker_lock_active", lambda: False)
    monkeypatch.setattr(
        updater,
        "_background_command",
        lambda command, timeout: starts.append(command),
    )
    candidate = auto_update.UpdateCandidate("a" * 40, "b" * 40, "origin", "main")

    with pytest.raises(auto_update.RepositoryIntegrityError, match="HEAD changed"):
        updater.deploy(candidate)

    payload = json.loads(gate.read_text(encoding="utf-8"))
    assert payload["state"] == "INTEGRITY_FAILED"
    assert starts == []

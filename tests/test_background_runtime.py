from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone

import background_control
import background_launcher


class FinishedProcess:
    pid = 4242

    def poll(self) -> int:
        return 7


class SafetyHaltedProcess:
    pid = 4343

    def poll(self) -> int:
        return background_launcher.TESTNET_SAFETY_EXIT_CODE


class RunningProcess:
    pid = 4444

    def poll(self):
        return None


def _logger() -> logging.Logger:
    logger = logging.getLogger("test-background-runtime")
    logger.handlers.clear()
    logger.addHandler(logging.NullHandler())
    return logger


def test_stop_request_is_addressed_to_current_run(tmp_path, monkeypatch) -> None:
    request_path = tmp_path / "background_stop.json"
    monkeypatch.setattr(background_launcher, "STOP_REQUEST_FILE", request_path)

    request_path.write_text(json.dumps({"run_id": "old-run"}), encoding="utf-8")
    assert not background_launcher._targeted_stop_requested("current-run")

    request_path.write_text(json.dumps({"run_id": "current-run"}), encoding="utf-8")
    assert background_launcher._targeted_stop_requested("current-run")


def test_control_writes_atomic_targeted_stop_request(tmp_path, monkeypatch) -> None:
    request_path = tmp_path / "background_stop.json"
    monkeypatch.setattr(background_control, "STOP_REQUEST_FILE", request_path)

    background_control._write_stop_request("run-123")

    payload = json.loads(request_path.read_text(encoding="utf-8"))
    assert payload["run_id"] == "run-123"
    assert payload["requested_at"].endswith("+00:00")
    assert not list(tmp_path.glob("*.tmp"))


def test_failed_child_is_restarted_after_backoff(monkeypatch) -> None:
    child = background_launcher.ManagedChild(
        name="worker",
        command=["python", "trading_bot.py", "--loop"],
        environment={},
        process=FinishedProcess(),  # type: ignore[arg-type]
        started_monotonic=10.0,
    )
    launched: list[str] = []

    def fake_launch(target, logger, job) -> None:
        del logger, job
        launched.append(target.name)
        target.process = None

    monkeypatch.setattr(background_launcher, "_launch", fake_launch)

    background_launcher._maintain(child, _logger(), now=12.0)
    assert child.last_exit_code == 7
    assert child.restarts == 1
    assert child.next_start_monotonic == 17.0
    assert launched == []

    background_launcher._maintain(child, _logger(), now=16.9)
    assert launched == []
    background_launcher._maintain(child, _logger(), now=17.0)
    assert launched == ["worker"]


def test_safety_halted_worker_is_not_restarted(tmp_path, monkeypatch) -> None:
    safety_file = tmp_path / "safety.json"
    monkeypatch.setattr(background_launcher, "SAFETY_HALT_FILE", safety_file)
    child = background_launcher.ManagedChild(
        name="worker",
        command=["python", "trading_bot.py", "--loop"],
        environment={},
        process=SafetyHaltedProcess(),  # type: ignore[arg-type]
        started_monotonic=10.0,
    )
    launched: list[str] = []

    def fake_launch(target, logger, job) -> None:
        del logger, job
        launched.append(target.name)

    monkeypatch.setattr(background_launcher, "_launch", fake_launch)

    background_launcher._maintain(child, _logger(), now=12.0)
    background_launcher._maintain(child, _logger(), now=1_000.0)

    assert child.halted
    assert child.last_exit_code == background_launcher.TESTNET_SAFETY_EXIT_CODE
    assert child.restarts == 0
    assert launched == []
    assert json.loads(safety_file.read_text(encoding="utf-8"))["exit_code"] == 78


def test_supervisor_preserves_worker_safety_reason(tmp_path, monkeypatch) -> None:
    safety_file = tmp_path / "safety.json"
    original = {
        "created_at": "2026-08-24T12:00:00+00:00",
        "exit_code": 78,
        "reason": "specific reconciliation failure",
    }
    safety_file.write_text(json.dumps(original), encoding="utf-8")
    monkeypatch.setattr(background_launcher, "SAFETY_HALT_FILE", safety_file)
    child = background_launcher.ManagedChild(
        name="worker",
        command=["python", "trading_bot.py", "--loop"],
        environment={},
        process=SafetyHaltedProcess(),  # type: ignore[arg-type]
        started_monotonic=10.0,
    )

    background_launcher._maintain(child, _logger(), now=12.0)

    assert json.loads(safety_file.read_text(encoding="utf-8")) == original


def test_new_update_gate_stops_running_worker_and_blocks_restart(
    tmp_path, monkeypatch
) -> None:
    gate = tmp_path / "update-gate.json"
    safety = tmp_path / "safety.json"
    stop_file = tmp_path / "worker.stop"
    gate.write_text('{"state":"INTEGRITY_FAILED"}', encoding="utf-8")
    monkeypatch.setattr(background_launcher, "UPDATE_GATE_FILE", gate)
    monkeypatch.setattr(background_launcher, "SAFETY_HALT_FILE", safety)
    monkeypatch.setattr(background_launcher, "WORKER_STOP_FILE", stop_file)
    process = RunningProcess()
    child = background_launcher.ManagedChild(
        name="worker",
        command=["python", "trading_bot.py", "--loop"],
        environment={},
        process=process,  # type: ignore[arg-type]
    )
    terminated: list[bool] = []

    def fake_terminate(target, logger, timeout, heartbeat=None) -> None:
        del logger, timeout, heartbeat
        assert stop_file.is_file()
        assert target is child
        terminated.append(True)

    monkeypatch.setattr(background_launcher, "_terminate", fake_terminate)

    background_launcher._synchronize_worker_gate(child, _logger(), "run-1")

    assert terminated == [True]
    assert child.halted
    assert child.halt_reason == "UPDATE_GATE"
    assert child.process is None
    assert not stop_file.exists()

    gate.unlink()
    background_launcher._synchronize_worker_gate(child, _logger(), "run-1")
    assert not child.halted
    assert child.halt_reason == ""


def test_instance_lease_allows_only_one_supervisor(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(background_launcher, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(background_launcher, "DATA_DIR", tmp_path)
    monkeypatch.setattr(background_launcher, "STATUS_FILE", tmp_path / "status.json")
    background_launcher._atomic_json(
        background_launcher.STATUS_FILE,
        {"supervisor_pid": os.getpid()},
    )

    first = background_launcher.InstanceLease()
    second = background_launcher.InstanceLease()
    try:
        assert first.acquire()
        assert not second.acquire()
    finally:
        second.release()
        first.release()


def test_runtime_rejects_invalid_and_stale_status(tmp_path, monkeypatch) -> None:
    status_path = tmp_path / "background_status.json"
    monkeypatch.setattr(background_control, "STATUS_FILE", status_path)
    monkeypatch.setattr(background_control, "pid_is_alive", lambda process_id: True)

    status_path.write_text(
        json.dumps({"supervisor_pid": "broken", "updated_at": "not-a-date"}),
        encoding="utf-8",
    )
    _, running = background_control._runtime()
    assert not running

    status_path.write_text(
        json.dumps(
            {
                "supervisor_pid": 123,
                "updated_at": (
                    datetime.now(timezone.utc) - timedelta(minutes=5)
                ).isoformat(),
            }
        ),
        encoding="utf-8",
    )
    _, running = background_control._runtime()
    assert not running

    status_path.write_text(
        json.dumps(
            {
                "supervisor_pid": 123,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        ),
        encoding="utf-8",
    )
    _, running = background_control._runtime()
    assert running


def test_stop_refuses_orphan_worker_without_supervisor(monkeypatch) -> None:
    monkeypatch.setattr(background_control, "_runtime", lambda: ({}, False))
    monkeypatch.setattr(background_control, "_dashboard_online", lambda: False)
    monkeypatch.setattr(background_control, "_worker_lock_active", lambda: True)

    assert background_control.stop_background() == 1

"""RUN_WORKER_IN_API: the background jobs run in a thread of the API process."""

import logging
import threading
import time

from fastapi.testclient import TestClient

import app.main as main_module
from app import worker
from app.settings import get_settings


def _worker_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "resilience-worker" and t.is_alive()]


def _record_jobs(monkeypatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(worker, "purge_seen_auth_events", lambda: calls.append("purge") or 0)
    monkeypatch.setattr(worker, "expire_disbursements", lambda: calls.append("expire") or {})
    monkeypatch.setattr(worker, "recheck_nip05", lambda: calls.append("nip05") or {})
    return calls


def _app_with(monkeypatch, enabled: bool):
    settings = get_settings().model_copy(update={"run_worker_in_api": enabled})
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)
    return main_module.create_app()


def test_api_runs_the_jobs_in_a_thread_and_stops_it_on_shutdown(monkeypatch):
    calls = _record_jobs(monkeypatch)
    with TestClient(_app_with(monkeypatch, True)):
        deadline = time.monotonic() + 5
        while len(set(calls)) < 3 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert {"purge", "expire", "nip05"} <= set(calls)
        assert len(_worker_threads()) == 1
    assert _worker_threads() == []


def test_api_does_not_run_the_jobs_by_default(monkeypatch):
    calls = _record_jobs(monkeypatch)
    assert get_settings().run_worker_in_api is False
    with TestClient(_app_with(monkeypatch, False)):
        time.sleep(0.1)
        assert _worker_threads() == []
    assert calls == []


def test_jobs_log_at_info_when_nothing_else_configured_logging(monkeypatch, capsys):
    # Under uvicorn the root logger has no handler, which used to drop every INFO line here.
    _record_jobs(monkeypatch)
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    monkeypatch.setattr(worker.log, "handlers", [])
    monkeypatch.setattr(worker.log, "disabled", False)  # alembic's fileConfig disables it in tests
    try:
        thread, stop = worker.start_in_background()
        stop.set()
        thread.join(timeout=5)
    finally:
        worker.log.setLevel(logging.NOTSET)
    assert "worker: background jobs are running inside the API process" in capsys.readouterr().err


def test_a_failing_job_does_not_stop_the_loop(monkeypatch):
    calls = _record_jobs(monkeypatch)

    def broken() -> int:
        calls.append("purge")
        raise RuntimeError("database went away")

    monkeypatch.setattr(worker, "purge_seen_auth_events", broken)
    thread, stop = worker.start_in_background()
    try:
        deadline = time.monotonic() + 5
        while "nip05" not in calls and time.monotonic() < deadline:
            time.sleep(0.02)
        assert "nip05" in calls and thread.is_alive()
    finally:
        stop.set()
        thread.join(timeout=5)
    assert not thread.is_alive()

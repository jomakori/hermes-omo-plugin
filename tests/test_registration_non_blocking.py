"""Registration must not block on orphaned self-patch dispatch (cold-boot fix).

`_restore()` runs synchronously inside `OmoEngine.__init__`, which `register()`
calls directly and the gateway waits on. Before this fix, `_restore()` called
`_maybe_dispatch_self_patch()` inline once per orphaned INTERRUPTED worker it
found on disk -- a chain resolution plus a provider round trip per worker --
which is exactly what blocked registration past the gateway's 60s load timeout
with a double-digit INTERRUPTED backlog (~14 orphaned runs in a real
`~/.omo/runs.json`). The fix queues that work into `_deferred_self_patch_workers`
and drains it from a background thread, triggered from `set_status_notifier()`
once the gateway is actually serving -- `register()` returns the moment that
call does, not the moment the backlog finishes dispatching.
"""

from __future__ import annotations

import logging
import pathlib
import sys
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from orchestrator import session
from orchestrator.engine import OmoEngine
from orchestrator.models import RUNNING, Run, Worker
from orchestrator.store import RunStore


class FakeLifecycle:
    """No real dispatch is expected anywhere in this suite -- only queuing."""

    def launch(self, request):
        raise AssertionError("no real dispatch expected in this suite")

    def wait(self, handle, *, timeout_seconds=None):
        return None

    def result(self, handle):
        return {}

    def cancel(self, handle, *, reason=""):
        return None


class FakeCtx:
    def __init__(self, lifecycle):
        self.subagent_lifecycle = lifecycle

    def get_config(self, key, default=None):
        return default

    def emit(self, event, payload=None):
        pass


@pytest.fixture(autouse=True)
def _one_process_per_test(monkeypatch):
    # Liveness is a hold kept in process memory (orchestrator.session); a hold
    # left over from an earlier test would make these orphaned runs read as live.
    monkeypatch.setattr(session, "_HELD_RUNS", {})


def _orphaned_runs(count: int) -> dict[str, Run]:
    """N runs left RUNNING by a process that is gone: no live hold, no session."""
    runs: dict[str, Run] = {}
    for i in range(count):
        run_id = f"orphaned_{i}"
        worker = Worker(run_id=run_id, agent_name="hephaestus", task="fix it", chain=(), status=RUNNING)
        runs[run_id] = Run(run_id=run_id, goal="fix it", workers=[worker])
    return runs


def _slow_self_patch_tracker(monkeypatch, delay=0.05):
    """Patch `_maybe_dispatch_self_patch` to record calls and simulate real latency.

    Patched on the class, before the engine that will call it exists -- this is
    what proves `_restore()` cannot be calling it inline: a 20-worker backlog at
    50ms each would take >=1s if dispatched synchronously during `__init__`.
    """
    calls: list[str] = []

    def fake(self, worker):
        calls.append(worker.run_id)
        time.sleep(delay)

    monkeypatch.setattr(OmoEngine, "_maybe_dispatch_self_patch", fake)
    return calls


def _wait_for(predicate, timeout=2.0, step=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


def test_restore_does_not_dispatch_self_patch_inline(tmp_path, monkeypatch):
    """register() -> __init__ -> _restore() must return fast even with a 20-run backlog."""
    store = RunStore(path=tmp_path / "runs.json")
    orphaned = _orphaned_runs(20)
    store.save(orphaned)

    calls = _slow_self_patch_tracker(monkeypatch, delay=0.05)

    start = time.monotonic()
    engine = OmoEngine(FakeCtx(FakeLifecycle()), store=store)
    elapsed = time.monotonic() - start

    assert elapsed < 1.0, f"registration took {elapsed:.2f}s; _restore() must not dispatch inline"
    assert calls == [], "no self-patch dispatch may happen during _restore()/__init__"
    assert len(engine._deferred_self_patch_workers) == 20
    assert {w.run_id for w in engine._deferred_self_patch_workers} == set(orphaned)


def test_self_patch_fires_only_after_set_status_notifier(tmp_path, monkeypatch):
    """The deferred backlog drains once the gateway wires a notifier -- not before."""
    store = RunStore(path=tmp_path / "runs.json")
    orphaned = _orphaned_runs(5)
    store.save(orphaned)

    calls = _slow_self_patch_tracker(monkeypatch, delay=0.02)
    engine = OmoEngine(FakeCtx(FakeLifecycle()), store=store)

    assert calls == []  # construction alone must not fire anything

    engine.set_status_notifier(None)

    assert _wait_for(lambda: len(calls) == 5), f"expected 5 dispatches, saw {calls}"
    assert set(calls) == set(orphaned)
    assert engine._deferred_self_patch_workers == []


def test_second_set_status_notifier_does_not_double_dispatch(tmp_path, monkeypatch):
    """A reload calling set_status_notifier again must not re-fire the same workers."""
    store = RunStore(path=tmp_path / "runs.json")
    orphaned = _orphaned_runs(3)
    store.save(orphaned)

    calls = _slow_self_patch_tracker(monkeypatch, delay=0.02)
    engine = OmoEngine(FakeCtx(FakeLifecycle()), store=store)

    engine.set_status_notifier(None)
    assert _wait_for(lambda: len(calls) == 3)

    engine.set_status_notifier(None)  # simulate a reload re-attaching the notifier
    time.sleep(0.1)  # give any (wrongly re-armed) drain thread a chance to run

    assert len(calls) == 3, f"expected no further dispatch, saw {calls}"


def test_restore_logs_duration_and_deferred_count(tmp_path, caplog):
    """_restore() (what register() blocks on) must log its own time and backlog size."""
    store = RunStore(path=tmp_path / "runs.json")
    orphaned = _orphaned_runs(4)
    store.save(orphaned)

    with caplog.at_level(logging.INFO, logger="orchestrator.engine"):
        OmoEngine(FakeCtx(FakeLifecycle()), store=store)

    restore_logs = [record.getMessage() for record in caplog.records if "restore completed" in record.getMessage()]
    assert restore_logs, caplog.text
    assert "4" in restore_logs[0]

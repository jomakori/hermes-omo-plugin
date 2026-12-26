"""A restart inherits pinned status messages; it must finish them in place.

The message id is persisted by the process that posted the message, but the live
tracker only knows ids it has been told, and `register()` runs while
`engine.runs` is still empty — the record is loaded lazily by `_restore()`.
Adoption therefore has to follow the load, and every run this process inherited
and is not executing must be repainted once and unpinned once: an edit on the
message it already owns, never a second post (a restart that inherited
twenty-five rows must not answer with twenty-five new pings).
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import sys
import types

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from orchestrator import session
from orchestrator.chains import ChainResolver
from orchestrator.engine import ORPHANED_CAUSE, OmoEngine
from orchestrator.models import INTERRUPTED, RUNNING
from orchestrator.status_tracker import StatusTracker
from orchestrator.store import RunStore


# ── the host bridge and its stand-ins ────────────────────────────────────
def bind_session(monkeypatch, session_id):
    module = types.ModuleType("gateway.session_context")
    values = {"HERMES_SESSION_ID": session_id}
    module.get_session_env = lambda name, default="": values.get(name, default)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "gateway", types.ModuleType("gateway"))
    monkeypatch.setitem(sys.modules, "gateway.session_context", module)


def unbind_session(monkeypatch):
    monkeypatch.setitem(sys.modules, "gateway.session_context", None)
    # A dead process holds nothing: drop any in-process run hold the seed left.
    with session._HELD_LOCK:
        session._HELD_RUNS.clear()


@dataclasses.dataclass
class FakeRequest:
    goal: str
    context: str | None
    role: str
    model: str | None
    allowed_toolsets: tuple
    metadata: dict


def request_factory(*, goal, context, spec, model, toolsets):
    return FakeRequest(
        goal=goal,
        context=context,
        role="orchestrator" if spec.orchestrator else "leaf",
        model=model,
        allowed_toolsets=toolsets,
        metadata={"omo_agent": spec.name},
    )


@dataclasses.dataclass
class FakeHandle:
    model: str


class FakeLifecycle:
    def __init__(self):
        self.launches = []
        self.cancelled = []

    def launch(self, request):
        self.launches.append(request.model)
        return FakeHandle(request.model)

    def wait(self, handle, *, timeout_seconds=None):
        return None

    def result(self, handle):
        return {"summary": "done", "model": handle.model}

    def create(self, *args, **kwargs):
        raise AssertionError("unexpected create")

    def cancel(self, handle, *, reason=""):
        self.cancelled.append(handle.model)
        return None


class FakeCtx:
    def __init__(self, lifecycle, config=None):
        self.subagent_lifecycle = lifecycle
        self._config = config or {}
        self.spawned = []
        self.events = []

    def get_config(self, key, default=None):
        return self._config.get(key, default)

    def emit(self, event, payload=None):
        self.events.append((event, payload))

    def spawn_task(self, coro):
        self.spawned.append(coro)


class FakeNotifier:
    """Records the two calls the sweep is allowed to make, in order.

    It has no `post`: the sweep can only adopt and edit, and a test that could
    pass with a fresh message would not be testing the sweep.
    """

    def __init__(self):
        self.calls = []
        self.adopted = []
        self.settled = []

    def adopt(self, run_key, message_id):
        self.calls.append(("adopt", run_key))
        self.adopted.append((run_key, message_id))

    def settle_inherited(self, run_key, message_id, events):
        self.calls.append(("settle", run_key))
        self.settled.append((run_key, message_id, events))


@pytest.fixture(autouse=True)
def _one_process_per_test(monkeypatch):
    monkeypatch.setattr(session, "_HELD_RUNS", {})


def make_engine(path, config=None, restore=True, monkeypatch=None):
    lifecycle = FakeLifecycle()
    ctx = FakeCtx(lifecycle, config)
    if not restore:
        original = OmoEngine._restore
        monkeypatch.setattr(OmoEngine, "_restore", lambda self: None)
        try:
            engine = OmoEngine(ctx, lifecycle=lifecycle, request_factory=request_factory, store=RunStore(path=path))
        finally:
            monkeypatch.setattr(OmoEngine, "_restore", original)
    else:
        engine = OmoEngine(ctx, lifecycle=lifecycle, request_factory=request_factory, store=RunStore(path=path))
    engine.chains = ChainResolver(config or {})
    return engine


def record_with_pin(path, message_id="persisted-1"):
    """A record a dead process left behind: RUNNING, mid-flight, with a pinned id."""
    bind_session_value = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    record = bind_session_value["runs"][0]
    record["workers"][0]["status"] = RUNNING
    record["workers"][0]["finished_at"] = None
    record["workers"][0]["error"] = ""
    record["status_message_id"] = message_id
    pathlib.Path(path).write_text(json.dumps(bind_session_value), encoding="utf-8")
    return record["run_id"]


def record_terminal_pin(path, message_id="persisted-1", status="FAILED"):
    """A record whose run already ended but still carries a stale pin."""
    bind_session_value = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    record = bind_session_value["runs"][0]
    record["workers"][0]["status"] = status
    record["workers"][0]["finished_at"] = 1234.0
    record["workers"][0]["error"] = "boom" if status == "FAILED" else ""
    record["status_message_id"] = message_id
    record["status_pinned_id"] = message_id
    pathlib.Path(path).write_text(json.dumps(bind_session_value), encoding="utf-8")
    return record["run_id"]


def seed_terminal_pin(path, message_id="persisted-1", status="FAILED"):
    """Dispatch once, then rewrite the record as a terminal run with a stale pin."""
    engine = make_engine(path)
    engine.dispatch(goal="fix the flaky test", target="hephaestus")
    engine._persist()
    del engine
    return record_terminal_pin(path, message_id, status)


def seed_run(path, message_id="persisted-1"):
    """Dispatch once so the record exists, then leave it the way a dead process did."""
    engine = make_engine(path)
    engine.dispatch(goal="fix the flaky test", target="hephaestus")
    engine._persist()
    del engine
    return record_with_pin(path, message_id)


def test_an_attach_before_the_load_adopts_before_the_reconcile_speaks(tmp_path, monkeypatch):
    """The plugin's real order: notifier first, record load second.

    `_restore` emits `worker_interrupted` for the runs it settles, and an event
    whose message id the tracker does not know has no struct to edit — it would
    leave the pre-restart message frozen. So the load adopts before it speaks.
    """
    path = tmp_path / "runs.json"
    bind_session(monkeypatch, "sess-gone")
    run_id = seed_run(path)
    unbind_session(monkeypatch)

    restarted = make_engine(path, restore=False, monkeypatch=monkeypatch)
    notifier = FakeNotifier()
    restarted.set_status_notifier(notifier)
    assert notifier.calls == []  # nothing loaded yet, nothing adopted

    restarted._restore()

    assert notifier.calls[:2] == [("adopt", run_id), ("settle", run_id)]


# ── the engine: adopt after the load, sweep once ──────────────────────────
def test_the_restart_adopts_the_persisted_id_before_it_speaks(tmp_path, monkeypatch):
    path = tmp_path / "runs.json"
    bind_session(monkeypatch, "sess-gone")
    run_id = seed_run(path)
    unbind_session(monkeypatch)

    restarted = make_engine(path)
    notifier = FakeNotifier()
    # Registration order is the bug: the notifier arrives after the record does,
    # so the attach itself has to teach the tracker and finish what it inherited.
    restarted.set_status_notifier(notifier)

    assert (run_id, "persisted-1") in notifier.adopted
    # The interruption emit carries a cause the tracker needs an id to edit.
    assert [call for call in notifier.calls if call[0] == "adopt"][0] == ("adopt", run_id)
    assert ("settle", run_id) in notifier.calls
    assert notifier.calls.index(("adopt", run_id)) < notifier.calls.index(("settle", run_id))
    assert [run for run, _id, _events in notifier.settled] == [run_id]
    assert notifier.settled[0][1] == "persisted-1"
    assert [payload["cause"] for _event, payload in notifier.settled[0][2]] == [ORPHANED_CAUSE]
    assert restarted.runs[run_id].workers[0].status == INTERRUPTED


def test_the_sweep_is_one_pass_not_a_tick(tmp_path, monkeypatch):
    path = tmp_path / "runs.json"
    bind_session(monkeypatch, "sess-gone")
    run_id = seed_run(path)
    unbind_session(monkeypatch)

    restarted = make_engine(path)
    first = FakeNotifier()
    restarted.set_status_notifier(first)
    second = FakeNotifier()
    restarted.set_status_notifier(second)
    restarted.status(run_id)
    restarted.status(run_id)

    assert len(first.settled) == 1
    # A second attach repaints nothing: the run was already finished once.
    assert second.settled == []


def test_a_terminal_run_with_a_stale_pin_is_settled_once_on_restart(tmp_path, monkeypatch):
    path = tmp_path / "runs.json"
    bind_session(monkeypatch, "sess-gone")
    run_id = seed_terminal_pin(path, status="FAILED")
    unbind_session(monkeypatch)

    restarted = make_engine(path)
    assert restarted.runs[run_id].workers[0].status == "FAILED"
    first = FakeNotifier()
    restarted.set_status_notifier(first)
    second = FakeNotifier()
    restarted.set_status_notifier(second)

    assert [run for run, _id, _events in first.settled] == [run_id]
    assert first.settled[0][1] == "persisted-1"
    events = first.settled[0][2]
    assert [event for event, _payload in events] == ["worker_failed"]
    # The stale pin is swept once; a second attach does not queue it again.
    assert second.settled == []


def test_a_late_notifier_also_sweeps_a_terminal_stale_pin(tmp_path, monkeypatch):
    path = tmp_path / "runs.json"
    bind_session(monkeypatch, "sess-gone")
    run_id = seed_terminal_pin(path, status="CANCELLED")
    unbind_session(monkeypatch)

    restarted = make_engine(path)
    restarted.status(run_id)  # load before any notifier exists
    notifier = FakeNotifier()
    restarted.set_status_notifier(notifier)

    assert [run for run, _id, _events in notifier.settled] == [run_id]
    assert notifier.settled[0][2][0][0] == "worker_cancelled"


def test_a_run_this_process_still_holds_is_not_settled(tmp_path, monkeypatch):
    path = tmp_path / "runs.json"
    bind_session(monkeypatch, "sess-live")
    engine = make_engine(path)
    # Background: this process holds the run, so it is not inherited work.
    run_id = engine.dispatch(goal="long job", target="hephaestus", background=True)["run_id"]
    engine.runs[run_id].status_message_id = "persisted-1"
    engine.runs[run_id].workers[0].status = RUNNING
    engine.runs[run_id].workers[0].finished_at = None
    engine._persist()

    restarted = make_engine(path)
    notifier = FakeNotifier()
    restarted.set_status_notifier(notifier)
    restarted.status(run_id)

    # Liveness is the hold, so the reconcile must leave a held run alone…
    assert restarted.runs[run_id].workers[0].status == RUNNING
    # …and the sweep must refuse it even when handed the worker directly.
    restarted._settle_inherited_status([(restarted.runs[run_id].workers[0], ORPHANED_CAUSE)])
    assert notifier.settled == []
    for coro in engine._ctx.spawned:
        coro.close()


def test_a_run_with_no_recorded_message_is_left_alone(tmp_path, monkeypatch):
    path = tmp_path / "runs.json"
    bind_session(monkeypatch, "sess-gone")
    engine = make_engine(path)
    run_id = engine.dispatch(goal="fix it", target="hephaestus")["run_id"]
    engine._persist()
    del engine
    record_with_pin(path, message_id=None)
    unbind_session(monkeypatch)

    restarted = make_engine(path)
    notifier = FakeNotifier()
    restarted.set_status_notifier(notifier)
    restarted.status(run_id)

    assert notifier.settled == []
    # The record is still settled: no message to repaint does not mean a live run.
    assert restarted.runs[run_id].workers[0].status == INTERRUPTED


def test_a_late_notifier_still_learns_the_ids_of_runs_already_loaded(tmp_path, monkeypatch):
    path = tmp_path / "runs.json"
    bind_session(monkeypatch, "sess-gone")
    run_id = seed_run(path)
    unbind_session(monkeypatch)

    restarted = make_engine(path)
    restarted.status(run_id)  # loads and settles before any notifier exists
    notifier = FakeNotifier()
    restarted.set_status_notifier(notifier)

    assert (run_id, "persisted-1") in notifier.adopted


# ── the tracker: settle in place, release the pin once ────────────────────
class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _interrupted_payload(run_id="omo_1"):
    return {
        "run_id": run_id,
        "goal": "fix the bug",
        "agent": "hephaestus",
        "task": "fix the bug",
        "cause": ORPHANED_CAUSE,
    }


def test_settle_edits_the_owned_message_and_releases_its_pin():
    tracker = StatusTracker(clock=FakeClock())
    tracker.apply("worker_running", _interrupted_payload())
    tracker.note_message_id("omo_1", "1")

    action = tracker.settle("omo_1", [("worker_interrupted", _interrupted_payload())])

    assert action is not None
    assert action.kind == "edit"
    assert action.message_id == "1"
    assert action.unpin is True
    assert "⚠️" in action.text or "interrupted" in action.text.lower()
    # Nothing ticks a terminal inherited run again.
    assert tracker.tick() == []


def test_settle_releases_the_pin_only_once():
    tracker = StatusTracker(clock=FakeClock())
    tracker.apply("worker_running", _interrupted_payload())
    tracker.note_message_id("omo_1", "1")
    tracker.settle("omo_1", [("worker_interrupted", _interrupted_payload())])

    # The state is terminal: a second pass has nothing left to say or release.
    assert tracker.settle("omo_1", [("worker_interrupted", _interrupted_payload())]) is None


def test_settle_without_a_message_id_says_nothing():
    tracker = StatusTracker(clock=FakeClock())
    assert tracker.settle("omo_unknown", [("worker_interrupted", _interrupted_payload("omo_unknown"))]) is None


def test_an_adopted_id_with_no_content_does_not_heartbeat():
    # An adopted id whose run has heard no event has no struct to render: a
    # heartbeat would replace the previous process's message with an empty one.
    tracker = StatusTracker(clock=FakeClock(), heartbeat_interval=1.0)
    tracker.adopt("omo_1", "1")
    assert tracker.tick() == []

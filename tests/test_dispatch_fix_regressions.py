"""Regressions for dispatch defects: non-blocking registration, holds, settle queue.

These tests pin the boundary between `register()` (which the gateway waits on and
abandons after a 60s load timeout) and status delivery / cleanup work that must
happen off that path. They also pin a deferred self-patch log counter so a
skipped candidate is never reported as a dispatch.
"""

from __future__ import annotations

import dataclasses
import logging
import pathlib
import sys
import threading
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import __init__ as plugin
from orchestrator import session
from orchestrator.chains import ChainResolver
from orchestrator.engine import OmoEngine
from orchestrator.models import FAILED, RUNNING, Run, Worker
from orchestrator.status_notifier import StatusNotifier
from orchestrator.store import RunStore


class FakeRequest:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


@dataclasses.dataclass
class FakeHandle:
    model: str


class FakeLifecycle:
    def __init__(self):
        self.launched = []
        self.cancelled = []

    def launch(self, request):
        self.launched.append(request)
        return FakeHandle(getattr(request, "model", None))

    def wait(self, handle, *, timeout_seconds=None):
        return None

    def result(self, handle):
        return {"summary": "done"}

    def cancel(self, handle, *, reason=""):
        self.cancelled.append(handle)
        return None


class FakeCtx:
    def __init__(self, lifecycle=None, config=None):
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


class RecordingCtx(FakeCtx):
    def __init__(self, lifecycle=None, config=None):
        super().__init__(lifecycle, config)
        self.tools = {}
        self.hooks = {}
        self.commands = {}
        self.skills = {}
        self.unload = []

    def register_tool(self, **kwargs):
        self.tools[kwargs["name"]] = kwargs

    def register_hook(self, hook_name, callback):
        self.hooks[hook_name] = callback

    def register_command(self, name, handler, description=""):
        self.commands[name] = handler

    def register_skill(self, name, path, description=""):
        self.skills[name] = path

    def on_unload(self, callback):
        self.unload.append(callback)


@pytest.fixture(autouse=True)
def _one_process_per_test(monkeypatch):
    monkeypatch.setattr(session, "_HELD_RUNS", {})


def _request_factory(*, goal, context, spec, model, toolsets):
    return FakeRequest(
        goal=goal,
        context=context,
        role="orchestrator" if spec.orchestrator else "leaf",
        model=model,
        allowed_toolsets=toolsets,
        metadata={"omo_agent": spec.name},
    )


def _make_engine(path, config=None):
    lifecycle = FakeLifecycle()
    ctx = FakeCtx(lifecycle, config)
    engine = OmoEngine(
        ctx,
        lifecycle=lifecycle,
        request_factory=_request_factory,
        store=RunStore(path=path),
    )
    engine.chains = ChainResolver(config or {})
    return engine


def _write_orphan(path, run_id="inherited_run_1", message_id="persisted-1", *, route=True):
    worker = Worker(
        run_id=run_id,
        agent_name="hephaestus",
        task="fix the flaky test",
        chain=("hephaestus",),
        status=RUNNING,
    )
    run = Run(
        run_id=run_id,
        goal="fix the flaky test",
        workers=[worker],
        status_message_id=message_id,
        platform="discord" if route else None,
        chat_id="chat-1" if route else None,
        thread_id="" if route else None,
        session_id=None,
    )
    RunStore(path=path).save({run_id: run})
    return run_id


def _write_terminal_pinned(path, run_id="inherited_failed_1", message_id="persisted-pin-1"):
    worker = Worker(
        run_id=run_id,
        agent_name="hephaestus",
        task="fix the flaky test",
        chain=("hephaestus",),
        status=FAILED,
        error="boom",
        finished_at=1234.0,
    )
    run = Run(
        run_id=run_id,
        goal="fix the flaky test",
        workers=[worker],
        status_message_id=message_id,
        status_pinned_id=message_id,
        platform="discord",
        chat_id="chat-1",
        thread_id="",
        session_id=None,
    )
    RunStore(path=path).save({run_id: run})
    return run_id


def _wait_for(predicate, timeout=2.0, step=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


class FakeTransport:
    usable = True
    last_gone = False
    last_pin_limit = False
    loop = None

    def __init__(self):
        self.edits = []
        self.unpins = []
        self.posts = []

    def edit(self, run_key, message_id, text):
        self.edits.append((run_key, message_id, text))
        return True

    def unpin(self, run_key, message_id):
        self.unpins.append((run_key, message_id))
        return True

    def post(self, run_key, text):
        self.posts.append((run_key, text))
        raise AssertionError("a settling inherited message must never post a new one")


def test_register_returns_and_registers_surfaces_while_status_delivery_blocks(tmp_path, monkeypatch):
    path = tmp_path / "runs.json"
    _write_orphan(path, message_id="persisted-1")
    ctx = RecordingCtx(
        config={
            "state_path": str(path),
            "reconcile_seconds": 0,
            "self_patch_enabled": False,
        }
    )
    release = threading.Event()
    entered = threading.Event()
    calls = []

    def blocking_settle(self, run_key, message_id, events):
        calls.append((run_key, message_id, events))
        entered.set()
        release.wait(timeout=3.0)

    monkeypatch.setattr(StatusNotifier, "settle_inherited", blocking_settle)

    errors = []

    def run_register():
        try:
            plugin.register(ctx)
        except BaseException as exc:  # noqa: BLE001 - surfaced in the assertion
            errors.append(exc)

    thread = threading.Thread(target=run_register, name="register-under-test", daemon=True)
    try:
        thread.start()
        thread.join(timeout=1.5)
        blocked = thread.is_alive()
        release.set()
        thread.join(timeout=2.0)

        assert not blocked, "register() blocked on inherited status delivery"
        assert errors == []
        assert set(ctx.tools) == {"omo", "omo_task", "jev_ask"}
        assert set(ctx.commands) == {"omo", "jev_report"}
        assert set(ctx.skills) == set(plugin.AGENTS)
        assert len(ctx.unload) == 1
        assert entered.wait(1.0), "the queued inherited settle never reached the worker"
        assert [run_key for run_key, _id, _events in calls] == ["inherited_run_1"]
        assert calls[0][1] == "persisted-1"
    finally:
        release.set()
        thread.join(timeout=2.0)
        if ctx.unload:
            ctx.unload[0]()


def test_engine_queues_inherited_settle_until_the_notifier_starts(tmp_path):
    path = tmp_path / "runs.json"
    run_id = _write_orphan(path, message_id="persisted-1")
    engine = OmoEngine(
        FakeCtx(
            config={
                "state_path": str(path),
                "reconcile_seconds": 0,
                "self_patch_enabled": False,
            }
        ),
        store=RunStore(path=path),
    )
    transport = FakeTransport()
    notifier = StatusNotifier(
        None,
        engine=engine,
        transport_factory=lambda route: transport,
        tick_seconds=0.05,
    )
    try:
        engine.set_status_notifier(notifier)
        assert run_id in engine._swept_runs, "the sweep is marked settled once queued"
        assert transport.edits == []
        assert transport.unpins == []

        # A second attach must not queue the same inherited run twice.
        engine.set_status_notifier(notifier)
        assert notifier._queue.qsize() == 1

        notifier.start()
        assert _wait_for(lambda: len(transport.edits) == 1 and len(transport.unpins) == 1)
        time.sleep(0.1)
        assert len(transport.edits) == 1
        assert transport.edits[0][0] == run_id
        assert transport.edits[0][1] == "persisted-1"
        assert transport.unpins == [(run_id, "persisted-1")]
        assert transport.posts == []
    finally:
        notifier.stop()
        engine.shutdown()


def test_restart_unpins_a_terminal_run_with_a_stale_pin_and_clears_bookkeeping(tmp_path):
    path = tmp_path / "runs.json"
    run_id = _write_terminal_pinned(path)
    engine = OmoEngine(
        FakeCtx(
            config={
                "state_path": str(path),
                "reconcile_seconds": 0,
                "self_patch_enabled": False,
            }
        ),
        store=RunStore(path=path),
    )
    transport = FakeTransport()
    notifier = StatusNotifier(
        None,
        engine=engine,
        transport_factory=lambda route: transport,
        tick_seconds=0.05,
    )
    try:
        engine.set_status_notifier(notifier)
        notifier.start()
        assert _wait_for(
            lambda: (
                transport.unpins == [(run_id, "persisted-pin-1")]
                and engine.runs[run_id].status_pinned_id is None
                and RunStore(path=path).load()[run_id].status_pinned_id is None
            )
        )
        assert len(transport.edits) == 1
        assert transport.posts == []
        assert engine.runs[run_id].workers[0].status == FAILED
        # The historical record stays in the ledger; only the stale pin clears.
        persisted = RunStore(path=path).load()
        assert run_id in persisted
        assert persisted[run_id].status_pinned_id is None
    finally:
        notifier.stop()
        engine.shutdown()


def test_shutdown_releases_only_holds_this_engine_took(tmp_path):
    engine_a = _make_engine(tmp_path / "a.json")
    engine_b = _make_engine(tmp_path / "b.json")
    try:
        run_a = engine_a.dispatch(goal="long job a", target="hephaestus", background=True)["run_id"]
        run_b = engine_b.dispatch(goal="long job b", target="hephaestus", background=True)["run_id"]
        assert session.run_is_held(run_a)
        assert session.run_is_held(run_b)

        engine_b.shutdown()
        assert not session.run_is_held(run_b), "shutdown must release every hold it took"
        assert session.run_is_held(run_a), "shutdown must never release a sibling engine's hold"

        engine_a.shutdown()
        assert not session.run_is_held(run_a)
    finally:
        for engine in (engine_a, engine_b):
            for coro in getattr(engine._ctx, "spawned", []):
                coro.close()


def test_shutdown_releases_a_taken_hold_even_if_the_run_left_the_registry(tmp_path):
    engine = _make_engine(tmp_path / "runs.json")
    try:
        run_id = engine.dispatch(goal="long job", target="hephaestus", background=True)["run_id"]
        assert session.run_is_held(run_id)
        engine.runs.pop(run_id, None)

        engine.shutdown()

        assert not session.run_is_held(run_id)
    finally:
        for coro in getattr(engine._ctx, "spawned", []):
            coro.close()


def test_deferred_self_patch_log_counts_only_actual_dispatches(tmp_path, caplog):
    path = tmp_path / "runs.json"
    engine = OmoEngine(FakeCtx(config={"self_patch_enabled": True}), store=RunStore(path=path))
    calls = []

    def fake_dispatch(**kwargs):
        calls.append(kwargs)
        return {"run_id": "spawned", "status": "running"}

    engine.dispatch = fake_dispatch
    workers = []
    for i in range(3):
        run_id = f"eligible_{i}"
        worker = Worker(
            run_id=run_id,
            agent_name="explore",
            task="do the thing",
            chain=("deepseek-v4-flash-direct",),
            status=FAILED,
            crash_reason={"status": "RETAINED", "reason": "RuntimeError: boom"},
        )
        engine.runs[run_id] = Run(run_id=run_id, goal="do the thing", workers=[worker], session_id=f"sess-{i}")
        workers.append(worker)
    for i in range(3):
        workers.append(
            Worker(
                run_id=f"skipped_{i}",
                agent_name="explore",
                task="do the thing",
                chain=("deepseek-v4-flash-direct",),
                status=FAILED,
                crash_reason={"status": "WITHHELD"},
            )
        )
    engine._deferred_self_patch_workers.extend(workers)

    with caplog.at_level(logging.INFO, logger="orchestrator.engine"):
        engine._drain_deferred_self_patch_queue()

    assert len(calls) == 3
    messages = [record.getMessage() for record in caplog.records]
    assert any("dispatched 3 deferred self-patch diagnostic(s)" in message for message in messages), messages

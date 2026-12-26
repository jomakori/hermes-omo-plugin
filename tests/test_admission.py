"""Admission control bounds the child calls actually in flight (SL-9).

Nothing bounded this before: a dispatch reached `launch` immediately, so ten
tasks in flight were ten concurrent provider calls and one burst earned a wall
of 429s. The cap is about calls, not queue depth, so these tests count what the
fake lifecycle sees running at once - the maximum in flight across ten tasks
against a cap of two must be two, never three.
"""

from __future__ import annotations

import asyncio
import dataclasses
import pathlib
import sys
import threading
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from test_engine import FakeCtx, FakeHandle, request_factory  # noqa: E402

from orchestrator.admission import DEFAULT_ADMISSION_CAP, AdmissionGate  # noqa: E402
from orchestrator.chains import ChainResolver, clear_bench  # noqa: E402
from orchestrator.engine import OmoEngine  # noqa: E402
from orchestrator.models import CANCELLED, QUEUED, RUNNING, SUCCEEDED  # noqa: E402

LAYER_GO = "litellm/deepseek-v4-flash-go"
LAYER_GO_SIBLING = "litellm/mimo-v2.6-flash"


@dataclasses.dataclass
class _TerminalState:
    name: str = "SUCCEEDED"


@dataclasses.dataclass
class TurnResult:
    summary: str
    terminal_state: _TerminalState = dataclasses.field(default_factory=_TerminalState)


class CountingLifecycle:
    """Records how many child calls overlap, the way a provider would feel it."""

    def __init__(self, hold: float = 0.05):
        self.hold = hold
        self._lock = threading.Lock()
        self._in_flight = 0
        self.max_in_flight = 0
        self.launched: list[str] = []

    def launch(self, request):
        with self._lock:
            self.launched.append(request.model)
            self._in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self._in_flight)
        return FakeHandle(request.model)

    def wait(self, handle, *, timeout_seconds=None):
        # The call is "at the provider" for this long, so overlapping launches
        # are visible as a wider count rather than a tighter race.
        time.sleep(self.hold)
        return None

    def result(self, handle):
        with self._lock:
            self._in_flight = max(0, self._in_flight - 1)
        return TurnResult(summary="did the work")

    def status_of(self, handle):
        return True

    def cancel(self, handle, *, reason=""):
        return None


@pytest.fixture(autouse=True)
def _no_bench_from_another_test():
    clear_bench()
    yield
    clear_bench()


def make_engine(config: dict | None = None, lifecycle: CountingLifecycle | GatedLifecycle | None = None):
    lifecycle = lifecycle or CountingLifecycle()
    settings = {"chains": {"hephaestus": [LAYER_GO]}}
    settings.update(config or {})
    ctx = FakeCtx(lifecycle, settings)
    engine = OmoEngine(ctx, lifecycle=lifecycle, request_factory=request_factory)
    engine.chains = ChainResolver(settings)
    return lifecycle, engine


def run_ten(engine, *, target: str = "hephaestus") -> list[dict]:
    """Dispatch ten tasks at once, each on its own thread, and collect the outcomes."""
    outcomes: list[dict] = []
    lock = threading.Lock()

    def one(index: int) -> None:
        out = engine.dispatch(goal=f"task {index}", target=target)
        with lock:
            outcomes.append(out)

    threads = [threading.Thread(target=one, args=(index,)) for index in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not any(thread.is_alive() for thread in threads), "a worker never left the gate"
    return outcomes


# SL-9, verbatim: 10 tasks against a cap of 2 never exceed 2 concurrent calls.


def test_ten_tasks_against_a_cap_of_two_never_exceed_two_calls():
    lifecycle, engine = make_engine({"admission_cap": DEFAULT_ADMISSION_CAP})

    outcomes = run_ten(engine)

    assert lifecycle.max_in_flight == 2
    assert len(lifecycle.launched) == 10
    assert [out["status"] for out in outcomes] == ["succeeded"] * 10
    assert all(out["result"].summary == "did the work" for out in outcomes)


def test_the_default_cap_is_two_without_any_setting():
    lifecycle, engine = make_engine()

    run_ten(engine)

    assert DEFAULT_ADMISSION_CAP == 2
    assert lifecycle.max_in_flight == 2


# b. a narrower tier binds before the default does.


def test_a_per_model_tier_can_narrow_below_the_default():
    lifecycle, engine = make_engine(
        {"admission_cap": 8, "admission_per_model": {"deepseek-v4-flash-go": 1}},
    )

    run_ten(engine)

    assert lifecycle.max_in_flight == 1


def test_a_per_provider_tier_counts_aliases_on_one_layer_together():
    # Both aliases sit on the Go layer, so a provider cap of one admits one of
    # them at a time however the model tier reads.
    lifecycle, engine = make_engine(
        {
            "admission_cap": 8,
            "admission_per_provider": {"opencode-go": 1},
            "chains": {"hephaestus": [LAYER_GO], "atlas": [LAYER_GO_SIBLING]},
        }
    )
    threads = [
        threading.Thread(target=engine.dispatch, kwargs={"goal": f"task {index}", "target": target})
        for index, target in enumerate(["hephaestus", "atlas"] * 5)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not any(thread.is_alive() for thread in threads)
    assert lifecycle.max_in_flight == 1


# c. the gate is the same object every call uses, and it lets go.


def test_a_gate_reads_its_tiers_from_the_plugin_settings():
    gate = AdmissionGate.from_config(
        {"admission_cap": 3, "admission_per_provider": {"opencode-go": 1}, "admission_per_model": '{"x": 1}'}
    )

    assert gate.default_cap == 3
    assert gate.per_provider == {"opencode-go": 1}
    assert gate.per_model == {"x": 1}


def test_the_slot_is_released_when_a_hop_fails():
    class FailingLifecycle(CountingLifecycle):
        def result(self, handle):
            super().result(handle)
            raise RuntimeError("provider refused")

    lifecycle = FailingLifecycle(hold=0)
    _, engine = make_engine({"admission_cap": 1}, lifecycle=lifecycle)

    engine.dispatch(goal="task", target="hephaestus")

    assert engine._admission_gate().in_flight == 0


# -- strict FIFO by arrival ticket ------------------------------------------


class _GateWaiter:
    """One thread blocked in ``AdmissionGate.enter`` with observable milestones."""

    def __init__(self, gate, model, label, release):
        self.gate = gate
        self.model = model
        self.label = label
        self.release = release
        self.queued = threading.Event()
        self.admitted = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        def on_queued(position):
            self.positions[self.label] = position
            self.queued.set()

        self.gate.enter(self.model, on_queued=on_queued)
        self.admitted_list.append(self.label)
        self.admitted.set()
        self.release.wait(10)
        self.gate.leave(self.model)

    def start(self, positions, admitted_list):
        self.positions = positions
        self.admitted_list = admitted_list
        self.thread.start()
        return self


def test_the_gate_admits_three_waiters_in_strict_arrival_order():
    gate = AdmissionGate(default_cap=1)
    model = LAYER_GO
    gate.enter(model)
    base_held = True
    waiters = []
    try:
        waiters = [_GateWaiter(gate, model, label, threading.Event()) for label in ("first", "second", "third")]
        positions: dict[str, int] = {}
        admitted: list[str] = []
        for waiter in waiters:
            waiter.start(positions, admitted)
            assert waiter.queued.wait(5), f"{waiter.label} never queued"

        assert positions == {"first": 1, "second": 2, "third": 3}
        assert admitted == []
        assert gate.in_flight == 1
        assert gate.max_observed == 1

        gate.leave(model)
        base_held = False
        assert waiters[0].admitted.wait(5)
        assert admitted == ["first"]
        assert gate.in_flight == 1
        assert not waiters[1].admitted.is_set()

        waiters[0].release.set()
        assert waiters[1].admitted.wait(5)
        assert admitted == ["first", "second"]
        assert not waiters[2].admitted.is_set()

        waiters[1].release.set()
        assert waiters[2].admitted.wait(5)
        assert admitted == ["first", "second", "third"]
        waiters[2].release.set()
    finally:
        for waiter in waiters:
            waiter.release.set()
        if base_held:
            gate.leave(model)
        for waiter in waiters:
            waiter.thread.join(5)

    assert gate.in_flight == 0
    assert gate.max_observed == 1


def test_a_later_call_that_would_fit_waits_behind_an_earlier_blocked_one():
    gate = AdmissionGate(default_cap=2, per_model={"deepseek-v4-flash-go": 1})
    gate.enter(LAYER_GO)
    base_held = True
    waiters = []
    try:
        specs = [
            ("first", LAYER_GO),
            ("second", "litellm/qwen3.6-35b-local"),
            ("third", "litellm/glm-5.3"),
        ]
        positions: dict[str, int] = {}
        admitted: list[str] = []
        for label, model in specs:
            waiter = _GateWaiter(gate, model, label, threading.Event())
            waiter.start(positions, admitted)
            assert waiter.queued.wait(5), f"{label} never queued"
            waiters.append(waiter)

        assert positions == {"first": 1, "second": 2, "third": 3}
        assert admitted == []
        assert gate.in_flight == 1

        gate.leave(LAYER_GO)
        base_held = False
        assert waiters[0].admitted.wait(5)
        assert waiters[1].admitted.wait(5)
        assert admitted == ["first", "second"]
        assert not waiters[2].admitted.is_set()
        assert gate.in_flight == 2
        assert gate.max_observed == 2

        waiters[0].release.set()
        assert waiters[2].admitted.wait(5)
        assert admitted == ["first", "second", "third"]
        waiters[1].release.set()
        waiters[2].release.set()
    finally:
        for waiter in waiters:
            waiter.release.set()
        if base_held:
            gate.leave(LAYER_GO)
        for waiter in waiters:
            waiter.thread.join(5)

    assert gate.in_flight == 0
    assert gate.max_observed == 2


@dataclasses.dataclass
class GatedHandle:
    model: str
    goal: str


class GatedLifecycle:
    """Holds each launched call until its goal is explicitly released."""

    def __init__(self):
        self.launches: list[str] = []
        self.max_in_flight = 0
        self._in_flight = 0
        self._lock = threading.Lock()
        self._gates: dict[str, threading.Event] = {}

    def launch(self, request):
        with self._lock:
            gate = threading.Event()
            self._gates[request.goal] = gate
            self.launches.append(request.goal)
            self._in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self._in_flight)
        return GatedHandle(request.model, request.goal)

    def wait(self, handle, *, timeout_seconds=None):
        with self._lock:
            gate = self._gates[handle.goal]
        assert gate.wait(10), f"{handle.goal} was never released"
        return None

    def result(self, handle):
        with self._lock:
            self._in_flight = max(0, self._in_flight - 1)
        return TurnResult(summary="did the work")

    def status_of(self, handle):
        return True

    def cancel(self, handle, *, reason=""):
        return None

    def release(self, goal: str) -> None:
        with self._lock:
            gate = self._gates.get(goal)
        if gate is not None:
            gate.set()


def _wait_for(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def test_three_dispatches_admit_in_arrival_order_and_never_overtake():
    lifecycle = GatedLifecycle()
    _, engine = make_engine({"admission_cap": 1}, lifecycle=lifecycle)
    ctx = engine._ctx
    outs = [engine.dispatch(goal=f"task {index}", target="hephaestus", background=True) for index in range(1, 4)]
    run_ids = [out["run_id"] for out in outs]
    workers = [engine.runs[run_id].workers[0] for run_id in run_ids]
    assert [worker.status for worker in workers] == [QUEUED] * 3
    coros = list(ctx.spawned)
    assert len(coros) == 3

    errors: list[BaseException] = []

    def run(coro):
        try:
            asyncio.run(coro)
        except BaseException as exc:  # pragma: no cover - surfaced in the assertion below
            errors.append(exc)

    threads = []
    try:
        first_thread = threading.Thread(target=run, args=(coros[0],), daemon=True)
        threads.append(first_thread)
        first_thread.start()
        assert _wait_for(lambda: lifecycle.launches == ["task 1"])
        assert workers[0].status == RUNNING

        for index in (1, 2):
            thread = threading.Thread(target=run, args=(coros[index],), daemon=True)
            threads.append(thread)
            thread.start()
            run_id = run_ids[index]
            assert _wait_for(
                lambda rid=run_id: any(
                    name == "worker_queued" and payload.get("run_id") == rid for name, payload in list(ctx.events)
                )
            )
            assert workers[index].status == QUEUED

        queued_payloads = {payload["run_id"]: payload for name, payload in list(ctx.events) if name == "worker_queued"}
        assert queued_payloads[run_ids[1]]["queue_position"] == 1
        assert queued_payloads[run_ids[2]]["queue_position"] == 2
        assert queued_payloads[run_ids[1]]["status"] == QUEUED
        assert lifecycle.launches == ["task 1"]
        assert not any(
            name == "worker_running" and payload.get("run_id") in run_ids[1:] for name, payload in list(ctx.events)
        )

        lifecycle.release("task 1")
        assert _wait_for(lambda: lifecycle.launches == ["task 1", "task 2"])
        assert workers[1].status == RUNNING
        assert workers[2].status == QUEUED

        lifecycle.release("task 2")
        assert _wait_for(lambda: lifecycle.launches == ["task 1", "task 2", "task 3"])
        assert workers[2].status == RUNNING
        lifecycle.release("task 3")
    finally:
        for goal in ("task 1", "task 2", "task 3"):
            lifecycle.release(goal)
        for thread in threads:
            thread.join(10)

    assert not errors
    assert not any(thread.is_alive() for thread in threads)
    assert lifecycle.launches == ["task 1", "task 2", "task 3"]
    assert lifecycle.max_in_flight == 1
    assert [worker.status for worker in workers] == [SUCCEEDED] * 3
    assert engine._admission_gate().in_flight == 0


def test_a_cancelled_waiter_abandons_its_ticket_for_later_waiters():
    gate = AdmissionGate(default_cap=1)
    model = LAYER_GO
    gate.enter(model)
    base_held = True
    cancelled = threading.Event()
    first_queued = threading.Event()
    second_queued = threading.Event()
    first_done = threading.Event()
    second_admitted = threading.Event()
    release_second = threading.Event()
    first_result: dict[str, bool] = {}
    positions: dict[str, int] = {}
    admitted: list[str] = []
    errors: list[BaseException] = []

    def first():
        try:
            ok = gate.enter(
                model,
                on_queued=lambda position: (positions.__setitem__("first", position), first_queued.set()) and None,
                cancelled=cancelled.is_set,
            )
            first_result["admitted"] = ok
            if ok:
                admitted.append("first")
                gate.leave(model)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)
        finally:
            first_done.set()

    def second():
        try:
            ok = gate.enter(
                model,
                on_queued=lambda position: (positions.__setitem__("second", position), second_queued.set()) and None,
            )
            if ok:
                admitted.append("second")
                second_admitted.set()
                release_second.wait(10)
                gate.leave(model)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    first_thread = threading.Thread(target=first, daemon=True)
    second_thread = threading.Thread(target=second, daemon=True)
    try:
        first_thread.start()
        assert first_queued.wait(5)
        second_thread.start()
        assert second_queued.wait(5)
        assert positions == {"first": 1, "second": 2}
        assert gate.in_flight == 1
        assert admitted == []

        cancelled.set()
        gate.notify()
        assert first_done.wait(5), "cancelled waiter never left the queue"
        assert first_result == {"admitted": False}
        assert admitted == []
        assert not second_admitted.is_set()
        assert gate.in_flight == 1

        gate.leave(model)
        base_held = False
        assert second_admitted.wait(5), "abandoned ticket still blocked the later waiter"
        assert admitted == ["second"]
        assert gate.in_flight == 1
        release_second.set()
        second_thread.join(5)
    finally:
        cancelled.set()
        release_second.set()
        gate.notify()
        if base_held:
            gate.leave(model)
        for thread in (first_thread, second_thread):
            thread.join(5)

    assert not errors
    assert not first_thread.is_alive() and not second_thread.is_alive()
    assert gate.in_flight == 0
    assert gate.max_observed == 1


def test_cancelling_a_queued_worker_frees_the_ticket_for_the_next_dispatch():
    lifecycle = GatedLifecycle()
    _, engine = make_engine({"admission_cap": 1}, lifecycle=lifecycle)
    ctx = engine._ctx
    outs = [engine.dispatch(goal=f"task {index}", target="hephaestus", background=True) for index in (1, 2, 3)]
    run_ids = [out["run_id"] for out in outs]
    workers = [engine.runs[run_id].workers[0] for run_id in run_ids]
    coros = list(ctx.spawned)
    errors: list[BaseException] = []

    def run(coro):
        try:
            asyncio.run(coro)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads: list[threading.Thread] = []
    try:
        first = threading.Thread(target=run, args=(coros[0],), daemon=True)
        threads.append(first)
        first.start()
        assert _wait_for(lambda: lifecycle.launches == ["task 1"])

        second = threading.Thread(target=run, args=(coros[1],), daemon=True)
        threads.append(second)
        second.start()
        assert _wait_for(
            lambda: any(
                name == "worker_queued" and payload.get("run_id") == run_ids[1] for name, payload in list(ctx.events)
            )
        )
        third = threading.Thread(target=run, args=(coros[2],), daemon=True)
        threads.append(third)
        third.start()
        assert _wait_for(
            lambda: any(
                name == "worker_queued" and payload.get("run_id") == run_ids[2] for name, payload in list(ctx.events)
            )
        )
        assert [worker.status for worker in workers] == [RUNNING, QUEUED, QUEUED]

        cancelled = engine.cancel(run_ids[1])
        assert cancelled["cancelled"] == 1
        assert workers[1].status == CANCELLED
        second.join(5)
        assert not second.is_alive(), "the cancelled queued worker never abandoned its ticket"

        # The freed ticket must not let task 3 jump the still-held cap.
        assert lifecycle.launches == ["task 1"]
        assert workers[2].status == QUEUED
        lifecycle.release("task 1")
        assert _wait_for(lambda: lifecycle.launches == ["task 1", "task 3"])
        assert workers[2].status == RUNNING
        lifecycle.release("task 3")
    finally:
        for goal in ("task 1", "task 2", "task 3"):
            lifecycle.release(goal)
        for thread in threads:
            thread.join(10)

    assert not errors
    assert not any(thread.is_alive() for thread in threads)
    assert lifecycle.launches == ["task 1", "task 3"]
    assert lifecycle.max_in_flight == 1
    assert [worker.status for worker in workers] == [SUCCEEDED, CANCELLED, SUCCEEDED]
    assert engine._admission_gate().in_flight == 0

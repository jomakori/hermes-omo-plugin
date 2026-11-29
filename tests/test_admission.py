"""Admission control bounds the child calls actually in flight (SL-9).

Nothing bounded this before: a dispatch reached `launch` immediately, so ten
tasks in flight were ten concurrent provider calls and one burst earned a wall
of 429s. The cap is about calls, not queue depth, so these tests count what the
fake lifecycle sees running at once - the maximum in flight across ten tasks
against a cap of two must be two, never three.
"""

from __future__ import annotations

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


def make_engine(config: dict | None = None, lifecycle: CountingLifecycle | None = None):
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

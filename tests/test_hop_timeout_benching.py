"""A hop that accepts the request and never streams is aborted and benched.

omo_5d1f4229's claude-sonnet-5 worker sat at ~390 bytes for minutes while a
direct probe of the same model answered in 2.9s: with no per-hop deadline the
walk never reached its next rung, never recorded why, and only a human cancel
ended it. The hop deadline is time to first signal — separate from the run's
hard timeout — and a rung that misses it is failed, its layer benched, and the
walk moved on.
"""

from __future__ import annotations

import time

from test_engine import FakeLifecycle, make_engine

from orchestrator.chains import (
    BOUNDED_BENCH_SECONDS,
    LAYER_CLAUDE_PROXY,
    layer_benched,
    layer_benched_until,
)

HANG_DEADLINE = 0.05
CHAIN = ["claude-sonnet-5", "deepseek-v4-flash-go", "deepseek-v4-flash-direct"]


class HangingLifecycle(FakeLifecycle):
    """The launch is accepted, then nothing: no result ever becomes ready."""

    def __init__(self, hang: tuple[str, ...] = ()):
        super().__init__()
        self.hang = hang

    def wait(self, handle, *, timeout_seconds=None):
        time.sleep(0.01)
        return None

    def result(self, handle):
        if not self.hang or handle.model in self.hang:
            return {"ready": False}
        return {"summary": "done", "model": handle.model}


def _engine(hang: tuple[str, ...], models: list[str]):
    lifecycle = HangingLifecycle(hang)
    config = {
        "chains": {"explore": models},
        "worker_activity_slice_seconds": 0.01,
        "hop_timeout_seconds": HANG_DEADLINE,
        "worker_stall_seconds": 0,
        "worker_timeout_seconds": 30,
    }
    _, engine = make_engine(lifecycle, config)
    engine._activity_at = lambda worker: None
    return lifecycle, engine


def test_a_hop_that_never_streams_reaches_its_deadline_and_the_chain_advances():
    lifecycle, engine = _engine(hang=("claude-sonnet-5",), models=CHAIN[:2])

    started = time.time()
    out = engine.dispatch(goal="write the module", target="explore")
    elapsed = time.time() - started

    # The walk moved on and served on its next rung, bounded by the hop deadline.
    assert out["status"] == "succeeded"
    assert out["model"] == "deepseek-v4-flash-go"
    assert elapsed < 5, elapsed
    # The hung rung was tried once — a hop with no first byte is not resumed — and
    # the rung after it was tried next.
    assert lifecycle.launches == ["claude-sonnet-5", "deepseek-v4-flash-go"]
    assert out["hop_history"] == [
        {"model": "claude-sonnet-5", "reason": "transport"},
        {"model": "deepseek-v4-flash-go", "reason": "success"},
    ]
    # The whole provider layer is held out of the next walk, for a bounded window.
    until = layer_benched_until(LAYER_CLAUDE_PROXY)
    assert until is not None
    assert until - time.time() <= BOUNDED_BENCH_SECONDS
    assert layer_benched("claude-haiku-4-5")
    assert not layer_benched("deepseek-v4-flash-go")


def test_every_rung_hanging_fails_once_and_names_every_rung():
    lifecycle, engine = _engine(hang=(*CHAIN,), models=CHAIN)

    started = time.time()
    out = engine.dispatch(goal="write the module", target="explore")
    elapsed = time.time() - started

    assert out["status"] == "failed"
    # Bounded by one deadline per rung, not by the 30s run timeout.
    assert elapsed < 5, elapsed
    assert out["error"].startswith("HOP_TIMEOUT:")
    for model in CHAIN:
        assert f"{model} (no stream within {HANG_DEADLINE:g}s)" in out["error"]
    assert [hop["model"] for hop in out["hop_history"]] == CHAIN
    assert [hop["reason"] for hop in out["hop_history"]] == ["transport", "transport", "transport"]
    # Each rung was tried exactly once, and every layer it served is benched.
    assert lifecycle.launches == CHAIN
    assert all(layer_benched(model) for model in CHAIN)


def test_the_hop_deadline_defaults_to_120_seconds_and_is_configurable():
    _, engine = make_engine(FakeLifecycle())
    assert engine._hop_seconds() == 120.0

    _, configured = make_engine(FakeLifecycle(), {"hop_timeout_seconds": 45})
    assert configured._hop_seconds() == 45.0

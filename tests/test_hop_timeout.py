"""A hop that answers nothing must time out and hand the chain on.

omo_5d1f4229 wrote its third transcript row and then sat at 393 bytes for nine
minutes: the child never produced a first message, so the activity watchdog had
no evidence to judge and the walk waited out the half-hour hard timeout while a
direct call to the same model answered in 2.2s. A silent hop is dead on that
model, so it must be recorded as a failure inside a bounded slice and advance.
"""

from __future__ import annotations

import time

from test_engine import FakeCtx, FakeLifecycle, request_factory

from orchestrator.chains import ChainResolver
from orchestrator.engine import OmoEngine


class SilentLifecycle(FakeLifecycle):
    """A child that starts, never finishes a message, and answers nothing."""

    def wait(self, handle, *, timeout_seconds=None):
        time.sleep(0.01)
        return None

    def result(self, handle):
        return {"ready": False}


def _engine(config):
    lifecycle = SilentLifecycle()
    ctx = FakeCtx(lifecycle, config)
    engine = OmoEngine(ctx, lifecycle=lifecycle, request_factory=request_factory)
    engine.chains = ChainResolver(config)
    engine._activity_at = lambda worker: None
    # A silence verdict needs a store that opened; this hop's store is readable
    # and its pinned session wrote nothing (see test_hop_timeout_benching.py).
    engine._activity_store_readable = lambda worker: True
    return lifecycle, engine


def test_a_silent_hop_times_out_and_the_chain_advances():
    config = {
        "chains": {"explore": ["claude-sonnet-5", "deepseek-v4-flash"]},
        "worker_activity_slice_seconds": 0.01,
        "hop_timeout_seconds": 0.05,
        "worker_stall_seconds": 0,
        "worker_timeout_seconds": 30,
    }
    lifecycle, engine = _engine(config)

    started = time.time()
    out = engine.dispatch(goal="write the module", target="explore")
    elapsed = time.time() - started

    assert out["status"] == "failed"
    assert "hop made no progress" in out["error"]
    # Bounded by the hop, not by the 30s hard timeout that used to absorb this.
    assert elapsed < 5, elapsed
    # One launch per rung: a hop that never streamed its first byte has no place
    # to resume from, so the walk moves straight to the next hop.
    assert lifecycle.launches == ["claude-sonnet-5", "deepseek-v4-flash"]
    assert [hop["reason"] for hop in out["hop_history"]] == ["transport", "transport"]
    assert [hop["model"] for hop in out["hop_history"]] == lifecycle.launches

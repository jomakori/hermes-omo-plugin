"""A run that never took a turn must never be reported as success.

omo_77e11de0 was stamped SUCCEEDED after one hop whose whole answer was
"Stopped before this turn started. Your message was not processed." — the
notice the harness writes when the turn lease was never served. Zero turns ran,
so nothing was built: that is an interrupted run, not a finished one.
"""

from __future__ import annotations

import dataclasses
import enum

from test_engine import FakeCtx, FakeHandle, request_factory

from orchestrator.chains import ChainResolver
from orchestrator.engine import OmoEngine

NOT_STARTED = "Stopped before this turn started. Your message was not processed."


class TerminalState(enum.Enum):
    SUCCEEDED = "succeeded"
    INTERRUPTED = "interrupted"
    CANCELLED = "cancelled"


@dataclasses.dataclass
class LifecycleResult:
    summary: str
    terminal_state: TerminalState
    ready: bool = True


class OneResultLifecycle:
    """A child that closes on its first hop with ``result``."""

    def __init__(self, result):
        self._result = result
        self.launches = []

    def launch(self, request):
        self.launches.append(request.model)
        return FakeHandle(request.model)

    def wait(self, handle, *, timeout_seconds=None):
        return None

    def result(self, handle):
        return self._result

    def status_of(self, handle):
        return True

    def cancel(self, handle, *, reason=""):
        return None


def _dispatch(result):
    lifecycle = OneResultLifecycle(result)
    ctx = FakeCtx(lifecycle)
    engine = OmoEngine(ctx, lifecycle=lifecycle, request_factory=request_factory)
    engine.chains = ChainResolver({})
    return engine.dispatch(goal="ship the feature", target="explore")


def test_a_turn_that_never_started_is_not_a_success():
    out = _dispatch(LifecycleResult(summary=NOT_STARTED, terminal_state=TerminalState.SUCCEEDED))

    assert out["status"] != "succeeded"
    assert out["status"] == "failed"
    assert "not processed" in out["error"]


def test_an_interrupted_turn_is_not_a_success():
    out = _dispatch(LifecycleResult(summary="half written", terminal_state=TerminalState.INTERRUPTED))

    assert out["status"] != "succeeded"
    assert out["status"] == "failed"


def test_a_cancelled_turn_is_not_a_success():
    out = _dispatch(LifecycleResult(summary="", terminal_state=TerminalState.CANCELLED))

    assert out["status"] != "succeeded"
    assert out["status"] in {"failed", "cancelled"}

"""A diagnostic must not be spawned for a turn the providers could not serve.

Every FAILED run used to get an automatic "Diagnostic follow-up". When the
failure was provider exhaustion the follow-up inherited the same dead tier,
failed with the same no-reply text, and spawned another one - live,
`omo_b4f997d8` -> `omo_3366dbaf` and `omo_91350ad1` -> `omo_ecb46c00`, all
"Diagnostic follow-up" rows that failed on the same text. Provider exhaustion is
a routing fact, not a defect worth investigating, and a diagnostic must never
breed a grandchild diagnostic either.
"""

from __future__ import annotations

import dataclasses
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from test_engine import FakeCtx, FakeHandle, request_factory  # noqa: E402

from orchestrator.chains import ChainResolver, clear_bench  # noqa: E402
from orchestrator.engine import OmoEngine  # noqa: E402
from orchestrator.self_patch import SELF_PATCH_ORIGIN  # noqa: E402

# The exact text the harness returned in the live runs, verbatim.
NO_REPLY = (
    "⚠️ No reply: every provider in the fallback chain kept failing over, so the "
    "turn stopped instead of retrying forever. Send `continue` or switch provider."
)

CHAIN = ["litellm/deepseek-v4-flash-go"]


@dataclasses.dataclass
class _TerminalState:
    name: str


@dataclasses.dataclass
class TurnResult:
    summary: str
    terminal_state: _TerminalState = dataclasses.field(default_factory=lambda: _TerminalState("SUCCEEDED"))


class ScriptedLifecycle:
    """`noreply` closes SUCCEEDED carrying the outage; `boom` raises a real fault."""

    def __init__(self, script: str = "noreply"):
        self.script = script
        self.launched: list[str] = []

    def launch(self, request):
        self.launched.append(request.model)
        return FakeHandle(request.model)

    def wait(self, handle, *, timeout_seconds=None):
        return None

    def result(self, handle):
        if self.script == "boom":
            raise RuntimeError("the child crashed reading its own worktree")
        return TurnResult(summary=NO_REPLY)

    def status_of(self, handle):
        return True

    def cancel(self, handle, *, reason=""):
        return None


@pytest.fixture(autouse=True)
def _no_bench_from_another_test():
    clear_bench()
    yield
    clear_bench()


def make_engine(script: str = "noreply", config: dict | None = None):
    lifecycle = ScriptedLifecycle(script)
    settings = {"chains": {"hephaestus": CHAIN}}
    settings.update(config or {})
    ctx = FakeCtx(lifecycle, settings)
    engine = OmoEngine(ctx, lifecycle=lifecycle, request_factory=request_factory)
    engine.chains = ChainResolver(settings)
    return ctx, engine


def _titles(engine) -> list[str]:
    return [worker.title for run in engine.runs.values() for worker in run.workers]


def _diagnostics(engine) -> list:
    """The runs the engine spawned itself as diagnostic follow-ups."""
    return [worker for run in engine.runs.values() for worker in run.workers if worker.origin == SELF_PATCH_ORIGIN]


# a. provider exhaustion is not a defect: no diagnostic, and the reason is the
#    classification chains.py already keeps.


def test_a_provider_exhausted_failure_does_not_dispatch_a_diagnostic():
    ctx, engine = make_engine("noreply")

    out = engine.dispatch(goal="build the thing", target="hephaestus")

    assert out["status"] == "failed"
    assert "No reply" in out["error"]
    # The dead tier is inherited evidence: a follow-up here would fail the same
    # way and spawn another one.
    assert _diagnostics(engine) == []


def test_provider_exhaustion_is_read_from_the_summary_when_the_hop_closed_clean():
    # The harness reports an unserved turn as SUCCEEDED with the outage only in
    # the summary, so the guard must read the text, not the status.
    _, engine = make_engine("noreply")
    engine.dispatch(goal="build the thing", target="hephaestus")
    worker = next(iter(engine.runs.values())).workers[0]

    assert engine._provider_exhausted(worker) is True


# b. the guards must not swallow the diagnostics they exist to keep.


def test_a_real_failure_still_dispatches_one_diagnostic():
    ctx, engine = make_engine("boom")

    out = engine.dispatch(goal="build the thing", target="hephaestus")

    assert out["status"] == "failed"
    diagnostic = [title for title in _titles(engine) if title.startswith("Diagnostic follow-up")]
    assert len(diagnostic) == 1
    assert len(_diagnostics(engine)) == 1


def test_a_diagnostic_run_never_spawns_a_grandchild():
    ctx, engine = make_engine("boom")

    out = engine.dispatch(goal="diagnose the failure", target="hephaestus", origin=SELF_PATCH_ORIGIN)

    assert out["status"] == "failed"
    # The origin guard is unconditional: a self-patch worker gets no follow-up of
    # its own, whatever its crash_reason says. The one diagnostic run on record is
    # the parent itself.
    assert len(_diagnostics(engine)) == 1


def test_one_automatic_diagnostic_per_session():
    ctx, engine = make_engine("boom")

    engine.dispatch(goal="first task", target="hephaestus")
    engine.dispatch(goal="second task", target="hephaestus")

    # Two parents failed, one diagnostic: a session that is already being
    # diagnosed does not get a second worker spawned at the same dead tier.
    assert len(_diagnostics(engine)) == 1

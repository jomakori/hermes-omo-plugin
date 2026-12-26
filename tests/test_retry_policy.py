"""Bounded automatic re-dispatch, by failure class (see orchestrator/retry_policy.py).

Every test injects its own `sleep`/`backoff` so nothing here ever really sleeps,
and drives `RetryCoordinator` directly against hand-built `Worker`/`Run` records
rather than the full engine, so each failure class is isolated and deterministic.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from orchestrator.chains import HOP_REASON_PROVIDER_UNUSABLE, ChainResolver
from orchestrator.engine import OmoEngine
from orchestrator.models import (
    BLOCKED,
    CANCELLED,
    FAILED,
    PENDING,
    QUEUED,
    RUNNING,
    SUCCEEDED,
    UNAUTHENTICATED,
    Run,
    Worker,
)
from orchestrator.retry_policy import (
    AUTO_RETRY_ORIGIN,
    DEPENDENCY_BLOCKED,
    PERMANENT,
    PROVIDER_HANG,
    PROVIDER_UNUSABLE,
    RESUME_NOTE,
    STALL,
    TIMEOUT,
    VERIFIER_MISMATCH,
    LiveWorkerError,
    RetryCoordinator,
    classify_failure,
    narrow_goal,
)


class DispatchRecorder:
    """Stands in for OmoEngine.dispatch: records every call, never launches anything."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"run_id": "auto-retry"}


def make_worker(**overrides: Any) -> Worker:
    base = dict(run_id="r1", agent_name="hephaestus", task="goal text", chain=())
    base.update(overrides)
    return Worker(**base)


def make_run() -> Run:
    return Run(run_id="r1", goal="goal text")


def make_coordinator(**overrides: Any) -> tuple[RetryCoordinator, DispatchRecorder]:
    dispatch = DispatchRecorder()
    kwargs: dict[str, Any] = dict(dispatch=dispatch, sleep=lambda _s: None, backoff=lambda _attempt: 0.0)
    kwargs.update(overrides)
    return RetryCoordinator(**kwargs), dispatch


# ── TIMEOUT: exactly one retry, narrowed goal, never byte-identical ─────────


def test_timeout_retries_once_with_a_narrowed_goal():
    long_goal = "Implement the entire feature end to end. " * 30
    worker = make_worker(task=long_goal, status=FAILED, error="worker hit the 1800s timeout cap")
    run = make_run()
    coordinator, dispatch = make_coordinator()

    first = coordinator.evaluate(run, worker)

    assert first is None
    assert len(dispatch.calls) == 1
    retried_goal = dispatch.calls[0]["goal"]
    assert retried_goal != long_goal
    assert len(retried_goal) < len(long_goal)
    assert worker.failure_class == TIMEOUT


def test_timeout_escalates_after_its_one_retry_is_exhausted():
    worker = make_worker(task="goal", status=FAILED, error="worker hit the 1800s timeout cap")
    run = make_run()
    coordinator, dispatch = make_coordinator()

    coordinator.evaluate(run, worker)  # consumes the one allowed retry
    second = coordinator.evaluate(run, worker)

    assert second is not None
    assert second["class"] == TIMEOUT
    assert second["missing_deliverable"] == "retry bound exhausted"
    assert len(dispatch.calls) == 1  # no second dispatch


def test_narrow_goal_is_never_byte_identical_even_for_a_tiny_goal():
    assert narrow_goal("x") != "x"
    assert narrow_goal("") != ""


# ── PROVIDER_UNUSABLE: one retry, same goal, relies on chain cooldown ──────


def test_provider_unusable_retries_once_on_same_goal():
    worker = make_worker(
        task="goal",
        status=FAILED,
        hop_history=[{"reason": HOP_REASON_PROVIDER_UNUSABLE}],
    )
    run = make_run()
    coordinator, dispatch = make_coordinator()

    result = coordinator.evaluate(run, worker)

    assert result is None
    assert len(dispatch.calls) == 1
    assert dispatch.calls[0]["goal"] == "goal"
    assert worker.failure_class == PROVIDER_UNUSABLE


def test_provider_unusable_escalates_after_its_one_retry():
    worker = make_worker(task="goal", status=FAILED, hop_history=[{"reason": HOP_REASON_PROVIDER_UNUSABLE}])
    run = make_run()
    coordinator, dispatch = make_coordinator()

    coordinator.evaluate(run, worker)
    escalation = coordinator.evaluate(run, worker)

    assert escalation is not None
    assert escalation["class"] == PROVIDER_UNUSABLE
    assert len(dispatch.calls) == 1


# ── STALL: one resume retry, carrying the existing resume brief ───────────


def test_stall_retries_once_with_the_resume_note():
    worker = make_worker(task="goal", status=FAILED, error="watchdog stopped it: no activity for 400s")
    run = make_run()
    coordinator, dispatch = make_coordinator()

    result = coordinator.evaluate(run, worker)

    assert result is None
    assert len(dispatch.calls) == 1
    assert RESUME_NOTE in dispatch.calls[0]["goal"]
    assert worker.failure_class == STALL


def test_stall_escalates_after_its_one_resume_retry():
    worker = make_worker(task="goal", status=FAILED, error="watchdog stopped it: no activity for 400s")
    run = make_run()
    coordinator, dispatch = make_coordinator()

    coordinator.evaluate(run, worker)
    escalation = coordinator.evaluate(run, worker)

    assert escalation is not None
    assert escalation["class"] == STALL
    assert len(dispatch.calls) == 1


# ── VERIFIER_MISMATCH: reverify only, never re-run the task ───────────────


def test_verifier_mismatch_recovers_on_reverify_without_rerunning_the_task():
    worker = make_worker(task="goal", status=UNAUTHENTICATED)
    run = make_run()
    reverify_calls: list[Worker] = []

    def reverify(w: Worker) -> dict[str, Any]:
        reverify_calls.append(w)
        return {"verified": True}

    coordinator, dispatch = make_coordinator(reverify=reverify)

    result = coordinator.evaluate(run, worker)

    assert result is None
    assert len(reverify_calls) == 1
    assert dispatch.calls == []  # the work itself is never re-run
    assert worker.failure_class == VERIFIER_MISMATCH


def test_verifier_mismatch_escalates_with_what_it_could_not_read():
    worker = make_worker(task="goal", status=UNAUTHENTICATED)
    run = make_run()

    def reverify(_w: Worker) -> dict[str, Any]:
        return {"verified": False, "detail": "could not read PR #12"}

    coordinator, dispatch = make_coordinator(reverify=reverify)

    escalation = coordinator.evaluate(run, worker)

    assert escalation is not None
    assert escalation["class"] == VERIFIER_MISMATCH
    assert escalation["missing_deliverable"] == "could not read PR #12"
    assert dispatch.calls == []
    # Second evaluation must not loop: already escalated.
    assert coordinator.evaluate(run, worker) is None
    assert len(coordinator.escalations) == 1


# ── DEPENDENCY_BLOCKED: re-queue only once the parent succeeds ────────────


def test_dependency_blocked_defers_then_requeues_on_parent_success():
    worker = make_worker(task="goal", status=BLOCKED, depends_on=("parent-1",))
    run = make_run()
    coordinator, dispatch = make_coordinator()

    deferred = coordinator.evaluate(run, worker)
    assert deferred is None
    assert dispatch.calls == []  # not re-queued yet - parent has not succeeded

    requeued = coordinator.on_parent_succeeded("parent-1")

    assert len(requeued) == 1
    assert len(dispatch.calls) == 1
    assert dispatch.calls[0]["goal"] == "goal"
    # A second success notice for the same parent re-queues nothing further.
    assert coordinator.on_parent_succeeded("parent-1") == []
    assert len(dispatch.calls) == 1


def test_dependency_blocked_without_a_parent_escalates_immediately():
    worker = make_worker(task="goal", status=BLOCKED, depends_on=())
    run = make_run()
    coordinator, dispatch = make_coordinator()

    escalation = coordinator.evaluate(run, worker)

    assert escalation is not None
    assert escalation["class"] == DEPENDENCY_BLOCKED
    assert escalation["missing_deliverable"] == "no parent task recorded to wait on"
    assert dispatch.calls == []


def test_dependency_blocked_escalates_if_requeued_attempt_fails_again():
    worker = make_worker(task="goal", status=BLOCKED, depends_on=("parent-1",))
    run = make_run()
    coordinator, dispatch = make_coordinator()

    coordinator.evaluate(run, worker)
    coordinator.on_parent_succeeded("parent-1")  # consumes the one allowed requeue

    escalation = coordinator.evaluate(run, worker)  # blocked again after the requeue

    assert escalation is not None
    assert escalation["class"] == DEPENDENCY_BLOCKED
    assert escalation["missing_deliverable"] == "dependency never succeeded"
    assert len(dispatch.calls) == 1  # no further re-queue attempt


# ── PERMANENT: no retry, straight to escalation ────────────────────────────


def test_permanent_escalates_with_no_retry_at_all():
    worker = make_worker(task="goal", status=FAILED, error="TypeError: unexpected keyword argument")
    run = make_run()
    coordinator, dispatch = make_coordinator()

    escalation = coordinator.evaluate(run, worker)

    assert escalation is not None
    assert escalation["class"] == PERMANENT
    assert dispatch.calls == []


# ── liveness guard: RUNNING/PENDING is never retried or classified ─────────


def test_running_worker_is_never_retried_or_dispatched():
    worker = make_worker(task="goal", status=RUNNING)
    run = make_run()
    coordinator, dispatch = make_coordinator()

    assert coordinator.evaluate(run, worker) is None
    assert dispatch.calls == []
    assert worker.failure_class == ""  # never even classified


def test_pending_worker_is_never_retried_or_dispatched():
    worker = make_worker(task="goal", status=PENDING)
    run = make_run()
    coordinator, dispatch = make_coordinator()

    assert coordinator.evaluate(run, worker) is None
    assert dispatch.calls == []


def test_classify_failure_refuses_a_live_or_succeeded_worker():
    running = make_worker(task="goal", status=RUNNING)
    succeeded = make_worker(task="goal", status=SUCCEEDED)
    with pytest.raises(LiveWorkerError):
        classify_failure(running)
    with pytest.raises(LiveWorkerError):
        classify_failure(succeeded)


# ── escalation: emitted exactly once, never loops ──────────────────────────


def test_escalation_is_emitted_once_and_never_loops(capsys):
    worker = make_worker(task="goal", status=FAILED, error="boom, nothing recognizable")
    run = make_run()
    coordinator, dispatch = make_coordinator()

    results = [coordinator.evaluate(run, worker) for _ in range(5)]

    assert results[0] is not None
    assert all(r is None for r in results[1:])
    assert len(coordinator.escalations) == 1
    assert dispatch.calls == []
    printed = capsys.readouterr().out
    assert printed.count("[omo-retry] ESCALATION") == 1


# ── backoff: injected, never a real sleep ──────────────────────────────────


def test_backoff_is_injected_and_never_a_real_sleep():
    sleeps: list[float] = []
    backoffs: list[int] = []

    def fake_backoff(attempt: int) -> float:
        backoffs.append(attempt)
        return 7.5

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    worker = make_worker(task="goal", status=FAILED, error="worker hit the 1800s timeout cap")
    run = make_run()
    coordinator, _dispatch = make_coordinator(sleep=fake_sleep, backoff=fake_backoff)

    coordinator.evaluate(run, worker)

    assert backoffs == [0]
    assert sleeps == [7.5]  # the coordinator's own fake delay, never time.sleep


# ── PROVIDER_HANG: one hop to the next layer, a second hang escalates ──────


def test_a_provider_hang_is_its_own_class():
    worker = make_worker(
        task="goal", status=FAILED, error="provider hang: no model response since 130s on claude-sonnet-5"
    )
    assert classify_failure(worker) == PROVIDER_HANG


def test_a_provider_hang_is_not_mistaken_for_a_stall():
    """The stall path resumes the same brief; a hung provider needs a different layer."""
    hang = make_worker(task="goal", status=FAILED, error="provider hang: no model response since 130s on m")
    stall = make_worker(
        task="goal",
        status=FAILED,
        error="watchdog stopped it: no activity for 900s (worker_stall_seconds=900)",
    )
    assert classify_failure(hang) != classify_failure(stall)


def test_a_provider_hang_reruns_the_same_goal_once():
    worker = make_worker(
        task="goal", status=FAILED, error="provider hang: no model response since 130s on claude-sonnet-5"
    )
    run = make_run()
    coordinator, dispatch = make_coordinator()

    result = coordinator.evaluate(run, worker)

    assert result is None
    assert len(dispatch.calls) == 1
    assert dispatch.calls[0]["goal"] == "goal", "a hung provider is not the goal's fault: no narrowing"
    assert worker.failure_class == PROVIDER_HANG


def test_a_second_provider_hang_escalates_instead_of_hopping_again():
    worker = make_worker(
        task="goal", status=FAILED, error="provider hang: no model response since 130s on claude-sonnet-5"
    )
    run = make_run()
    coordinator, dispatch = make_coordinator()

    coordinator.evaluate(run, worker)  # the one allowed hop
    second = coordinator.evaluate(run, worker)

    assert second is not None
    assert second["class"] == PROVIDER_HANG
    assert len(dispatch.calls) == 1, "a second hang must not hop again: two bad layers would ping-pong"


# ── retry storm guards: no duplicate dispatch while live work holds ticket ──


def test_auto_retry_skips_dispatch_when_another_live_run_holds_the_ticket(caplog):
    worker = make_worker(
        task="goal",
        task_id="STRD-95",
        status=FAILED,
        error="worker hit the 1800s timeout cap",
    )
    run = make_run()
    coordinator, dispatch = make_coordinator(has_live_run=lambda _w: True)

    with caplog.at_level(logging.INFO):
        assert coordinator.evaluate(run, worker) is None
        assert coordinator.evaluate(run, worker) is None

    assert dispatch.calls == []
    skips = [r for r in caplog.records if "skipping auto_retry" in r.getMessage()]
    assert len(skips) == 1, "the skip must be logged once per key, not per failure"


def test_auto_retry_dispatches_when_no_live_run_exists():
    worker = make_worker(
        task="goal",
        task_id="STRD-95",
        status=FAILED,
        error="worker hit the 1800s timeout cap",
    )
    coordinator, dispatch = make_coordinator(has_live_run=lambda _w: False)

    assert coordinator.evaluate(make_run(), worker) is None

    assert len(dispatch.calls) == 1
    assert dispatch.calls[0]["origin"] == AUTO_RETRY_ORIGIN
    assert dispatch.calls[0]["task_id"] == "STRD-95"


def test_auto_retry_dispatch_leaves_empty_task_id_empty():
    worker = make_worker(task="goal", status=FAILED, error="worker hit the 1800s timeout cap")
    coordinator, dispatch = make_coordinator(has_live_run=lambda _w: False)

    assert coordinator.evaluate(make_run(), worker) is None
    assert dispatch.calls[0]["task_id"] == ""


def test_auto_retry_dispatch_carries_failed_worker_root_and_propagates_it():
    coordinator, dispatch = make_coordinator(has_live_run=lambda _w: False)
    failed = make_worker(
        run_id="graph-a",
        task="fix it",
        task_id="task-1",
        status=FAILED,
        error="worker hit the 1800s timeout cap",
    )
    coordinator.evaluate(make_run(), failed)

    assert len(dispatch.calls) == 1
    assert dispatch.calls[0]["retry_root_run_id"] == "graph-a"

    # A retry worker that fails again keeps the original root, not its own run id.
    retried = make_worker(
        run_id="retry-run-2",
        agent_name="explore",
        task="fix it another way",
        task_id="task-1",
        retry_root_run_id="graph-a",
        status=FAILED,
        error="worker hit the 1800s timeout cap",
    )
    coordinator.evaluate(make_run(), retried)

    assert len(dispatch.calls) == 2
    assert dispatch.calls[1]["retry_root_run_id"] == "graph-a"


def test_dependency_requeue_dispatch_carries_ticket_task_id():
    worker = make_worker(task="goal", task_id="OKT-334", status=BLOCKED, depends_on=("parent-1",))
    coordinator, dispatch = make_coordinator(has_live_run=lambda _w: False)

    assert coordinator.evaluate(make_run(), worker) is None
    assert coordinator.on_parent_succeeded("parent-1")
    assert len(dispatch.calls) == 1
    assert dispatch.calls[0]["task_id"] == "OKT-334"


def test_dependency_requeue_skips_when_live_run_exists():
    worker = make_worker(task="goal", task_id="OKT-334", status=BLOCKED, depends_on=("parent-1",))
    coordinator, dispatch = make_coordinator(has_live_run=lambda _w: True)

    assert coordinator.evaluate(make_run(), worker) is None
    assert coordinator.on_parent_succeeded("parent-1") == []
    assert dispatch.calls == []


def test_success_cancels_leftover_auto_retry_duplicates_for_the_ticket():
    winner = make_worker(run_id="r1", task="goal", task_id="STRD-95", status=SUCCEEDED)
    cancelled: list[Any] = []

    def cancel_duplicates(worker: Worker) -> list[str]:
        cancelled.append(worker)
        return ["duplicate-run"]

    coordinator, _dispatch = make_coordinator(cancel_duplicates=cancel_duplicates)

    assert coordinator.on_worker_succeeded(winner) == ["duplicate-run"]
    assert cancelled == [winner]


def test_success_without_task_id_leaves_duplicate_handling_unchanged():
    worker = make_worker(run_id="r1", task="goal", status=SUCCEEDED)  # task_id=""
    calls: list[Any] = []
    coordinator, _dispatch = make_coordinator(cancel_duplicates=lambda w: calls.append(w) or ["x"])

    assert coordinator.on_worker_succeeded(worker) == []
    assert calls == []


# ── engine helpers wired into coordinator: live detection + duplicate cancel ─


class _FakeLifecycle:
    def __init__(self) -> None:
        self.cancelled: list[tuple[Any, str]] = []

    def cancel(self, handle: Any, *, reason: str = "") -> None:
        self.cancelled.append((handle, reason))


class _FakeCtx:
    def __init__(self, lifecycle: _FakeLifecycle, config: dict[str, Any] | None = None) -> None:
        self.subagent_lifecycle = lifecycle
        self._config = config or {}
        self.spawned: list[Any] = []

    def get_config(self, key: str, default: Any = None) -> Any:
        return self._config.get(key, default)

    def emit(self, event: str, payload: Any = None) -> None:
        pass

    def spawn_task(self, coro: Any) -> None:
        self.spawned.append(coro)
        close = getattr(coro, "close", None)
        if callable(close):
            close()


def make_engine_harness(config: dict[str, Any] | None = None) -> tuple[OmoEngine, _FakeLifecycle]:
    lifecycle = _FakeLifecycle()
    engine = OmoEngine(_FakeCtx(lifecycle, config), lifecycle=lifecycle)
    return engine, lifecycle


def test_engine_has_live_run_matches_same_ticket_only_while_unfinished():
    engine, _lifecycle = make_engine_harness()
    failed = make_worker(run_id="failed", task="goal", task_id="STRD-95", status=FAILED)
    # Same originating root (a retry worker for the failed run's ticket).
    live = make_worker(run_id="live", task="other goal", task_id="STRD-95", status=RUNNING, retry_root_run_id="failed")
    other = make_worker(run_id="other", task="goal", task_id="OKT-334", status=RUNNING)

    for run in (Run(run_id="live", goal="goal", workers=[live]), Run(run_id="other", goal="goal", workers=[other])):
        engine.runs[run.run_id] = run

    assert engine.has_live_run(failed) is True
    for status in (PENDING, QUEUED, RUNNING):
        live.status = status
        assert engine.has_live_run(failed) is True
    live.status = FAILED
    assert engine.has_live_run(failed) is False
    # Only the failed worker itself in the registry is not "another" run.
    own = Run(run_id="own", goal="goal", workers=[failed])
    engine.runs["own"] = own
    assert engine.has_live_run(failed) is False


def test_engine_has_live_run_falls_back_to_stage_key_without_task_id():
    engine, _lifecycle = make_engine_harness()
    failed = make_worker(run_id="failed", agent_name="hephaestus", task="same goal", status=FAILED)
    live = make_worker(run_id="live", agent_name="hephaestus", task="same goal", status=RUNNING)
    other_agent = make_worker(run_id="other", agent_name="explore", task="same goal", status=RUNNING)
    engine.runs["live"] = Run(run_id="live", goal="same goal", workers=[live])
    engine.runs["other"] = Run(run_id="other", goal="same goal", workers=[other_agent])

    assert engine.has_live_run(failed) is True
    live.status = SUCCEEDED
    assert engine.has_live_run(failed) is False


def test_engine_success_cancels_only_unfinished_auto_retry_duplicates_for_same_ticket():
    engine, lifecycle = make_engine_harness()
    winner = make_worker(run_id="winner", task="goal", task_id="STRD-95", status=SUCCEEDED)
    duplicate_handle = object()
    duplicate = make_worker(
        run_id="dup",
        task="goal",
        task_id="STRD-95",
        retry_root_run_id="winner",
        status=RUNNING,
        origin=AUTO_RETRY_ORIGIN,
    )
    duplicate.handle = duplicate_handle
    direct = make_worker(
        run_id="direct", task="goal", task_id="STRD-95", retry_root_run_id="winner", status=RUNNING, origin=""
    )
    other_ticket = make_worker(
        run_id="other",
        task="goal",
        task_id="OKT-334",
        retry_root_run_id="winner",
        status=RUNNING,
        origin=AUTO_RETRY_ORIGIN,
    )
    unrelated_root = make_worker(
        run_id="unrelated",
        task="goal",
        task_id="STRD-95",
        status=RUNNING,
        origin=AUTO_RETRY_ORIGIN,
    )
    finished_duplicate = make_worker(
        run_id="old",
        task="goal",
        task_id="STRD-95",
        retry_root_run_id="winner",
        status=FAILED,
        origin=AUTO_RETRY_ORIGIN,
    )
    for run in (
        Run(run_id="winner", goal="goal", workers=[winner]),
        Run(run_id="dup", goal="goal", workers=[duplicate]),
        Run(run_id="direct", goal="goal", workers=[direct]),
        Run(run_id="other", goal="goal", workers=[other_ticket]),
        Run(run_id="unrelated", goal="goal", workers=[unrelated_root]),
        Run(run_id="old", goal="goal", workers=[finished_duplicate]),
    ):
        engine.runs[run.run_id] = run

    cancelled = engine.cancel_auto_retry_duplicates(winner)

    assert cancelled == ["dup"]
    assert duplicate.status == CANCELLED
    assert duplicate.cancel_requested is True
    assert lifecycle.cancelled == [(duplicate_handle, "superseded by succeeded worker")]
    assert winner.status == SUCCEEDED
    assert winner.cancel_requested is False
    assert direct.status == RUNNING and direct.cancel_requested is False
    assert other_ticket.status == RUNNING and other_ticket.cancel_requested is False
    assert unrelated_root.status == RUNNING and unrelated_root.cancel_requested is False
    assert finished_duplicate.status == FAILED


def test_maybe_auto_retry_on_success_cancels_leftover_duplicate():
    engine, lifecycle = make_engine_harness()
    winner = make_worker(run_id="winner", task="goal", task_id="STRD-95", status=SUCCEEDED)
    duplicate_handle = object()
    duplicate = make_worker(
        run_id="dup",
        task="goal",
        task_id="STRD-95",
        retry_root_run_id="winner",
        status=RUNNING,
        origin=AUTO_RETRY_ORIGIN,
    )
    duplicate.handle = duplicate_handle
    winner_run = Run(run_id="winner", goal="goal", workers=[winner])
    dup_run = Run(run_id="dup", goal="goal", background=True, workers=[duplicate])
    engine.runs[winner_run.run_id] = winner_run
    engine.runs[dup_run.run_id] = dup_run

    engine._maybe_auto_retry(winner_run, winner)

    assert duplicate.status == CANCELLED
    assert lifecycle.cancelled == [(duplicate_handle, "superseded by succeeded worker")]


def test_maybe_auto_retry_skips_dispatch_when_engine_finds_live_duplicate():
    engine, _lifecycle = make_engine_harness({"auto_retry_enabled": True, "retry_backoff_base_seconds": 0})
    calls: list[dict[str, Any]] = []
    engine.dispatch = lambda **kwargs: calls.append(kwargs) or {"run_id": "should-not-happen"}

    failed = make_worker(
        run_id="failed", task="goal", task_id="STRD-95", status=FAILED, error="worker hit the 1800s timeout cap"
    )
    live = make_worker(run_id="live", task="other", task_id="STRD-95", status=RUNNING, retry_root_run_id="failed")
    failed_run = Run(run_id="failed", goal="goal", workers=[failed])
    engine.runs[failed_run.run_id] = failed_run
    engine.runs["live"] = Run(run_id="live", goal="other", workers=[live])

    engine._maybe_auto_retry(failed_run, failed)

    assert calls == []


def test_maybe_auto_retry_dispatches_when_engine_has_no_live_duplicate():
    engine, _lifecycle = make_engine_harness({"auto_retry_enabled": True, "retry_backoff_base_seconds": 0})
    calls: list[dict[str, Any]] = []
    engine.dispatch = lambda **kwargs: calls.append(kwargs) or {"run_id": "new-run"}

    failed = make_worker(
        run_id="failed", task="goal", task_id="STRD-95", status=FAILED, error="worker hit the 1800s timeout cap"
    )
    failed_run = Run(run_id="failed", goal="goal", workers=[failed])
    engine.runs[failed_run.run_id] = failed_run

    engine._maybe_auto_retry(failed_run, failed)

    assert len(calls) == 1
    assert calls[0]["origin"] == AUTO_RETRY_ORIGIN
    assert calls[0]["target"] == failed.agent_name
    assert calls[0]["task_id"] == "STRD-95"
    assert calls[0]["retry_root_run_id"] == "failed"


def test_engine_dispatch_stamps_task_id_and_defaults_empty():
    engine, _lifecycle = make_engine_harness()
    engine._resolve_dispatch_target = lambda **kwargs: ("hephaestus", (), "test")
    engine._request_factory = lambda **kwargs: object()

    auto = engine.dispatch(
        goal="fix it",
        target="hephaestus",
        background=True,
        title="Fix STRD-95",
        origin=AUTO_RETRY_ORIGIN,
        task_id="STRD-95",
        retry_root_run_id="graph-root",
    )
    auto_worker = engine.runs[auto["run_id"]].workers[0]
    assert auto_worker.task_id == "STRD-95"
    assert auto_worker.retry_root_run_id == "graph-root"
    assert auto_worker.origin == AUTO_RETRY_ORIGIN
    assert "retry_root_run_id" not in auto_worker.to_dict()

    plain = engine.dispatch(goal="plain work", target="hephaestus", background=True)
    assert engine.runs[plain["run_id"]].workers[0].task_id == ""
    assert engine.runs[plain["run_id"]].workers[0].retry_root_run_id == ""
    assert engine.runs[plain["run_id"]].workers[0].origin == ""


def test_two_graphs_with_task_1_neither_suppress_nor_cancel_each_other():
    engine, _lifecycle = make_engine_harness(
        {"auto_retry_enabled": True, "retry_backoff_base_seconds": 0, "chains": {"hephaestus": ["m"]}}
    )
    engine.chains = ChainResolver({"chains": {"hephaestus": ["m"]}})
    engine._resolve_dispatch_target = lambda **kwargs: ("hephaestus", (), "test")
    engine._request_factory = lambda **kwargs: object()

    out_a = engine.dispatch_graph(
        tasks=[{"agent": "hephaestus", "prompt": "graph A work"}], goal="graph A", background=True
    )
    out_b = engine.dispatch_graph(
        tasks=[{"agent": "explore", "prompt": "graph B work"}], goal="graph B", background=True
    )
    run_a = engine.runs[out_a["run_id"]]
    run_b = engine.runs[out_b["run_id"]]
    failed_a = run_a.workers[0]
    failed_b = run_b.workers[0]
    assert failed_a.task_id == failed_b.task_id == "task-1"
    assert run_a.run_id != run_b.run_id

    # A live task-1 in graph B must not suppress graph A's retry.
    failed_b.status = RUNNING
    assert engine.has_live_run(failed_a) is False

    failed_a.status = FAILED
    failed_a.error = "worker hit the 1800s timeout cap"
    engine._maybe_auto_retry(run_a, failed_a)
    auto_a = next(
        run.workers[0]
        for run in engine.runs.values()
        if run.run_id not in {run_a.run_id, run_b.run_id}
        and run.workers
        and run.workers[0].retry_root_run_id == run_a.run_id
    )
    assert auto_a.task_id == "task-1"
    assert auto_a.retry_root_run_id == run_a.run_id
    assert auto_a.status == QUEUED
    # Same-root dedupe still sees graph A's queued retry for graph A's task-1.
    assert engine.has_live_run(failed_a) is True

    # But graph B's failed task-1 is a different root, so it is not suppressed
    # by graph A's retry and gets its own retry.
    failed_b.status = FAILED
    failed_b.error = "worker hit the 1800s timeout cap"
    assert engine.has_live_run(failed_b) is False
    engine._maybe_auto_retry(run_b, failed_b)
    auto_b = next(
        run.workers[0]
        for run in engine.runs.values()
        if run.run_id not in {run_a.run_id, run_b.run_id}
        and run.workers
        and run.workers[0].retry_root_run_id == run_b.run_id
    )
    assert auto_b is not auto_a
    assert auto_b.retry_root_run_id == run_b.run_id

    # A success for graph B's task-1 must not cancel graph A's retry.
    winner_b = make_worker(
        run_id=run_b.run_id,
        agent_name="explore",
        task="graph B work",
        task_id="task-1",
        status=SUCCEEDED,
    )
    assert engine.cancel_auto_retry_duplicates(winner_b) == [auto_b.run_id]
    assert auto_b.status == CANCELLED
    assert auto_a.status == QUEUED
    assert auto_a.cancel_requested is False

    # Same-root cancel still works for graph A's winner.
    winner_a = make_worker(
        run_id=run_a.run_id,
        agent_name="hephaestus",
        task="graph A work",
        task_id="task-1",
        status=SUCCEEDED,
    )
    assert engine.cancel_auto_retry_duplicates(winner_a) == [auto_a.run_id]
    assert auto_a.status == CANCELLED
    assert auto_a.cancel_requested is True


def test_auto_retry_storm_stops_on_live_retry_and_success_cancels_leftover(caplog):
    engine, _lifecycle = make_engine_harness({"auto_retry_enabled": True, "retry_backoff_base_seconds": 0})
    engine._resolve_dispatch_target = lambda **kwargs: ("hephaestus", (), "test")
    engine._request_factory = lambda **kwargs: object()

    failed = make_worker(
        run_id="failed",
        agent_name="hephaestus",
        task="fix it",
        title="Fix STRD-95",
        task_id="STRD-95",
        status=FAILED,
        error="worker hit the 1800s timeout cap",
    )
    failed_run = Run(run_id="failed", goal="fix it", workers=[failed])
    engine.runs[failed_run.run_id] = failed_run

    engine._maybe_auto_retry(failed_run, failed)

    auto_runs = [r for r in engine.runs.values() if r.run_id != "failed"]
    assert len(auto_runs) == 1
    duplicate = auto_runs[0].workers[0]
    assert duplicate.task_id == "STRD-95"
    assert duplicate.origin == AUTO_RETRY_ORIGIN
    assert duplicate.status == QUEUED
    assert engine.has_live_run(failed) is True

    # Another failed worker for the same ticket sees the queued auto retry and
    # skips dispatch (logged once), even across agents with a fresh attempt key.
    other_failed = make_worker(
        run_id="failed2",
        agent_name="explore",
        task="fix it other route",
        title="Fix STRD-95",
        task_id="STRD-95",
        retry_root_run_id="failed",
        status=FAILED,
        error="worker hit the 1800s timeout cap",
    )
    other_run = Run(run_id="failed2", goal="fix it other route", workers=[other_failed])
    engine.runs[other_run.run_id] = other_run
    with caplog.at_level(logging.INFO):
        engine._maybe_auto_retry(other_run, other_failed)
    assert len(engine.runs) == 3
    assert other_failed.failure_class == TIMEOUT
    assert [r for r in caplog.records if "skipping auto_retry" in r.getMessage()]

    # A successful worker for the same ticket cancels the leftover auto retry.
    winner = make_worker(
        run_id="winner",
        agent_name="hephaestus",
        task="fix it",
        title="Fix STRD-95",
        task_id="STRD-95",
        retry_root_run_id="failed",
        status=SUCCEEDED,
    )
    winner_run = Run(run_id="winner", goal="fix it", workers=[winner])
    engine.runs[winner_run.run_id] = winner_run
    engine._maybe_auto_retry(winner_run, winner)

    assert duplicate.status == CANCELLED
    assert duplicate.cancel_requested is True
    assert winner.status == SUCCEEDED
    assert winner.cancel_requested is False

from __future__ import annotations

import asyncio
import contextvars
import logging
import math
import os
import re
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

from orchestrator import host_bridge, live_transcript, session
from orchestrator.admission import DEFAULT_ADMISSION_CAP, AdmissionGate
from orchestrator.artifact_verify import COULD_NOT_CHECK, default_verifier, verification_for
from orchestrator.boundary import claim_boundary
from orchestrator.chains import (
    BOUNDED_BENCH_SECONDS,
    HOP_REASON_PROVIDER_UNUSABLE,
    HOP_REASON_UNVERIFIABLE,
    bench_layer,
    classify_failure_reason,
    client_disconnected,
    hop_dead,
    hop_timeout_message,
    layer_of,
    provider_exhausted,
    refusal_message,
    render_hop_trail,
    status_from_message,
    turn_not_started,
    worker_timed_out,
)
from orchestrator.crash_reason import crash_reason_for
from orchestrator.guards import GuardError, check_delegation
from orchestrator.models import (
    BLOCKED,
    CANCELLED,
    FAILED,
    INTERRUPTED,
    PENDING,
    QUEUED,
    RUNNING,
    SUCCEEDED,
    UNFINISHED,
    Run,
    Worker,
    demote_unauthenticated,
)
from orchestrator.personas import MAX_CONTEXT_CHARS, compose_context
from orchestrator.retry_policy import (
    AUTO_RETRY_ORIGIN,
    DEFAULT_BACKOFF_BASE_SECONDS,
    DEFAULT_BACKOFF_CAP_SECONDS,
    DEFAULT_BACKOFF_FACTOR,
    RetryCoordinator,
    _stage_key,
    exponential_backoff_with_jitter,
)
from orchestrator.self_patch import SELF_PATCH_ORIGIN, build_self_patch_task
from roster import AGENTS, CATEGORIES, ROLE_ALIASES

logger = logging.getLogger(__name__)

# The last element of a chain is the premium, quota-bounded route, so the hop onto
# it hands over a brief plus artifacts instead of re-sending the whole launch
# payload verbatim. The budget is a setting (see README) so it can move without a
# release; `0` restores the old behaviour of hand-off-as-is.
DEFAULT_ESCALATION_BUDGET_CHARS = 6000
_ESCALATION_BRIEF_SHARE = 3
_ESCALATION_MIN_BRIEF_CHARS = 500
_HANDOFF_TRUNCATED = "\n[truncated: last-hop handoff — the full text ran on the earlier chain hops]"

# A stage that keeps failing must stop instead of walking the chain again on every
# re-dispatch: the host's `max_turns` is a global bound on one agent's loop, not a
# bound on how many times this engine will retry the same work.
DEFAULT_MAX_ATTEMPTS_PER_AGENT = 3

# What a restart leaves behind: the record survives, the process does not, so the
# work must be verified on disk rather than re-dispatched blind.
INTERRUPTED_ERROR = (
    "gateway restarted before this worker finished; its work (and any branch or PR it produced) "
    "is unverified — check the working tree before re-dispatching"
)
SHUTDOWN_ERROR = "gateway shut down mid-run; verify its work on disk before re-dispatching"
# The short cause the live status row shows for an interrupted worker; the long
# error above stays on the record for the reader who needs the detail.
INTERRUPTED_CAUSE = "gateway restart"
# What a record left `RUNNING` by a process that is gone reads as: no session in
# this process holds it any more, so it was never going to move on its own and it
# held a dispatch slot until an operator noticed (#59). The tail is the restart
# wording, because the reader's next move is the same either way.
ORPHANED_ERROR = (
    "orphaned record: no live session for this run{claims}; its work (and any branch or PR it produced) "
    "is unverified — check the working tree before re-dispatching"
)
ORPHANED_CAUSE = "orphaned record"

# The claim kinds worth naming back when the settled record already carries one.
_CLAIM_KINDS = ("branch", "pr", "commit")


def _claimed_note(worker: Worker) -> str:
    """The branch/PR/commit already on the record, as a clause ("" when it names none)."""
    verification = worker.verification if isinstance(worker.verification, dict) else {}
    claims = [
        f"{str(artifact.get('kind')).strip()} {str(artifact.get('claimed')).strip()}"
        for artifact in verification.get("artifacts") or ()
        if isinstance(artifact, dict)
        and str(artifact.get("kind") or "").strip() in _CLAIM_KINDS
        and str(artifact.get("claimed") or "").strip()
    ]
    return f" (claimed {', '.join(claims)})" if claims else ""


def _orphaned_error(worker: Worker) -> str:
    """Why a record still reading RUNNING is settled: no session holds it in this process."""
    return ORPHANED_ERROR.format(claims=_claimed_note(worker))


# A brief names its deliverables one per line: `ARTIFACT: <path>`. The host returns
# a worker's result as text plus a duration — no tool names, no repository state —
# so the brief is the only place a deliverable can be stated. A lane that names
# none is checked for nothing, which keeps read-only personas unaffected.
ARTIFACT_MARKER = re.compile(r"^[ \t]*ARTIFACT:[ \t]*(\S+)[ \t]*$", re.IGNORECASE | re.MULTILINE)
ARTIFACT_MISSING_ERROR = "closed without producing the declared deliverable(s): {paths}"


def declared_artifacts(brief: str) -> list[str]:
    """Deliverables a brief declares, in the order they appear."""
    return ARTIFACT_MARKER.findall(brief or "")


def artifact_failure(
    brief: str,
    enabled: bool = True,
    exists: Callable[[str], bool] = os.path.exists,
) -> str:
    """An error naming a brief's unmet deliverables, or "" when satisfied.

    A child that explores for its whole budget and closes cleanly reports a
    non-FAILED terminal state, so the run would otherwise read SUCCEEDED with
    nothing on disk. Requiring what the brief declared is what makes that outcome
    visible; a brief that declares nothing is never failed here.
    """
    if not enabled:
        return ""
    missing = [path for path in declared_artifacts(brief) if not exists(os.path.expanduser(path))]
    return ARTIFACT_MISSING_ERROR.format(paths=", ".join(missing)) if missing else ""


_TASK_CONTEXT_OPEN = "<task_context>"
_TASK_CONTEXT_CLOSE = "\n</task_context>"

# How often a running child is reported as still alive. Not every watchdog slice:
# a thirty-minute worker would otherwise post ninety status edits to say "nothing yet".
_HEARTBEAT_INTERVAL_SECONDS = 60.0

# How often the periodic orphan sweep re-runs after start (see `_arm_reconcile_timer`).
# Issue #59 fixed the record going stale once, at start; a process that stays up
# for hours still needs to notice a sibling's worker going quiet well before the
# worker_timeout_seconds (1800s) cap, so a dependent is unblocked in about a
# minute instead of riding that cap out.
DEFAULT_RECONCILE_SECONDS = 60.0

# The one-line nudge a dispatch payload carries when its run has a live
# transcript (see orchestrator.live_transcript): named once so every payload
# that adds it says the same thing.
_LIVE_HINT = "Tail the path(s) in live_transcripts to watch this run as it happens."


def _live_transcripts_payload(run: Run) -> dict[str, str]:
    """{task_id or agent -> transcript path} for every worker in `run`, or {}.

    One run has one transcript file; every worker in it maps to the same
    path, keyed by whatever a caller would use to find that worker again
    (its task_id for a graph, its agent name for a plain dispatch). Empty
    when the run has no transcript (``for_run`` returned None at open time).
    """
    if not run.transcript_path:
        return {}
    return {(worker.task_id or worker.agent_name): run.transcript_path for worker in run.workers}


def _live_payload_fields(run: Run) -> dict[str, Any]:
    """The `live_transcripts`/`live_hint` pair a dispatch payload adds, or just the former, empty.

    `live_transcripts` is always added (an empty dict costs nothing and lets a
    caller check it without a KeyError); `live_hint` is added only when there is
    something to tail, so a run with no transcript reads exactly as it did
    before this field existed.
    """
    transcripts = _live_transcripts_payload(run)
    fields: dict[str, Any] = {"live_transcripts": transcripts}
    if transcripts:
        fields["live_hint"] = _LIVE_HINT
    return fields


def _status_run_row(run: Run) -> dict[str, Any]:
    """One `status` entry per run ({run_id, tree}), plus its transcript path when it has one.

    Omitted rather than set to None, so a run without a transcript renders exactly
    as it did before the field existed.
    """
    row: dict[str, Any] = {"run_id": run.run_id, "tree": run.tree()}
    if run.transcript_path:
        row["transcript_path"] = run.transcript_path
    return row


def _status_rows(run: Run) -> list[dict[str, Any]]:
    """Worker rows for `status`, each naming the run's transcript path when it has one.

    One run has one transcript file (see ``orchestrator.live_transcript``), so the
    path is the same on every row; repeating it per row is what lets a reader of
    a single worker line know where to tail.
    """
    rows = [worker.as_row() for worker in run.workers]
    if run.transcript_path:
        for row in rows:
            row["transcript_path"] = run.transcript_path
    return rows


class WatchdogStop(RuntimeError):
    """A child the watchdog stopped, so the caller fails the hop instead of waiting."""

    def __init__(self, message: str, *, timed_out: bool = False) -> None:
        super().__init__(message)
        # Explicit kind so the walk never mistakes the hard cap for a stall it
        # may resume on the same model.
        self.timed_out = timed_out


def _finite_epoch(value: Any) -> float | None:
    """Parse an epoch timestamp defensively; unparsable or non-finite is None."""
    try:
        stamp = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return stamp if math.isfinite(stamp) else None


def _result_field(result: Any, name: str) -> Any:
    """Read a result field from a mapping or an object.

    The lifecycle returns a dataclass, but hosts and tests hand back plain dicts;
    ``getattr`` on a dict silently reads "" and would make a real summary look empty.
    """
    if isinstance(result, dict):
        return result.get(name)
    return getattr(result, name, None)


def _result_ready(result: Any) -> bool:
    """Whether ``result`` is a finished child's result rather than a not-ready placeholder.

    The Hermes lifecycle hands back a ``SubagentResult(ready=False)`` while the child
    still runs, so "there is an object" says nothing. A mapping carries no readiness
    flag — hosts and tests that return one return the finished result.
    """
    ready = _result_field(result, "ready")
    if ready is None:
        return True
    return bool(ready)


def _clip(text: str, limit: int) -> str:
    """Bound `text` to `limit` characters, naming the cut when one happens."""
    text = (text or "").strip()
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit <= len(_HANDOFF_TRUNCATED):
        return text[:limit]
    return text[: limit - len(_HANDOFF_TRUNCATED)] + _HANDOFF_TRUNCATED


def _brief_allowance(budget: int) -> int:
    """How much of a handoff budget the brief may take; the rest is artifacts."""
    return max(min(_ESCALATION_MIN_BRIEF_CHARS, budget), budget // _ESCALATION_BRIEF_SHARE)


class OmoEngine:
    def __init__(self, ctx: Any, *, lifecycle: Any = None, request_factory: Any = None, store: Any = None) -> None:
        self._ctx = ctx
        self._lifecycle = lifecycle
        self._request_factory = request_factory
        self._store = store
        self._restored = False
        # The periodic sweep's own thread/stop-event (see `_arm_reconcile_timer`);
        # `None` until `_restore` arms it, and stays `None` when `reconcile_seconds`
        # disables it (tests that want to drive `_reconcile_tick` on their own).
        self._reconcile_thread: threading.Thread | None = None
        self._reconcile_stop: threading.Event | None = None
        self._persist_lock = threading.Lock()
        self._runs_lock = threading.RLock()
        self.chains: Any = None
        self.runs: dict[str, Run] = {}
        # Run ids this engine itself put in the process-wide hold registry.
        # Tracked per engine so shutdown/cancel release only holds this engine
        # took and never a sibling engine's.
        self._held_runs: set[str] = set()
        self._held_runs_lock = threading.Lock()
        # The shadow dispatch id per run, so the outcome written when a worker
        # finishes can join back to the row written when it started.
        self._dispatch_ids: dict[str, str] = {}
        # The live status notifier, attached by the plugin entry point. Optional:
        # every progress emit is a no-op without it.
        self._status: Any = None
        # What the start-of-process reconcile settled, kept until a notifier is
        # attached: registration happens before the plugin hands one over, and a
        # sweep with no notifier has no message to edit. `_swept_runs` makes the
        # late sweep idempotent (a second attach settles nothing twice).
        self._inherited_settled: list[tuple[Worker, str]] = []
        # Terminal inherited runs that still carry pin bookkeeping but no live
        # worker to settle them: queued for the same one-pass settle sweep.
        self._inherited_stale_pins: list[tuple[str, str, list[tuple[str, dict[str, Any]]]]] = []
        self._swept_runs: set[str] = set()
        # The live transcript writer per run (orchestrator.live_transcript), keyed
        # by run_id. A cached ``None`` is a valid value -- a run whose writer could
        # not be built -- so every lookup below checks membership rather than
        # treating a missing writer as "not yet built".
        self._transcripts: dict[str, Any] = {}
        # The newest (tool, target) pair already written to a worker's transcript,
        # so the watchdog's existing slice loop writes a "tool" line only when it
        # changes, not once per slice.
        self._last_activity: dict[str, tuple[str, str]] = {}
        # The status last written per worker, so a heartbeat repeat of a status
        # already announced (same worker, same RUNNING) is not written again.
        self._last_status: dict[str, str] = {}
        # Orphaned workers whose self-patch dispatch was deferred out of
        # `_restore()` (see its docstring): queued here, drained by a
        # background thread so a cold-boot backlog never blocks register().
        # Must exist before `_restore()` runs below -- it appends to these.
        self._deferred_self_patch_workers: list[Worker] = []
        self._deferred_patch_runs: set[str] = set()
        self._deferred_patch_lock = threading.Lock()
        # Adopt the record now, so the first caller after a restart is answered from
        # it rather than from an empty registry.
        self._restore()
        # Failures per (agent, stage), counted engine-wide so the bound survives the
        # session-scoped FallbackState that every dispatch rebuilds from scratch.
        self._stage_failures: dict[tuple[str, str], int] = {}
        self._stage_lock = threading.Lock()
        # The daemon loop that owns this engine's background walks (see _spawn).
        self._spawn_loop: asyncio.AbstractEventLoop | None = None
        self._spawn_lock = threading.Lock()
        # The provider-health cache (orchestrator.health_probe.HealthProbeCache),
        # attached by the plugin entry point. Optional: with none attached, Jev
        # candidate selection treats every agent/category as available (unprobed
        # is not evidence of dead — the same rule `alive_candidates` itself uses).
        self._health_cache: Any = None
        # How a claimed branch / PR / commit gets checked (see
        # orchestrator.artifact_verify). Injectable so a test can answer without
        # git, gh or a network; production uses the subprocess verifier.
        self.artifact_verifier: Any = None
        # Bounded automatic re-dispatch (see orchestrator.retry_policy). Built
        # lazily so production wires it to this engine's own dispatch/reverify
        # without a test ever having to construct one of its own.
        self._retry_coordinator: RetryCoordinator | None = None
        # Bounds how many child calls are actually in flight (see
        # orchestrator.admission), built lazily from the plugin settings on the
        # first call. Per engine, like the retry coordinator, so a fresh engine
        # starts with no admission held.
        self._admission: AdmissionGate | None = None
        # The sessions that have already spent their one automatic diagnostic
        # (see `_claim_diagnostic_slot`), and the lock that makes the claim atomic
        # when two workers finish at once.
        self._self_patch_sessions: set[str] = set()
        self._self_patch_lock = threading.Lock()

    def _admission_gate(self) -> AdmissionGate:
        """The in-flight cap for child calls, read from settings once per engine."""
        if self._admission is None:
            self._admission = AdmissionGate.from_config(
                {
                    "admission_cap": self._config("admission_cap", DEFAULT_ADMISSION_CAP),
                    "admission_per_provider": self._config("admission_per_provider", None),
                    "admission_per_model": self._config("admission_per_model", None),
                }
            )
        return self._admission

    def _verifier(self) -> Any:
        if self.artifact_verifier is None:
            self.artifact_verifier = default_verifier()
        return self.artifact_verifier

    def _verify_claimed_artifacts(self, worker: Worker) -> None:
        """Record whether this worker's claimed artifacts actually exist.

        Runs once per finished worker, and only on a clean exit: a FAILED or
        cancelled worker already reads as unproven, so checking its narrative
        would cost calls to prove something nobody was claiming. Fails open —
        any failure of the check itself is recorded as "could not check" and
        never changes the worker's status, because an unverifiable claim is not
        evidence the work is missing. Nothing is re-dispatched here: work that
        claims a branch may have half-landed, and a re-run risks a duplicate
        branch or PR.
        """
        if worker.status != SUCCEEDED or worker.verification or worker.result is None:
            return
        if not bool(self._config("verify_claimed_artifacts", True)):
            return
        try:
            worker.verification = verification_for(worker.result, self._verifier())
        except Exception as exc:  # noqa: BLE001 - the gate must never fail the run
            worker.verification = {
                "verifiable": True,
                "verified": False,
                "reason": HOP_REASON_UNVERIFIABLE,
                "detail": f"{COULD_NOT_CHECK}: {exc}",
            }

    def _service(self) -> Any:
        if self._lifecycle is not None:
            return self._lifecycle
        self._lifecycle = self._ctx.subagent_lifecycle
        return self._lifecycle

    def _restore(self) -> None:
        """Adopt the record from disk, settling what no live session holds any more."""
        if self._restored or self._store is None:
            return
        self._restored = True
        started = time.monotonic()
        loaded = self._store.load()
        # Adopt the persisted ids before the reconcile pass speaks: it emits
        # `worker_interrupted` for exactly these runs, and an event whose message
        # id the tracker does not know has no struct to edit.
        self._adopt_status_messages(loaded)
        # Reconcile before adoption and before anything reads `self.runs`: `status`,
        # the live status message and any later dispatch all answer from that dict,
        # so a dead row must already read INTERRUPTED by the time they see it.
        newly_interrupted = self._reconcile_orphans(loaded)
        self._inherited_settled = list(newly_interrupted)
        self._inherited_stale_pins = self._collect_stale_pinned(loaded)
        self._arm_reconcile_timer()
        adopted = {run_id: run for run_id, run in loaded.items() if run_id not in self.runs}
        if adopted:
            with self._runs_lock:
                self.runs.update(adopted)
                snapshot = dict(self.runs)
            # Write the downgrade back: the record must not keep claiming a
            # process that is gone, and a second reader must not have to
            # rediscover it.
            with self._persist_lock:
                self._store.save(snapshot)
        # A self-patch dispatch calls back into `self.dispatch` -- chain
        # resolution, a provider round trip, persistence of its own new run --
        # and `_restore()` runs inline in the constructor `register()` calls.
        # Doing that dispatch here, once per orphaned run, is what blocked
        # registration past the gateway's load timeout with a double-digit
        # INTERRUPTED backlog. Queue it instead: `_spawn_deferred_self_patch_
        # dispatch` (driven from `set_status_notifier`, once the gateway is
        # actually serving) fires it off this thread entirely.
        for worker, _cause in newly_interrupted:
            self._deferred_self_patch_workers.append(worker)
            self._deferred_patch_runs.add(worker.run_id)
        # Last, once: repaint and unpin the messages this process inherited. It has
        # to follow the adoption — the route the delivery resolves off `self.runs`.
        self._settle_inherited_status(newly_interrupted)
        self._settle_inherited_pins(self._inherited_stale_pins)
        logger.info(
            "omo: restore completed in %.3fs; %d orphaned worker(s) queued for deferred self-patch",
            time.monotonic() - started,
            len(newly_interrupted),
        )

    def _reconcile_orphans(self, loaded: dict[str, Run]) -> list[tuple[Worker, str]]:
        """Settle the records this process is not executing, once, at start.

        Issue #59: a row could still read RUNNING hours after the process executing
        it was gone, so it went on booking a dispatch slot for work nobody was doing
        and kept reading as live work to everyone who asked. Liveness is session
        ownership and nothing else — a run this process still executes holds its
        session (`orchestrator.session.hold_run`), and that hold lives in process
        memory, so it cannot outlive its process the way a stored field does.
        `last_activity_at` and a call count are not consulted: both are written by a
        process that keeps writing them right up to its last breath, so a fresh one
        proves nothing about whether anyone is still there.

        Returns the settled workers with the cause each was settled under, so the
        callers can do the rest: self-patch dispatch, and the message sweep.
        """
        settled: list[tuple[Worker, str]] = []
        for run_id, run in loaded.items():
            if run_id in self.runs:
                continue
            if session.run_is_held(run_id) or session.session_is_held(run.session_id):
                continue
            for worker in run.workers:
                if worker.status not in UNFINISHED:
                    continue
                # RUNNING is the case #59 reports: a process was executing this and
                # wrote nothing since. With no session holding it, that process is
                # gone, so the record says so instead of keeping the dispatch slot.
                was_running = worker.status == RUNNING
                cause = ORPHANED_CAUSE if was_running else INTERRUPTED_CAUSE
                worker.status = INTERRUPTED
                worker.error = _orphaned_error(worker) if was_running else INTERRUPTED_ERROR
                worker.crash_reason = crash_reason_for(worker.error)
                worker.finished_at = worker.finished_at or time.time()
                run.recovered = True
                settled.append((worker, cause))
                # Name the interruption on the live message too, so a restart that
                # re-attaches to the same message renders ⚠️ rather than leaving a
                # stuck 🔁 (best-effort: a host with no listener just drops it).
                self._progress(
                    "worker_interrupted",
                    {
                        **self._worker_event(run, worker),
                        "cause": cause,
                    },
                )
        return settled

    def _settle_inherited_status(self, settled: list[tuple[Worker, str]]) -> None:
        """Repaint and unpin the messages of the runs this process inherited.

        The start-of-process pass has just settled these workers: no live session
        holds their runs, so nothing in this process is executing them — the same
        liveness rule `_reconcile_orphans` applies, never a stored field. The
        message the previous process pinned is still on screen, still showing 🔁
        and still pinned, and its process never got to finish it.

        The sweep edits what already exists: one settling edit per run naming the
        interruption, then one unpin. It posts nothing — a restart that inherited
        twenty-five rows would otherwise answer with twenty-five new pings, which
        is worse than the pins. A run with no recorded id never had a message, so
        there is nothing to repaint.
        """
        notifier = self._status
        if notifier is None or not settled:
            return
        by_run: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for worker, cause in settled:
            run = self.runs.get(worker.run_id)
            if run is None or not getattr(run, "status_message_id", None):
                continue
            if run.run_id in self._swept_runs:
                continue
            by_run.setdefault(run.run_id, []).append(
                ("worker_interrupted", {**self._worker_event(run, worker), "cause": cause})
            )
        for run_id, events in by_run.items():
            run = self.runs[run_id]
            if session.run_is_held(run_id) or session.session_is_held(run.session_id):
                continue
            try:
                enqueue = getattr(notifier, "enqueue_settle_inherited", None)
                if callable(enqueue):
                    enqueue(run_id, str(run.status_message_id), events)
                else:
                    notifier.settle_inherited(run_id, str(run.status_message_id), events)
            except Exception:  # noqa: BLE001 - status is a courtesy, never a gate
                logger.debug("OMO inherited-pin sweep failed for %s", run_id, exc_info=True)
            else:
                self._swept_runs.add(run_id)

    def _collect_stale_pinned(self, loaded: dict[str, Run]) -> list[tuple[str, str, list[tuple[str, dict[str, Any]]]]]:
        """Already-terminal inherited runs still carrying pin bookkeeping.

        A run that ended before the process died never gets another worker
        event, so the orphan pass has nothing to settle. Its old message can
        still be pinned and its `status_pinned_id` still names that pin; leave
        it alone and it stays pinned forever and keeps a stale entry for the
        pin-cap eviction. Collect it once for the same settle sweep.
        """
        pending: list[tuple[str, str, list[tuple[str, dict[str, Any]]]]] = []
        for run_id, run in loaded.items():
            if run_id in self.runs or run_id in self._swept_runs:
                continue
            if not getattr(run, "status_pinned_id", None):
                continue
            if session.run_is_held(run_id) or session.session_is_held(run.session_id):
                continue
            if any(worker.status in UNFINISHED for worker in run.workers):
                continue
            message_id = getattr(run, "status_message_id", None) or getattr(run, "status_pinned_id", None)
            if not message_id:
                continue
            pending.append((run_id, str(message_id), self._terminal_status_events(run)))
        return pending

    def _terminal_status_events(self, run: Run) -> list[tuple[str, dict[str, Any]]]:
        """The terminal worker events that already finished this run, for a repaint."""
        events: list[tuple[str, dict[str, Any]]] = []
        for worker in run.workers:
            status = worker.status
            if status == SUCCEEDED:
                event = "worker_succeeded"
            elif status == CANCELLED:
                event = "worker_cancelled"
            elif status == INTERRUPTED:
                event = "worker_interrupted"
            elif status == BLOCKED:
                event = "worker_blocked"
            else:
                event = "worker_failed"
            payload = self._worker_event(run, worker)
            if event == "worker_interrupted":
                payload = {**payload, "cause": worker.error or INTERRUPTED_CAUSE}
            events.append((event, payload))
        if not events:
            events.append(("run_finished", {"run_id": run.run_id, "goal": run.goal, "status": "FAILED"}))
        return events

    def _settle_inherited_pins(self, pending: list[tuple[str, str, list[tuple[str, dict[str, Any]]]]]) -> None:
        """Queue the one-pass repaint/unpin for terminal inherited stale pins."""
        notifier = self._status
        if notifier is None or not pending:
            return
        for run_id, message_id, events in pending:
            if run_id in self._swept_runs:
                continue
            run = self.runs.get(run_id)
            if run is None:
                continue
            if session.run_is_held(run_id) or session.session_is_held(run.session_id):
                continue
            try:
                enqueue = getattr(notifier, "enqueue_settle_inherited", None)
                if callable(enqueue):
                    enqueue(run_id, message_id, events)
                else:
                    notifier.settle_inherited(run_id, message_id, events)
            except Exception:  # noqa: BLE001 - status is a courtesy, never a gate
                logger.debug("OMO inherited stale-pin sweep failed for %s", run_id, exc_info=True)
            else:
                self._swept_runs.add(run_id)

    def _reconcile_tick(self) -> None:
        """Settle whatever died since the last pass, then make that answer the one on disk.

        Same question as the start-of-process reconcile, asked again: liveness is a
        session hold in this process, so a run whose worker is gone can be found
        without asking a stored field that a dying process kept writing.
        """
        if self._store is None:
            return
        loaded = self._store.load()
        newly_interrupted = self._reconcile_orphans(loaded)
        stale_pins = self._collect_stale_pinned(loaded)
        if not newly_interrupted and not stale_pins:
            return
        adopted = {run_id: run for run_id, run in loaded.items() if run_id not in self.runs}
        with self._runs_lock:
            self.runs.update(adopted)
            snapshot = dict(self.runs)
        # Runs found on disk after registration get their message ids now: the
        # tracker must edit the struct the previous process posted, not post again.
        self._adopt_status_messages(adopted)
        with self._persist_lock:
            self._store.save(snapshot)
        for worker, _cause in newly_interrupted:
            self._maybe_dispatch_self_patch(worker)
        self._settle_inherited_status(newly_interrupted)
        self._settle_inherited_pins(stale_pins)

    def _reconcile_loop(self, stop: threading.Event, seconds: float) -> None:
        while not stop.wait(seconds):
            try:
                self._reconcile_tick()
            except Exception as error:  # a sweep must never take the gateway down
                self._progress("reconcile_failed", {"error": str(error)})

    def _arm_reconcile_timer(self) -> None:
        """Run the orphan sweep on a timer for as long as this process lives.

        Issue #59 settled the record once, at start. A gateway that stays up for
        hours never looks again, so a worker that died at minute ten went on reading
        RUNNING — booking a dispatch slot for work nobody was doing — until the
        1800s cap released whatever waited on it. A one-minute pass makes the cap
        the outer limit it was meant to be rather than the notice period.
        """
        seconds = float(self._config("reconcile_seconds", DEFAULT_RECONCILE_SECONDS))
        if seconds <= 0 or self._reconcile_thread is not None:
            return
        stop = threading.Event()
        thread = threading.Thread(
            target=self._reconcile_loop,
            args=(stop, seconds),
            name="omo-reconcile",
            daemon=True,
        )
        self._reconcile_stop = stop
        self._reconcile_thread = thread
        thread.start()

    def _release_if_settled(self, run: Run) -> None:
        """Drop a run's session hold once nothing in this process executes it.

        A retry leaves a successor worker unfinished and that one keeps the session
        live, so the hold is only dropped when the whole run is done.
        """
        if not any(worker.status in UNFINISHED for worker in run.workers):
            self._release_held_run(run.run_id)

    def _release_held_run(self, run_id: str) -> None:
        """Release a hold only when this engine took it; siblings stay untouched."""
        with self._held_runs_lock:
            if run_id not in self._held_runs:
                return
            self._held_runs.discard(run_id)
        session.release_run(run_id)

    def _persist(self) -> None:
        """Checkpoint the registry: a restart must find the work, not an empty list."""
        if self._store is None:
            return
        self._restore()
        with self._runs_lock:
            snapshot = dict(self.runs)
        with self._persist_lock:
            self._store.save(snapshot)

    def _resolve_target(
        self, *, target: str | None, category: str | None, parent_agent: str | None
    ) -> tuple[str, tuple[str, ...]]:
        target, category = self._apply_role_alias(target, category)
        resolved = check_delegation(target=target, category=category, parent_agent=parent_agent)
        if category is not None:
            if category not in CATEGORIES:
                raise GuardError(f"Unknown category '{category}'.")
            spec = AGENTS["sisyphus-junior"]
            self._check_enabled(spec.name)
            return spec.name, tuple(self.chains.category_chain(category, CATEGORIES[category]))
        spec = AGENTS[resolved]
        self._check_enabled(spec.name)
        return spec.name, tuple(self.chains.chain_for(spec.name, spec.chain))

    def _apply_role_alias(self, target: str | None, category: str | None) -> tuple[str | None, str | None]:
        """Resolve caller-facing role names (implementer, documenter, …) to roster entries.

        The roster is OMO's codenames; callers think in roles. Aliases are
        overridable through the ``roles`` setting, and an alias may point at a
        category, in which case it is routed as one.
        """
        if not target:
            return target, category
        aliases = dict(ROLE_ALIASES)
        configured = self._config("roles", None)
        if isinstance(configured, dict):
            aliases.update({str(k).strip().lower(): str(v).strip() for k, v in configured.items()})
        resolved = aliases.get(target.strip().lower(), target)
        if resolved in CATEGORIES and category is None:
            return None, resolved
        return resolved, category

    def _enabled_agents(self) -> set[str] | None:
        raw = self._config("enabled_agents", None)
        if not raw:
            return None
        if isinstance(raw, str):
            raw = raw.split(",")
        names = {str(name).strip() for name in raw if str(name).strip()}
        return names or None

    def _check_enabled(self, name: str) -> None:
        enabled = self._enabled_agents()
        if enabled is not None and name not in enabled:
            raise GuardError(f"Agent '{name}' is not enabled. enabled_agents = {', '.join(sorted(enabled))}.")

    def dispatch_graph(
        self,
        *,
        tasks: list[dict[str, Any]],
        goal: str = "",
        review: bool = False,
        max_parallel: int | None = None,
        max_review_cycles: int | None = None,
        background: bool = False,
    ) -> dict[str, Any]:
        """Run a declared dependency graph: parallel where independent, ordered where not.

        ``background`` mirrors a plain dispatch: the graph is declared, a ``run_id``
        is returned, and the schedule runs after the tool call has already answered.
        Without it the call blocks until the last task settles — which is what held a
        long graph open for the host's whole tool budget.
        """
        from orchestrator.graph import TaskGraph

        graph = TaskGraph(
            self,
            tasks,
            goal=goal,
            review=review,
            max_parallel=max_parallel,
            max_review_cycles=max_review_cycles,
        )
        # Declared before the branch, so a rejected graph is still a caller error
        # (`GuardError` from TaskGraph's validation) rather than a silent run_id.
        run = graph.build()
        # Wake metadata is stamped here rather than inside TaskGraph: only a
        # background graph needs waking, and only this frame can resolve the
        # caller's session_key (the walk itself runs off the caller's turn).
        run.session_key = session.current_session_key()
        run.background = background
        self._persist()
        if background:
            self._spawn(self._run_graph(graph, run))
            return {
                "run_id": run.run_id,
                "status": "running",
                "tree": run.tree(),
                "claim_boundary": claim_boundary(),
                **_live_payload_fields(run),
            }
        graph.execute(run)
        return graph._payload(run)

    def dispatch(
        self,
        *,
        goal: str,
        target: str | None = None,
        category: str | None = None,
        context: str | None = None,
        background: bool = False,
        parent_agent: str | None = None,
        title: str | None = None,
        origin: str = "",
        task_id: str = "",
        retry_root_run_id: str = "",
    ) -> dict[str, Any]:
        # Who is calling. The tool handlers cannot name their own caller — the
        # agent name lives on the worker this process launched, not on the call —
        # so the identity is read off the running turn here. Without it no
        # dispatch ever looks like it came from the coordinator, which is what
        # kept the coordinator's second hop unreachable.
        if parent_agent is None:
            parent_agent = self._calling_agent_name()
        name, chain, routed_by = self._resolve_dispatch_target(
            goal=goal, target=target, category=category, parent_agent=parent_agent
        )
        chain = tuple(self._normalize_model(model) or model for model in chain)
        run_id = f"omo_{uuid.uuid4().hex[:8]}"
        # Stamp the run with the session that is paying for it, so a later read or
        # cancel from another session can be told apart from the owner's. The
        # session_key travels too: it is what _wake_caller needs to hand a
        # background run's result back into this same gateway session later.
        run = Run(
            run_id=run_id,
            goal=goal,
            session_id=session.current_session_id(),
            session_key=session.current_session_key(),
            background=background,
        )
        self._open_transcript(run, title=title)
        worker = Worker(
            run_id=run_id,
            agent_name=name,
            task=goal,
            chain=chain,
            title=str(title or "").strip(),
            model=chain[0] if chain else None,
            # Auto-retry dispatches carry the originating ticket id so another
            # failure for the same ticket can see this retry and a later winner
            # can cancel it; plain dispatches leave it empty.
            task_id=str(task_id or "").strip(),
            # Runtime-only attribution for that ticket: the failed worker's root
            # run, so task ids like the graph default `task-1` never collide
            # across unrelated runs.
            retry_root_run_id=str(retry_root_run_id or "").strip(),
            # Tagged before anything else touches this worker: the recursion
            # guard in _maybe_dispatch_self_patch checks this first and
            # unconditionally refuses a second self-patch dispatch from a run
            # that was itself a self-patch follow-up.
            origin=origin,
        )
        run.workers.append(worker)
        # Observation only: Jev runs beside the resolved decision and never feeds
        # back into it. Written once the run exists, so the outcome recorded when
        # the worker finishes can join back to the row written here.
        dispatch_id = uuid.uuid4().hex[:8]
        self._dispatch_ids[run_id] = dispatch_id
        self._shadow_dispatch(
            goal=goal,
            caller_decision=category or name,
            dispatch_id=dispatch_id,
            source=routed_by,
        )
        # Remember where the session's replies land before leaving the caller's
        # turn: the worker thread that reports progress has no ContextVars.
        session.apply_route(run, session.current_route())
        with self._runs_lock:
            self.runs[run_id] = run
        # This process is executing it, so its session counts as held until the last
        # worker settles — the only liveness evidence reconciliation trusts (#59).
        session.hold_run(run_id, run.session_id)
        with self._held_runs_lock:
            self._held_runs.add(run_id)
        self._persist()

        spec = AGENTS[name]
        # Children inherit the parent's toolsets: Hermes validates that a launch's
        # allowed_toolsets is a subset of the parent's set and refuses it otherwise
        # ("Requested toolsets would broaden parent permissions"), and the parent's
        # set is not exposed to plugins.
        request = self._request(goal=goal, context=context, spec=spec, model=worker.model, toolsets=None)

        # Announce the run the moment it is accepted, before the worker has done
        # anything at all. The status message has to be visibly alive from t+0:
        # without this the first post waits for a worker event, and the window
        # where someone is actually staring at an empty channel is exactly the
        # window it is silent in. The coordinator row gives the heartbeat
        # rotation something to edit until the first real event lands.
        self._progress(
            "run_dispatched",
            {
                "run_id": run_id,
                "goal": goal,
                "workers": [
                    {
                        "agent": name,
                        "task_id": worker.task_id or "",
                        "display": spec.display,
                        "task": goal,
                        "title": str(title or "").strip(),
                    }
                ],
                "coordinator": {
                    "agent": parent_agent if parent_agent in AGENTS else name,
                    "model": worker.model or "",
                },
            },
        )

        if background:
            # Not admitted yet: the spawned walk takes a slot before it may be
            # reported RUNNING (the gate reports QUEUED while it waits).
            worker.status = QUEUED
            self._spawn(self._run_worker_and_wake(run, worker, request))
            return {
                "run_id": run_id,
                "status": worker.status.lower(),
                "agent": spec.display,
                "model": worker.model,
                "tree": run.tree(),
                "claim_boundary": claim_boundary(),
                **_live_payload_fields(run),
            }

        return self._run_sync(run, worker, request)

    def _config(self, key: str, default: Any = None) -> Any:
        try:
            return self._ctx.get_config(key, default)
        except Exception:
            return default

    def _calling_agent_name(self) -> str | None:
        """The OMO agent whose turn is dispatching, or ``None`` when it is not one of ours.

        The host stamps a delegated child with a subagent id, and this process
        launched every OMO worker under one — so the caller's id names the worker,
        and the worker carries the agent name. Read off the live handle rather
        than ``host_subagent_id``: a retried hop relaunches the child under a fresh
        id, and the newest handle is the child that is actually calling.

        Fails closed to ``None``: an ordinary chat turn (root agent, no subagent
        id), a host without the lifecycle bridge, and a child this process did not
        launch all read as no caller — which is the routing that existed before
        the identity was threaded, never a guess at who might be calling.
        """
        subagent_id = host_bridge.calling_subagent_id()
        if not subagent_id:
            return None
        # Snapshot: a dispatch from another thread can append runs (see _spawn).
        with self._runs_lock:
            runs = list(self.runs.values())
        for run in runs:
            for worker in run.workers:
                if str(getattr(worker.handle, "subagent_id", "") or "") == subagent_id:
                    return worker.agent_name
        return None

    def _resolve_dispatch_target(
        self, *, goal: str, target: str | None, category: str | None, parent_agent: str | None
    ) -> tuple[str, tuple[str, ...], str]:
        """Resolve the dispatch target and who chose it: the coordinator, Jev's pick, or the caller's.

        A dispatch that names nobody used to land on the static default chain with no
        coordinator in the loop, so the first hop of that case is now the configured
        ``coordinator_agent``, announced as ``coordinator``. That rule runs before
        ``jev_routing_enabled``: the flag only covers the unnamed dispatch when no
        coordinator is configured, so a setting that is not about the coordinator can
        never displace it.

        An explicit ``agent=``/``category=`` is never second-guessed, not by the
        coordinator either. A caller that named one has already decided, and forcing a
        coordinator over it makes targeted work impossible — every "review this diff"
        would become another round of delegation, each round spending the very budget
        the targeted dispatch existed to save.

        The coordinator's own unnamed dispatch is Jev's to place, under the same
        ``jev_routing_threshold`` as ``target="auto"``, announced as ``jev``. No
        confident pick is a ``GuardError`` rather than a default lane: a worker sent on
        an unconfident fit burns its whole budget, and unlike the caller the coordinator
        can always name an agent or category itself. The coordinator is kept out of the
        candidates Jev is scored against, and a pick that names it anyway counts as no
        pick, so a coordinator cannot route itself into delegating to itself.

        ``target="auto"`` asks for a routed choice on purpose — the caller has no
        specialist in mind and wants Jev's — and works without either setting. A pick
        that does not clear the threshold is not acted on, and every outcome is
        announced so a lane is never routed on a fit nobody was sure about.
        """
        wants_auto = str(target or "").strip().lower() == "auto" or str(category or "").strip().lower() == "auto"
        if wants_auto:
            target = None
            category = None
        coordinator = str(self._config("coordinator_agent", None) or "").strip()
        if not wants_auto and (target is not None or category is not None):
            name, chain = self._resolve_target(target=target, category=category, parent_agent=parent_agent)
            # Silent only when nothing routes: an explicit target under a coordinator
            # still announces, so every lane in a routed setup is accounted for.
            if coordinator or bool(self._config("jev_routing_enabled", False)):
                self._emit_route("static", 0.0, name, "explicit")
            return name, chain, "caller"
        if coordinator:
            if parent_agent == coordinator:
                return self._coordinator_second_hop(goal=goal, coordinator=coordinator, parent_agent=parent_agent)
            name, chain = self._resolve_coordinator(coordinator)
            self._emit_route("coordinator", 0.0, name, "configured")
            return name, chain, "coordinator"
        if not wants_auto and not bool(self._config("jev_routing_enabled", False)):
            name, chain = self._resolve_target(target=target, category=category, parent_agent=parent_agent)
            return name, chain, "caller"
        pick, confidence, status = self._jev_pick(goal)
        if pick is not None:
            try:
                name, chain = self._resolve_target(target=pick, category=None, parent_agent=parent_agent)
            except Exception:
                pass
            else:
                self._emit_route("jev", confidence, name, status)
                return name, chain, "jev"
        # No pick to act on. A dispatch on an unconfident fit is the shape that burns
        # a worker for its whole budget, so the caller is told what Jev saw instead of
        # hearing the same silence it would hear with no Jev at all. `auto` has now
        # spent its one way of naming a target, so it fails the way an unnamed
        # dispatch always has rather than inventing one.
        self._emit_route("jev-low-confidence" if status == "ok" else "jev-unavailable", confidence, None, status)
        if wants_auto:
            raise GuardError("No confident pick for this task: name an agent= or category= instead of 'auto'.")
        name, chain = self._resolve_target(target=target, category=category, parent_agent=parent_agent)
        return name, chain, "caller"

    def _resolve_coordinator(self, coordinator: str) -> tuple[str, tuple[str, ...]]:
        """Resolve the configured coordinator to a launchable agent, or say why not.

        A ``coordinator_agent`` that does not resolve is a misconfiguration, and it is
        reported as one: quietly falling back to the default lane would hide a setting
        the operator believes is routing their dispatches.
        """
        try:
            return self._resolve_target(target=coordinator, category=None, parent_agent=None)
        except GuardError as exc:
            raise GuardError(f"coordinator_agent '{coordinator}' is not a usable target: {exc}") from exc

    def _coordinator_second_hop(
        self, *, goal: str, coordinator: str, parent_agent: str | None
    ) -> tuple[str, tuple[str, ...], str]:
        """Place the coordinator's own dispatch: Jev names the specialist, or nothing does.

        The coordinator is excluded from the candidates Jev scores, and a pick that
        names it anyway is treated as no pick — either way the delegation loop cannot
        be routed into. Both failures end in the same ``GuardError`` because the
        coordinator can name the specialist itself; a default lane here is exactly the
        shape that spends a worker's whole budget on work nobody chose.
        """
        pick, confidence, status = self._jev_pick(goal, exclude=frozenset({coordinator}))
        if pick is not None and pick != coordinator:
            try:
                name, chain = self._resolve_target(target=pick, category=None, parent_agent=parent_agent)
            except Exception:
                pass
            else:
                self._emit_route("jev", confidence, name, status)
                return name, chain, "jev"
        self._emit_route("jev-low-confidence" if status == "ok" else "jev-unavailable", confidence, None, status)
        raise GuardError(
            f"No confident specialist for this dispatch (coordinator '{coordinator}'). "
            "Name an agent= or category= instead."
        )

    def _jev_pick(self, goal: str, *, exclude: frozenset[str] | None = None) -> tuple[str | None, float, str]:
        """One synchronous, bounded ``pick_agent`` call for authoritative routing.

        Fail-open: a broken import, a missing key, a timeout, or any error returns
        ``(None, 0.0, ...)`` so the caller keeps its static target. ``exclude`` removes
        names from the candidate map before Jev ever scores them, which is how the
        coordinator is kept out of its own second hop: a name Jev never sees cannot be
        the pick.
        """
        try:
            from jev.packs import agent_candidates
            from jev.routing import route_agent  # noqa: PLC0415 - optional routing surface

            unavailable: set[str] = set()
            if self._health_cache is not None:
                try:
                    from orchestrator.health_probe import alive_candidates

                    enabled_agents = self._enabled_agents()
                    # Build a chain to probe: use the first agent's chain, or default to the first category.
                    if enabled_agents:
                        from roster import AGENTS

                        for name in enabled_agents:
                            spec = AGENTS.get(name)
                            if spec and spec.chain:
                                alive = alive_candidates(spec.chain, self._health_cache)
                                unavailable = set(spec.chain) - set(alive)
                                break
                except Exception:
                    # Health probe unavailable or errored; unprobed is not evidence of dead,
                    # so we proceed with an empty unavailable set (everything appears live).
                    pass

            enabled = self._enabled_agents()
            if exclude:
                from roster import AGENTS

                # A coordinator Jev can see is a coordinator Jev can name in its own
                # second hop, so it leaves the option set before Jev scores anything.
                enabled = (enabled if enabled is not None else set(AGENTS)) - set(exclude)
            candidates = agent_candidates(enabled, unavailable=unavailable)
            return route_agent(
                state={"user_message": goal},
                valid_targets=set(candidates),
                candidates=candidates,
                unavailable=unavailable,
                threshold=float(self._config("jev_routing_threshold", 0.75)),
                base_url=self._config("jev_base_url", "https://api.typesafe.ai"),
                model=self._config("jev_model", "jev-latest"),
                timeout_s=float(self._config("jev_timeout_s", 10)),
                api_key_env=self._config("jev_api_key_env", "TYPESAFE_AI_API_KEY"),
            )
        except Exception:
            return None, 0.0, "error"

    def _emit_route(self, source: str, confidence: float, target: str | None, status: str = "") -> None:
        """Announce how a dispatch target was chosen: source, confidence, target."""
        emit = getattr(self._ctx, "emit", None)
        if not callable(emit):
            return
        try:
            emit(
                "jev_route",
                {"source": source, "confidence": float(confidence), "target": target or "", "status": status},
            )
        except Exception:
            pass

    def _shadow_dispatch(self, *, goal: str, caller_decision: str, dispatch_id: str = "", source: str = "") -> None:
        """Observe Jev's routing verdict beside the engine's, off the hot path.

        Fire-and-forget: a daemon thread runs the shadow packs so neither the
        network call nor the JSONL write can add latency to (or fail) a dispatch.
        Every failure is swallowed here as well, so a broken jev import, a missing
        `$HOME`, or a full disk cannot cost the dispatch it is merely observing.
        """
        try:
            if not self._config("jev_shadow_enabled", False):
                return
            packs = self._config("jev_shadow_packs", ["pick_agent"])
            if isinstance(packs, str):
                packs = [packs]
            packs = [str(pack) for pack in (packs or []) if str(pack).strip()]
            if not packs:
                return
            from jev.shadow import run_shadow  # noqa: PLC0415 - observation surface, never on the dispatch path

            thread = threading.Thread(
                target=run_shadow,
                kwargs={
                    "packs": packs,
                    "state": {"user_message": goal},
                    "caller_decision": caller_decision,
                    "dispatch_id": dispatch_id,
                    "source": source,
                    "path": self._config("jev_shadow_path", "~/.omo/jev-shadow.jsonl"),
                    "base_url": self._config("jev_base_url", "https://api.typesafe.ai"),
                    "model": self._config("jev_model", "jev-latest"),
                    "timeout_s": float(self._config("jev_timeout_s", 10)),
                    "api_key_env": self._config("jev_api_key_env", "TYPESAFE_AI_API_KEY"),
                    "thresholds": self._config("jev_thresholds", None),
                },
                daemon=True,
            )
            thread.start()
        except Exception:
            return

    # ── live status ───────────────────────────────────────────────────
    def set_status_notifier(self, notifier: Any) -> None:
        """Attach the live status notifier; every progress emit drives it."""
        self._status = notifier
        # A run already in this process still owns the message the tracker must
        # edit rather than duplicate.
        self._adopt_status_messages(self.runs)
        # And a run the start-of-process reconcile settled before this notifier
        # existed still owes its repaint and its unpin: the sweep is deferred
        # until there is something to deliver it to.
        self._settle_inherited_status(self._inherited_settled)
        self._settle_inherited_pins(self._inherited_stale_pins)
        # `register()` calls this synchronously before it returns, so the
        # self-patch backlog `_restore()` queued must drain off this thread,
        # not on it -- that inline call is exactly what used to block
        # registration (see `_spawn_deferred_self_patch_dispatch`'s docstring).
        self._spawn_deferred_self_patch_dispatch()

    def _adopt_status_messages(self, runs: dict[str, Run]) -> None:
        """Teach the live tracker the persisted message ids of these runs.

        Registration alone cannot do this: `engine.runs` is empty when a plugin
        is registered, because the record is loaded lazily by `_restore()`. So
        every place that puts runs into `self.runs` — the restore, the periodic
        reconcile, an attach after the fact — adopts their ids here. A tracker
        that does not know the id of a message has nothing to edit, and the
        pre-restart struct would stay frozen on screen for good.
        """
        notifier = self._status
        if notifier is None:
            return
        for run_id, run in runs.items():
            message_id = getattr(run, "status_message_id", None)
            if not message_id:
                continue
            try:
                notifier.adopt(run_id, message_id)
            except Exception:  # noqa: BLE001 - status is a courtesy, never a gate
                logger.debug("OMO status id adopt failed for %s", run_id, exc_info=True)

    # ── live transcript ───────────────────────────────────────────────
    def _open_transcript(self, run: Run, *, title: str | None = None) -> None:
        """Build `run`'s live transcript writer once; cache even a failed build.

        ``live_transcript.for_run`` returning ``None`` (an unusable live dir)
        is itself cached under ``run.run_id`` so every later write site can
        check membership rather than re-attempting construction on every
        event. ``run.transcript_path`` is left unset in that case — the
        field's own contract (see ``orchestrator.models.Run.transcript_path``)
        is that ``None`` there means no transcript for this run.
        """
        if run.run_id in self._transcripts:
            return
        try:
            writer = live_transcript.for_run(run.run_id, title=title, goal=run.goal)
        except Exception:  # noqa: BLE001 - a transcript must never block a dispatch
            writer = None
        self._transcripts[run.run_id] = writer
        if writer is not None:
            run.transcript_path = str(writer.path)

    def _write_transcript(
        self, run_id: str, *, agent: str = "", task_id: str | None = None, kind: str = "status", text: str = ""
    ) -> None:
        """Append one line to `run_id`'s transcript and tee it to the host dock.

        The single call site every seam below goes through. ``LiveTranscript.write``
        itself never raises (see its own docstring), so there is nothing to guard
        here beyond the membership check that makes a missing writer inert. The
        host tee rides the same call for the same reason: two feeds written from
        one seam cannot diverge, and a run with no private transcript can still
        have a live dock row.
        """
        writer = self._transcripts.get(run_id)
        if writer is not None:
            writer.write({"agent": agent, "task_id": task_id, "kind": kind, "text": text})
        self._tee_host(run_id, agent=agent, task_id=task_id, kind=kind, text=text)

    def _tee_host(self, run_id: str, *, agent: str, task_id: str | None, kind: str, text: str) -> None:
        """Forward one transcript line to the dock row of the worker it belongs to.

        ``host_bridge.emit`` and ``update_fields`` are already best-effort and the
        host writer redacts through its own choke point, so no second redaction
        path exists here. A tool line also bumps the row's tool count, which is
        what the dock shows instead of the whole tool text.
        """
        if not text:
            return
        worker = self._host_worker(run_id, agent=agent, task_id=task_id)
        if worker is None or worker.host_writer is None:
            return
        host_bridge.emit(worker.host_writer, kind, text)
        if kind != "tool":
            return
        worker.host_tool_count += 1
        host_bridge.update_fields(
            worker.host_subagent_id, status=worker.status, tool_count=worker.host_tool_count, last_tool=text
        )

    def _host_worker(self, run_id: str, *, agent: str, task_id: str | None) -> Worker | None:
        """The bridged worker a transcript line belongs to, or None.

        A line names its run, agent and task id but not its worker, so the match
        goes most specific first: exact task id, then agent name. A run-level
        line names neither, and belongs to no row: its run status already lives
        on every row of the run, and picking an arbitrary worker would put it on
        the wrong one.
        """
        run = self.runs.get(run_id)
        if run is None:
            return None
        bridged = [worker for worker in run.workers if worker.host_writer is not None]
        if task_id:
            for worker in bridged:
                if worker.task_id == task_id:
                    return worker
        if agent:
            for worker in bridged:
                if worker.agent_name == agent:
                    return worker
        return None

    def _emit_transcript_status(self, payload: dict[str, Any]) -> None:
        """Mirror a status-tracker emit onto its run's transcript, e.g. ``t2 -> RUNNING``.

        Driven from ``_progress`` — the engine's one existing seam for every
        status transition — so no new call sites are needed at each of the
        many places that already call it. Silently does nothing for an event
        payload that names no run or no status (e.g. ``jev_route``).
        """
        run_id = payload.get("run_id")
        status = payload.get("status")
        if not run_id or not status:
            return
        label = payload.get("task_id") or payload.get("agent") or ""
        text = f"{label} -> {str(status).upper()}".strip()
        # Per worker, not per run: a graph's workers change status independently.
        cache_key = f"{run_id}:{label}"
        if self._last_status.get(cache_key) == text:
            return
        self._last_status[cache_key] = text
        self._write_transcript(
            str(run_id),
            agent=str(payload.get("agent") or ""),
            task_id=payload.get("task_id") or None,
            kind="status",
            text=text,
        )

    def _emit_activity_transcript(self, worker: Worker, profiles: Any) -> None:
        """Write the worker's live tool call, e.g. ``read_file x.py``, when it changes.

        Reuses the same session read the watchdog's ``_activity_at`` already
        performs each slice; ``_last_activity`` keeps this a one-line write per
        change rather than once per slice.
        """
        if self._transcripts.get(worker.run_id) is None:
            return
        try:
            from orchestrator import worker_activity  # noqa: PLC0415 - optional

            pair = worker_activity.read_activity(worker.agent_name, worker.activity_session or "", profiles)
        except Exception:
            return
        if pair is None:
            return
        cache_key = f"{worker.run_id}:{worker.task_id or worker.agent_name}"
        if self._last_activity.get(cache_key) == pair:
            return
        self._last_activity[cache_key] = pair
        tool, target = pair
        self._write_transcript(
            worker.run_id,
            agent=worker.agent_name,
            task_id=worker.task_id or None,
            kind="tool",
            text=f"{tool} {target}".strip(),
        )

    def _emit_completion_transcript(self, run: Run, worker: Worker) -> None:
        """Write a finished worker's outcome: ``result`` on success, ``error`` otherwise.

        Called once from ``_outcome`` — the single funnel every terminal
        worker transition already passes through — rather than at each of the
        several return sites that reach a terminal state.
        """
        if worker.status == SUCCEEDED:
            text = str(_result_field(worker.result, "summary") or "").strip() or "succeeded"
            kind = "result"
        else:
            text = worker.error or str(worker.status)
            kind = "error"
        self._write_transcript(
            run.run_id, agent=worker.agent_name, task_id=worker.task_id or None, kind=kind, text=text
        )

    def _worker_event(self, run: Run, worker: Worker) -> dict[str, Any]:
        """The payload every worker progress event carries.

        Beyond the ids, this is where the live message learns everything it shows
        for a worker: the roster display (name · role), the serving model, the
        worker's error (so a stopped row names its reason), the chain hop it fell
        back to, and the child session its live tool call can be read from.
        """
        return {
            "run_id": run.run_id,
            "goal": run.goal,
            "agent": worker.agent_name,
            "task_id": worker.task_id,
            "task": worker.task,
            "title": worker.title,
            "run_ref": worker.task_id or run.run_id,
            "status": worker.status,
            "display": self._display(worker.agent_name),
            "model": worker.model or "",
            "error": worker.error or "",
            "hop": self._hop_note(worker),
            "activity_session": worker.activity_session or "",
        }

    @staticmethod
    def _display(agent_name: str) -> str:
        """The roster line for an agent (``hephaestus · Deep Agent``)."""
        spec = AGENTS.get(agent_name)
        return spec.display if spec is not None else str(agent_name or "")

    @staticmethod
    def _hop_note(worker: Worker) -> str:
        """The whole chain walk, in order, as ``model (reason) -> model (reason)...``.

        Empty when the primary served the work outright. See
        ``orchestrator.chains.render_hop_trail`` for the exact format.
        """
        return render_hop_trail(worker.hop_history)

    def _attempt_baseline(self, worker: Worker) -> float:
        """When this launch attempt began; each resumed/new attempt has its own."""
        for name in ("attempt_started_at", "started_at"):
            stamp = _finite_epoch(getattr(worker, name, None))
            if stamp is not None and stamp > 0:
                return stamp
        return time.time()

    def _capture_activity_session(self, worker: Worker) -> None:
        """Pin the child session the watchdog and the status line read.

        The launch handle names no child session (see ``orchestrator.worker_activity``),
        so the profile's newest session at launch is adopted. Done once per launch
        attempt, and never fatal: no session just means the canned phrase stands and
        the watchdog has no liveness signal to judge by. A resumed attempt clears the
        old pin in ``_run_sync`` and adopts a session started at or after its own
        launch, so stale messages from the previous child cannot be read as silence.
        """
        if worker.activity_session:
            return
        try:
            from orchestrator import worker_activity  # noqa: PLC0415 - optional

            worker.activity_session = (
                worker_activity.session_at_launch(
                    worker.agent_name,
                    self._config("activity_profiles_dir", None),
                    since=self._attempt_baseline(worker),
                    profile=self._activity_profile(),
                )
                or ""
            )
        except Exception:
            worker.activity_session = ""

    def _attach_host_bridge(self, run: Run, worker: Worker, handle: Any) -> None:
        """Register this worker in the host's live Subagents dock, once, best-effort.

        Runs right after the launch handle comes back (see ``orchestrator.host_bridge``).
        A handle whose host names no ``subagent_id`` (older host, a lifecycle shim with
        no dock concept) degrades silently: the worker still runs, it just gets no row.
        A later hop/retry on the same worker calls this again but ``host_bridge_attempted``
        makes every call after the first a no-op -- one row per worker, not per launch.
        """
        if worker.host_bridge_attempted:
            return
        worker.host_bridge_attempted = True
        subagent_id = str(getattr(handle, "subagent_id", "") or "")
        if not subagent_id:
            return
        # Short label only: the full task is already the dock row goal, and the writer
        # repeats its goal twice in the header and the kickoff line.
        label = worker.title or worker.task.strip().splitlines()[0][:60]
        writer = host_bridge.open_writer(goal=label, model=worker.model)
        shim = host_bridge.register_row(
            subagent_id=subagent_id,
            parent_session_id=getattr(handle, "parent_session_id", None),
            goal=worker.task,
            model=worker.model,
            owner_session_id=run.session_id,
            live_transcript_path=str(writer.path) if writer is not None else None,
        )
        worker.host_writer = writer
        worker.host_shim = shim
        worker.host_subagent_id = subagent_id

    def _settle_host_bridge(self, worker: Worker, status: str) -> None:
        """Retire a worker's host-dock row at its terminal status; idempotent, never fatal.

        Guarded by ``host_subagent_id``: a worker never attached (no handle subagent id, or
        the host unavailable) or already settled reads empty here and is a no-op, so a
        finished worker never leaves a ghost row and a second settle call cannot
        double-unregister.
        """
        if not worker.host_subagent_id:
            return
        subagent_id, shim = worker.host_subagent_id, worker.host_shim
        worker.host_subagent_id = ""
        worker.host_shim = None
        try:
            host_bridge.update_status(subagent_id, status)
        finally:
            host_bridge.unregister_row(subagent_id, shim)

    def _settle_host_rows(self, run: Run) -> None:
        """Retire the dock row of every worker in `run` that has settled.

        Called from the settle seams (``_wake_when_settled``, ``_outcome``,
        ``shutdown``) instead of at each terminal return site, so the row can
        never outlive the worker that owns it. A worker still running keeps its
        row; ``_settle_host_bridge`` is idempotent, so the overlapping seams
        cannot double-unregister.
        """
        for worker in run.workers:
            if worker.status in UNFINISHED:
                continue
            self._settle_host_bridge(worker, worker.status)

    def _progress(self, event: str, payload: dict[str, Any]) -> None:
        """Announce one real transition.

        The bare event goes onto the host bus (the host namespaces it), and the
        locally attached notifier is driven directly so the live message follows
        the same thread that changed the state — no reordering across hops.
        Both halves are best-effort: progress must never fail the work.
        """
        emit = getattr(self._ctx, "emit", None)
        if callable(emit):
            try:
                emit(event, dict(payload))
            except Exception:
                pass
        notifier = self._status
        if notifier is not None:
            try:
                notifier.handle(event, payload)
            except Exception:
                pass
        self._emit_transcript_status(payload)

    def run_route(self, run_id: str) -> dict[str, Any] | None:
        """Where to deliver a run's status message, or None when unknown."""
        run = self.runs.get(run_id)
        if run is None or not run.chat_id:
            return None
        return {"platform": run.platform or "", "chat_id": run.chat_id, "thread_id": run.thread_id or ""}

    def note_status_message(self, run_id: str, message_id: str | None) -> None:
        """Record the run's live status message id (or clear one that is gone)."""
        run = self.runs.get(run_id)
        if run is None:
            return
        run.status_message_id = message_id
        self._persist()

    def note_status_pin(self, run_id: str, pinned_id: str | None) -> None:
        """Record the run's pinned status message id (or clear it)."""
        run = self.runs.get(run_id)
        if run is None:
            return
        run.status_pinned_id = str(pinned_id) if pinned_id else None
        self._persist()

    def clear_status_pin(self, run_id: str, pinned_id: str | None) -> None:
        """Forget a run's pin only when the record still names that exact message.

        A move pins the fresh struct and releases the previous one; without this
        guard the release would clear the fresh pin by accident.
        """
        run = self.runs.get(run_id)
        if run is None or not pinned_id or run.status_pinned_id != str(pinned_id):
            return
        run.status_pinned_id = None
        self._persist()

    def oldest_status_pin(self, exclude_run_id: str | None = None) -> tuple[str, str] | None:
        """The oldest pin this registry owns, for the pin-cap eviction.

        Only runs that recorded a pin are considered, and the current run is
        excluded, so the eviction never touches a pin we do not own.
        """
        candidates = [run for run in self.runs.values() if run.status_pinned_id and run.run_id != exclude_run_id]
        if not candidates:
            return None
        oldest = min(candidates, key=lambda run: run.created_at)
        return oldest.run_id, str(oldest.status_pinned_id)

    def _request(
        self, *, goal: str, context: str | None, spec: Any, model: str | None, toolsets: tuple[str, ...] | None
    ) -> Any:
        composed = compose_context(spec.name, context)
        if self._request_factory is not None:
            return self._request_factory(goal=goal, context=composed, spec=spec, model=model, toolsets=toolsets)
        from agent.subagent_lifecycle import SubagentLaunchRequest  # noqa: PLC0415

        return SubagentLaunchRequest(
            goal=goal,
            context=composed,
            role="orchestrator" if spec.orchestrator else "leaf",
            model=self._normalize_model(model),
            allowed_toolsets=toolsets or None,
            metadata={"omo_agent": spec.name, "omo_role": spec.role},
        )

    def _run_sync(self, run: Run, worker: Worker, request: Any) -> dict[str, Any]:
        service = self._service()
        state = self.chains.state_for(worker.agent_name, worker.chain)
        last_error = ""
        last_reason = ""
        stall_retried = False
        dead_hops: list[str] = []
        if state.refused_probes:
            # Every rung was benched and none answered the one re-probe pass: the
            # bench still tells the truth, so refuse here instead of paying for
            # hops the probes just called dead. No stage failure is recorded —
            # provider unusable never counts against the stage's budget.
            worker.status = FAILED
            worker.error = refusal_message(state.refused_probes)
            worker.hop_history = [{"model": state.refused_probes[-1].model, "reason": HOP_REASON_PROVIDER_UNUSABLE}]
            worker.crash_reason = crash_reason_for(worker.error)
            worker.finished_at = time.time()
            self._progress("worker_failed", self._worker_event(run, worker))
            return self._outcome(run, worker)
        if self._attempts_exhausted(worker):
            # This stage has already been paid for `max_attempts_per_agent` times and
            # failed every time: another walk would start at the primary and, on a
            # provider-wide failure, end at the premium hop again.
            worker.status = FAILED
            worker.error = self._attempts_exhausted_error(worker)
            worker.crash_reason = crash_reason_for(worker.error)
            worker.finished_at = time.time()
            self._progress("worker_failed", self._worker_event(run, worker))
            return self._outcome(run, worker)
        while True:
            worker.model = request.model
            error = ""
            # Admission control (SL-9): the slot is held from launch until the
            # child's result is in hand, so a burst queues here instead of at the
            # provider. The model is pinned before `request` can be rewritten by a
            # stall resume, so the release always matches the acquisition.
            admitted = request.model or ""

            def on_queued(position: int, _run: Run = run, _worker: Worker = worker) -> None:
                # Still waiting for a slot: never report RUNNING before admission,
                # because that is what booked a dispatch slot for work nobody was
                # doing (#59).
                if _worker.cancel_requested or _worker.status == CANCELLED:
                    return
                _worker.status = QUEUED
                payload = self._worker_event(_run, _worker)
                payload["queue_position"] = position
                self._progress("worker_queued", payload)

            if worker.cancel_requested or worker.status == CANCELLED:
                # Cancelled between dispatch and admission: take no slot at all.
                worker.status = CANCELLED
                worker.error = worker.error or "cancelled before start"
                worker.crash_reason = crash_reason_for(worker.error)
                worker.finished_at = worker.finished_at or time.time()
                self._progress("worker_cancelled", self._worker_event(run, worker))
                return self._outcome(run, worker)

            entered = self._admission_gate().enter(
                admitted,
                on_queued=on_queued,
                cancelled=lambda _worker=worker: _worker.cancel_requested or _worker.status == CANCELLED,
            )
            if not entered:
                # Cancelled while queued: enter() abandoned the ticket without
                # taking a slot, so there is nothing to leave.
                worker.status = CANCELLED
                worker.error = worker.error or "cancelled while queued"
                worker.crash_reason = crash_reason_for(worker.error)
                worker.finished_at = worker.finished_at or time.time()
                self._progress("worker_cancelled", self._worker_event(run, worker))
                return self._outcome(run, worker)
            if worker.cancel_requested or worker.status == CANCELLED:
                self._admission_gate().leave(admitted)
                worker.status = CANCELLED
                worker.error = worker.error or "cancelled"
                worker.crash_reason = crash_reason_for(worker.error)
                worker.finished_at = time.time()
                self._progress("worker_cancelled", self._worker_event(run, worker))
                return self._outcome(run, worker)
            worker.status = RUNNING
            self._progress("worker_running", self._worker_event(run, worker))
            try:
                # Fresh attempt baseline: a resume/new launch must ignore old
                # sessions, old activity and give-up rows from earlier attempts.
                worker.attempt_started_at = time.time()
                worker.activity_session = ""
                worker.last_activity_at = 0.0
                handle = service.launch(request)
                worker.handle = handle
                self._capture_activity_session(worker)
                self._attach_host_bridge(run, worker, handle)
                self._write_transcript(
                    run.run_id,
                    agent=worker.agent_name,
                    task_id=worker.task_id or None,
                    kind="launch",
                    text=f"{worker.agent_name} \u00b7 {worker.model or ''}".strip(" \u00b7"),
                )
                if worker.cancel_requested:
                    try:
                        service.cancel(handle, reason="cancelled before start")
                    except Exception:
                        pass
                    worker.status = CANCELLED
                    worker.error = worker.error or "cancelled before start"
                    worker.crash_reason = crash_reason_for(worker.error)
                    worker.finished_at = time.time()
                    self._progress("worker_cancelled", self._worker_event(run, worker))
                    return self._outcome(run, worker)
                result, stopped = self._await_worker(run, worker, service, handle)
                if stopped:
                    # Stop the child before failing the hop: a stalled worker keeps
                    # spending tokens on the provider side even when nobody reads it.
                    self._cancel_child(service, handle, stopped)
                    raise WatchdogStop(stopped, timed_out=worker_timed_out(stopped))
                worker.result = result
                if not self._result_failed(result):
                    silent_error = self._no_output_failure(worker)
                    if silent_error:
                        # A clean close that reported nothing is not evidence of
                        # work: two observed runs returned SUCCEEDED with an empty
                        # summary while nothing had been built, and the dependent
                        # tasks then reported on results that did not exist. The
                        # chain is untouched — this says nothing about the model.
                        worker.status = FAILED
                        worker.error = silent_error
                        worker.crash_reason = crash_reason_for(worker.error)
                        worker.finished_at = time.time()
                        self._progress("worker_failed", self._worker_event(run, worker))
                        return self._outcome(run, worker)
                    artifact_error = self._artifact_failure(worker)
                    if artifact_error:
                        # The child closed cleanly but produced nothing the brief
                        # asked for. Not a stage failure — the chain says nothing
                        # about whether a model can do the work — so the hop budget
                        # is untouched and the outcome is simply FAILED.
                        worker.status = FAILED
                        worker.error = artifact_error
                        worker.crash_reason = crash_reason_for(worker.error)
                        worker.finished_at = time.time()
                        self._progress("worker_failed", self._worker_event(run, worker))
                        return self._outcome(run, worker)
                    worker.status = SUCCEEDED
                    state.record_success(worker.model or "")
                    worker.hop_history = state.trace()
                    worker.finished_at = time.time()
                    self._progress("worker_succeeded", self._worker_event(run, worker))
                    return self._outcome(run, worker)
                error = self._result_error(result)
            except WatchdogStop as exc:
                error = str(exc)
                timed_out = bool(getattr(exc, "timed_out", False)) or worker_timed_out(error)
                if not timed_out and not stall_retried and not worker.cancel_requested and not hop_dead(error):
                    # One resume on the same model before the hop fails: the brief says
                    # where the child stopped, so the retry does not start from zero.
                    # A hard timeout is not a stall and must not resume the same model;
                    # a hop that never streamed has no such place and is not resumed.
                    stall_retried = True
                    request = self._resume_request(request)
                    continue
            except Exception as exc:
                error = str(exc)
            finally:
                # Every path out of the call — success, failure, cancel, a stall
                # retry's `continue` — frees the slot, so a queued worker is never
                # left behind by a hop that ended early.
                self._admission_gate().leave(admitted)

            # A child that fails inside itself returns a result rather than raising,
            # so a provider error (402 credits, 429, 5xx) must walk the chain here
            # too — otherwise the fallback layer is inert for exactly the failures
            # it exists to handle.
            last_error = error
            if worker.cancel_requested:
                # The caller is gone: the answer has nowhere to land, so every further
                # hop spends tokens nobody can receive.
                break
            if client_disconnected(error):
                break
            reason = classify_failure_reason(status=status_from_message(error), message=error)
            last_reason = reason
            if hop_dead(error):
                # The rung accepted the request and never streamed: hold its layer
                # out of the next walk for a bounded window, then move on.
                dead_hops.append(request.model or "")
                bench_layer(layer_of(request.model or ""), time.time() + BOUNDED_BENCH_SECONDS)
            if not state.retryable(status=status_from_message(error), message=error):
                state.record_failure(request.model or "", reason=reason, message=error)
                break
            state.record_failure(request.model or "", reason=reason, message=error)
            next_model = state.next_model()
            if next_model is None:
                break
            request = self._advance_hop(request, state, next_model)

        if worker.cancel_requested or client_disconnected(last_error):
            # Cancelled work is not a stage failure: it says nothing about whether the
            # agent can do the work, so it must not consume the stage's attempt budget.
            # The row still names a reason rather than echoing the task text.
            worker.status = CANCELLED
            worker.error = last_error or "cancelled"
        else:
            worker.status = FAILED
            # Every hop that was tried hung, so the row says that once for the whole
            # walk rather than leaving the last rung's text to stand for all of them.
            if dead_hops and len(dead_hops) == len(state.hop_history):
                last_error = hop_timeout_message(dead_hops, self._hop_seconds())
            worker.error = last_error
            if last_reason != HOP_REASON_PROVIDER_UNUSABLE:
                # A walk that ends on a drained-quota hop (GitHub Copilot's 402
                # `quota_exceeded`, see orchestrator/health_probe.py REASON_QUOTA)
                # says nothing about whether this agent/model can do the work —
                # the seat is simply unusable until its quota window resets. It
                # must not consume the stage's `max_attempts_per_agent` budget,
                # or a transient quota drain would wrongly block every future
                # walk for this stage until a human intervenes.
                self._record_stage_failure(worker)
        worker.crash_reason = crash_reason_for(worker.error)
        # The walk is over: keep which hops were tried and why they were dropped,
        # whatever the terminal state (cancelled hops are history too). A hop
        # collapsed for sharing a layer rides here as `same_layer`, so a chain
        # shorter than the configured one still accounts for every entry.
        worker.hop_history = state.trace()
        worker.finished_at = time.time()
        # The chain-walk terminal states (cancel/fallback-exhausted) do not pass
        # through the early returns above, so name them here too or the live
        # message would stay stuck on 🔁 for the most common failure path.
        event = "worker_cancelled" if worker.status == CANCELLED else "worker_failed"
        self._progress(event, self._worker_event(run, worker))
        return self._outcome(run, worker)

    def _advance_hop(self, request: Any, state: Any, next_model: str) -> Any:
        """Build the request for the next chain element.

        Every hop but the last re-issues the same payload with the model swapped:
        the payload *is* the task, and a cheaper model deserves the same brief. The
        last element of the chain is the premium, quota-bounded route, so the hop
        onto it carries a bounded handoff instead (see `_handoff`).
        """
        if self._is_last_hop(state):
            return self._handoff(request, next_model)
        return self._with_model(request, next_model)

    @staticmethod
    def _is_last_hop(state: Any) -> bool:
        chain = tuple(getattr(state, "chain", ()) or ())
        return bool(chain) and int(getattr(state, "current_index", 0)) >= len(chain) - 1

    def _escalation_budget(self) -> int:
        try:
            return int(self._config("escalation_budget_chars", DEFAULT_ESCALATION_BUDGET_CHARS))
        except (TypeError, ValueError):
            return DEFAULT_ESCALATION_BUDGET_CHARS

    def _handoff(self, request: Any, next_model: str) -> Any:
        """The bounded payload a premium hop receives: a brief plus explicit artifacts.

        The budget bounds the *task payload* — the goal and the caller's task
        context. The worker contract and persona are constant per agent rather than
        accumulated payload, so they travel whole, still inside the host's own
        32,000-char launch-context cap.
        """
        import dataclasses  # noqa: PLC0415

        budget = self._escalation_budget()
        if budget <= 0:
            # Opt-out: hand the request over as it stands (the pre-bound behaviour).
            return self._with_model(request, next_model)
        brief = _clip(getattr(request, "goal", "") or "", _brief_allowance(budget))
        artifacts_budget = max(0, budget - len(brief))
        context = self._handoff_context(getattr(request, "context", None), artifacts_budget)
        metadata = dict(getattr(request, "metadata", None) or {})
        metadata["omo_handoff"] = "bounded_last_hop"
        metadata["omo_handoff_budget_chars"] = budget
        return dataclasses.replace(
            request,
            goal=brief,
            context=context,
            model=self._normalize_model(next_model),
            metadata=metadata,
        )

    @staticmethod
    def _handoff_context(composed: str | None, artifacts_budget: int) -> str | None:
        """Re-frame the launch context around a bounded copy of the task artifacts.

        `compose_context` frames the caller's task context in a `<task_context>`
        block; splitting there keeps the constant contract/persona head and bounds
        only the per-task payload. A context with no such frame carries no caller
        payload at all, so it is handed over untouched.
        """
        if not composed:
            return None
        head, marker, tail = composed.partition(_TASK_CONTEXT_OPEN)
        if not marker:
            return composed
        artifacts = tail[: -len(_TASK_CONTEXT_CLOSE)] if tail.endswith(_TASK_CONTEXT_CLOSE) else tail
        # The host rejects a launch whose context exceeds its own cap, so the constant
        # head decides how much room the artifacts have left.
        room = MAX_CONTEXT_CHARS - len(head) - len(_TASK_CONTEXT_OPEN) - len(_TASK_CONTEXT_CLOSE)
        bounded = _clip(artifacts, min(artifacts_budget, room))
        if not bounded:
            return head
        return f"{head}{_TASK_CONTEXT_OPEN}\n{bounded}{_TASK_CONTEXT_CLOSE}"

    def _max_attempts_per_agent(self) -> int:
        try:
            return int(self._config("max_attempts_per_agent", DEFAULT_MAX_ATTEMPTS_PER_AGENT))
        except (TypeError, ValueError):
            return DEFAULT_MAX_ATTEMPTS_PER_AGENT

    @staticmethod
    def _stage_key(worker: Worker) -> tuple[str, str]:
        return worker.agent_name, (worker.task or "").strip()

    @staticmethod
    def _retry_root_run_id(worker: Worker) -> str:
        """The run a worker's ticket belongs to for cross-run dedupe."""
        return (
            str(getattr(worker, "retry_root_run_id", "") or "").strip()
            or str(getattr(worker, "run_id", "") or "").strip()
        )

    def _attempts_exhausted(self, worker: Worker) -> bool:
        budget = self._max_attempts_per_agent()
        if budget <= 0:
            return False
        with self._stage_lock:
            return self._stage_failures.get(self._stage_key(worker), 0) >= budget

    def _attempts_exhausted_error(self, worker: Worker) -> str:
        with self._stage_lock:
            failures = self._stage_failures.get(self._stage_key(worker), 0)
        return (
            f"agent '{worker.agent_name}' has already failed this stage {failures} times "
            f"(max_attempts_per_agent={self._max_attempts_per_agent()}); refusing another attempt"
        )

    def _record_stage_failure(self, worker: Worker) -> None:
        key = self._stage_key(worker)
        with self._stage_lock:
            self._stage_failures[key] = self._stage_failures.get(key, 0) + 1

    def _normalize_model(self, model: str | None) -> str | None:
        # OMO/OpenCode chains are written `provider/model`; Hermes wants the bare
        # model and takes the provider from `delegation.provider`. Only the
        # `litellm/` prefix is stripped — aliases like `claude/sonnet-5` are real
        # model names and must survive intact.
        if model and model.startswith("litellm/"):
            return model[len("litellm/") :]
        return model

    def _resume_request(self, request: Any) -> Any:
        """Re-issue a stalled child's brief with a resume note instead of starting over."""
        import dataclasses  # noqa: PLC0415

        note = (
            "\n\nRESUME: your previous attempt was stopped for no activity. Check your worktree "
            "(git status, git rev-parse HEAD), keep work already done, do not restart. Your final "
            "summary must name the branch, the HEAD SHA and what changed."
        )
        return dataclasses.replace(request, goal=f"{request.goal}{note}")

    def _with_model(self, request: Any, model: str) -> Any:
        import dataclasses  # noqa: PLC0415

        return dataclasses.replace(request, model=self._normalize_model(model))

    def _result_failed(self, result: Any) -> bool:
        # A returned result is not automatically a success: the child's terminal
        # state can be FAILED (e.g. the provider rejected the model) while the
        # handle-side status still reads succeeded. Trust the child's own state.
        state = _result_field(result, "terminal_state")
        name = str(getattr(state, "name", state) or "").upper()
        if "FAILED" in name or "INTERRUPTED" in name or "CANCELLED" in name:
            # Work that was cut off or never started did not happen: the hop fails.
            return True
        summary = str(_result_field(result, "summary") or "")
        # A turn the harness could not serve closes as *succeeded* with the failure
        # only in its summary ("No reply: every provider in the fallback chain kept
        # failing over"). Read as a success it ends the walk where the outage is and
        # leaves the chain inert, so the hop must advance to its next model instead.
        if provider_exhausted(summary):
            return True
        return turn_not_started(summary)

    def _no_output_failure(self, worker: Worker) -> str:
        """The reason a clean-but-empty result is not a success, or "" when it reported.

        The graph hands a dependency's summary to the tasks below it, so an empty
        summary is not a cosmetic gap: the dependent task has nothing to reconcile
        and either invents a report or returns nothing itself. Structured payloads
        count as output — a worker may answer in data instead of prose.
        """
        if not bool(self._config("require_worker_summary", True)):
            return ""
        result = worker.result
        if str(_result_field(result, "summary") or "").strip():
            return ""
        if _result_field(result, "structured_payload"):
            return ""
        return "worker returned no summary and no structured payload; nothing to report or verify"

    def _artifact_failure(self, worker: Worker) -> str:
        """The brief's unmet deliverables, or "" when satisfied."""
        return artifact_failure(
            worker.task,
            enabled=bool(self._config("require_declared_artifacts", True)),
        )

    def _result_error(self, result: Any) -> str:
        return str(getattr(result, "error_message", "") or getattr(result, "summary", "") or "subagent failed")

    def _await_worker(self, run: Run, worker: Worker, service: Any, handle: Any) -> tuple[Any, str]:
        """Wait for one launched child in slices, not one long block.

        ``service.wait`` was called once for the whole ``worker_timeout_seconds``,
        so a child that stopped working held its slot — and the run — until the
        hard timeout fired half an hour later. Waiting in slices lets the run see
        the child's own message store go quiet and stop it while the caller still
        has budget to re-dispatch.

        A stall is only declared on evidence: the pinned session's newest message
        must have been readable and must have stopped advancing. No signal (no
        session, an unreadable store, a host that keeps no transcript) means no
        judgement, and the hard timeout stays the only bound. The per-hop deadline
        follows the same rule: silence counts only once a store has opened.

        Returns ``(result, "")`` when the child finished, or ``(None, reason)``
        when it was stopped — the caller cancels and fails the hop.
        """
        total = self._timeout_seconds()
        stall = self._stall_seconds()
        hop = self._hop_seconds()
        abandoned = self._abandoned_model_call_seconds()
        slice_seconds = self._slice_seconds()
        started = self._attempt_baseline(worker)
        deadline = started + total
        # The child cannot be idle for longer than it has existed.
        last_activity = started
        last_beat = started
        saw_activity = False  # a stall is only real once evidence has been seen at all
        store_readable = None  # unknown until the hop deadline needs a verdict
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                return None, f"worker hit the {int(total)}s timeout"
            service.wait(handle, timeout_seconds=min(slice_seconds, remaining))
            result = service.result(handle)
            if _result_ready(result):
                return result, ""
            activity = _finite_epoch(self._activity_at(worker))
            if activity is not None:
                saw_activity = True
                last_activity = max(last_activity, activity)
                worker.last_activity_at = activity
                self._emit_activity_transcript(worker, self._config("activity_profiles_dir", None))
            idle = max(0.0, time.time() - last_activity)
            abandoned_at = _finite_epoch(self._model_wait_abandoned_at(worker))
            # A give-up row from an earlier attempt (including the attempt that
            # was just stalled and resumed) says nothing about this child.
            if abandoned_at is not None and abandoned_at >= started and abandoned > 0:
                idle_since_abandon = max(0.0, time.time() - abandoned_at)
                if idle_since_abandon >= abandoned:
                    # The harness's own give-up row is proof the provider already
                    # hung once; waiting out the full worker_stall_seconds on top
                    # of that only adds dead time and blames "no activity" for a
                    # cause that already has a name.
                    model = worker.model or "the model"
                    return None, f"provider hang: no model response since {int(idle_since_abandon)}s on {model}"
            if not saw_activity and hop > 0 and time.time() - started >= hop:
                if store_readable is None:
                    store_readable = self._activity_store_readable(worker)
                if store_readable:
                    # A readable store that showed nothing is real evidence of a hang.
                    elapsed = time.time() - started
                    model = worker.model or "the model"
                    return None, f"hop made no progress in {elapsed:.1f}s on {model} (hop_timeout_seconds={hop:g})"
            if saw_activity and stall > 0 and idle >= stall:
                return None, (f"watchdog stopped it: no activity for {int(idle)}s (worker_stall_seconds={int(stall)})")
            now = time.time()
            if now - last_beat >= _HEARTBEAT_INTERVAL_SECONDS:
                last_beat = now
                self._beat(run, worker, now - started, idle)

    def _cancel_child(self, service: Any, handle: Any, reason: str) -> None:
        """Stop a child the watchdog gave up on. Best effort: the failure stands either way."""
        try:
            service.cancel(handle, reason=reason)
        except Exception:
            pass

    def _model_wait_abandoned_at(self, worker: Worker) -> Any:
        """When the pinned session's newest row is the harness's own give-up text, else None.

        Read-only and best-effort like `_activity_at`: no session, no store, or any
        read error all answer None so the caller falls back to the normal stall path.
        """
        if not worker.activity_session:
            return None
        try:
            from orchestrator import worker_activity  # noqa: PLC0415 - optional

            profiles = self._config("activity_profiles_dir", None)
            profile = self._activity_profile()
            return worker_activity.model_wait_abandoned(worker.agent_name, worker.activity_session, profiles, profile)
        except Exception:
            return None

    def _activity_at(self, worker: Worker) -> float | None:
        """The epoch second this child last showed life, or None if unknown.

        A tool call still awaiting its result writes nothing until it returns, so
        it counts as alive for TOOL_CALL_OPEN_TTL_SECONDS from when it was issued.
        Open longer than that, it is silence and the watchdog may stop it.

        A child that is mid-answer writes nothing either: one long generation lands
        as a single row, so a slow model looks exactly like a hung one. While the
        newest message leaves a reply owed, the child counts as alive now — the hard
        timeout remains the bound.
        """
        # The child's session row may not exist yet at launch; retry the binding each slice.
        self._capture_activity_session(worker)
        if not worker.activity_session:
            return None
        try:
            from orchestrator import worker_activity  # noqa: PLC0415 - optional

            profiles = self._config("activity_profiles_dir", None)
            profile = self._activity_profile()
            last = worker_activity.last_message_at(worker.agent_name, worker.activity_session, profiles, profile)
            opened = worker_activity.open_tool_call_at(worker.agent_name, worker.activity_session, profiles, profile)
            if opened is not None:
                alive_until = opened + float(
                    self._config("tool_call_open_ttl_seconds", worker_activity.TOOL_CALL_OPEN_TTL_SECONDS)
                )
                last = alive_until if last is None else max(last, alive_until)
            if worker_activity.reply_pending(worker.agent_name, worker.activity_session, profiles, profile):
                now = time.time()
                last = now if last is None else max(last, now)
            return last
        except Exception:
            return None

    def _activity_profile(self) -> str | None:
        """The profile this run's workers write under, when one is recorded."""
        value = str(self._config("activity_profile", "") or "").strip()
        return value or None

    def _activity_store_readable(self, worker: Worker) -> bool:
        """Whether this worker's own session was pinned and can be read.

        False is *unknown*, not silence: a run whose launch never bound a child
        session has no way to tell a working child from a wedged one, so nothing
        observed here may fail the hop (the hard timeout still bounds it).
        """
        if not worker.activity_session:
            return False
        try:
            from orchestrator import worker_activity  # noqa: PLC0415 - optional

            profiles = self._config("activity_profiles_dir", None)
            profile = self._activity_profile()
            if worker_activity.session_store(worker.agent_name, worker.activity_session, profiles, profile) is not None:
                return True
            tried = ", ".join(
                str(path) for path in worker_activity.store_candidates(worker.agent_name, profiles, profile)
            )
            logger.debug(
                "hop progress unknown for agent %s: pinned session %s is in none of %s",
                worker.agent_name,
                worker.activity_session,
                tried,
            )
            return False
        except Exception:
            return False

    def _beat(self, run: Run, worker: Worker, elapsed: float, idle: float) -> None:
        """Announce a child that is still running, so a stall is visible while it happens."""
        payload = self._worker_event(run, worker)
        payload["elapsed_seconds"] = round(elapsed)
        payload["idle_seconds"] = round(idle)
        self._progress("worker_heartbeat", payload)

    def _timeout_seconds(self) -> float:
        return float(self._config("worker_timeout_seconds", 1800))

    def _stall_seconds(self) -> float:
        """How long a child may go without writing a message before it is stopped.

        Fifteen minutes, not six: a deep-agent worker legitimately goes quiet for
        several minutes at a time mid-reasoning hop — no tool call, no message —
        before it writes again, and six minutes was firing on live workers doing
        exactly that, not on hung ones. Fifteen minutes still sits comfortably
        under the thirty-minute hard timeout, which remains the only bound on a
        child that truly never comes back.
        """
        return float(self._config("worker_stall_seconds", 900))

    def _hop_seconds(self) -> float:
        """How long a hop may run with nothing readable back before it counts as dead.

        Time to first signal, not a budget for the whole run: a rung that accepts
        the request and streams nothing is dead on that alias (a direct probe of
        the same model answered in ~3s), and the walk must reach its next hop
        rather than sit until `worker_timeout_seconds`. Default 120s.
        """
        return float(self._config("hop_timeout_seconds", 120))

    def _abandoned_model_call_seconds(self) -> float:
        """How long the harness's own give-up row may sit before it fails the hop outright.

        Shorter than `worker_stall_seconds` on purpose: a row matching
        ``worker_activity.model_wait_abandoned`` already proves the provider hung once
        (the harness itself gave up waiting on it) -- there is no new evidence to wait
        for, so sitting idle for the full 900s stall bound only adds dead time and
        blames "no activity" for a cause that already has a name. Default 120s.
        """
        return float(self._config("abandoned_model_call_seconds", 120))

    def _slice_seconds(self) -> float:
        """How often the watchdog looks at a running child."""
        return float(self._config("worker_activity_slice_seconds", 20))

    def _record_outcome(self, worker: Worker, *, delivered: bool) -> None:
        """Close the shadow pair for a finished worker with what it actually produced.

        Only a verdict on the work is recorded — SUCCEEDED or FAILED. A cancel or an
        interrupted run says something about the caller or the gateway, not about
        whether the routing source was right, and counting those would score a source
        for someone else's behaviour. Best-effort: never raises, like every other
        shadow write, so a bad path cannot cost the outcome it is describing.
        """
        dispatch_id = self._dispatch_ids.pop(worker.run_id, "")
        if not dispatch_id or worker.status not in (SUCCEEDED, FAILED):
            return
        try:
            if not self._config("jev_shadow_enabled", False):
                return
            from jev.shadow import ShadowLogger  # noqa: PLC0415 - observation only

            ShadowLogger(self._config("jev_shadow_path", "~/.omo/jev-shadow.jsonl")).outcome(
                dispatch_id=dispatch_id,
                delivered=delivered,
                status=worker.status,
                agent=worker.agent_name,
            )
        except Exception:
            return

    def _provider_exhausted(self, worker: Worker) -> bool:
        """Whether the providers refused this turn, rather than it being a defect.

        Uses the same classification `_result_failed` already trusts, and checks
        the same places the outage can hide: `error`, the stored crash reason, and
        the child's summary (the harness closes an unserved turn as SUCCEEDED with
        the outage only in its summary, so the status alone proves nothing).
        """
        crash = worker.crash_reason if isinstance(worker.crash_reason, dict) else {}
        summary = _result_field(worker.result, "summary")
        texts = (worker.error or "", crash.get("reason") or "", summary or "")
        return any(provider_exhausted(text) for text in texts if text)

    def _claim_diagnostic_slot(self, worker: Worker) -> bool:
        """Take this session's one automatic diagnostic, or report it is taken.

        The origin guard stops a diagnostic's own follow-up; this is the second
        lock behind it, per session rather than per run, so a broken session
        cannot breed a chain of diagnostics from different parents either.
        """
        run = self.runs.get(worker.run_id)
        key = (getattr(run, "session_id", "") or "") if run is not None else ""
        with self._self_patch_lock:
            if key in self._self_patch_sessions:
                return False
            self._self_patch_sessions.add(key)
            return True

    def _maybe_dispatch_self_patch(self, worker: Worker) -> bool:
        """Auto-dispatch a diagnostic follow-up for a FAILED/INTERRUPTED worker.

        Returns True only when a follow-up dispatch was actually issued, so a
        caller counting dispatches never counts a skipped or failed candidate.

        Recursion guard first, unconditionally: a worker that is itself a
        self-patch follow-up (tagged ``origin=SELF_PATCH_ORIGIN`` at dispatch
        time, see ``dispatch()``) never gets a second one built for it, no
        matter what its own crash_reason says. Everything else -- the feature
        flag, the terminal-state/crash_reason gate -- is secondary to that.

        A turn the providers could not serve is not a plugin defect and does not
        get a diagnostic either. The follow-up inherits the same dead tier, fails
        the same way, and spawns another diagnostic: live, `omo_b4f997d8` ended
        `omo_3366dbaf` and `omo_91350ad1` ended `omo_ecb46c00`, every one of them
        a "Diagnostic follow-up" that FAILED with the same no-reply text. That is
        routing news, not evidence worth investigating, and it burned the whole
        tier twice over.

        ``build_self_patch_task`` already returns ``None`` for WITHHELD (or any
        non-FAILED/INTERRUPTED state); this only adds the dispatch side effect
        on top of a non-``None`` spec. Best-effort like the shadow-logging path
        beside it: a failure here must never turn into a failure of the run
        that just finished.
        """
        if worker.origin == SELF_PATCH_ORIGIN:
            return False
        if not bool(self._config("self_patch_enabled", True)):
            return False
        if self._provider_exhausted(worker):
            return False
        try:
            task = build_self_patch_task(
                run_id=worker.run_id,
                terminal_state=worker.status,
                title=worker.title or worker.task,
                crash_reason=worker.crash_reason,
            )
            if task is None:
                return False
            if not self._claim_diagnostic_slot(worker):
                return False
            self.dispatch(
                goal=task["goal"],
                category="deep",
                context=task.get("context"),
                background=True,
                title=task.get("title"),
                origin=SELF_PATCH_ORIGIN,
            )
            return True
        except Exception:
            return False

    def _spawn_deferred_self_patch_dispatch(self) -> None:
        """Drain the self-patch backlog `_restore()` queued, off this thread.

        `set_status_notifier()` runs synchronously inside `register()` -- calling
        the dispatch loop directly from here would just move the block from
        `_restore()` to here, which defeats the whole point. A daemon thread
        does the actual dispatching instead, so `register()` returns the moment
        this call does.
        """
        if not self._deferred_self_patch_workers:
            return
        threading.Thread(
            target=self._drain_deferred_self_patch_queue,
            name="omo-deferred-self-patch",
            daemon=True,
        ).start()

    def _drain_deferred_self_patch_queue(self) -> None:
        """Dispatch every queued self-patch once, then empty the queue.

        `_deferred_patch_lock` makes the claim-and-clear atomic: a second
        drain (another `set_status_notifier()` call on reload, or a race with
        this same thread) finds nothing left to dispatch, so a worker is never
        dispatched twice no matter how many times the trigger fires.
        """
        with self._deferred_patch_lock:
            if not self._deferred_self_patch_workers:
                return
            workers = list(self._deferred_self_patch_workers)
            self._deferred_self_patch_workers.clear()
            self._deferred_patch_runs.clear()
        dispatched = 0
        for worker in workers:
            try:
                did_dispatch = self._maybe_dispatch_self_patch(worker)
            except Exception:  # noqa: BLE001 - one bad worker must not drop the rest
                continue
            if did_dispatch:
                dispatched += 1
        logger.info(
            "omo: dispatched %d deferred self-patch diagnostic(s) after gateway startup",
            dispatched,
        )

    def _get_retry_coordinator(self) -> RetryCoordinator:
        """The bounded auto-retry coordinator, built once and wired to this engine.

        Lazy, not module-level: a RetryCoordinator carries per-worker attempt
        counters and must not be shared across engine instances (each test
        builds its own OmoEngine and must start with a clean counter).
        """
        if self._retry_coordinator is None:
            self._retry_coordinator = RetryCoordinator(
                dispatch=self.dispatch,
                reverify=self._reverify,
                has_live_run=self.has_live_run,
                cancel_duplicates=self.cancel_auto_retry_duplicates,
                backoff=lambda attempt: exponential_backoff_with_jitter(
                    attempt,
                    base=float(self._config("retry_backoff_base_seconds", DEFAULT_BACKOFF_BASE_SECONDS)),
                    factor=float(self._config("retry_backoff_factor", DEFAULT_BACKOFF_FACTOR)),
                    cap=float(self._config("retry_backoff_cap_seconds", DEFAULT_BACKOFF_CAP_SECONDS)),
                ),
            )
        return self._retry_coordinator

    def has_live_run(self, worker: Worker) -> bool:
        """True when another unfinished worker already holds this ticket/task key.

        Thread-safe snapshot over ``self.runs``. Ticket identity is the pair
        (originating run, ``worker.task_id``) when set — a graph's default
        ``task-1`` from one run must never suppress an unrelated run's retry — and
        a plain dispatch falls back to ``_stage_key`` (agent plus title/task key).
        The failed worker itself never counts as the live duplicate.
        """
        task_id = str(getattr(worker, "task_id", "") or "").strip()
        root = self._retry_root_run_id(worker)
        key = _stage_key(worker)
        with self._runs_lock:
            runs = list(self.runs.values())
        for run in runs:
            for other in list(run.workers):
                if other is worker:
                    continue
                if other.status not in UNFINISHED:
                    continue
                if task_id:
                    if (
                        self._retry_root_run_id(other) == root
                        and str(getattr(other, "task_id", "") or "").strip() == task_id
                    ):
                        return True
                elif _stage_key(other) == key:
                    return True
        return False

    def cancel_auto_retry_duplicates(self, winner: Worker) -> list[str]:
        """Cancel unfinished auto_retry-origin workers for a succeeded ticket.

        Only workers with the same non-empty ``task_id`` under the same
        originating root run (``retry_root_run_id`` or own ``run_id``) and
        ``origin == AUTO_RETRY_ORIGIN`` are touched: the winner and any direct
        or user dispatch are never cancelled, and a same-numbered ticket in an
        unrelated run is left alone. Best-effort — a failing cancel call is
        swallowed so reporting the success is never blocked.
        """
        task_id = str(getattr(winner, "task_id", "") or "").strip()
        if not task_id:
            return []
        root = self._retry_root_run_id(winner)
        cancelled: list[str] = []
        handles: list[Any] = []
        touched: list[Run] = []
        cancelled_events: list[tuple[Run, Worker]] = []
        with self._runs_lock:
            for run in list(self.runs.values()):
                for worker in list(run.workers):
                    if worker is winner:
                        continue
                    if worker.origin != AUTO_RETRY_ORIGIN:
                        continue
                    if str(getattr(worker, "task_id", "") or "").strip() != task_id:
                        continue
                    if self._retry_root_run_id(worker) != root:
                        continue
                    if worker.status not in UNFINISHED:
                        continue
                    worker.cancel_requested = True
                    worker.status = CANCELLED
                    worker.finished_at = worker.finished_at or time.time()
                    cancelled.append(worker.run_id)
                    touched.append(run)
                    cancelled_events.append((run, worker))
                    if worker.handle is not None:
                        handles.append(worker.handle)
        # Stop the cancelled children outside the registry lock so a slow
        # lifecycle cancel cannot stall engine lookups; failures are swallowed.
        for handle in handles:
            try:
                self._service().cancel(handle, reason="superseded by succeeded worker")
            except Exception:
                pass
        # Settle the status board too: the run is terminal, so it releases its pin.
        for run, worker in cancelled_events:
            try:
                self._progress("worker_cancelled", self._worker_event(run, worker))
            except Exception:
                pass
        if cancelled:
            # Wake queued auto-retry waiters so they can abandon their tickets.
            self._admission_gate().notify()
            try:
                self._persist()
            except Exception:
                pass
            for run in touched:
                try:
                    self._release_if_settled(run)
                except Exception:
                    pass
        return cancelled

    def _reverify(self, worker: Worker) -> dict[str, Any]:
        """Re-run artifact verification only for VERIFIER_MISMATCH — never the task.

        A SUCCEEDED claim that was demoted to UNAUTHENTICATED (see
        ``orchestrator.models.demote_unauthenticated``) may have been demoted on
        a transient read — a branch that had not yet propagated when the first
        check ran. Re-running the same check can recover from that without ever
        re-running the worker's own task. A check that now verifies restores
        SUCCEEDED; one that still fails leaves the worker demoted and hands the
        policy what it still could not read, for the escalation record.
        """
        try:
            verification = verification_for(worker.result, self._verifier())
        except Exception as exc:  # noqa: BLE001 - the gate must never raise
            verification = {
                "verifiable": True,
                "verified": False,
                "reason": HOP_REASON_UNVERIFIABLE,
                "detail": f"{COULD_NOT_CHECK}: {exc}",
            }
        worker.verification = verification
        if verification.get("verifiable") and verification.get("verified"):
            worker.status = SUCCEEDED
        self._persist()
        return verification

    def _maybe_auto_retry(self, run: Run, worker: Worker) -> None:
        """Bounded automatic re-dispatch for this worker's terminal outcome.

        Best-effort and additive, like the self-patch hook beside it: a broken
        coordinator must never turn into a failure of the run that just
        finished. Feature-flagged (``auto_retry_enabled``, default on) so a
        deployment can turn it off with no code change. A SUCCEEDED worker with
        a task_id is the DEPENDENCY_BLOCKED unblock signal — it re-queues
        whatever was waiting on this task rather than being classified itself
        (``RetryCoordinator.evaluate`` is a no-op for SUCCEEDED anyway).
        """
        if not bool(self._config("auto_retry_enabled", True)):
            return
        try:
            coordinator = self._get_retry_coordinator()
            if worker.status == SUCCEEDED and worker.task_id:
                # A succeeded ticket wins: cancel leftover auto_retry duplicates
                # first, then unblock anything waiting on this parent.
                coordinator.on_worker_succeeded(worker)
                coordinator.on_parent_succeeded(worker.task_id)
                return
            escalation = coordinator.evaluate(run, worker)
            if escalation is not None:
                self._progress("retry_escalated", {**self._worker_event(run, worker), **escalation})
        except Exception:
            return

    def pending_escalations(self, run_id: str | None = None) -> list[dict[str, Any]]:
        """Every auto-retry escalation on record, retrievable through the tool surface.

        So the calling orchestrator persona can read what is actually blocked
        and re-dispatch with a plan change, instead of guessing or blind-retrying.
        """
        if self._retry_coordinator is None:
            return []
        return self._retry_coordinator.pending_escalations(run_id)

    def _outcome(self, run: Run, worker: Worker) -> dict[str, Any]:
        # Every terminal transition of a worker funnels through here, so this is the
        # one checkpoint that matters: what the record says the worker got to.
        # Check the claim before the record is written, so the stored row and the
        # returned payload agree about whether anyone confirmed the work.
        self._verify_claimed_artifacts(worker)
        # A SUCCEEDED claim the check just ran and backed with nothing demotes here,
        # before anything downstream reads worker.status as the terminal verdict.
        worker.status = demote_unauthenticated(worker.status, worker.verification)
        self._emit_completion_transcript(run, worker)
        self._record_outcome(worker, delivered=worker.status == SUCCEEDED)
        self._persist()
        # Additive side effect only: does not change what this payload reports
        # about `worker` itself (see _maybe_dispatch_self_patch's own docstring
        # for the recursion guard and feature flag that gate it).
        self._maybe_dispatch_self_patch(worker)
        # Bounded automatic re-dispatch, classified and policy-driven (see
        # orchestrator.retry_policy). Additive like the two hooks above: never
        # changes what this payload reports about `worker`.
        self._maybe_auto_retry(run, worker)
        self._release_if_settled(run)
        # Terminal funnel for a worker, so this is also where its dock row retires
        # on the synchronous dispatch path (no walk, no wake seam behind it).
        self._settle_host_rows(run)
        payload: dict[str, Any] = {
            "run_id": run.run_id,
            "agent": AGENTS[worker.agent_name].display,
            "model": worker.model,
            "status": worker.status.lower(),
            "result": worker.result,
            "error": worker.error,
            # Which hops were tried, in order, with the reason each was dropped:
            # empty means the primary served it.
            "hop_history": list(worker.hop_history),
            # Named separately from a caller-requested cancel: this one says the client
            # that wanted the answer disconnected, so no answer can be delivered.
            "client_gone": client_disconnected(worker.error),
            "tree": run.tree(),
            "claim_boundary": claim_boundary(),
            **_live_payload_fields(run),
        }
        if worker.verification:
            # The caller that dispatched synchronously reads this payload and never
            # the row, so the verdict on its claimed branch/PR belongs here too.
            payload["verification"] = dict(worker.verification)
        return payload

    async def _run_worker(self, run: Run, worker: Worker, request: Any) -> None:
        """One worker's walk, off the host's loop. The wake belongs to `_run_worker_walk`."""
        await asyncio.to_thread(self._run_worker_sync, run, worker, request)

    def _run_worker_sync(self, run: Run, worker: Worker, request: Any) -> None:
        if worker.cancel_requested:
            worker.status = CANCELLED
            worker.error = worker.error or "cancelled"
            worker.crash_reason = crash_reason_for(worker.error)
            self._progress("worker_cancelled", self._worker_event(run, worker))
            self._persist()
            return
        self._run_sync(run, worker, request)
        self._progress("worker_done", self._worker_event(run, worker))

    async def _run_worker_and_wake(self, run: Run, worker: Worker, request: Any) -> None:
        # The caller's turn ended when the run_id came back, so this wake is the only
        # thing that re-opens it. Two seams: the thread that walks the worker wakes
        # from where the walk actually ends, and this frame covers a walk that never
        # got that far. Both defer until the run is settled, and ``Run.woken`` keeps
        # the delivery to one.
        try:
            await asyncio.to_thread(self._run_worker_walk, run, worker, request)
        finally:
            self._wake_when_settled(run)

    def _run_worker_walk(self, run: Run, worker: Worker, request: Any) -> None:
        """Walk one background worker on this thread, ending at the wake seam.

        Awaiting a thread is cancellable, and the coroutine that launched this walk
        can be cancelled — or dropped with the turn that spawned it — while the
        worker keeps running here. A wake that lived only in that coroutine would
        then fire with the worker still RUNNING; ``Run.woken`` being persisted, that
        wrong notice would be the only one the caller ever got. So the wake rides the
        walk, which is also what settles the run in the first place.
        """
        try:
            self._run_worker_sync(run, worker, request)
        finally:
            self._settle_unfinished(run, "the walk ended before this worker settled")
            self._wake_when_settled(run)

    async def _run_graph(self, graph: Any, run: Run) -> None:
        # The schedule is a long, blocking walk of a thread pool: keep it off the
        # host's loop, exactly like a single background worker.
        try:
            await asyncio.to_thread(self._run_graph_walk, graph, run)
        finally:
            self._wake_when_settled(run)
        self._ctx.emit(f"{self._key()}:graph_done", {"run_id": run.run_id, **graph._payload(run)})

    def _run_graph_walk(self, graph: Any, run: Run) -> None:
        """Drive the schedule on this thread, waking when its last worker settles.

        Same hazard as ``_run_worker_walk``: the frame awaiting this can go away
        while the pool is still working, and a wake taken from it would report a
        run whose workers are all still RUNNING. Here the wake waits for the walk
        to drain, then fires once.
        """
        try:
            graph.execute(run)
        finally:
            self._settle_unfinished(run, "the walk ended before this worker settled")
            self._wake_when_settled(run)

    def _unfinished(self, run: Run) -> list[Worker]:
        """The run's workers that can still change state."""
        return [worker for worker in run.workers if worker.status in UNFINISHED]

    def _settle_unfinished(self, run: Run, reason: str) -> None:
        """Give every still-live worker a terminal status, so the run can be reported.

        Only a walk that ended without settling its worker leaves one behind. Left
        RUNNING it would hold the wake forever, and the caller would never be told —
        the failure being precisely what the caller has to hear about.
        """
        changed = False
        for worker in self._unfinished(run):
            worker.status = FAILED
            worker.error = worker.error or reason
            worker.crash_reason = crash_reason_for(worker.error)
            worker.finished_at = worker.finished_at or time.time()
            changed = True
            self._progress("worker_failed", self._worker_event(run, worker))
        if changed:
            self._persist()

    def _wake_when_settled(self, run: Run) -> None:
        """Wake the caller once the run has nothing left running.

        A background run reports ``RUNNING`` for however long the work takes, so the
        wake cannot belong to the frame that launched it: it belongs to the last
        worker to settle. Deferring is safe because every settling seam calls this
        again, and ``Run.woken`` keeps the delivery to one notice. Every call also
        retires the dock row of any worker that has settled, so a worker whose
        walk ended without an outcome still cannot leave a ghost row behind.
        """
        self._settle_host_rows(run)
        if self._unfinished(run):
            return
        self._wake_caller(run)

    def _wake_caller(self, run: Run) -> None:
        """Hand a finished background run back to the conversation that dispatched it.

        A background dispatch answers with its ``run_id`` and the caller's turn ends
        there, so without this the outcome is only ever seen by a session that thinks
        to poll for it. One notice per run: ``Run.woken`` is persisted, so a restart
        that re-adopts the record cannot deliver a second one.

        Best-effort by design — a host with no ``inject_message``, a session that has
        since gone away, or an injection the host refuses all mean no wake and
        nothing else. A missed wake is worth an event, never a broken run.
        """
        if run.woken or not run.background or not run.session_key:
            return
        if self._unfinished(run):
            # A run with a worker still RUNNING has not finished. Reporting it here
            # would be the last thing the caller ever heard about it, so leave
            # ``woken`` unset for the seam where the last worker settles.
            return
        inject = getattr(self._ctx, "inject_message", None)
        if not callable(inject):
            return
        # Marked before the call: an injector that raises must not be retried by the
        # next terminal transition this run reports.
        run.woken = True
        self._persist()
        try:
            delivered = bool(inject(self._wake_text(run), session_key=run.session_key))
        except Exception:
            delivered = False
        if not delivered:
            self._ctx.emit(f"{self._key()}:wake_failed", {"run_id": run.run_id})

    def _wake_text(self, run: Run) -> str:
        """The notice a woken session reads: enough to act on without polling."""
        unfinished = self._unfinished(run)
        settled = len(run.workers) - len(unfinished)
        # Never "finished" over a run that still has a live worker: the headline
        # would contradict the worker lines beneath it, and the caller would stop
        # waiting for work that is still being done.
        state = "still running" if unfinished else "finished"
        lines = [f"OMO run {run.run_id} {state} — {settled}/{len(run.workers)} worker(s) settled."]
        for worker in run.workers:
            spec = AGENTS.get(worker.agent_name)
            label = worker.title or worker.task.strip().splitlines()[0][:60]
            lines.append(f"- {spec.display if spec else worker.agent_name} [{worker.status}] {label}")
            if worker.error:
                lines.append(f"  error: {worker.error.strip().splitlines()[0][:200]}")
        lines.append(f"Details: omo action=status run_id={run.run_id}")
        return "\n".join(lines)

    def _key(self) -> str:
        return "omo"

    def _background_loop(self) -> asyncio.AbstractEventLoop:
        """The engine's own loop, so a walk can outlive the call that started it."""
        loop = self._spawn_loop
        if loop is not None and loop.is_running():
            return loop
        with self._spawn_lock:
            if self._spawn_loop is None or not self._spawn_loop.is_running():
                self._spawn_loop = asyncio.new_event_loop()
                threading.Thread(
                    target=self._spawn_loop.run_forever,
                    name="omo-background",
                    daemon=True,
                ).start()
            return self._spawn_loop

    def _spawn(self, coro: Any) -> None:
        spawn = getattr(self._ctx, "spawn_task", None)
        if spawn is not None:
            spawn(coro)
            return
        # Hermes closes the tool handler's loop on return, so this walk must own its own.
        context = contextvars.copy_context()

        def start() -> None:
            context.run(asyncio.ensure_future, coro)

        self._background_loop().call_soon_threadsafe(start)

    def status(self, run_id: str | None = None, all_sessions: bool = False) -> dict[str, Any]:
        """Runs, scoped to the calling session unless `all_sessions` is set.

        The registry is process-wide: every session the gateway serves reads the
        same dict, so an unfiltered answer would hand one session another's runs.
        A record with no session id (written before attribution, or by a host with
        no bridge) belongs to no live session and stays out of the default view —
        counted in `hidden_runs` rather than dropped silently — and is reachable
        only through the opt-in.
        """
        self._restore()
        caller = session.current_session_id()
        if run_id:
            run = self.runs.get(run_id)
            if run is None:
                return {"error": f"unknown run {run_id}"}
            if not all_sessions and not session.belongs_to(run, caller):
                return session.foreign_run(run_id, run.session_id, caller)
            return {
                "run_id": run_id,
                "session_id": run.session_id,
                "tree": run.tree(),
                "workers": _status_rows(run),
                "claim_boundary": claim_boundary(),
                # Retrievable here rather than only printed, so the calling
                # orchestrator persona can see a bounded-retry exhaustion and
                # re-dispatch with a plan change instead of a blind retry.
                "escalations": self.pending_escalations(run_id),
                **({"transcript_path": run.transcript_path} if run.transcript_path else {}),
            }
        visible = [run for run in self.runs.values() if all_sessions or session.belongs_to(run, caller)]
        payload: dict[str, Any] = {
            "runs": [_status_run_row(r) for r in visible],
            "session_id": caller,
            "scope": "all_sessions" if all_sessions else "session",
            "claim_boundary": claim_boundary(),
            "escalations": [e for e in self.pending_escalations() if e["run_id"] in {r.run_id for r in visible}],
        }
        hidden = len(self.runs) - len(visible)
        if hidden:
            # Named, not vanished: the caller learns that other records exist (and how
            # to reach them) without being shown another session's work.
            payload["hidden_runs"] = hidden
        return payload

    def cancel(self, run_id: str, reason: str = "cancelled by Hermes", all_sessions: bool = False) -> dict[str, Any]:
        """Cancel a run — refusing one that belongs to a different session.

        The refusal is the point of attribution: a run id that leaks across
        sessions (read from a log, guessed, or carried over from another channel)
        must not become a way to kill work this session did not pay for.
        `all_sessions=True` is the deliberate override, not the default.
        """
        run = self.runs.get(run_id)
        if run is None:
            return {"error": f"unknown run {run_id}"}
        caller = session.current_session_id()
        if not all_sessions and not session.belongs_to(run, caller):
            return session.foreign_run(run_id, run.session_id, caller)
        service = self._service()
        cancelled = 0
        for worker in run.workers:
            if worker.status not in (PENDING, QUEUED, RUNNING):
                continue
            worker.cancel_requested = True
            if worker.handle is not None:
                try:
                    service.cancel(worker.handle, reason=reason)
                except Exception:
                    pass
            worker.status = CANCELLED
            self._progress("worker_cancelled", self._worker_event(run, worker))
            cancelled += 1
        if cancelled:
            # A worker blocked in the admission queue checks its predicate only
            # when woken; wake it now so the abandoned ticket never head-of-lines
            # later arrivals behind it.
            self._admission_gate().notify()
        self._release_if_settled(run)
        self._persist()
        # Cancelling settles the run, so the caller hears about it here rather than
        # waiting on a walk that may never report again (a restart, a dead pool).
        self._wake_when_settled(run)
        return {
            "run_id": run_id,
            "cancelled": cancelled,
            "tree": run.tree(),
            "claim_boundary": claim_boundary(),
        }

    def shutdown(self) -> None:
        for run in list(self.runs.values()):
            for worker in run.workers:
                if worker.status not in UNFINISHED:
                    continue
                # The process is going away: no further hop is paid for, and the record
                # must say the work is unverified rather than still running.
                worker.cancel_requested = True
                worker.status = INTERRUPTED
                worker.error = SHUTDOWN_ERROR
                worker.finished_at = worker.finished_at or time.time()
                self._progress(
                    "worker_interrupted",
                    {**self._worker_event(run, worker), "cause": INTERRUPTED_CAUSE},
                )
                if worker.handle is not None:
                    try:
                        self._service().cancel(worker.handle, reason="plugin unloaded")
                    except Exception:
                        pass
        # Nothing here is executing any of it now, so no session it served stays held.
        for run in list(self.runs.values()):
            self._release_if_settled(run)
            # A plugin unload can outlive this process's registry, and a dock row
            # pointing at a dead writer is worse than no row at all.
            self._settle_host_rows(run)
        # Every hold this engine took is released even if its run is no longer in
        # the registry; holds belonging to another engine are never touched.
        with self._held_runs_lock:
            remaining = list(self._held_runs)
        for run_id in remaining:
            self._release_held_run(run_id)
        self._persist()

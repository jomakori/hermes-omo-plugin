"""Turn OMO progress events into ONE live status message per run.

This is the tested half of the live status feature: it owns the run-state
machine, the edit/move cadence, the no-op dedupe and the rotating phrase, and it
touches neither Discord nor the clock — both are injected (the worker-activity
reader is injected too). The threaded delivery shell lives in ``status_notifier``
so the rules below can be exercised with a fake clock and no gateway in the loop.

Rules encoded here:

* one message per ``run_id`` — the first render posts, every later one updates it;
* the goal is stated once, in the run heading; every worker carries a condensed
  label (its ticket id, else its first clause) instead of a second copy of the goal;
* an update whose rendered text is unchanged is skipped (no-op dedupe) and
  otherwise throttled to at least ``min_edit_interval`` seconds apart;
* a throttled update is remembered as *pending* and flushed on the next tick, so
  a fast burst of transitions never loses the last state;
* the current struct is edited in place — a positive ``move_interval`` opts into
  the moving struct: once per interval a changed render is posted fresh below the
  newest message, the previous one deleted, and the new id kept. ``0`` (the
  default) never moves;
* a terminal state stops the moving — it forces one final in-place edit and the
  final struct stays where it is;
* the running phase carries the worker's real tool call (``{emoji} {tool}
  {target}``) when one is observable, falling back to the rotating ``↳ cycling:``
  phrase so the line is never blank;
* a review is folded into the producing worker's block: the reviewer's own run
  events name the ``review`` row of that block, never a block of their own;
* the run's ``review`` flag is read off the payload, never inferred: no flag means
  no review row at all.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from orchestrator.status_message import (
    DEFAULT_MAX_CHARS,
    PHASES,
    condense_label,
    label_limit,
    render_status,
)
from orchestrator.status_rotation import ROTATE_INTERVAL_SECONDS, cycling_phrase
from roster import AGENTS

DEFAULT_MIN_EDIT_INTERVAL = 2.0
# Kept as the phrase-timer default; the interval itself lives with the phrases.
DEFAULT_PHRASE_INTERVAL = ROTATE_INTERVAL_SECONDS
# 0 is the edit-in-place default: the one message is updated in place for the
# whole run and never re-posted. A positive value — or the host setting
# ``status_move_interval`` — re-enables the moving struct (post a fresh copy on
# that cadence, then delete the previous one).
DEFAULT_MOVE_INTERVAL = 0.0
# Pin the live struct while the run is live (default on). Pinning itself is the
# transport's job; the tracker only decides when: pin on the post that places the
# struct and unpin the moment the run reaches any terminal outcome.
DEFAULT_PIN_MESSAGE = True

# A non-terminal run is re-rendered on this cadence even when no worker event
# ever arrives (no block has reached "current"). Without this a run whose
# dispatch/start events never land sits frozen at its initial snapshot for its
# whole life: tick() would never call `_maybe_emit` for it at all, because the
# only other tick trigger (`_has_current`) can never become true. The heartbeat
# fires through the exact same throttle/dedupe path as any other edit — it is
# just one more reason to re-render, not a bypass of the rules above.
DEFAULT_HEARTBEAT_INTERVAL = ROTATE_INTERVAL_SECONDS

# First-post retry backoff (seconds): a run with no `message_id` yet is retried
# on every tick once `post_backoff` has elapsed since the last attempt, with the
# backoff doubling each miss up to `DEFAULT_POST_RETRY_MAX`. Bounded means the
# *backoff* is capped, not that retries ever stop while the run stays live — a
# run that can never reach a working transport must still keep trying, quietly,
# rather than give up and leave the thread with no status message at all.
DEFAULT_POST_RETRY_INITIAL = 2.0
DEFAULT_POST_RETRY_MAX = 30.0

# Run-phase statuses that mean "this worker is finished".
_SETTLED_RUN = ("done", "failed", "cancelled", "blocked", "interrupted")

_SUCCEEDED = {"SUCCEEDED", "SUCCESS", "DONE", "PASS", "PASSED", "OK"}
_CANCELLED = {"CANCELLED", "CANCELED"}

_REVIEW_SUFFIX = ":review"


@dataclass
class Action:
    """A delivery instruction for the notifier.

    ``post`` sends a fresh message; ``edit`` updates ``message_id`` in place;
    ``move`` is the opt-in alternative to an edit (``move_interval > 0``): it
    sends a fresh message and then deletes ``message_id`` (the previous struct),
    keeping exactly the newest one live.

    The ``pin`` flag asks the notifier to pin the message this action leaves live
    (the fresh id of a ``post``/``move``). The ``unpin`` flag asks it to release
    ``message_id``, once, when the run has reached a terminal outcome. A run
    that ends there without a render change emits the dedicated ``unpin`` kind
    (no text, nothing to edit) so the release still happens.
    """

    kind: str  # "post" | "edit" | "move" | "unpin"
    run_key: str
    text: str
    message_id: str | None = None
    pin: bool = False
    unpin: bool = False


@dataclass
class _Phase:
    name: str
    status: str = "pending"
    run_id: str = ""
    task_id: str = ""
    detail: str = ""
    duration: str = ""
    cause: str = ""
    model: str = ""
    reviewer: str = ""
    verdict: str = ""
    cycle: int = 0
    queue_position: int = 0


@dataclass
class _Block:
    key: str = "?"
    agent: str = "?"
    display: str = ""
    process: str = ""
    # Optional, caller-declared: wins over anything derived from `process`.
    title: str = ""
    activity_session: str = ""
    activity: str = ""
    hop: str = ""
    phases: list[_Phase] = field(default_factory=list)
    started_at: float | None = None

    def phase(self, name: str) -> _Phase:
        for phase in self.phases:
            if phase.name == name:
                return phase
        phase = _Phase(name)
        self.phases.append(phase)
        return phase

    def run_status(self) -> str:
        return self.phase("run").status


@dataclass
class _RunState:
    run_key: str
    blocks: list[_Block] = field(default_factory=list)
    process: str = ""
    # The review flag exactly as the run_created payload carried it; no key means
    # no review, so the review row is never inferred into existence.
    review: bool = False
    fanout: int = 0
    message_id: str | None = None
    last_text: str = ""
    last_edit_at: float = float("-inf")
    last_move_at: float = float("-inf")
    phrase_index: int = 0
    phrase_at: float = float("-inf")
    pending: bool = False
    terminal: bool = False
    # Pinned/unpinned bookkeeping: `unpinned` latches the one allowed release so a
    # late tick or a duplicated terminal event cannot unpin twice; `unpin_pending`
    # carries the release to the next emitted action.
    unpinned: bool = False
    unpin_pending: bool = False
    # When the state was created (the clock's time, not wall time): the basis
    # for "how long has this run had no worker reach current" — the exact
    # question D2's frozen screen needs answered honestly instead of an
    # eternal pending hourglass.
    created_at: float | None = None
    # Heartbeat cadence bookkeeping: ticks independently of `_has_current` so
    # a run with zero worker events still gets re-rendered periodically.
    heartbeat_at: float = float("-inf")
    # First-post retry bookkeeping (D1): while `message_id` is still unset,
    # `tick()` retries the post on this backoff instead of waiting forever for
    # the next real event.
    post_attempt_at: float = float("-inf")
    post_backoff: float = 0.0
    # The agent that owns the run and the model serving it, folded in from the
    # dispatch-time event. Rendered as the coordinator row, and the only state
    # that exists when the message is first posted — its elapsed clock and
    # rotating phrase are what keep the message alive before the first worker
    # event arrives.
    coordinator_agent: str = ""
    coordinator_model: str = ""
    # When the run reached its terminal state: the coordinator row's clock stops
    # here rather than ticking past the end of the run.
    ended_at: float | None = None


class StatusTracker:
    """Pure run-state machine: apply an event or tick the clock, get an Action."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        min_edit_interval: float = DEFAULT_MIN_EDIT_INTERVAL,
        phrase_interval: float = DEFAULT_PHRASE_INTERVAL,
        move_interval: float = DEFAULT_MOVE_INTERVAL,
        pin_message: bool = DEFAULT_PIN_MESSAGE,
        max_chars: int = DEFAULT_MAX_CHARS,
        activity_provider: Callable[[str, str], str | None] | None = None,
        activity_interval: float | None = None,
        heartbeat_interval: float = DEFAULT_HEARTBEAT_INTERVAL,
        post_retry_initial: float = DEFAULT_POST_RETRY_INITIAL,
        post_retry_max: float = DEFAULT_POST_RETRY_MAX,
    ) -> None:
        self._clock = clock
        self.min_edit_interval = max(0.0, float(min_edit_interval))
        self.phrase_interval = max(0.0, float(phrase_interval))
        self.move_interval = max(0.0, float(move_interval))
        # D2 fix: a non-terminal run is re-rendered on this cadence even when no
        # worker event ever arrives, so the screen cannot sit frozen forever.
        self.heartbeat_interval = max(0.0, float(heartbeat_interval))
        # D1 fix: a run with no message id yet is retried on this backoff by
        # tick() instead of waiting for the next real event (which may never
        # come, or may come only after the route finally resolves).
        self.post_retry_initial = max(0.0, float(post_retry_initial))
        self.post_retry_max = max(self.post_retry_initial, float(post_retry_max))
        # Whether to pin the live struct at all. Off means neither the pin nor its
        # matching unpin is ever emitted, so the two can never disagree.
        self.pin_message = bool(pin_message)
        self.max_chars = max_chars
        # Optional, injected: reads the worker's live tool call from its profile
        # state DB. Absent (the default) means no activity is observable and the
        # canned phrase is used — the tracker stays pure.
        self._activity_provider = activity_provider
        self.activity_interval = max(
            0.0, float(self.phrase_interval if activity_interval is None else activity_interval)
        )
        self._activity_cache: dict[str, tuple[float, str]] = {}
        self._runs: dict[str, _RunState] = {}

    # ── public surface ────────────────────────────────────────────────
    def apply(self, event: str, payload: dict[str, Any] | None = None) -> Action | None:
        """Fold one progress event into the run state and return what to deliver."""
        payload = payload or {}
        run_key = str(payload.get("run_id") or "")
        if not run_key:
            return None
        now = self._clock()
        state = self._state_for(run_key)
        # A single-worker dispatch has no `run_created`; take the headline from the
        # first event that carries one so the header is never bare.
        if not state.process and payload.get("goal"):
            state.process = str(payload.get("goal") or "").strip()
        self._reduce(state, str(event), payload, now)
        if self._settled(state):
            state.terminal = True
        # Freeze the coordinator row's clock at the moment the run ended, so the
        # final edit reports how long the whole run took rather than how long ago
        # the message was last drawn.
        if state.terminal and state.ended_at is None:
            state.ended_at = now
        # Unpin exactly once on any terminal outcome — success, failure,
        # cancellation, interruption or block all stop the run, so the pin must
        # not outlive it. A non-terminal state stays pinned.
        if self.pin_message and self._releases_pin(state) and not state.unpinned:
            state.unpinned = True
            state.unpin_pending = True
        action = self._maybe_emit(state, now, force=state.terminal)
        if state.unpin_pending:
            state.unpin_pending = False
            if action is None:
                # The terminal edit rendered the same text, so no delivery would
                # otherwise carry the release: ask for it on its own.
                action = Action("unpin", state.run_key, "", state.message_id)
            else:
                action.unpin = True
        return action

    def tick(self) -> list[Action]:
        """Advance the rotation clock and flush anything throttled, rotated,
        stalled-on-first-post (D1), or due for a heartbeat (D2).
        """
        now = self._clock()
        actions: list[Action] = []
        for state in self._runs.values():
            if state.terminal:
                continue
            rotated = False
            # A coordinator row rotates on its own: between accepting a dispatch
            # and the worker's first event there is no `current` phase to gate on,
            # and standing still is exactly what the run looks like from Discord.
            rotating = self._has_current(state) or bool(state.coordinator_agent)
            if rotating and (now - state.phrase_at) >= self.phrase_interval:
                state.phrase_at = now
                state.phrase_index += 1
                rotated = True
            # D1: the first post never landed (no message_id yet). Retry it on
            # this tick with a bounded, doubling backoff instead of waiting on
            # a worker event that may never arrive (or may arrive only after
            # the route/adapter finally resolves, which could be minutes).
            due_retry = not state.message_id and (now - state.post_attempt_at) >= state.post_backoff
            if due_retry:
                state.post_attempt_at = now
                state.post_backoff = min(
                    self.post_retry_max,
                    state.post_backoff * 2 if state.post_backoff else self.post_retry_initial,
                )
            # D2: no worker ever reached "current" (no `_has_current` rotation
            # trigger exists for it), so without this the screen would never be
            # re-rendered after its initial snapshot. The render itself reports
            # a long-stalled pending block honestly (see `_render`'s `waiting`
            # field), so the text actually changes and clears the dedupe.
            #
            # Only for a state that knows something: an adopted id whose run this
            # process has heard no event about has no struct to re-render, and an
            # empty one would replace the message the previous process left. The
            # heartbeat waits for the first real event instead.
            has_content = bool(state.blocks) or bool(state.coordinator_agent)
            due_heartbeat = state.message_id and has_content and (now - state.heartbeat_at) >= self.heartbeat_interval
            if due_heartbeat:
                state.heartbeat_at = now
            if rotated or state.pending or due_retry or due_heartbeat:
                action = self._maybe_emit(state, now, force=False)
                if action is not None:
                    actions.append(action)
        return actions

    def note_message_id(self, run_key: str, message_id: str | None) -> None:
        """Record the id a post returned, or clear it when the message is gone.

        Clearing makes the next emit a fresh post: a gateway restart (or a
        deleted message) adopts the stored id, and only a failed edit falls back
        to posting anew.
        """
        state = self._runs.get(run_key)
        if state is None:
            return
        state.message_id = message_id or None

    def adopt(self, run_key: str, message_id: str | None) -> None:
        """Seed a persisted message id so a restart edits instead of re-posting.

        The adopted struct is treated as freshly placed: the next update edits it
        in place, and only a later change past the move cadence moves it. A stored
        id that is gone is cleared by the notifier's failed edit, after which the
        next emit posts fresh.
        """
        if not message_id:
            return
        state = self._state_for(run_key)
        state.message_id = message_id
        state.last_move_at = self._clock()

    def settle(self, run_key: str, events: list[tuple[str, dict[str, Any]]]) -> Action | None:
        """Fold settling events into an inherited run, then release it in place.

        The message was placed by the process that ran the work, so this is an
        edit on that message — never a post and never a move: a move posts a
        second struct, and a run nobody executes any more does not get one.
        `apply()` cannot be reused here: a fan-out run whose other worker is
        still unfinished is not terminal, so the move cadence would fire and a
        restart would answer every stale pin with a fresh ping.

        The state is marked terminal — nothing in this process will tick it
        again — and it carries the one pin release the run is owed. No message
        id means there is nothing to repaint (the previous process never posted,
        or a failed edit already dropped the id), so nothing is returned.
        """
        state = self._state_for(run_key)
        if not state.message_id:
            return None
        now = self._clock()
        for event, payload in events:
            if not state.process and payload.get("goal"):
                state.process = str(payload.get("goal") or "").strip()
            self._reduce(state, str(event), payload, now)
        state.terminal = True
        if state.ended_at is None:
            state.ended_at = now
        if not state.unpinned:
            state.unpinned = True
            state.unpin_pending = True
        action = self._maybe_emit(state, now, force=True)
        if state.unpin_pending:
            state.unpin_pending = False
            if action is None:
                action = Action("unpin", state.run_key, "", state.message_id)
            else:
                action.unpin = True
        return action

    # ── state construction ────────────────────────────────────────────
    def _state_for(self, run_key: str) -> _RunState:
        state = self._runs.get(run_key)
        if state is None:
            now = self._clock()
            state = _RunState(run_key=run_key, created_at=now, heartbeat_at=now)
            self._runs[run_key] = state
        return state

    def _new_block(self, agent: Any, task_id: Any, process: str = "") -> _Block:
        name = str(agent or "?").strip() or "?"
        task = str(task_id or "").strip()
        key = task or f"agent:{name}"
        # The roster display (`hephaestus · Deep Agent`) is the fallback: a payload
        # that already carries it (the engine/graph do) overrides it in `_enrich`.
        return _Block(
            key=key,
            agent=name,
            display=_display_for(name),
            process=process,
            phases=[_Phase(p) for p in PHASES],
        )

    def _block(self, state: _RunState, agent: Any, task_id: Any, process: str = "") -> _Block:
        task = str(task_id or "").strip()
        key = task or f"agent:{str(agent or '?').strip() or '?'}"
        for block in state.blocks:
            if block.key == key:
                if process and not block.process:
                    block.process = process
                return block
        block = self._new_block(agent, task_id, process or state.process)
        state.blocks.append(block)
        return block

    @staticmethod
    def _producer_task(task_id: Any) -> str | None:
        """The producing task a reviewer ref belongs to, or None if not a review."""
        task = str(task_id or "").strip()
        if not task.endswith(_REVIEW_SUFFIX):
            return None
        return task[: -len(_REVIEW_SUFFIX)]

    def _find(self, state: _RunState, task_id: Any) -> _Block | None:
        key = str(task_id or "").strip()
        for block in state.blocks:
            if block.key == key:
                return block
        return None

    def _has_current(self, state: _RunState) -> bool:
        return any(block.run_status() == "current" for block in state.blocks)

    def _settled(self, state: _RunState) -> bool:
        if not state.blocks:
            return False
        return all(block.run_status() in _SETTLED_RUN for block in state.blocks)

    def _releases_pin(self, state: _RunState) -> bool:
        """Whether the state has reached the condition that releases the pin.

        Every terminal outcome releases it, never a still-active state. Overriding
        this inverts the release (a test uses that to prove the condition is not
        vacuous).
        """
        return state.terminal

    # ── rendering ─────────────────────────────────────────────────────
    def _activity_for(self, block: _Block, now: float) -> str:
        """The worker's real tool call, cached on the rotation cadence."""
        if self._activity_provider is None or not block.activity_session:
            return block.activity
        session = block.activity_session
        cached = self._activity_cache.get(session)
        if cached is not None and (now - cached[0]) < self.activity_interval:
            return cached[1]
        try:
            value = self._activity_provider(session, block.agent)
        except Exception:
            value = None
        text = str(value).strip() if value else ""
        self._activity_cache[session] = (now, text)
        return text

    def _render(self, state: _RunState, now: float) -> str:
        limit = label_limit(state.fanout or len(state.blocks))
        workers: list[dict[str, Any]] = []
        for index, block in enumerate(state.blocks):
            run_phase = block.phase("run")
            phases: list[dict[str, Any]] = []
            for phase in block.phases:
                rendered: dict[str, Any] = {"name": phase.name, "status": phase.status}
                # D2: a phase stuck pending (dispatch or run) renders honestly
                # how long it has been waiting since the run was created,
                # instead of a static hourglass with no information at all.
                if phase.status in ("pending", "queued") and state.created_at is not None:
                    rendered["waiting"] = _format_duration(state.created_at, now)
                if phase.name == "run":
                    rendered["run_id"] = phase.run_id
                    rendered["task_id"] = phase.task_id
                    rendered["detail"] = phase.detail
                    rendered["duration"] = phase.duration
                    rendered["cause"] = phase.cause
                    rendered["model"] = phase.model
                    if phase.queue_position:
                        rendered["queue_position"] = phase.queue_position
                    if phase.status == "current":
                        # Live rows carry the work's name and how long it has run,
                        # never the opaque task ref.
                        rendered["elapsed"] = _format_duration(block.started_at, now)
                        rendered["phrase"] = cycling_phrase(
                            "run",
                            state.phrase_index + index,
                            task=run_phase.detail,
                            title=block.title,
                        )
                        rendered["rotate_seconds"] = int(self.phrase_interval)
                elif phase.name == "review":
                    rendered["reviewer"] = phase.reviewer
                    rendered["run_id"] = phase.run_id
                    rendered["task_id"] = phase.task_id
                    rendered["verdict"] = phase.verdict
                    rendered["cycle"] = phase.cycle
                    rendered["cause"] = phase.cause
                phases.append(rendered)
            activity = self._activity_for(block, now) if run_phase.status == "current" else ""
            workers.append(
                {
                    "agent": block.agent,
                    "display": block.display or block.agent,
                    "process": block.process,
                    "title": block.title,
                    "label": condense_label(block.process, limit, title=block.title),
                    "label_limit": limit,
                    "review": state.review,
                    "model": run_phase.model,
                    "activity": activity,
                    # The whole chain-walk trail, not gated to "current": a fallback
                    # cascade is exactly the kind of thing a reader wants to see
                    # *after* the worker has settled, not only while it is live.
                    "hop": block.hop,
                    "phases": phases,
                }
            )
        coordinator: dict[str, Any] = {}
        if state.coordinator_agent:
            live = not state.terminal
            coordinator = {
                "agent": state.coordinator_agent,
                "model": state.coordinator_model,
                "workers": len(state.blocks),
                "elapsed": _format_duration(state.created_at, now if live else (state.ended_at or now)),
                "rotate_seconds": int(self.phrase_interval),
            }
            if live:
                coordinator["phrase"] = cycling_phrase("coordinator", state.phrase_index)
        run = {
            "run_id": state.run_key,
            "goal": state.process,
            "review": state.review,
            "workers": workers,
            "coordinator": coordinator,
        }
        return render_status(run, max_chars=self.max_chars)

    def _maybe_emit(self, state: _RunState, now: float, *, force: bool) -> Action | None:
        text = self._render(state, now)
        if not state.message_id:
            state.last_text = text
            state.last_edit_at = now
            state.last_move_at = now
            state.pending = False
            # D1: stamp the attempt here too (not only in tick()'s due_retry
            # branch), so the very first post — emitted straight from apply(),
            # before tick() ever runs — also starts the backoff clock. Without
            # this, post_attempt_at stays at its -inf default and the next
            # tick() sees `now - (-inf) >= 0.0` as always true, firing a
            # duplicate "post" retry one tick after the first one already went
            # out (violates "no duplicate messages").
            state.post_attempt_at = now
            if not state.post_backoff:
                state.post_backoff = self.post_retry_initial
            return Action("post", state.run_key, text, pin=self.pin_message)
        if text == state.last_text:
            state.pending = False
            return None
        if not force and (now - state.last_edit_at) < self.min_edit_interval:
            state.pending = True
            return None
        state.last_text = text
        state.last_edit_at = now
        state.pending = False
        # The struct moves on its own cadence — never on the terminal edit, which
        # must leave the final struct exactly where it is.
        if (
            not force
            and not state.terminal
            and self.move_interval > 0.0
            and (now - state.last_move_at) >= self.move_interval
        ):
            state.last_move_at = now
            return Action("move", state.run_key, text, state.message_id, pin=self.pin_message)
        return Action("edit", state.run_key, text, state.message_id)

    # ── event reduction ───────────────────────────────────────────────
    def _reduce(self, state: _RunState, event: str, payload: dict[str, Any], now: float) -> None:
        handler = _HANDLERS.get(event)
        if handler is not None:
            handler(self, state, payload, now)

    def _enrich(self, block: _Block, payload: dict[str, Any]) -> None:
        """Carry the launch facts a worker event teaches us onto its block."""
        display = str(payload.get("display") or "").strip()
        if display:
            block.display = display
        # The caller-declared work title, when the dispatch carried one: it wins
        # over anything the renderer would derive from the raw task text.
        title = str(payload.get("title") or "").strip()
        if title:
            block.title = title
        session = str(payload.get("activity_session") or "").strip()
        if session:
            block.activity_session = session
        hop = str(payload.get("hop") or "").strip()
        if hop:
            block.hop = hop

    def _queue(self, block: _Block, payload: dict[str, Any], now: float) -> None:
        """A worker waiting behind the admission gate: live, but not launched."""
        block.phase("dispatch").status = "done"
        run = block.phase("run")
        run.status = "queued"
        run.run_id = str(payload.get("run_id") or "")
        run.task_id = str(payload.get("task_id") or payload.get("run_ref") or "")
        run.detail = str(payload.get("task") or payload.get("goal") or block.process or "").strip()
        run.model = str(payload.get("model") or run.model or "").strip()
        try:
            run.queue_position = int(payload.get("queue_position") or 0)
        except (TypeError, ValueError):
            run.queue_position = 0
        self._enrich(block, payload)

    def _start(self, block: _Block, payload: dict[str, Any], now: float) -> None:
        block.phase("dispatch").status = "done"
        run = block.phase("run")
        run.status = "current"
        run.queue_position = 0
        run.run_id = str(payload.get("run_id") or "")
        run.task_id = str(payload.get("task_id") or payload.get("run_ref") or "")
        run.detail = str(payload.get("task") or payload.get("goal") or block.process or "").strip()
        run.model = str(payload.get("model") or run.model or "").strip()
        self._enrich(block, payload)
        if block.started_at is None:
            block.started_at = now

    def _finish(self, block: _Block, status: str, payload: dict[str, Any], now: float) -> None:
        block.phase("dispatch").status = "done"
        run = block.phase("run")
        run.status = status
        run.task_id = str(payload.get("task_id") or run.task_id or "")
        run.model = str(payload.get("model") or run.model or "").strip()
        # A stopped row names its reason instead of echoing the task text.
        cause = str(payload.get("cause") or payload.get("error") or "").strip()
        if status == "done":
            run.duration = _format_duration(block.started_at, now)
        elif not cause:
            run.cause = "cancelled" if status == "cancelled" else ""
        else:
            run.cause = cause
        # The worker is no longer live: its tool-call activity must not linger.
        # The chain-walk trail is the opposite — it is exactly what a reader
        # wants to see *after* the fact — so it is refreshed from the final
        # payload (which carries the whole walk) rather than cleared.
        block.activity = ""
        hop = str(payload.get("hop") or "").strip()
        if hop:
            block.hop = hop


def _display_for(agent_name: str) -> str:
    """The roster display for an agent (``name · role``), or the bare name."""
    name = str(agent_name or "").strip()
    spec = AGENTS.get(name)
    return spec.display if spec is not None else name


def _format_duration(started_at: float | None, now: float) -> str:
    if not started_at:
        return ""
    seconds = max(0, int(now - started_at))
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    return f"{minutes // 60}h{minutes % 60}m"


# ── event handlers (kept as free functions so the mapping is one table) ──
def _h_run_created(tracker: StatusTracker, state: _RunState, payload: dict[str, Any], now: float) -> None:
    state.process = str(payload.get("goal") or payload.get("process") or state.process or "").strip()
    # Read the review flag straight off the payload: no key means no review row.
    state.review = bool(payload.get("review", False))
    _seed_blocks(tracker, state, payload)


def _h_run_dispatched(tracker: StatusTracker, state: _RunState, payload: dict[str, Any], now: float) -> None:
    """Fold the snapshot the engine has when it accepts a run.

    Emitted at dispatch, before the worker has done anything: it carries the
    coordinator (agent + model) and the worker rows still pending, which is what
    makes the status message post and stay alive from t+0 instead of waiting for
    the first worker event. The blocks seeded here are the same ones the later
    worker events update, so nothing is rendered twice.
    """
    coordinator = payload.get("coordinator")
    if isinstance(coordinator, dict):
        state.coordinator_agent = str(coordinator.get("agent") or coordinator.get("display") or "").strip()
        state.coordinator_model = str(coordinator.get("model") or "").strip()
    _seed_blocks(tracker, state, payload)


def _seed_blocks(tracker: StatusTracker, state: _RunState, payload: dict[str, Any]) -> None:
    """Create one pending block per declared worker, so rows exist pre-event."""
    workers = payload.get("workers") or []
    if workers:
        state.fanout = len([w for w in workers if isinstance(w, dict)])
        for entry in workers:
            if not isinstance(entry, dict):
                continue
            block = tracker._block(state, entry.get("agent"), entry.get("task_id"))
            # The block's headline is its own task when the run declared one;
            # otherwise the run's goal stands in.
            block.process = str(entry.get("task") or state.process or "").strip()
            title = str(entry.get("title") or "").strip()
            if title:
                block.title = title
            display = str(entry.get("display") or "").strip()
            if display:
                block.display = display
        return
    agents = payload.get("agents") or ([payload.get("agent")] if payload.get("agent") else [])
    state.fanout = len(agents)
    for name in agents:
        tracker._block(state, name, payload.get("task_id"))


def _h_task_started(tracker: StatusTracker, state: _RunState, payload: dict[str, Any], now: float) -> None:
    parent = tracker._producer_task(payload.get("task_id"))
    if parent is not None:
        _reviewer_running(tracker, state, payload, parent)
        return
    tracker._start(tracker._block(state, payload.get("agent"), payload.get("task_id")), payload, now)


def _h_task_blocked(tracker: StatusTracker, state: _RunState, payload: dict[str, Any], now: float) -> None:
    if tracker._producer_task(payload.get("task_id")) is not None:
        return
    block = tracker._block(state, payload.get("agent"), payload.get("task_id"))
    block.phase("dispatch").status = "done"
    run = block.phase("run")
    run.status = "blocked"
    run.run_id = str(payload.get("run_id") or "")
    run.task_id = str(payload.get("task_id") or "")
    run.cause = str(payload.get("cause") or payload.get("error") or "blocked").strip()


def _h_task_settled(tracker: StatusTracker, state: _RunState, payload: dict[str, Any], now: float) -> None:
    if tracker._producer_task(payload.get("task_id")) is not None:
        return
    tracker._finish(
        tracker._block(state, payload.get("agent"), payload.get("task_id")),
        _status_from(payload.get("status")),
        payload,
        now,
    )


def _h_worker_interrupted(tracker: StatusTracker, state: _RunState, payload: dict[str, Any], now: float) -> None:
    if tracker._producer_task(payload.get("task_id")) is not None:
        return
    block = tracker._block(state, payload.get("agent"), payload.get("task_id"))
    block.phase("dispatch").status = "done"
    run = block.phase("run")
    run.status = "interrupted"
    run.task_id = str(payload.get("task_id") or "")
    run.cause = str(payload.get("cause") or payload.get("error") or "gateway restart").strip()


def _h_review_verdict(tracker: StatusTracker, state: _RunState, payload: dict[str, Any], now: float) -> None:
    block = tracker._block(state, payload.get("agent"), payload.get("task_id"))
    block.phase("dispatch").status = "done"
    review = block.phase("review")
    review.status = "done"
    review.reviewer = str(payload.get("reviewer") or "momus").strip()
    review.verdict = str(payload.get("verdict") or "").strip()
    review.cycle = int(payload.get("cycle") or 0)


def _h_reviewer_failed(tracker: StatusTracker, state: _RunState, payload: dict[str, Any], now: float) -> None:
    parent = tracker._producer_task(payload.get("task_id"))
    block = tracker._find(state, parent) if parent is not None else None
    if block is None:
        block = tracker._block(state, payload.get("agent"), parent or payload.get("task_id"))
    review = block.phase("review")
    review.status = "failed"
    review.reviewer = str(payload.get("reviewer") or payload.get("agent") or "").strip()
    review.verdict = str(payload.get("verdict") or "reviewer failed").strip()


def _h_run_finished(tracker: StatusTracker, state: _RunState, payload: dict[str, Any], now: float) -> None:
    overall = _status_from(payload.get("status"))
    for block in state.blocks:
        block.phase("dispatch").status = "done"
        run = block.phase("run")
        if run.status in ("pending", "queued", "current"):
            run.status = "done" if overall == "done" else overall
        # Only the live tool-call activity is scrubbed here: the hop trail
        # (set by the worker's own terminal event, if any) must survive a
        # run_finished sweep exactly as it survives `_finish`.
        block.activity = ""
    state.terminal = True


def _reviewer_running(tracker: StatusTracker, state: _RunState, payload: dict[str, Any], parent: str) -> None:
    block = tracker._find(state, parent)
    if block is None:
        # No block knows this producer (a review of a worker the message never
        # saw): nothing to fold the row into, so it is dropped rather than shown
        # as a second agent.
        return
    review = block.phase("review")
    review.status = "reviewing"
    review.reviewer = str(payload.get("agent") or "").strip()
    review.run_id = str(payload.get("run_id") or "")
    review.task_id = str(payload.get("task_id") or "")


def _status_from(raw: Any) -> str:
    value = str(raw or "").strip().upper()
    if value in _SUCCEEDED:
        return "done"
    if value in _CANCELLED:
        return "cancelled"
    return "failed"


def _worker_handler(status: str):
    def handler(tracker: StatusTracker, state: _RunState, payload: dict[str, Any], now: float) -> None:
        parent = tracker._producer_task(payload.get("task_id"))
        if parent is not None:
            # A reviewer's run names the producer's review row; its terminal event
            # says nothing new, because the row is settled by `review_verdict` /
            # `reviewer_failed`, not by the review worker finishing.
            if status == "current":
                _reviewer_running(tracker, state, payload, parent)
            return
        block = tracker._block(state, payload.get("agent"), payload.get("task_id"))
        if status == "queued":
            tracker._queue(block, payload, now)
        elif status == "current":
            tracker._start(block, payload, now)
        else:
            tracker._finish(block, status, payload, now)

    return handler


_HANDLERS: dict[str, Callable[[StatusTracker, _RunState, dict[str, Any], float], None]] = {
    "run_created": _h_run_created,
    "run_dispatched": _h_run_dispatched,
    "task_started": _h_task_started,
    "task_blocked": _h_task_blocked,
    "task_settled": _h_task_settled,
    "worker_interrupted": _h_worker_interrupted,
    "review_verdict": _h_review_verdict,
    "reviewer_failed": _h_reviewer_failed,
    "run_finished": _h_run_finished,
    "worker_queued": _worker_handler("queued"),
    "worker_running": _worker_handler("current"),
    "worker_succeeded": _worker_handler("done"),
    "worker_failed": _worker_handler("failed"),
    "worker_cancelled": _worker_handler("cancelled"),
    "worker_blocked": _worker_handler("blocked"),
    "worker_done": _worker_handler("done"),
}


__all__ = [
    "DEFAULT_MIN_EDIT_INTERVAL",
    "DEFAULT_MOVE_INTERVAL",
    "DEFAULT_PHRASE_INTERVAL",
    "DEFAULT_PIN_MESSAGE",
    "ROTATE_INTERVAL_SECONDS",
    "Action",
    "StatusTracker",
]

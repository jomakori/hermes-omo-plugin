"""Declared task graphs: dependencies, parallel scheduling, review cycles.

This layer sits on top of the engine's single-worker path. Hermes still owns the
conversation, the synthesis and the decision to delegate at all — the graph only
decides what may run when, and what happens when a task comes back with problems.
"""

from __future__ import annotations

import contextvars
import dataclasses
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
from uuid import uuid4

from orchestrator import session
from orchestrator.boundary import claim_boundary
from orchestrator.chains import render_hop_trail
from orchestrator.engine import _clip, _live_payload_fields, _result_field
from orchestrator.guards import GuardError
from orchestrator.models import (
    BLOCKED,
    RETRYING,
    SUCCEEDED,
    Run,
    Worker,
)
from roster import AGENTS

REVIEW_AGENT = "momus"

# A dependent task receives its dependencies' results as context. Bounded: the
# handoff rides next to the worker's persona in the same context window.
_HANDOFF_PER_DEP_CHARS = 1500
_HANDOFF_TOTAL_CHARS = 6000

# The reviewer must answer in a shape the scheduler can read; a verdict buried in
# prose would make the retry decision a guess.
REVIEW_INSTRUCTION = (
    "Review the work above as an internal critic. Reply with JSON only, no prose: "
    '{"verdict": "pass"|"problems", "problems": ["<what is wrong>", ...]}'
)


def _literal_prefix(pattern: str) -> str:
    """Everything before the glob's first wildcard char (*, ?, or [)."""
    cut = min((i for i in (pattern.find(c) for c in "*?[") if i != -1), default=len(pattern))
    return pattern[:cut]


def _hop_note(worker: Worker) -> str:
    """The whole chain walk, in order, as ``model (reason) -> model (reason)...``.

    Empty when the primary served the work outright. See
    ``orchestrator.chains.render_hop_trail`` for the exact format.
    """
    return render_hop_trail(worker.hop_history)


class TaskGraph:
    """Validate, schedule and collect a declared dependency graph."""

    def __init__(
        self,
        engine: Any,
        tasks: list[dict[str, Any]],
        *,
        goal: str = "",
        review: bool = False,
        max_parallel: int | None = None,
        max_review_cycles: int | None = None,
    ) -> None:
        self.engine = engine
        self.tasks = self._normalize(tasks)
        self.goal = goal or (self.tasks[0]["prompt"][:60] if self.tasks else "task graph")
        self.review = review
        self.max_parallel = max(1, int(max_parallel or engine._config("max_parallel", 4)))
        cycles = engine._config("max_review_cycles", 1) if max_review_cycles is None else max_review_cycles
        self.max_review_cycles = max(0, int(cycles))
        self._validate()

    # ── validation ────────────────────────────────────────────────────
    @staticmethod
    def _normalize(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not isinstance(tasks, list) or not tasks:
            raise GuardError("tasks must be a non-empty list of task objects.")
        normalized = []
        for index, raw in enumerate(tasks):
            if not isinstance(raw, dict):
                raise GuardError(f"task {index} is not an object.")
            prompt = str(raw.get("prompt") or "").strip()
            if not prompt:
                raise GuardError(f"task {raw.get('id') or index} has no prompt.")
            agent_name = raw.get("agent")
            category = raw.get("category")
            if bool(agent_name) == bool(category):
                raise GuardError(f"task {raw.get('id') or index} needs exactly one of agent or category.")
            deps = raw.get("depends_on") or []
            if not isinstance(deps, list):
                raise GuardError(f"task {raw.get('id') or index} has non-list depends_on.")
            normalized.append(
                {
                    "id": str(raw.get("id") or f"task-{index + 1}"),
                    "agent": agent_name,
                    "category": category,
                    "prompt": prompt,
                    # Optional, caller-declared: the work's own short name, shown
                    # as `TICKET · title` on the live status message instead of a
                    # fragment derived from the raw prompt.
                    "title": str(raw.get("title") or "").strip(),
                    "depends_on": [str(d) for d in deps],
                    # Declared by a reconciler: report on the work even when a
                    # dependency failed, instead of being blocked by it.
                    "runs_on_failure": bool(raw.get("runs_on_failure")),
                    "parent_id": str(raw.get("parent_id") or ""),
                    # Optional, caller-declared: globs this task writes to. Lets the
                    # graph catch two concurrent tasks about to clobber each other's
                    # output before either one launches.
                    "write_paths": [str(p) for p in (raw.get("write_paths") or [])],
                }
            )
        return normalized

    def _validate(self) -> None:
        ids = [t["id"] for t in self.tasks]
        if len(set(ids)) != len(ids):
            raise GuardError("task ids must be unique.")
        known = set(ids)
        for task in self.tasks:
            for dep in task["depends_on"]:
                if dep not in known:
                    raise GuardError(f"task {task['id']} depends on unknown task {dep}.")
                if dep == task["id"]:
                    raise GuardError(f"task {task['id']} depends on itself.")
        # Kahn: a cycle would otherwise schedule nothing and look like a hang.
        remaining = {t["id"]: set(t["depends_on"]) for t in self.tasks}
        while remaining:
            ready = [tid for tid, deps in remaining.items() if not (deps & set(remaining))]
            if not ready:
                raise GuardError("task graph has a cycle: " + ", ".join(sorted(remaining)))
            for tid in ready:
                remaining.pop(tid)
        self._check_write_path_overlap()

    def _check_write_path_overlap(self) -> None:
        """Two tasks that may run concurrently must not declare overlapping write_paths.

        "Concurrent" means neither is a transitive dependency of the other —
        the same ordering the scheduler itself uses to decide what may overlap.
        Tasks without write_paths are untouched by this check (current behaviour).
        """
        deps_by_id = {t["id"]: set(t["depends_on"]) for t in self.tasks}
        ancestor_cache: dict[str, set[str]] = {}

        def ancestors_of(tid: str) -> set[str]:
            if tid in ancestor_cache:
                return ancestor_cache[tid]
            seen: set[str] = set()
            stack = list(deps_by_id[tid])
            while stack:
                dep = stack.pop()
                if dep in seen:
                    continue
                seen.add(dep)
                stack.extend(deps_by_id[dep])
            ancestor_cache[tid] = seen
            return seen

        writers = [t for t in self.tasks if t["write_paths"]]
        for i, a in enumerate(writers):
            for b in writers[i + 1 :]:
                if b["id"] in ancestors_of(a["id"]) or a["id"] in ancestors_of(b["id"]):
                    continue  # ordered by a dependency path: never runs concurrently
                # Overlap: one glob's literal prefix (text before its first */?/[) starts the other's.
                if any(
                    _literal_prefix(pa).startswith(_literal_prefix(pb))
                    or _literal_prefix(pb).startswith(_literal_prefix(pa))
                    for pa in a["write_paths"]
                    for pb in b["write_paths"]
                ):
                    raise GuardError(
                        f"tasks {a['id']} and {b['id']} run concurrently and have overlapping write_paths."
                    )

    # ── scheduling ────────────────────────────────────────────────────
    def run(self) -> dict[str, Any]:
        """Build the run, execute it to completion, and report what happened."""
        run = self.build()
        self.execute(run)
        return self._payload(run)

    def build(self) -> Run:
        """Declare the run and its workers without launching any of them.

        Split out of ``run()`` so a background dispatch can hand the caller a
        ``run_id`` before the first launch: the record is what the caller polls,
        and it has to exist while the work is still pending.
        """
        engine = self.engine
        # The graph is dispatched from the caller's turn, so the session id is
        # resolved here rather than inside a worker thread (ContextVars would not
        # carry it there, and the whole graph belongs to the one session anyway).
        run = Run(run_id=f"omo_{uuid4().hex[:8]}", goal=self.goal, session_id=session.current_session_id())
        engine._open_transcript(run, title=self.goal)
        for task in self.tasks:
            name, chain = engine._resolve_target(target=task["agent"], category=task["category"], parent_agent=None)
            chain = tuple(engine._normalize_model(model) or model for model in chain)
            worker = Worker(
                run_id=run.run_id,
                agent_name=name,
                task=task["prompt"],
                chain=chain,
                title=task["title"],
                model=chain[0] if chain else None,
                task_id=task["id"],
                depends_on=tuple(task["depends_on"]),
                runs_on_failure=bool(task.get("runs_on_failure")),
                parent_id=task["parent_id"],
            )
            run.workers.append(worker)
        # Where the session's replies land, captured before the worker threads run.
        session.apply_route(run, session.current_route())
        with engine._runs_lock:
            engine.runs[run.run_id] = run
        engine._persist()
        engine._progress(
            "run_created",
            {
                "run_id": run.run_id,
                "goal": run.goal,
                "review": bool(self.review),
                "workers": [
                    {
                        "agent": w.agent_name,
                        "task_id": w.task_id,
                        "task": w.task,
                        "title": w.title,
                        "display": (AGENTS[w.agent_name].display if w.agent_name in AGENTS else w.agent_name),
                    }
                    for w in run.workers
                ],
            },
        )
        return run

    def execute(self, run: Run) -> None:
        """Drive ``run``'s schedule to completion, in this thread."""
        engine = self.engine
        workers: dict[str, Worker] = {worker.task_id: worker for worker in run.workers}

        pending = set(workers)
        settled: dict[str, bool] = {}
        with ThreadPoolExecutor(max_workers=self.max_parallel) as pool:
            in_flight: dict[Any, str] = {}
            while pending:
                for task_id in [t for t in list(pending) if all(d in settled for d in workers[t].depends_on)]:
                    worker = workers[task_id]
                    pending.discard(task_id)
                    if any(settled[dep] is False for dep in worker.depends_on) and not worker.runs_on_failure:
                        worker.status = BLOCKED
                        worker.error = "dependency failed"
                        worker.finished_at = time.time()
                        settled[task_id] = False
                        engine._persist()
                        # Name the dependency the block is waiting on: "waiting on
                        # prometheus" is the reader's signal, "dependency failed"
                        # is only the record's.
                        waiting = [dep for dep in worker.depends_on if settled.get(dep) is False]
                        cause = f"waiting on {', '.join(waiting)}" if waiting else "dependency failed"
                        engine._progress("task_blocked", {**self._task_event(run, worker), "cause": cause})
                        continue
                    # Threads do not inherit ContextVars, and the host resolves the
                    # active parent session from one (agent/subagent_lifecycle), so a
                    # bare submit has every launch refused with "No active Hermes
                    # parent session is available." Run each task inside a copy of the
                    # caller's context.
                    in_flight[pool.submit(contextvars.copy_context().run, self._run_one, run, worker)] = task_id
                    engine._progress("task_started", self._task_event(run, worker))
                if not in_flight:
                    # Nothing runnable and nothing running: the remainder is blocked
                    # behind a failure (cycles are rejected in _validate).
                    for task_id in pending:
                        worker = workers[task_id]
                        worker.status = BLOCKED
                        worker.error = "dependency unresolved"
                        worker.finished_at = time.time()
                        settled[task_id] = False
                        engine._progress(
                            "task_blocked",
                            {**self._task_event(run, worker), "cause": "dependency unresolved"},
                        )
                    engine._persist()
                    pending.clear()
                    break
                for future in as_completed(list(in_flight)):
                    task_id = in_flight.pop(future)
                    settled[task_id] = workers[task_id].status == SUCCEEDED
                    engine._progress("task_settled", self._task_event(run, workers[task_id]))
                    break  # re-evaluate readiness after each completion
        engine._persist()
        engine._progress(
            "run_finished",
            {"run_id": run.run_id, "goal": run.goal, "status": self._payload(run).get("status")},
        )

    @staticmethod
    def _task_event(run: Run, worker: Worker) -> dict[str, Any]:
        """The payload every task progress event carries.

        Mirrors the engine's worker payload: the roster display, the serving
        model, the worker's error (so a stopped row names its reason), and the
        chain hop it fell back to all ride along for the live message.
        """
        spec = AGENTS.get(worker.agent_name)
        return {
            "run_id": run.run_id,
            "goal": run.goal,
            "agent": worker.agent_name,
            "task_id": worker.task_id,
            "task": worker.task,
            "title": worker.title,
            "run_ref": worker.task_id or run.run_id,
            "status": worker.status,
            "display": spec.display if spec is not None else worker.agent_name,
            "model": worker.model or "",
            "error": worker.error or "",
            "hop": _hop_note(worker),
            "activity_session": worker.activity_session or "",
        }

    def _run_one(self, run: Run, worker: Worker) -> None:
        engine = self.engine
        spec = AGENTS[worker.agent_name]
        request = engine._request(
            goal=worker.task,
            context=self._dependency_handoff(run, worker),
            spec=spec,
            model=worker.model,
            toolsets=None,
        )
        engine._run_sync(run, worker, request)
        if self.review and self.max_review_cycles and worker.status == SUCCEEDED:
            self._review_loop(run, worker, request)

    def _dependency_handoff(self, run: Run, worker: Worker) -> str | None:
        """What this task's dependencies produced, as its context.

        A dependent task used to launch with ``context=None``, so the one task
        asked to reconcile the others could report only what its own prompt
        said — never what the work it was reporting on actually did. Observed
        twice: the coordinator returned ``NO_DATA`` while its siblings held the
        answers, and the caller had to read the run and reconcile by hand.

        Bounded on purpose: the handoff rides in the child's context window next
        to its persona, which is clipped against the same budget.
        """
        if not worker.depends_on:
            return None
        by_id = {w.task_id: w for w in run.workers}
        blocks: list[str] = []
        for dep_id in worker.depends_on:
            dep = by_id.get(dep_id)
            if dep is None:
                continue
            summary = _clip(str(_result_field(dep.result, "summary") or ""), _HANDOFF_PER_DEP_CHARS)
            headline = dep.title or _clip(" ".join(dep.task.split()), 80) or dep_id
            lines = [f"### {dep_id} — {headline} · {dep.status}"]
            lines.append(summary or "(no summary was returned)")
            if dep.error:
                lines.append(f"error: {_clip(dep.error, _HANDOFF_PER_DEP_CHARS)}")
            blocks.append("\n".join(lines))
        if not blocks:
            return None
        text = "## Dependency results\n\n" + "\n\n".join(blocks)
        return _clip(text, _HANDOFF_TOTAL_CHARS)

    # ── review / verification ─────────────────────────────────────────
    def _review_loop(self, run: Run, worker: Worker, request: Any) -> None:
        engine = self.engine
        for cycle in range(1, self.max_review_cycles + 1):
            verdict, problems = self._review_once(run, worker)
            worker.review_verdict = verdict
            engine._progress(
                "review_verdict",
                {
                    **self._task_event(run, worker),
                    "verdict": verdict,
                    "reviewer": REVIEW_AGENT,
                    "cycle": cycle,
                },
            )
            if verdict != "problems" or not problems:
                return
            worker.review_cycles = cycle
            worker.status = RETRYING
            revised = dataclasses.replace(request, goal=f"{worker.task}\n\nREVIEW NOTES (cycle {cycle}):\n{problems}")
            engine._run_sync(run, worker, engine._with_model(revised, worker.model or ""))
            if worker.status != SUCCEEDED:
                return

    def _review_once(self, run: Run, worker: Worker) -> tuple[str, str]:
        engine = self.engine
        spec = AGENTS[REVIEW_AGENT]
        chain = tuple(engine._normalize_model(model) or model for model in spec.chain)
        reviewer = Worker(
            run_id=run.run_id,
            agent_name=REVIEW_AGENT,
            task=f"review {worker.task_id}",
            chain=chain,
            model=chain[0] if chain else None,
            task_id=f"{worker.task_id}:review",
            parent_id=worker.task_id,
        )
        run.workers.append(reviewer)
        # The review material travels as context so the run tree keeps the terse
        # label the caller can read.
        material = (
            f"TASK UNDER REVIEW:\n{worker.task}\n\n"
            f"WORKER'S OWN SUMMARY (a claim, not evidence):\n{self._result_text(worker)}\n\n"
            f"{REVIEW_INSTRUCTION}"
        )
        request = engine._request(goal=reviewer.task, context=material, spec=spec, model=reviewer.model, toolsets=None)
        engine._run_sync(run, reviewer, request)
        if reviewer.status != SUCCEEDED:
            engine._progress(
                "reviewer_failed",
                {**self._task_event(run, reviewer), "error": reviewer.error, "reviewer": REVIEW_AGENT},
            )
            return "reviewer_failed", ""
        return self._verdict(reviewer)

    @staticmethod
    def _result_text(worker: Worker) -> str:
        result = worker.result
        for attr in ("summary", "structured_payload"):
            value = getattr(result, attr, None)
            if value:
                return value if isinstance(value, str) else json.dumps(value, default=str)
        return str(result or worker.error or "")

    @classmethod
    def _verdict(cls, reviewer: Worker) -> tuple[str, str]:
        """Name the review outcome: pass, problems, or a verdict nobody could read.

        An unreadable verdict is not a pass by intent — it is recorded as
        `unparsed` so the caller can tell "reviewed and clean" from "review ran and
        said something the scheduler could not use". Both leave the task alone;
        only `problems` re-runs it.
        """

        payload = getattr(reviewer.result, "structured_payload", None)
        if payload is None:
            payload = cls._result_text(reviewer)
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except (ValueError, TypeError):
                return "unparsed", ""
        if not isinstance(payload, dict):
            return "unparsed", ""
        if str(payload.get("verdict", "")).lower() != "problems":
            return "pass", ""
        problems = payload.get("problems") or []
        text = problems if isinstance(problems, str) else "\n".join(str(p) for p in problems)
        return ("problems", text) if text else ("pass", "")

    # ── payload ───────────────────────────────────────────────────────
    def _payload(self, run: Run) -> dict[str, Any]:
        # Reviewer rows are reporting, not work: a review that failed to run leaves
        # the task's verdict as it was (see _review_once), so it must not drag the
        # run's overall status either. The row stays in the tree.
        statuses = [w.status for w in run.workers if not w.task_id.endswith(":review")]
        if all(s == SUCCEEDED for s in statuses):
            overall = "succeeded"
        elif any(s == SUCCEEDED for s in statuses):
            overall = "partial"
        else:
            overall = "failed"
        return {
            "run_id": run.run_id,
            "status": overall,
            "tree": run.tree(),
            "workers": [w.as_row() for w in run.workers],
            "results": [
                {
                    "task_id": w.task_id,
                    "status": w.status,
                    "error": w.error,
                    "review_verdict": w.review_verdict,
                    "result": w.result,
                }
                for w in run.workers
                if w.task_id and not w.task_id.endswith(":review")
            ],
            "claim_boundary": claim_boundary(),
            # Same live fields a plain dispatch payload carries: the run has one
            # transcript (opened by the engine when the graph was built), and the
            # caller of a synchronous graph reads this payload, not the record.
            **_live_payload_fields(run),
        }

"""A hop is only dead when its activity store was readable and silent.

dae7ba0 killed any hop that showed no activity within ``hop_timeout_seconds``, but
"no activity" is only evidence when a store opened: OMO workers named ``tester``,
``sisyphus`` and friends have no profile directory of their own, so the reader
returned None for a perfectly healthy hop and the deadline killed it (OKT-297).
Unknown is not silence. A readable store that stays silent is still a hang, and
that rung is still failed, benched and skipped.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from test_engine import FakeLifecycle, make_engine

from orchestrator import worker_activity
from orchestrator.chains import (
    BOUNDED_BENCH_SECONDS,
    LAYER_CLAUDE_PROXY,
    layer_benched,
    layer_benched_until,
)

HOP_DEADLINE = 0.05
CHAIN = ["claude-sonnet-5", "deepseek-v4-flash-go", "deepseek-v4-flash-direct"]


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    """Keep the live gateway store out of every read, as in the unit tests.

    Without this the shared-store candidate is the real ``<hermes_home>/state.db``,
    which holds this host's own sessions: a test about an unreadable store would
    silently read a live one and judge someone else's rows.
    """
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HERMES_PROFILES_DIR", raising=False)


class HopLifecycle(FakeLifecycle):
    """A child that streams nothing until its rung has been given its deadline."""

    def __init__(self, hang: tuple[str, ...] = (), ready_after: float = 0.0):
        super().__init__()
        self.hang = hang
        self.ready_after = ready_after
        self.rung_started = 0.0

    def launch(self, request):
        handle = super().launch(request)
        self.rung_started = time.time()
        return handle

    def wait(self, handle, *, timeout_seconds=None):
        time.sleep(0.005)

    def result(self, handle):
        if handle.model in self.hang:
            return {"ready": False}
        if time.time() - self.rung_started < self.ready_after:
            return {"ready": False}
        return {"summary": "done", "model": handle.model}


def _probe(activity: Any) -> Callable[[Any], float | None]:
    """Stand in for the engine's activity read: a constant time, or a clock."""

    def read(worker: Any) -> float | None:
        return activity() if callable(activity) else activity

    return read


def _store(profiles: Path, agent: str = "explore") -> Path:
    """A throwaway store shaped like the child's own profile state DB.

    The readable cases must judge a store this test created, never the live host
    store: the point of OKT-297 is that those are different databases.
    """
    path = profiles / agent / "state.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE sessions (id TEXT, started_at REAL)")
    conn.execute("CREATE TABLE messages (session_id TEXT, role TEXT, tool_name TEXT, tool_calls TEXT, timestamp REAL)")
    # The profile's previous work: a readable store whose pinned session (the
    # newest one at launch) has written nothing yet.
    conn.execute("INSERT INTO sessions VALUES ('seed', ?)", (time.time() + 60.0,))
    # The child's rows land after the parent's launch clock, so the seeded start
    # must not look older than the launch or the binding — and the whole hop
    # verdict — reads as unknown instead of silence.
    conn.execute("INSERT INTO messages VALUES ('seed', 'assistant', NULL, NULL, 1.0)")
    conn.commit()
    conn.close()
    return path


def _host_store(home: Path) -> Path:
    """The gateway's own ``<hermes_home>/state.db``: present, busy, unrelated."""
    (home / "profiles").mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(home / "state.db")
    conn.execute("CREATE TABLE sessions (id TEXT, started_at REAL)")
    conn.execute("CREATE TABLE messages (session_id TEXT, role TEXT, tool_name TEXT, tool_calls TEXT, timestamp REAL)")
    conn.execute("INSERT INTO sessions VALUES ('gateway-session', 1.0)")
    conn.execute("INSERT INTO messages VALUES ('gateway-session', 'assistant', 'read_file', NULL, 2.0)")
    conn.commit()
    conn.close()
    return home / "state.db"


def _engine(
    hang: tuple[str, ...],
    models: list[str],
    *,
    profiles: Path | None = None,
    ready_after: float = 0.0,
    activity: Any = None,
):
    lifecycle = HopLifecycle(hang, ready_after=ready_after)
    config: dict[str, Any] = {
        "chains": {"explore": models},
        "worker_activity_slice_seconds": 0.005,
        "hop_timeout_seconds": HOP_DEADLINE,
        "worker_stall_seconds": 0,
        "worker_timeout_seconds": 30,
    }
    if profiles is not None:
        config["activity_profiles_dir"] = str(profiles)
    _, engine = make_engine(lifecycle, config)
    engine._activity_at = _probe(activity)
    return lifecycle, engine


def test_an_unreadable_store_is_unknown_and_never_kills_a_healthy_hop(tmp_path):
    """The OKT-297 case: no store for the agent, so no verdict on its progress."""
    profiles = tmp_path / "profiles"  # no agent dir inside it at all
    lifecycle, engine = _engine((), CHAIN[:1], profiles=profiles, ready_after=HOP_DEADLINE * 6)
    assert worker_activity.activity_store("explore", profiles) is None

    started = time.time()
    out = engine.dispatch(goal="write the module", target="explore")
    elapsed = time.time() - started

    # The hop outlived its deadline and still finished on its own rung.
    assert elapsed > HOP_DEADLINE, elapsed
    assert out["status"] == "succeeded"
    assert out["model"] == CHAIN[0]
    assert lifecycle.launches == [CHAIN[0]]
    assert out["hop_history"] == [{"model": CHAIN[0], "reason": "success"}]
    # Nothing was benched: an unknown store proved nothing about the provider.
    assert layer_benched_until(LAYER_CLAUDE_PROXY) is None
    assert not layer_benched(CHAIN[0])


def test_a_persona_with_no_profile_dir_survives_a_live_host_store(tmp_path, monkeypatch):
    """No profile dir + a busy ``<hermes_home>/state.db`` is still *unknown*.

    This is the regression guard for the fallback that pinned ``tester`` to the
    gateway's own session: that store may be opened (a worker spawned by the
    gateway writes its child session there), but the host store must never answer
    for the worker unless the host tagged the row ``subagent``.
    """
    host = _host_store(tmp_path / "home")
    assert host.is_file()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HERMES_PROFILES_DIR", raising=False)
    assert worker_activity.activity_store("explore") == host
    # Readable, and still not this worker's: untagged rows are not adopted.
    assert worker_activity.session_store("explore", "gateway-session") is None
    assert worker_activity.session_at_launch("explore") is None

    lifecycle, engine = _engine((), CHAIN[:1], ready_after=HOP_DEADLINE * 6)

    started = time.time()
    out = engine.dispatch(goal="write the module", target="explore")
    elapsed = time.time() - started

    assert elapsed > HOP_DEADLINE, elapsed
    assert out["status"] == "succeeded"
    assert out["model"] == CHAIN[0]
    assert lifecycle.launches == [CHAIN[0]]
    assert layer_benched_until(LAYER_CLAUDE_PROXY) is None


def test_a_readable_store_that_stays_silent_kills_the_hop_and_names_the_deadline(tmp_path):
    profiles = tmp_path / "profiles"
    assert _store(profiles).is_file()
    lifecycle, engine = _engine((CHAIN[0],), CHAIN[:1], profiles=profiles)
    assert worker_activity.activity_store("explore", profiles) == profiles / "explore" / "state.db"

    started = time.time()
    out = engine.dispatch(goal="write the module", target="explore")
    elapsed = time.time() - started

    assert out["status"] == "failed"
    assert out["error"].startswith("HOP_TIMEOUT:")
    assert f"{CHAIN[0]} (no stream within {HOP_DEADLINE:g}s)" in out["error"]
    assert elapsed < 5, elapsed
    assert lifecycle.launches == [CHAIN[0]]
    until = layer_benched_until(LAYER_CLAUDE_PROXY)
    assert until is not None
    assert until - time.time() <= BOUNDED_BENCH_SECONDS


def test_a_readable_store_with_activity_inside_the_hop_is_left_alone(tmp_path):
    profiles = tmp_path / "profiles"
    assert _store(profiles).is_file()
    lifecycle, engine = _engine((), CHAIN[:1], profiles=profiles, ready_after=HOP_DEADLINE * 6, activity=time.time)

    started = time.time()
    out = engine.dispatch(goal="write the module", target="explore")
    elapsed = time.time() - started

    assert elapsed > HOP_DEADLINE, elapsed
    assert out["status"] == "succeeded"
    assert out["model"] == CHAIN[0]
    assert lifecycle.launches == [CHAIN[0]]
    assert layer_benched_until(LAYER_CLAUDE_PROXY) is None


def test_a_dead_rung_is_benched_and_the_walk_advances_to_the_next_hop(tmp_path):
    profiles = tmp_path / "profiles"
    assert _store(profiles).is_file()
    lifecycle, engine = _engine((CHAIN[0],), CHAIN[:2], profiles=profiles)

    started = time.time()
    out = engine.dispatch(goal="write the module", target="explore")
    elapsed = time.time() - started

    # The walk moved on and served on its next rung, bounded by the hop deadline.
    assert out["status"] == "succeeded"
    assert out["model"] == CHAIN[1]
    assert elapsed < 5, elapsed
    # The hung rung was tried once — a hop with no first byte is not resumed — and
    # the rung after it was tried next.
    assert lifecycle.launches == [CHAIN[0], CHAIN[1]]
    assert out["hop_history"] == [
        {"model": CHAIN[0], "reason": "transport"},
        {"model": CHAIN[1], "reason": "success"},
    ]
    # The whole provider layer is held out of the next walk, for a bounded window.
    until = layer_benched_until(LAYER_CLAUDE_PROXY)
    assert until is not None
    assert until - time.time() <= BOUNDED_BENCH_SECONDS
    assert layer_benched("claude-haiku-4-5")
    assert not layer_benched(CHAIN[1])


def test_every_readable_rung_hanging_fails_once_and_names_every_rung(tmp_path):
    profiles = tmp_path / "profiles"
    assert _store(profiles).is_file()
    lifecycle, engine = _engine((*CHAIN,), CHAIN, profiles=profiles)

    started = time.time()
    out = engine.dispatch(goal="write the module", target="explore")
    elapsed = time.time() - started

    assert out["status"] == "failed"
    # Bounded by one deadline per rung, not by the 30s run timeout.
    assert elapsed < 5, elapsed
    assert out["error"].startswith("HOP_TIMEOUT:")
    for model in CHAIN:
        assert f"{model} (no stream within {HOP_DEADLINE:g}s)" in out["error"]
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

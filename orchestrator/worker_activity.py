"""Read a worker's *live* tool call from its own Hermes profile state DB.

Spec T4 asks for the worker's real tool call on the activity line, not a canned
phrase, and the only place that call exists is the child session's profile store:
``<hermes home>/profiles/<agent>/state.db`` → ``messages`` (``tool_name``,
``tool_calls``, ``timestamp``).

**Worker → child-session mapping (spike result).** The launch handle the host
returns (``agent.subagent_lifecycle.SubagentHandle``) exposes ``subagent_id``,
``parent_session_id``, ``correlation_id``, ``created_at``, ``provider``,
``model``, ``role``, ``depth`` and ``capability`` — but **no child session id**,
and the child's row in ``sessions`` carries the *parent* session id, so neither
the handle nor a join names the child's session unambiguously (many workers share
the parent). The mapping therefore falls back, as the spec allows, to **the
profile's newest session at launch**: the engine captures it once, right after the
launch returns, and pins it on the worker. That is exact when one worker of an agent
runs at a time and approximate when two of the *same agent* launch within the
same instant, which the per-launch pin absorbs for every later tick.

The reader is best-effort and read-only: a missing DB, a locked DB or an unknown
session all return ``None`` so the caller keeps the canned phrase. Nothing here
raises. The emoji is resolved from the host tool registry (``status_message``),
never a hardcoded map.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from orchestrator.status_message import render_activity

# A tool call still awaiting its result is alive for this long after it began.
# Matches the hard timeout: a compile or test suite may legitimately run for many
# minutes writing nothing, and killing it there wastes the work the child did. The
# bound that matters is ``worker_timeout_seconds``; this only catches a call that
# never returns at all.
TOOL_CALL_OPEN_TTL_SECONDS = 1800.0

__all__ = [
    "activity_store",
    "make_activity_provider",
    "model_wait_abandoned",
    "profiles_root",
    "read_activity",
    "session_at_launch",
    "session_store",
    "store_candidates",
]

# The harness's own give-up text when its wait for a model call outran its patience
# before the provider ever answered (see orchestrator/engine.py's hop wait loop). This
# row is written as a plain assistant message with no tool_calls, so it is
# indistinguishable from a real (slow) answer by shape alone -- only the wording marks
# it. Matched case-insensitively because the exact phrasing varies by harness version.
_MODEL_WAIT_ABANDONED_PATTERN = re.compile(r"waiting for model response", re.IGNORECASE)


def _finite_stamp(value: Any) -> float | None:
    """Parse an epoch timestamp defensively; unparsable or non-finite is None."""
    try:
        stamp = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return stamp if math.isfinite(stamp) else None


# The argument keys that name *what* a tool call is aimed at, in the order most
# tools use them. The first present key wins; the value is what the activity line
# shows after the tool name.
_TARGET_KEYS = (
    "path",
    "file_path",
    "command",
    "query",
    "pattern",
    "url",
    "file",
    "directory",
    "target",
    "ref",
    "name",
    "prompt",
    "text",
)


def _hermes_home() -> Path | None:
    """The host's Hermes home, resolved the way the host itself resolves it."""
    try:
        from hermes_constants import get_hermes_home  # noqa: PLC0415 - host-only, optional

        return Path(get_hermes_home())
    except Exception:
        pass
    env = os.environ.get("HERMES_HOME", "").strip()
    if env:
        return Path(env)
    home = os.environ.get("HOME", "").strip()
    return Path(home) / ".hermes" if home else None


def profiles_root(profiles_dir: Any = None) -> Path | None:
    """Where the per-agent profile stores live, or None when it cannot be found."""
    if profiles_dir:
        return Path(str(profiles_dir))
    override = os.environ.get("HERMES_PROFILES_DIR", "").strip()
    if override:
        return Path(override)
    home = _hermes_home()
    return home / "profiles" if home is not None else None


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.25)
    conn.row_factory = sqlite3.Row
    return conn


def store_candidates(agent: str, profiles_dir: Any = None, profile: Any = None) -> list[Path]:
    """Every store this agent's activity could live in, in resolution order.

    Three kinds of store qualify, most specific first: the agent's own profile
    (``<profiles_root>/<agent>/state.db``), the run's profile when it names one,
    and the gateway's own store (``<hermes_home>/state.db``). A worker spawned by
    this gateway has **no profile session at all** — its child session is written
    to the gateway store with ``source = 'subagent'`` — so leaving that store out
    made every such worker look unbindable while its store still opened, which
    killed live children at the hop deadline.

    The gateway store is read under a stricter rule than the profile stores: only
    sessions the host tagged ``subagent`` may be adopted there, so a chat session
    of the operator's is never mistaken for a worker (OKT-297).
    """
    paths: list[Path] = []
    root = profiles_root(profiles_dir)
    name = str(agent or "").strip()
    if name and root is not None:
        paths.append(root / name / "state.db")
    run_profile = str(profile or "").strip()
    if run_profile and root is not None:
        paths.append(root / run_profile / "state.db")
    shared = _shared_store()
    if shared is not None:
        paths.append(shared)
    ordered: list[Path] = []
    for path in paths:
        if path not in ordered:
            ordered.append(path)
    return ordered


def _shared_store() -> Path | None:
    """The gateway's own state store — where this host writes subagent sessions."""
    home = _hermes_home()
    return home / "state.db" if home is not None else None


def activity_store(agent: str, profiles_dir: Any = None, profile: Any = None) -> Path | None:
    """The first store that actually opens for this agent, or None when none does.

    None means the store is *unknown*, never that the worker is silent: a caller
    judging liveness must not read it as a stall.
    """
    for path in store_candidates(agent, profiles_dir, profile):
        if not path.is_file():
            continue
        try:
            with contextlib.closing(_connect(path)) as conn:
                conn.execute("SELECT 1 FROM messages LIMIT 1").fetchone()
        except Exception:
            continue
        return path
    return None


def session_at_launch(agent: str, profiles_dir: Any = None, since: float = 0.0, profile: Any = None) -> str | None:
    """The agent profile's newest session id, or None when it cannot be read.

    The spike (module docstring) proved the launch handle names no child session,
    so this is the mapping: captured once, at launch, and pinned on the worker.

    In the gateway store only ``source = 'subagent'`` rows qualify — that store
    also holds the operator's own chats, and adopting one of those would report a
    stranger's tool call as this worker's activity. Profile stores keep the looser
    rule (any session started at or after the launch), because they hold the
    worker's own CLI/GUI sessions and nothing else.
    """
    shared = _shared_store()
    for path in store_candidates(agent, profiles_dir, profile):
        if not _opens(path):
            continue
        try:
            with contextlib.closing(_connect(path)) as conn:
                opened = _newest_session(conn, since, only_subagents=path == shared)
                if opened:
                    return opened
        except Exception:
            continue
    return None


def _opens(path: Path) -> bool:
    """Whether a store file exists and answers a trivial read."""
    if not path.is_file():
        return False
    try:
        with contextlib.closing(_connect(path)) as conn:
            conn.execute("SELECT 1 FROM messages LIMIT 1").fetchone()
        return True
    except Exception:
        return False


def _newest_session(conn: sqlite3.Connection, since: float, *, only_subagents: bool) -> str | None:
    """The newest session row at or after ``since``, subagent rows first."""
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(sessions)")}
    has_source = "source" in columns
    if only_subagents and not has_source:
        # An untagged shared store cannot prove a row is a worker's session.
        return None
    where = "id IS NOT NULL AND id != '' AND started_at >= ?"
    if only_subagents and has_source:
        where += " AND source = 'subagent'"
    order = "(CASE WHEN source = 'subagent' THEN 0 ELSE 1 END), started_at DESC" if has_source else "started_at DESC"
    row = conn.execute(f"SELECT id FROM sessions WHERE {where} ORDER BY {order} LIMIT 1", (since,)).fetchone()
    if row and row[0]:
        return str(row[0])
    if only_subagents:
        # A session the host has not tagged yet is not evidence of anything else.
        return None
    # A profile with no ``sessions`` row (older store) still has messages.
    row = conn.execute(
        "SELECT session_id FROM messages WHERE timestamp >= ? ORDER BY timestamp DESC LIMIT 1",
        (since,),
    ).fetchone()
    return str(row[0]) if row and row[0] else None


def session_store(agent: str, session: str, profiles_dir: Any = None, profile: Any = None) -> Path | None:
    """The store that actually holds this session's rows, or None when none does.

    Picking the first store that *opens* is not enough: an agent profile can carry
    an old session while the worker's own child session lives in the gateway store,
    and reading the wrong file reports "no activity" for a child that is working.
    """
    for path in store_candidates(agent, profiles_dir, profile):
        if not _opens(path):
            continue
        try:
            with contextlib.closing(_connect(path)) as conn:
                row = conn.execute("SELECT 1 FROM messages WHERE session_id = ? LIMIT 1", (session,)).fetchone()
                if row is None:
                    continue
                if path == _shared_store() and not _is_subagent(conn, session):
                    continue
                return path
        except Exception:
            continue
    return None


def _is_subagent(conn: sqlite3.Connection, session: str) -> bool:
    """Whether the host tagged this session as a subagent child in the shared store."""
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(sessions)")}
    if "source" not in columns:
        return False
    row = conn.execute("SELECT source FROM sessions WHERE id = ? LIMIT 1", (session,)).fetchone()
    return bool(row and str(row[0]) == "subagent")


def read_activity(agent: str, session_id: str, profiles_dir: Any = None, profile: Any = None) -> tuple[str, str] | None:
    """The session's newest tool call as ``(tool_name, target)``, or None.

    An assistant row carrying ``tool_calls`` is the authoritative "this is what
    the worker is doing"; a bare ``tool_name`` row (the result) is the fallback
    when the assistant row has already been compacted away.
    """
    session = str(session_id or "").strip()
    if not session:
        return None
    path = session_store(agent, session, profiles_dir, profile)
    if path is None:
        return None
    try:
        with contextlib.closing(_connect(path)) as conn:
            row = conn.execute(
                "SELECT tool_calls FROM messages "
                "WHERE session_id = ? AND tool_calls IS NOT NULL AND tool_calls != '' "
                "ORDER BY timestamp DESC LIMIT 1",
                (session,),
            ).fetchone()
            if row is not None:
                pair = _from_tool_calls(row[0])
                if pair is not None:
                    return pair
            row = conn.execute(
                "SELECT tool_name FROM messages "
                "WHERE session_id = ? AND tool_name IS NOT NULL AND tool_name != '' "
                "ORDER BY timestamp DESC LIMIT 1",
                (session,),
            ).fetchone()
            if row is not None and row[0]:
                return str(row[0]), ""
    except Exception:
        return None
    return None


def last_message_at(agent: str, session_id: str, profiles_dir: Any = None, profile: Any = None) -> float | None:
    """When the session last wrote a message, as an epoch second, or None.

    This is the watchdog's only honest liveness signal: a child that is still
    working keeps appending rows, and a child that is stuck stops. None means
    the store could not be read — the caller must then fall back to the hard
    timeout rather than treating silence as a stall.
    """
    session = str(session_id or "").strip()
    if not session:
        return None
    path = session_store(agent, session, profiles_dir, profile)
    if path is None:
        return None
    try:
        with contextlib.closing(_connect(path)) as conn:
            row = conn.execute(
                "SELECT MAX(timestamp) FROM messages WHERE session_id = ?",
                (session,),
            ).fetchone()
    except Exception:
        return None
    if row is None or row[0] is None:
        return None
    return _finite_stamp(row[0])


def open_tool_call_at(agent: str, session_id: str, profiles_dir: Any = None, profile: Any = None) -> float | None:
    """When the session's newest message is a tool call still awaiting its result, else None.

    A call writes its assistant row when issued and nothing until it returns, so
    a long CI or test wait is silent in ``messages`` while it is in flight.
    """
    session = str(session_id or "").strip()
    path = session_store(agent, session, profiles_dir, profile) if session else None
    if path is None:
        return None
    try:
        with contextlib.closing(_connect(path)) as conn:
            row = conn.execute(
                "SELECT role, tool_calls, timestamp FROM messages WHERE session_id = ? "
                "ORDER BY timestamp DESC, rowid DESC LIMIT 1",
                (session,),
            ).fetchone()
    except Exception:
        return None
    if row is None or row[0] != "assistant" or not row[1] or row[2] is None:
        return None
    return _finite_stamp(row[2])


def reply_pending(agent: str, session_id: str, profiles_dir: Any = None, profile: Any = None) -> bool:
    """Whether the session's newest message leaves the model owing a reply.

    A tool call writes its result row and then the child thinks — generating one long
    answer writes nothing at all until it lands. Judged by message timestamps alone that
    silence is indistinguishable from a hang, so a single slow generation used to be
    killed at the stall bound. A newest row that is a tool result (or the launching turn)
    means the model is mid-answer: no stall, and the hard timeout stays the only bound.
    """
    session = str(session_id or "").strip()
    path = session_store(agent, session, profiles_dir, profile) if session else None
    if path is None:
        return False
    try:
        with contextlib.closing(_connect(path)) as conn:
            row = conn.execute(
                "SELECT role FROM messages WHERE session_id = ? ORDER BY timestamp DESC, rowid DESC LIMIT 1",
                (session,),
            ).fetchone()
    except Exception:
        return False
    if row is None or not row[0]:
        return False
    return str(row[0]) != "assistant"


def model_wait_abandoned(agent: str, session_id: str, profiles_dir: Any = None, profile: Any = None) -> float | None:
    """When the session's newest row is the harness's own give-up text, else None.

    The harness writes this row itself when its wait for a model call outran its
    patience before the provider ever answered (see the ticket evidence: a plain
    assistant row, no ``tool_calls``, body matching "waiting for model response").
    That row is neither a live tool call (``open_tool_call_at``) nor a reply the
    model still owes (``reply_pending``) -- it is proof the provider already hung
    once, so the caller must not wait out the full stall bound hoping for activity
    that this row proves already stopped. Only the newest row is checked: once a
    worker is resumed and writes something else, that is new evidence and this
    reads None again.
    """
    session = str(session_id or "").strip()
    path = session_store(agent, session, profiles_dir, profile) if session else None
    if path is None:
        return None
    try:
        with contextlib.closing(_connect(path)) as conn:
            row = conn.execute(
                "SELECT role, content, tool_calls, timestamp FROM messages WHERE session_id = ? "
                "ORDER BY timestamp DESC, rowid DESC LIMIT 1",
                (session,),
            ).fetchone()
    except Exception:
        return None
    if row is None or row[0] != "assistant" or row[1] is None or row[2] or row[3] is None:
        return None
    if not _MODEL_WAIT_ABANDONED_PATTERN.search(str(row[1])):
        return None
    return _finite_stamp(row[3])


def _from_tool_calls(raw: Any) -> tuple[str, str] | None:
    """Parse the newest ``tool_calls`` JSON into ``(tool_name, target)``."""
    try:
        calls = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except (ValueError, TypeError):
        return None
    if not isinstance(calls, list) or not calls:
        return None
    first = calls[-1] if isinstance(calls[-1], dict) else None
    if first is None:
        return None
    function = first.get("function") if isinstance(first, dict) else None
    if isinstance(function, dict):
        name = str(function.get("name") or "").strip()
        args = function.get("arguments")
    else:
        name = str(first.get("name") or "").strip()
        args = first.get("arguments")
    if not name:
        return None
    return name, _target_from_args(args)


def _target_from_args(args: Any) -> str:
    if isinstance(args, (str, bytes)):
        try:
            args = json.loads(args)
        except (ValueError, TypeError):
            return str(args)
    if not isinstance(args, dict):
        return ""
    for key in _TARGET_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())
        if isinstance(value, (int, float)):
            return str(value)
    return ""


def make_activity_provider(profiles_dir: Any = None, emoji_resolver: Any = None) -> Any:
    """Build the injected ``provider(session_id, agent) -> str | None``.

    The returned callable formats ``{emoji} {tool} {target}`` (emoji from the host
    registry), bounded to ~48 chars, or None when nothing is observable yet — so
    the tracker falls back to the canned phrase and the line is never blank.
    """

    def provider(session_id: str, agent: str) -> str | None:
        pair = read_activity(agent, session_id, profiles_dir)
        if pair is None:
            return None
        tool, target = pair
        return render_activity(tool, target, emoji_resolver=emoji_resolver) or None

    return provider

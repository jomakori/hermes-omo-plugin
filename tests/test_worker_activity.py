"""The activity reader: profile state DB -> the worker's real tool call.

No host, no gateway: a throwaway sqlite file shaped like the Hermes profile store
(``sessions`` + ``messages``) is enough to pin the read, the target extraction and
the missing/locked-DB fallback that keeps the canned phrase.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from orchestrator.worker_activity import (
    make_activity_provider,
    model_wait_abandoned,
    read_activity,
    reply_pending,
    session_at_launch,
    store_candidates,
)


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    """Keep the real host store out of every read: HERMES_HOME points at a throwaway dir."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HERMES_PROFILES_DIR", raising=False)


def _profile(tmp_path, agent="hephaestus", *, sessions=(), messages=()):
    root = tmp_path / "profiles"
    db = root / agent / "state.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE sessions (id TEXT, started_at REAL)")
    conn.execute("CREATE TABLE messages (session_id TEXT, tool_name TEXT, tool_calls TEXT, timestamp REAL)")
    conn.executemany("INSERT INTO sessions VALUES (?, ?)", sessions)
    conn.executemany("INSERT INTO messages VALUES (?, ?, ?, ?)", messages)
    conn.commit()
    conn.close()
    return root


def test_session_at_launch_reads_the_newest_session(tmp_path):
    root = _profile(
        tmp_path,
        sessions=[("old", 1.0), ("newest", 3.0), ("middle", 2.0)],
        messages=[("newest", None, None, 5.0)],
    )
    assert session_at_launch("hephaestus", root) == "newest"


def test_session_at_launch_falls_back_to_message_timestamps(tmp_path):
    root = _profile(tmp_path, sessions=[], messages=[("s1", None, None, 1.0), ("s2", None, None, 2.0)])
    assert session_at_launch("hephaestus", root) == "s2"


def test_read_activity_parses_the_newest_tool_call_and_its_target(tmp_path):
    args = json.dumps({"path": "orchestrator/status_message.py"})
    calls = json.dumps([{"id": "1", "function": {"name": "read_file", "arguments": args}}])
    root = _profile(tmp_path, messages=[("s1", None, calls, 10.0)])
    assert read_activity("hephaestus", "s1", root) == ("read_file", "orchestrator/status_message.py")


def test_read_activity_uses_the_newest_call_not_the_first(tmp_path):
    older = json.dumps([{"function": {"name": "search_files", "arguments": {"pattern": "old"}}}])
    newer = json.dumps([{"function": {"name": "patch", "arguments": {"path": "a.py"}}}])
    root = _profile(tmp_path, messages=[("s1", None, older, 1.0), ("s1", None, newer, 2.0)])
    assert read_activity("hephaestus", "s1", root) == ("patch", "a.py")


def test_read_activity_falls_back_to_a_tool_result_row(tmp_path):
    root = _profile(tmp_path, messages=[("s1", "kanban_complete", None, 3.0)])
    assert read_activity("hephaestus", "s1", root) == ("kanban_complete", "")


def test_read_activity_returns_none_for_an_unknown_session(tmp_path):
    root = _profile(tmp_path, messages=[("s1", None, json.dumps([{"function": {"name": "x"}}]), 1.0)])
    assert read_activity("hephaestus", "other", root) is None


def _roled_profile(tmp_path, rows, agent="hephaestus"):
    """A profile store whose messages carry the role the watchdog reads."""
    root = tmp_path / "profiles"
    db = root / agent / "state.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE sessions (id TEXT, started_at REAL)")
    conn.execute("CREATE TABLE messages (session_id TEXT, role TEXT, timestamp REAL)")
    conn.execute("INSERT INTO sessions VALUES ('s1', 1.0)")
    conn.executemany("INSERT INTO messages VALUES (?, ?, ?)", rows)
    conn.commit()
    conn.close()
    return root


def test_reply_pending_while_the_model_owes_an_answer(tmp_path):
    """A tool result writes its row and then the child thinks: that silence is not a stall."""
    root = _roled_profile(tmp_path, [("s1", "tool", 10.0)])
    assert reply_pending("hephaestus", "s1", root) is True


def test_reply_not_pending_once_the_answer_lands(tmp_path):
    root = _roled_profile(tmp_path, [("s1", "tool", 10.0), ("s1", "assistant", 20.0)])
    assert reply_pending("hephaestus", "s1", root) is False


def test_reply_pending_is_false_without_a_readable_store(tmp_path):
    assert reply_pending("ghost", "s1", tmp_path / "profiles") is False


def test_missing_profile_db_is_none(tmp_path):
    assert session_at_launch("ghost", tmp_path / "profiles") is None
    assert read_activity("ghost", "s1", tmp_path / "profiles") is None


def test_a_live_host_store_never_stands_in_for_a_missing_profile(tmp_path, monkeypatch):
    """OKT-297: a chat session in the shared store is never adopted as a worker's.

    The gateway store holds the operator's own sessions, so a persona with no
    profile directory still binds nothing — and an untagged store cannot prove a
    row is a worker's either.
    """
    home = tmp_path / "home"
    (home / "profiles").mkdir(parents=True)
    conn = sqlite3.connect(home / "state.db")
    conn.execute("CREATE TABLE sessions (id TEXT, started_at REAL)")
    conn.execute("CREATE TABLE messages (session_id TEXT, tool_name TEXT, tool_calls TEXT, timestamp REAL)")
    conn.execute("INSERT INTO sessions VALUES ('gateway-session', 1.0)")
    conn.execute("INSERT INTO messages VALUES ('gateway-session', 'read_file', NULL, 2.0)")
    conn.commit()
    conn.close()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_PROFILES_DIR", raising=False)

    assert store_candidates("ghost") == [home / "profiles" / "ghost" / "state.db", home / "state.db"]
    assert session_at_launch("ghost") is None
    assert read_activity("ghost", "gateway-session") is None


def _tagged_home(tmp_path, monkeypatch, sessions):
    """A gateway store with a ``source`` column and the given session rows."""
    home = tmp_path / "home"
    (home / "profiles").mkdir(parents=True)
    conn = sqlite3.connect(home / "state.db")
    conn.execute("CREATE TABLE sessions (id TEXT, started_at REAL, source TEXT)")
    conn.execute("CREATE TABLE messages (session_id TEXT, tool_name TEXT, tool_calls TEXT, timestamp REAL)")
    conn.executemany("INSERT INTO sessions VALUES (?, ?, ?)", sessions)
    conn.commit()
    conn.close()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_PROFILES_DIR", raising=False)
    return home


def test_a_subagent_session_in_the_gateway_store_is_adopted(tmp_path, monkeypatch):
    """A worker spawned by this gateway writes no profile session; its child session is tagged subagent."""
    _tagged_home(
        tmp_path,
        monkeypatch,
        [("child", 5.0, "subagent"), ("operator-chat", 9.0, "discord")],
    )
    root = _profile(tmp_path, sessions=[("stale", 1.0)])

    assert session_at_launch("hephaestus", root, since=4.0) == "child"
    assert session_at_launch("hephaestus", root, since=6.0) is None


def test_an_operator_chat_session_is_never_adopted(tmp_path, monkeypatch):
    _tagged_home(tmp_path, monkeypatch, [("operator-chat", 9.0, "discord")])

    assert session_at_launch("ghost", since=1.0) is None


def test_read_activity_reads_through_to_the_gateway_store(tmp_path, monkeypatch):
    calls = json.dumps([{"function": {"name": "patch", "arguments": {"path": "orchestrator/engine.py"}}}])
    home = _tagged_home(tmp_path, monkeypatch, [("child", 5.0, "subagent")])
    conn = sqlite3.connect(home / "state.db")
    conn.execute("INSERT INTO messages VALUES ('child', NULL, ?, 6.0)", (calls,))
    conn.commit()
    conn.close()
    root = _profile(tmp_path, sessions=[("stale", 1.0)], messages=[("stale", "read_file", None, 1.5)])

    assert session_at_launch("hephaestus", root, since=4.0) == "child"
    assert read_activity("hephaestus", "child", root) == ("patch", "orchestrator/engine.py")


def test_make_provider_reads_the_db_and_formats_the_line(tmp_path):
    calls = json.dumps([{"function": {"name": "patch", "arguments": {"path": "a/b.py"}}}])
    root = _profile(tmp_path, messages=[("s1", None, calls, 1.0)])

    def resolver(name, default):
        return {"patch": "\U0001f527"}.get(name, default)

    provider = make_activity_provider(profiles_dir=root, emoji_resolver=resolver)
    assert provider("s1", "hephaestus") == "\U0001f527 patch a/b.py"
    # Nothing observable yet -> None, so the tracker keeps the canned phrase.
    assert provider("missing-session", "hephaestus") is None


def test_session_at_launch_ignores_sessions_older_than_the_launch(tmp_path):
    root = _profile(tmp_path, sessions=[("old", 1.0)], messages=[("old", None, None, 1.0)])
    assert session_at_launch("hephaestus", root, since=2.0) is None
    assert session_at_launch("hephaestus", root, since=0.5) == "old"


# ── the harness's own give-up row ────────────────────────────────────────────
#
# When the provider stops answering, the harness eventually stops waiting and writes
# ``Operation interrupted: waiting for model response (155.0s elapsed).`` as a plain
# assistant row. By shape it is indistinguishable from a finished (slow) answer, so a
# watchdog that only reads shapes waits out the whole stall bound on a run that is
# already dead. Only the wording marks it, and only the newest row counts.

GIVE_UP_TEXT = "Operation interrupted: waiting for model response (155.0s elapsed)."


def _rich_profile(tmp_path, rows):
    """A store with the real ``role``/``content`` columns, at the profile path."""
    root = tmp_path / "profiles"
    db = root / "hephaestus" / "state.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, "
        "content TEXT, tool_calls TEXT, timestamp REAL)"
    )
    conn.executemany(
        "INSERT INTO messages (session_id, role, content, tool_calls, timestamp) VALUES (?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()
    return root


def test_the_harness_give_up_row_reads_as_an_abandoned_model_wait(tmp_path):
    root = _rich_profile(
        tmp_path,
        [
            ("s", "assistant", None, json.dumps([{"function": {"name": "read_file", "arguments": {}}}]), 10.0),
            ("s", "tool", '{"output": "ok"}', None, 11.0),
            ("s", "assistant", GIVE_UP_TEXT, None, 42.0),
        ],
    )
    assert model_wait_abandoned("hephaestus", "s", root) == 42.0


def test_a_finished_answer_is_not_an_abandoned_model_wait(tmp_path):
    root = _rich_profile(tmp_path, [("s", "assistant", "Here is the fix, applied and tested.", None, 42.0)])
    assert model_wait_abandoned("hephaestus", "s", root) is None


def test_an_open_tool_call_is_not_an_abandoned_model_wait(tmp_path):
    calls = json.dumps([{"function": {"name": "terminal", "arguments": {"command": "cargo test"}}}])
    root = _rich_profile(tmp_path, [("s", "assistant", GIVE_UP_TEXT, calls, 42.0)])
    assert model_wait_abandoned("hephaestus", "s", root) is None, (
        "a row that carries a tool call is an open call, which has its own TTL"
    )


def test_an_older_give_up_row_is_forgotten_once_the_child_writes_again(tmp_path):
    root = _rich_profile(
        tmp_path,
        [
            ("s", "assistant", GIVE_UP_TEXT, None, 20.0),
            ("s", "tool", '{"output": "ok"}', None, 30.0),
        ],
    )
    assert model_wait_abandoned("hephaestus", "s", root) is None, (
        "only the newest row counts: work after the give-up row is new evidence"
    )


def test_an_unknown_session_is_not_an_abandoned_model_wait(tmp_path):
    root = _rich_profile(tmp_path, [("s", "assistant", GIVE_UP_TEXT, None, 20.0)])
    assert model_wait_abandoned("hephaestus", "other", root) is None

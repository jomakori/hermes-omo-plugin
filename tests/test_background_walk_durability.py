"""A background walk must outlive the loop the tool handler ran on.

Hermes serves an async tool handler on a loop it closes the moment the handler
returns, and the plugin ctx carries no ``spawn_task`` to hand the work to
instead. Scheduling the walk with ``ensure_future`` there left the task on that
dying loop: the transcript stopped at the launch rows while the run reported
RUNNING forever, with no exception anywhere. Every existing test injects a fake
``spawn_task``, so the branch the gateway actually takes had no coverage.
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from test_engine import FakeHandle, request_factory

from orchestrator import live_transcript
from orchestrator.chains import ChainResolver
from orchestrator.engine import OmoEngine


class SlowLifecycle:
    """A child that takes a slice to answer, the way a real turn does."""

    def __init__(self):
        self.launches = []

    def launch(self, request):
        self.launches.append(request.model)
        return FakeHandle(request.model)

    def wait(self, handle, *, timeout_seconds=None):
        time.sleep(0.02)
        return {"done": True}

    def result(self, handle):
        return {"summary": "done", "model": handle.model}

    def status_of(self, handle):
        return True

    def cancel(self, handle, *, reason=""):
        return None


class CtxWithoutSpawn:
    """The ctx shape the host builds: every seam but ``spawn_task``."""

    def __init__(self, lifecycle, config=None):
        self.subagent_lifecycle = lifecycle
        self._config = config or {}

    def get_config(self, key, default=None):
        return self._config.get(key, default)

    def emit(self, event, payload=None):
        pass


@pytest.fixture()
def live_dir(tmp_path, monkeypatch):
    path = tmp_path / "live"
    monkeypatch.setattr(live_transcript, "DEFAULT_LIVE_DIR", str(path))
    return path


def _dispatch_on_a_discarded_loop(engine):
    """Dispatch from a handler whose loop is thrown away the moment it answers.

    That is the shape a plugin tool gets: the handler runs on a private loop that
    is closed when it returns, so a task queued there and not yet stepped dies
    with it.
    """
    loop = asyncio.new_event_loop()
    box = {}

    async def handler():
        box.update(engine.dispatch(goal="long job", target="explore", background=True))
        loop.stop()

    try:
        loop.run_until_complete(handler())
    except RuntimeError:
        pass  # the loop stopped before its own future resolved: expected here
    finally:
        asyncio.set_event_loop(None)
        loop.close()
    return box


def _wait_until_settled(engine, run_id, seconds=5.0):
    deadline = time.time() + seconds
    status = "QUEUED"
    while time.time() < deadline:
        status = engine.status(run_id)["workers"][0]["status"]
        if status not in ("RUNNING", "QUEUED", "PENDING", "RETRYING"):
            break
        time.sleep(0.01)
    return status


def _wait_for_kind(path, kind, seconds=5.0):
    """Read the transcript until a row of ``kind`` lands.

    Status flips before the walk flushes its terminal row, so a single read
    straight after settle can miss it.
    """
    deadline = time.time() + seconds
    rows = []
    while True:
        if path.exists():
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
            if any(row["kind"] == kind for row in rows):
                return rows
        if time.time() >= deadline:
            return rows
        time.sleep(0.01)


def test_a_background_walk_outlives_the_transient_tool_loop(live_dir):
    lifecycle = SlowLifecycle()
    engine = OmoEngine(CtxWithoutSpawn(lifecycle), lifecycle=lifecycle, request_factory=request_factory)
    engine.chains = ChainResolver({})

    out = _dispatch_on_a_discarded_loop(engine)
    assert out["status"] == "queued"

    assert _wait_until_settled(engine, out["run_id"]) == "SUCCEEDED"
    assert lifecycle.launches == ["qwen3.6-35b-local"]

    transcript = _wait_for_kind(live_dir / f"{out['run_id']}.jsonl", "result", seconds=5.0)
    kinds = [line["kind"] for line in transcript]
    assert "launch" in kinds, transcript
    # Past the launch rows: the walk ran a turn and wrote its own terminal row.
    assert kinds.index("launch") < len(kinds) - 1, transcript
    assert "result" in kinds, transcript

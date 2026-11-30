"""A bench that covers every rung is a guess, so one probe pass re-checks it.

Benches are written from turn results and lifted only by expiry, so a chain
whose every rung is benched refuses every dispatch until the clock catches up
even when the provider has already come back. The resolver therefore asks each
benched rung once: a rung that answers is lifted and the walk proceeds with it,
and a chain where none answers is refused before a single hop is paid for, with
each rung's verdict in the refusal text.
"""

from __future__ import annotations

import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from orchestrator.chains import (  # noqa: E402
    LAYER_CLAUDE_PROXY,
    LAYER_DEEPSEEK_DIRECT,
    LAYER_OPENCODE_GO,
    ChainResolver,
    bench_layer,
    layer_benched,
)
from orchestrator.health_probe import ProbeResponse  # noqa: E402

CHAIN = ["claude-sonnet-5", "deepseek-v4-flash-go", "deepseek-v4-flash-direct"]


def _benched_probe(calls: list[str], responses: dict[str, ProbeResponse]):
    """A transport that records what it was asked and answers from `responses`."""

    def probe(model: str) -> ProbeResponse:
        calls.append(model)
        return responses.get(model, ProbeResponse(status=503, message="no route"))

    return probe


def _bench_every_rung() -> None:
    bench_layer(LAYER_CLAUDE_PROXY, time.time() + 3600)
    bench_layer(LAYER_OPENCODE_GO, time.time() + 3600)
    bench_layer(LAYER_DEEPSEEK_DIRECT, time.time() + 3600)


def test_every_benched_rung_is_re_probed_and_a_healthy_one_lifts_its_bench():
    _bench_every_rung()
    calls: list[str] = []
    probe = _benched_probe(calls, {CHAIN[1]: ProbeResponse(status=200, message="ok")})

    state = ChainResolver({"chains": {"hephaestus": CHAIN}}, probe=probe).policy("hephaestus", ())

    assert state.refused_probes == ()
    # The rung that answered is lifted and leads the walk; the two that did not
    # stay benched, trailing it so the walk still has somewhere to go.
    assert state.chain == (CHAIN[1], CHAIN[0], CHAIN[2])
    # Each benched rung was asked exactly once, in configured order.
    assert calls == CHAIN
    # The bench that was lifted is gone, so the next walk does not pay for a probe.
    assert not layer_benched(CHAIN[1])


def test_refusal_names_every_rung_and_its_status_when_none_answers():
    _bench_every_rung()
    calls: list[str] = []
    probe = _benched_probe(
        calls,
        {
            CHAIN[0]: ProbeResponse(status=None, message="timeout"),
            CHAIN[1]: ProbeResponse(status=429, message="rate limited"),
            CHAIN[2]: ProbeResponse(status=503, message="upstream down"),
        },
    )

    state = ChainResolver({"chains": {"hephaestus": CHAIN}}, probe=probe).policy("hephaestus", ())

    from orchestrator.chains import refusal_message  # noqa: PLC0415

    assert tuple(probe_report.model for probe_report in state.refused_probes) == tuple(CHAIN)
    assert [probe_report.status for probe_report in state.refused_probes] == [None, 429, 503]
    message = refusal_message(state.refused_probes)
    assert message.startswith("PROVIDER_UNUSABLE")
    for model in CHAIN:
        assert model in message
    assert calls == CHAIN
    # Nothing lifted, so the benches stand.
    assert layer_benched(CHAIN[0])


def test_without_a_probe_transport_the_bench_still_governs_the_walk():
    _bench_every_rung()

    state = ChainResolver({"chains": {"hephaestus": CHAIN}}).policy("hephaestus", ())

    assert state.refused_probes == ()
    assert tuple(state.chain) == tuple(CHAIN)


def test_a_partly_benched_chain_is_not_probed():
    bench_layer(LAYER_OPENCODE_GO, time.time() + 3600)
    calls: list[str] = []
    probe = _benched_probe(calls, {CHAIN[0]: ProbeResponse(status=200, message="ok")})

    ChainResolver({"chains": {"hephaestus": CHAIN}}, probe=probe).policy("hephaestus", ())

    # One live rung already: the bench costs nothing and no provider is asked.
    assert calls == []


def test_a_qualified_rung_is_probed_by_its_bare_alias():
    """The gateway rejects `litellm/<alias>` with 400, so probing it must strip the prefix."""
    qualified = [f"litellm/{model}" for model in CHAIN]
    _bench_every_rung()
    calls: list[str] = []
    probe = _benched_probe(calls, {CHAIN[1]: ProbeResponse(status=200, message="ok")})

    state = ChainResolver({"chains": {"hephaestus": qualified}}, probe=probe).policy("hephaestus", ())

    # Every rung was asked by the alias the gateway knows, never the routing prefix.
    assert calls == CHAIN
    assert state.refused_probes == ()
    assert not layer_benched(CHAIN[1])

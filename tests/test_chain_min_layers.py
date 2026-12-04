"""Every worker walks at least three distinct provider layers.

Two rungs is one retry, not a fallback: when the Claude proxy window and the
direct DeepSeek balance refuse in the same afternoon, a two-rung chain has
nothing left and the turn dies with a healthy Go lane still configured. The
floor is enforced where chains are resolved, so a settings file that violates
it cannot silence the walk; the built-in roster chain takes over and the
refusal is recorded.

The number is judged after same-layer collapse, because that is how the walk
runs: three aliases served by two layers is a two-rung chain no matter how long
the settings list looks.

The ladder also has a shape: a paid lane (Claude proxy or Go) holds one of the
first two rungs, and the credit-free direct key closes. Direct in the middle or
at the head spends the first refusal on the key that is guaranteed to refuse
when the balance is dry, then reaches the lane that was healthy all along.
"""

from __future__ import annotations

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import roster  # noqa: E402
from orchestrator.chains import (  # noqa: E402
    MIN_CHAIN_LAYERS,
    ChainResolver,
    chain_layers,
    chain_order_problem,
    chain_problem,
    chain_shortfall,
    enforce_chain_rules,
    validate_chain_config,
)

GO = "litellm/deepseek-v4-flash-go"
DIRECT = "litellm/deepseek-v4-flash-direct"
SONNET = "litellm/claude-sonnet-5"
HAIKU = "litellm/claude-haiku-4-5"
QWEN = "litellm/qwen3.6-35b-local"


def test_floor_is_three_layers():
    assert MIN_CHAIN_LAYERS == 3


@pytest.mark.parametrize(
    "chain",
    [
        (SONNET, GO, DIRECT),
        (HAIKU, GO, DIRECT),
        (GO, HAIKU, QWEN, DIRECT),
    ],
)
def test_three_distinct_layers_is_a_walk(chain):
    assert chain_shortfall(chain) is None
    assert len(chain_layers(chain)) >= MIN_CHAIN_LAYERS


@pytest.mark.parametrize(
    "chain",
    [
        (SONNET, GO),
        (HAIKU, DIRECT),
        (SONNET, HAIKU),
    ],
)
def test_two_layers_is_refused(chain):
    problem = chain_shortfall(chain)
    assert problem is not None
    assert "needs 3" in problem


def test_same_proxy_twice_counts_as_one_layer():
    """sonnet -> haiku -> go is two layers, not three, whatever the length."""
    chain = (SONNET, HAIKU, GO)
    assert chain_layers(chain) == ("claude-proxy", "opencode-go")
    assert chain_shortfall(chain) is not None


def test_enforce_drops_a_short_override_so_the_roster_chain_stands():
    config = {"chains": {"atlas": [SONNET, HAIKU]}, "categories": {"deep": [SONNET, GO, DIRECT]}}
    refused: list[str] = []

    cleaned = enforce_chain_rules(config, on_refused=refused.append)

    assert "atlas" not in cleaned["chains"]
    assert cleaned["categories"]["deep"] == [SONNET, GO, DIRECT]
    assert len(refused) == 1
    assert "chains.atlas" in refused[0]


def test_enforce_drops_a_long_but_single_layer_override():
    config = {"chains": {"explore": [SONNET, HAIKU, "litellm/claude-opus-5"]}}
    refused: list[str] = []

    cleaned = enforce_chain_rules(config, on_refused=refused.append)

    assert cleaned["chains"] == {}
    assert "needs 3" in refused[0]


def test_the_tail_is_always_the_direct_key():
    assert chain_order_problem((SONNET, GO, DIRECT)) is None
    problem = chain_order_problem((SONNET, GO, HAIKU))
    assert problem is not None
    assert "must end on deepseek-direct" in problem


def test_direct_may_not_lead_a_ladder():
    """`quick` used to open on the drained key: a guaranteed 402 before a live lane."""
    problem = chain_order_problem((DIRECT, GO, HAIKU))
    assert problem is not None
    assert "opens on deepseek-direct" in problem


def test_a_subscription_lane_takes_the_first_or_second_rung():
    local = "litellm/qwen3.6-35b-local"
    assert chain_order_problem((QWEN, GO, DIRECT)) is None
    problem = chain_order_problem((local, QWEN, DIRECT))
    assert problem is not None
    assert "subscription lane" in problem


def test_order_and_floor_are_reported_together():
    assert chain_problem((GO, HAIKU, DIRECT)) is None
    assert chain_problem((GO, HAIKU)) is not None  # too short
    assert chain_problem((GO, HAIKU, "litellm/qwen3.6-35b-local")) is not None  # wrong tail


def test_enforce_keeps_a_compliant_override():
    config = {"chains": {"explore": [GO, HAIKU, QWEN, DIRECT]}, "categories": {"quick": [GO, HAIKU, DIRECT]}}

    assert enforce_chain_rules(config, on_refused=lambda _: pytest.fail("nothing to refuse")) == config


def test_enforce_leaves_the_rest_of_the_settings_alone():
    config = {"max_fallback_attempts": 6, "chains": None, "runtime_fallback": {"enabled": True}}

    assert enforce_chain_rules(config) == config


def test_the_enforced_map_is_what_the_resolver_walks():
    cleaned = enforce_chain_rules({"chains": {"atlas": [SONNET, HAIKU]}})
    resolver = ChainResolver(cleaned)

    assert resolver.chain_for("atlas", (SONNET, GO, DIRECT)) == (SONNET, GO, DIRECT)


def test_validate_chain_config_names_every_offender():
    config = {
        "chains": {"atlas": [SONNET, GO, DIRECT], "metis": [SONNET, DIRECT]},
        "categories": {"deep": [SONNET, GO, DIRECT], "quick": [GO, QWEN]},
    }

    problems = validate_chain_config(config)

    assert len(problems) == 2
    assert any(p.startswith("chains.metis:") for p in problems)
    assert any(p.startswith("categories.quick:") for p in problems)


def test_validate_chain_config_accepts_the_live_map():
    config = {
        "chains": {
            "atlas": [SONNET, GO, DIRECT],
            "explore": [GO, HAIKU, QWEN, DIRECT],
            "sisyphus": [GO, HAIKU, DIRECT],
        },
        "categories": {"deep": [SONNET, GO, DIRECT], "quick": [GO, HAIKU, QWEN, DIRECT]},
    }

    assert validate_chain_config(config) == ()


def test_the_shipped_roster_clears_the_floor():
    """The built-in defaults are the safety net the resolver falls back to."""
    problems = []

    for name, spec in roster.AGENTS.items():
        shortfall = chain_shortfall(spec.chain)
        if shortfall:
            problems.append(f"AGENTS.{name}: {shortfall}")

    for name, chain in roster.CATEGORIES.items():
        shortfall = chain_shortfall(chain)
        if shortfall:
            problems.append(f"CATEGORIES.{name}: {shortfall}")

    assert problems == []

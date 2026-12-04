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
    chain_shortfall,
    enforce_min_layers,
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
        (QWEN, HAIKU, GO, DIRECT),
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

    cleaned = enforce_min_layers(config, on_refused=refused.append)

    assert "atlas" not in cleaned["chains"]
    assert cleaned["categories"]["deep"] == [SONNET, GO, DIRECT]
    assert len(refused) == 1
    assert "chains.atlas" in refused[0]


def test_enforce_drops_a_long_but_single_layer_override():
    config = {"chains": {"explore": [SONNET, HAIKU, "litellm/claude-opus-5"]}}
    refused: list[str] = []

    cleaned = enforce_min_layers(config, on_refused=refused.append)

    assert cleaned["chains"] == {}
    assert "needs 3" in refused[0]


def test_enforce_keeps_a_compliant_override():
    config = {"chains": {"explore": [QWEN, GO, DIRECT]}, "categories": {"quick": [QWEN, HAIKU, GO]}}

    assert enforce_min_layers(config, on_refused=lambda _: pytest.fail("nothing to refuse")) == config


def test_enforce_leaves_the_rest_of_the_settings_alone():
    config = {"max_fallback_attempts": 6, "chains": None, "runtime_fallback": {"enabled": True}}

    assert enforce_min_layers(config) == config


def test_the_enforced_map_is_what_the_resolver_walks():
    cleaned = enforce_min_layers({"chains": {"atlas": [SONNET, HAIKU]}})
    resolver = ChainResolver(cleaned)

    assert resolver.chain_for("atlas", (SONNET, GO, DIRECT)) == (SONNET, GO, DIRECT)


def test_validate_chain_config_names_every_offender():
    config = {
        "chains": {"atlas": [SONNET, GO, DIRECT], "metis": [SONNET, DIRECT]},
        "categories": {"deep": [SONNET, GO, DIRECT], "quick": [QWEN, HAIKU]},
    }

    problems = validate_chain_config(config)

    assert len(problems) == 2
    assert any(p.startswith("chains.metis:") for p in problems)
    assert any(p.startswith("categories.quick:") for p in problems)


def test_validate_chain_config_accepts_the_live_map():
    config = {
        "chains": {
            "atlas": [SONNET, GO, DIRECT],
            "explore": [QWEN, HAIKU, GO, DIRECT],
            "sisyphus": [GO, HAIKU, DIRECT],
        },
        "categories": {"deep": [SONNET, GO, DIRECT], "quick": [QWEN, HAIKU, GO, DIRECT]},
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

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from orchestrator.health_probe import ProbeTransport, probe_once

RETRYABLE_STATUS: frozenset[int] = frozenset({400, 401, 403, 404, 408, 425, 429, 500, 502, 503, 504, 529})
NON_RETRYABLE: frozenset[str] = frozenset({"abort"})
HOP_REASON_TRANSPORT = "transport"
HOP_REASON_RATE_LIMIT = "rate_limit"
HOP_REASON_SEMANTIC = "semantic"
HOP_REASON_SUCCESS = "success"
# Credits-out is its own bucket: it is the dominant failure on this stack and it
# is not fixable by retrying or by another hop on the same drained account.
HOP_REASON_BILLING = "billing"
# A provider that answers with its own "this account cannot serve right now"
# code — GitHub Copilot's 402 `quota_exceeded` being the verified case (see
# orchestrator/health_probe.py) — is not the same claim as billing: nobody
# necessarily owes money, the account is simply unusable until its quota
# window resets (a seat-based premium-request allowance, not a balance). It
# is kept apart from HOP_REASON_BILLING so a hop dropped for this reason can
# be exempted from the stage's model-capability attempt budget (see
# engine.py) without changing behaviour for the billing bucket, whose
# counting is deliberately left as-is.
HOP_REASON_PROVIDER_UNUSABLE = "provider_unusable"
# A worker whose process exited cleanly but whose claimed branch / PR / commit
# could not be found on the remote (see orchestrator/artifact_verify.py). It is
# never produced by `classify_failure_reason`: no provider failed, the hop
# served the request. It names the one thing a plain SUCCEEDED cannot say —
# that nobody confirmed the work exists — so a reader is not handed a claim as
# though the host had watched it happen.
HOP_REASON_UNVERIFIABLE = "unverifiable"
# A hop dropped before the walk started because it is served by the same
# provider layer as the hop kept just before it. Nothing was asked of it, so it
# is not a failure and never spends the fallback budget; it rides the hop trail
# so a chain shorter than the configured one says where the rest went.
HOP_REASON_SAME_LAYER = "same_layer"
# A hop the bench had taken out of the chain but that had to go back in because
# trimming had left the walk with nowhere to fall back to (see
# `ChainResolver.policy`). It is attempted like any other hop; this reason only
# says why it was out of the chain for a while, so the trail does not read as
# though the operator's own order was respected while the bench was ignored.
HOP_REASON_BENCHED = "benched"

# --- provider layers --------------------------------------------------------
#
# A fallback hop is only a fallback when it sits in a different layer from the
# hop before it: the same key, quota or proxy behind two aliases means the
# second hop inherits the first one's refusal. `layer_of` is the table that
# decides this, and it is the only place the stack's lanes are named.
#
# `deepseek-v4-flash-go` (opencode-Go plan) and `deepseek-v4-flash-direct` (the
# direct DeepSeek key) serve the same model through different lanes, so they are
# two layers; `claude-sonnet-5` and `claude-haiku-4-5` are one proxy and one
# quota window, so they are one layer.
LAYER_CLAUDE_PROXY = "claude-proxy"
LAYER_OPENCODE_GO = "opencode-go"
LAYER_DEEPSEEK_DIRECT = "deepseek-direct"
LAYER_KILO = "kilo"

# Every worker walks at least three distinct layers. Two is not a fallback, it
# is one retry: when the Claude window and the direct key both refuse on the
# same afternoon (the 2026-12-03 shape - 500 on the shared Claude quota, 402 on
# the drained direct balance) a two-rung chain has nothing left, and the turn
# dies with a healthy Go lane configured but never reached. Three layers means
# two independent accounts still stand behind any one refusal.
MIN_CHAIN_LAYERS = 3

# The ladder has a shape as well as a length: the credit-free direct key is the
# last resort, never a mid-ladder stop and never the head, and a subscription
# lane that can still answer (Claude proxy, Go) holds one of the first two rungs
# - a local lane may lead the read-heavy ladders when one of these sits right
# behind it. A ladder that begins on the drained key pays a guaranteed 402 before
# reaching a provider that was healthy all along, which is exactly what `quick`,
# `explore` and `librarian` did.
ORDER_HEAD_LAYERS = (LAYER_CLAUDE_PROXY, LAYER_OPENCODE_GO)
ORDER_TAIL_LAYER = LAYER_DEEPSEEK_DIRECT

# Kilo serves this whole family through one gateway key, so one drained window
# covers every alias in it.
_KILO_PREFIXES = (
    "kimi-",
    "bytedance-",
    "byteplus-coding/",
    "glm-",
    "minimax-",
    "qwen",
    "gemini-",
    "gpt-",
)

# --- layer benches ----------------------------------------------------------
#
# A drained window belongs to a layer, not to one alias and not to a brand:
# claude-sonnet-5 and claude-haiku-4-5 report the same five-hour reset, so
# benching whichever alias failed first just hands the refusal to its sibling.
# Two aliases that merely share an upstream brand are *not* one layer, though —
# a Go-plan drain says nothing about the direct DeepSeek key. These benches are
# held at module level, so they are shared across walks: the next dispatch
# starts already benched rather than paying for the same dead hop again. Expiry
# is the only thing that lifts one.

_LAYER_BENCH: dict[str, float] = {}


# "You've hit your session limit - resets 10:30am (UTC)": the proxy's own words.
_RESET_CLOCK_PATTERN = re.compile(r"resets?\s+(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m", re.IGNORECASE)
# The same fact when the body carries it machine-readably.
_RESETS_AT_PATTERN = re.compile(r"resets?_?at[\"\s:=]+(\d{10,})", re.IGNORECASE)

# A quota refusal that states no reset (Copilot's monthly `quota_exceeded`) is
# benched for a bounded window rather than a guessed one: writing the seat off
# for a month would forfeit it if the window reopened sooner, so the provider
# comes back on its own and the next attempt that reaches it re-probes it.
BOUNDED_BENCH_SECONDS = 900.0

# No subscription window runs longer than hours; a parsed clock further out is
# a misread, not a schedule.
MAX_BENCH_SECONDS = 6 * 3600.0


def bare_alias(model: str) -> str:
    """The alias as the chain names it, without a `litellm/` routing prefix."""
    raw = (model or "").strip()
    while raw.lower().startswith("litellm/"):
        raw = raw[len("litellm/") :]
    return raw.lower()


def layer_of(model: str) -> str:
    """Which key/quota/proxy serves this alias - the unit a fallback must leave.

    A hop only falls back when it is served somewhere else than the hop before
    it. Two aliases on the same key (the Claude proxy's sonnet and haiku share
    one five-hour window) are one layer however different their names look; the
    DeepSeek Go plan and the direct DeepSeek key serve the same model through
    different lanes and are therefore two.

    The table is exhaustive by prefix, with the alias itself as the fallback
    layer for anything unlisted - an unknown model is never silently merged into
    a neighbour it may not share a quota with.
    """
    alias = bare_alias(model)
    if not alias:
        return ""
    if alias.startswith("claude-"):
        return LAYER_CLAUDE_PROXY
    if alias.endswith("-go") or alias.startswith("mimo-"):
        return LAYER_OPENCODE_GO
    if alias.endswith("-direct"):
        return LAYER_DEEPSEEK_DIRECT
    for prefix in _KILO_PREFIXES:
        if alias.startswith(prefix):
            return LAYER_KILO
    return alias


def collapse_same_layer(chain: Sequence[str]) -> tuple[tuple[str, ...], tuple[tuple[str, str, str], ...]]:
    """Drop hops served by the same layer as the hop kept just before them.

    Hop 1 is always kept, and the surviving hops keep their configured order.
    The second element names every dropped hop against the kept hop it repeated
    (`skipped_model, kept_model, reason`) so the hop trail can say where the
    length went instead of silently reporting a chain the operator never wrote.
    """
    kept: list[str] = []
    skipped: list[tuple[str, str, str]] = []
    for model in chain:
        if not kept or layer_of(model) != layer_of(kept[-1]):
            kept.append(model)
        else:
            skipped.append((model, kept[-1], HOP_REASON_SAME_LAYER))
    return tuple(kept), tuple(skipped)


def chain_layers(chain: Sequence[str]) -> tuple[str, ...]:
    """The layer of each surviving hop, in walk order."""
    kept, _ = collapse_same_layer(chain)
    return tuple(layer_of(model) for model in kept)


def chain_shortfall(chain: Sequence[str]) -> str | None:
    """Why this chain is not a walk, or None when it clears the floor.

    Judged after same-layer collapse, because that is how the walk actually
    runs: a chain that lists two aliases of one proxy is a one-rung chain
    whatever its length looks like in the settings file.
    """
    layers = chain_layers(chain)
    if len(layers) >= MIN_CHAIN_LAYERS:
        return None
    named = " -> ".join(layers) if layers else "nothing"
    missing = MIN_CHAIN_LAYERS - len(layers)
    return (
        f"{len(layers)} layer(s) [{named}], needs {MIN_CHAIN_LAYERS}: "
        f"{missing} more provider(s) that do not share a key, quota or proxy"
    )


def chain_order_problem(chain: Sequence[str]) -> str | None:
    """Why this chain sits in the wrong order, or None when the shape holds.

    The shape is: a paid lane leads (Claude proxy or Go in the first two rungs),
    and the credit-free direct key closes. Direct in the middle or at the head
    means the walk spends its first refusal on the key that is guaranteed to
    refuse when the balance is dry, and reaches the lane that could have answered
    only after that detour.
    """
    layers = chain_layers(chain)
    if not layers:
        return "no hops"
    if layers[0] == ORDER_TAIL_LAYER:
        return f"opens on {ORDER_TAIL_LAYER}: the last resort closes the ladder, it never leads"
    if layers[-1] != ORDER_TAIL_LAYER:
        return f"ends on {layers[-1]}, must end on {ORDER_TAIL_LAYER}: the last resort closes the ladder"
    head = tuple(layers[:2])
    if not any(layer in ORDER_HEAD_LAYERS for layer in head):
        heads = ", ".join(ORDER_HEAD_LAYERS)
        lead = head[0] if head else "nothing"
        return f"starts [{lead}]: a subscription lane ({heads}) must hold the first or second hop"
    return None


def chain_problem(chain: Sequence[str]) -> str | None:
    """Every rule a walkable chain must satisfy, first failure wins."""
    return chain_shortfall(chain) or chain_order_problem(chain)


def enforce_chain_rules(
    config: Mapping[str, Any],
    *,
    on_refused: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """The settings map, minus any chain that is not a walk.

    This is the boundary where operator settings become the chains the fleet
    walks, so the floor and the shape are applied here once instead of in every
    walker: a configured chain that cannot fall back, or that sits in the wrong
    order, is dropped from the copy, which leaves the built-in roster chain in
    force, and the refusal is reported so an operator learns their entry never
    took effect. Silently honouring a two-rung chain - or one that opens on the
    drained key - is how the 2026-12-03 dead end shipped.
    """
    cleaned = dict(config)
    for scope in ("chains", "categories"):
        table = config.get(scope)
        if not isinstance(table, Mapping):
            continue
        kept: dict[str, Any] = {}
        for name, chain in table.items():
            problem = chain_problem(chain or ())
            if problem is None:
                kept[name] = chain
                continue
            if on_refused is not None:
                on_refused(f"{scope}.{name}: {problem}")
        if len(kept) != len(table):
            cleaned[scope] = kept
    return cleaned


def validate_chain_config(config: Mapping[str, Any]) -> tuple[str, ...]:
    """Every configured worker chain, judged by the floor and the shape.

    Returns one readable line per offender, so a gate can report them all in a
    single run instead of failing on the first. Empty means the whole map walks
    at least MIN_CHAIN_LAYERS distinct layers in the required order.
    """
    problems: list[str] = []
    for scope, table in (("chains", config.get("chains")), ("categories", config.get("categories"))):
        if not isinstance(table, Mapping):
            continue
        for name in sorted(table):
            problem = chain_problem(table[name] or ())
            if problem:
                problems.append(f"{scope}.{name}: {problem}")
    return tuple(problems)


def reset_at(message: str | None, *, now: float | None = None) -> float | None:
    """When a refusal says its window refills, or None when it does not say.

    Read from the message on every refusal, never cached: Claude's five-hour
    window rolls, so its reset moves with it (00:30, 05:30 and 10:30 UTC have
    all been observed in one day). Reading it fresh is what keeps the bench
    honest; a stored value would expire a live window early or late.
    """
    text = message or ""
    stamped = _RESETS_AT_PATTERN.search(text)
    if stamped:
        epoch = float(stamped.group(1))
        if epoch > 0:
            return epoch

    clock = _RESET_CLOCK_PATTERN.search(text)
    if not clock:
        return None
    current = time.time() if now is None else now
    hour = int(clock.group(1)) % 12
    minute = int(clock.group(2) or 0)
    if clock.group(3).lower() == "p":
        hour += 12

    # The message states a UTC clock, so build the candidate from the UTC date.
    utc = time.gmtime(current)
    midnight = current - (utc.tm_hour * 3600 + utc.tm_min * 60 + utc.tm_sec)
    candidate = midnight + hour * 3600 + minute * 60
    if candidate <= current:
        # Already past: the next occurrence of that clock time is the one meant.
        candidate += 86400
    # A reading further out than any subscription window is a misread, so treat
    # it as "no timestamp" and let the bounded bench handle it.
    return candidate if candidate - current <= MAX_BENCH_SECONDS else None


def _seat_is_drained(reason: str | None) -> bool:
    """True when a hop's reason says the account itself is out, not this hop.

    A rate limit is deliberately absent, and stays absent even when the refusal
    names a reset: LiteLLM puts a retry window on its 429 bodies, so trusting
    that time would turn one burst into a bench on the whole layer. A 429 cools
    the one alias down and the next walk tries it again.
    """
    return str(reason or "") in (HOP_REASON_PROVIDER_UNUSABLE, HOP_REASON_BILLING)


def bench_layer(layer: str, until: float, *, now: float | None = None) -> None:
    """Hold a provider layer out of every chain until `until`."""
    current = time.time() if now is None else now
    if not layer or until <= current:
        return
    # The longer window wins: a short bounded bench must never shorten a reset
    # the layer itself has already stated.
    if until > _LAYER_BENCH.get(layer, 0.0):
        _LAYER_BENCH[layer] = until


def layer_benched_until(layer: str, *, now: float | None = None) -> float | None:
    """When this layer may be tried again, or None when it is not benched."""
    current = time.time() if now is None else now
    until = _LAYER_BENCH.get(layer)
    if until is None or until <= current:
        _LAYER_BENCH.pop(layer, None)
        return None
    return until


def layer_benched(model: str, *, now: float | None = None) -> bool:
    """True while the layer behind this alias is held out."""
    return layer_benched_until(layer_of(model), now=now) is not None


def skip_benched(chain: Sequence[str], *, now: float | None = None) -> tuple[str, ...]:
    """The chain minus every candidate whose provider is benched.

    Applied as each walk is built, so a bench that has expired is simply absent
    from the next walk's chain and recovery needs no separate scheduler. With
    everything benched the chain is returned untouched: there is no live hop to
    move to, and one refusal says so more cheaply than a hard stop.
    """
    models = tuple(chain)
    return tuple(model for model in models if not layer_benched(model, now=now)) or models


def clear_bench() -> None:
    """Drop every bench (tests only)."""
    _LAYER_BENCH.clear()


@dataclass(frozen=True)
class RungProbe:
    """One benched rung's re-probe result, as a refusal report names it."""

    model: str
    status: int | None
    detail: str
    healthy: bool

    def report(self) -> str:
        """`model (HTTP 429)`, or the transport text when no status came back."""
        if self.status is not None:
            return f"{self.model} (HTTP {self.status})"
        return f"{self.model} ({self.detail or 'no answer'})"


def unbench_healthy(
    chain: Sequence[str], probe: ProbeTransport, *, now: float | None = None
) -> tuple[tuple[str, ...], tuple[RungProbe, ...]]:
    """Ask each benched rung once and lift the bench on the ones that answer.

    Expiry is the only thing that lifts a bench, so a chain whose every rung is
    benched would refuse every dispatch until the clock caught up even when the
    provider had already come back. One pass, each rung asked at most once.
    """
    probes: list[RungProbe] = []
    healed: set[str] = set()
    for model in tuple(chain):
        if not layer_benched(model, now=now):
            continue
        # The gateway knows the alias, not the roster's `litellm/` routing prefix:
        # probing the qualified name earns a 400 "invalid model" and benches a
        # healthy rung for good.
        alias = bare_alias(model)
        verdict = probe_once(alias, probe)
        probes.append(
            RungProbe(
                model=alias,
                status=verdict.status,
                detail=verdict.message or verdict.reason,
                healthy=verdict.alive,
            )
        )
        if verdict.alive:
            healed.add(layer_of(model))
    for layer in healed:
        _LAYER_BENCH.pop(layer, None)
    return skip_benched(chain, now=now), tuple(probes)


def refusal_message(probes: Sequence[RungProbe]) -> str:
    """The refusal text: every rung that was asked and what each one said."""
    listed = "; ".join(probe.report() for probe in probes)
    return f"PROVIDER_UNUSABLE: every rung is benched and none answered a health probe ({listed})"


def hop_timeout_message(models: Sequence[str], seconds: float) -> str:
    """One failure line naming every rung that hung at its no-progress deadline.

    A chain where each rung accepts the request and then streams nothing must
    close on a message that accounts for all of them; the last rung's own text
    would leave a reader unable to tell how far the walk got.
    """
    listed = "; ".join(f"{model or '(unnamed)'} (no stream within {seconds:g}s)" for model in models)
    return f"HOP_TIMEOUT: hop made no progress on any rung ({listed})"


_RETRYABLE_PATTERN = re.compile(
    r"rate.?limit|quota|overloaded|too many requests|temporarily unavailable|"
    r"service unavailable|bad gateway|gateway timeout|session limit|usage_limited|hit your limit",
    re.IGNORECASE,
)

# A hop that never answered: the model wedged before its first message, so it advances.
_HOP_DEAD_PATTERN = re.compile(r"hop made no progress", re.IGNORECASE)

# A window too small for the prompt: this rung cannot serve it, a larger one may.
_OVERFLOW_PATTERN = re.compile(r"context_overflow|prompt too long", re.IGNORECASE)

# A depleted provider answers 402, or wraps the same billing body in 403/404/429.
_BILLING_PATTERN = re.compile(
    r"insufficient (?:balance|funds)|add credits|can only afford|payment required|billing|out of funds",
    re.IGNORECASE,
)

# GitHub Copilot's verified 402 body for a drained seat quota (see
# orchestrator/health_probe.py REASON_QUOTA, built on the same signal). This is
# kept apart from `_BILLING_PATTERN`: nobody owes money on a `quota_exceeded`
# seat allowance, the account is simply unusable until the window resets, so
# it is not the same claim a credits-out body makes.
_PROVIDER_UNUSABLE_PATTERN = re.compile(r"quota_exceeded", re.IGNORECASE)

# The harness can close a turn it could not serve as a *succeeded* child, with
# the failure carried only in the summary text ("No reply: every provider in the
# fallback chain kept failing over" - agent/turn_explainers.py). Behind that hop
# nothing answered, so the walk must treat it as a provider failure and continue
# to its next (credit-independent) model rather than accepting an empty turn.
_NO_REPLY_PATTERN = re.compile(r"no reply|kept failing over", re.IGNORECASE)

# Zero turns ran: the harness's lease notice closes as a *succeeded* child with no work.
_TURN_NOT_STARTED_PATTERN = re.compile(r"your message was not processed", re.IGNORECASE)

_VARIANT_SUFFIXES = ("-thinking", "-max", "-high", "-medium", "-low", "-xhigh")

_STATUS_IN_MESSAGE = re.compile(r"\b(?:HTTP\s*)?([45]\d{2})\b")

# A client disconnect is not a provider failure: the caller that asked for the work
# is gone, so the answer has nowhere to land and re-issuing the request can only
# spend tokens nobody can receive. It is therefore never retryable, whatever
# `retry_on_errors` is configured to say.
CLIENT_DISCONNECT_STATUS = 499
_CLIENT_DISCONNECT_PATTERN = re.compile(
    r"client (?:closed|disconnected|gone|went away)|client_closed_request|client_disconnected|"
    r"connection closed (?:by|before) (?:the )?client",
    re.IGNORECASE,
)


def status_from_message(message: str | None) -> int | None:
    match = _STATUS_IN_MESSAGE.search(message or "")
    return int(match.group(1)) if match else None


def classify_failure_reason(*, status: int | None = None, error_type: str | None = None, message: str = "") -> str:
    """Why one hop was abandoned: billing, rate_limit, transport, semantic, or
    provider_unusable.

    `provider_unusable` is tested before billing even though both can arrive on
    a 402: GitHub Copilot's `quota_exceeded` body is a seat-quota drain, not a
    credit balance, so it must not collapse into the billing bucket (see
    `_PROVIDER_UNUSABLE_PATTERN`). Billing is tested before the remaining
    retryable patterns because a credit body often arrives wrapped in a
    retryable status, and a drained account must not be recorded as a
    transient one.
    """
    if error_type in NON_RETRYABLE:
        return HOP_REASON_SEMANTIC
    if _PROVIDER_UNUSABLE_PATTERN.search(message or ""):
        return HOP_REASON_PROVIDER_UNUSABLE
    if provider_exhausted(message):
        return HOP_REASON_PROVIDER_UNUSABLE
    if _HOP_DEAD_PATTERN.search(message or ""):
        return HOP_REASON_TRANSPORT
    if status == 402 or _BILLING_PATTERN.search(message or ""):
        return HOP_REASON_BILLING
    if status == 429:
        return HOP_REASON_RATE_LIMIT
    if status and status >= 500:
        return HOP_REASON_TRANSPORT
    if _RETRYABLE_PATTERN.search(message or ""):
        if any(word in message.lower() for word in ("rate", "quota", "too many", "session limit")):
            return HOP_REASON_RATE_LIMIT
        return HOP_REASON_TRANSPORT
    return HOP_REASON_SEMANTIC


# A hard worker timeout matches the engine's own wording in both the walk
# guard (which must not stall-resume it) and retry classification.
_WORKER_TIMEOUT_PATTERN = re.compile(r"hit the \d+s timeout")


def worker_timed_out(message: str | None) -> bool:
    """True when the failure is the hard worker timeout, not a stall."""
    return bool(_WORKER_TIMEOUT_PATTERN.search(message or ""))


def client_disconnected(message: str | None) -> bool:
    """True when the failure says the client that wanted the answer has gone away.

    A 499 is the proxy's report that the caller closed the request; the CLI behind
    it is gone and its answer can never be delivered, so the walk must not pay for
    another hop.
    """
    if status_from_message(message) == CLIENT_DISCONNECT_STATUS:
        return True
    return bool(_CLIENT_DISCONNECT_PATTERN.search(message or ""))


def provider_exhausted(message: str | None) -> bool:
    """True when the failure says no provider behind the hop had an answer left."""
    return bool(_NO_REPLY_PATTERN.search(message or ""))


def hop_dead(message: str | None) -> bool:
    """True when the failure says the hop never answered at all.

    A rung that accepted the request and streamed nothing is dead on that
    model: the walk records it and moves on instead of resuming it, because a
    resume asks the same wedged rung for the same first byte again.
    """
    return bool(_HOP_DEAD_PATTERN.search(message or ""))


def turn_not_started(message: str | None) -> bool:
    """True when the harness says the turn never began, so nothing was done."""
    return bool(_TURN_NOT_STARTED_PATTERN.search(message or ""))


def canonical_model(model: str) -> str:
    base = model.rsplit("/", 1)[-1]
    for suffix in _VARIANT_SUFFIXES:
        if base.endswith(suffix):
            base = base[: -len(suffix)]
    return base


def is_retryable(
    *,
    status: int | None = None,
    error_type: str | None = None,
    message: str = "",
    retry_on_errors: frozenset[int] | None = None,
) -> bool:
    if error_type in NON_RETRYABLE:
        return False
    if error_type == "context_overflow" or _OVERFLOW_PATTERN.search(message or ""):
        return True
    codes = retry_on_errors if retry_on_errors is not None else RETRYABLE_STATUS
    if status is not None and status in codes:
        return True
    if provider_exhausted(message):
        return True
    if _HOP_DEAD_PATTERN.search(message or ""):
        return True
    return bool(_RETRYABLE_PATTERN.search(message or ""))


def parse_retry_on_errors(value: Any) -> frozenset[int]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return RETRYABLE_STATUS
    codes = {int(item) for item in value if str(item).strip().lstrip("-").isdigit()}
    return frozenset(codes) if codes else RETRYABLE_STATUS


@dataclass
class FallbackState:
    chain: tuple[str, ...]
    enabled: bool = True
    retry_on_errors: frozenset[int] = RETRYABLE_STATUS
    max_attempts: int = 3
    cooldown_seconds: int = 30
    restore_primary_after_cooldown: bool = True
    original: str = ""
    current_index: int = 0
    attempt_count: int = 0
    cooldowns: dict[str, float] = field(default_factory=dict)
    # Per-hop outcome of this walk, in order, as {model, reason}: copied onto the
    # worker row so a cascade is legible after the fact.
    hop_history: list[dict[str, str]] = field(default_factory=list)
    # Hops left out of `chain` when the walk was built, as
    # (dropped_model, kept_model, reason): either dropped for sharing a layer
    # with the hop before them, or benched and then put back anyway because the
    # bench had left the walk with nowhere to go. They stay out of
    # `current_index` and `attempt_count`; `trace` splices them into the trail
    # where the chain had them, with the reason they were left out.
    skipped: tuple[tuple[str, str, str], ...] = ()
    # Set when every rung was benched and none answered the one re-probe pass:
    # the walk is refused before a single hop is paid for, and the entries are
    # the per-rung verdicts that refusal reports.
    refused_probes: tuple[RungProbe, ...] = ()

    def __post_init__(self) -> None:
        if not self.original and self.chain:
            self.original = self.chain[0]

    def retryable(self, *, status: int | None = None, error_type: str | None = None, message: str = "") -> bool:
        if not self.enabled:
            return False
        return is_retryable(status=status, error_type=error_type, message=message, retry_on_errors=self.retry_on_errors)

    def in_cooldown(self, model: str, now: float | None = None) -> bool:
        # Provider benches are applied once, when the walk's chain is built
        # (`skip_benched`), rather than re-consulted per hop: a walk that has
        # started is allowed to finish, and a bench that lifts mid-walk is
        # picked up by the next walk instead of by a half-advanced one.
        until = self.cooldowns.get(model)
        current = time.time() if now is None else now
        return until is not None and current < until

    def next_model(self, *, now: float | None = None) -> str | None:
        if not self.enabled or self.attempt_count >= self.max_attempts:
            return None
        seen = {canonical_model(model) for model in self.chain[: self.current_index + 1]}
        for index in range(self.current_index + 1, len(self.chain)):
            candidate = self.chain[index]
            canonical = canonical_model(candidate)
            if canonical in seen:
                continue
            seen.add(canonical)
            if self.in_cooldown(candidate, now):
                continue
            self.current_index = index
            self.attempt_count += 1
            return candidate
        return None

    def record_failure(
        self,
        model: str,
        *,
        now: float | None = None,
        reason: str | None = None,
        message: str | None = None,
    ) -> None:
        """Bench the model and record why this hop was abandoned.

        Only an account-level drain widens the bench from this alias to its
        whole layer - `HOP_REASON_BILLING`, or `HOP_REASON_PROVIDER_UNUSABLE` -
        and it lasts as long as the refusal says: the reset it names, or a
        bounded window when it names none. A rate limit never widens, whatever
        time its body carries: a 429 is one alias meeting one burst. Widening to
        the layer - not to the brand - is what keeps a drained Go plan from
        deleting the direct key's hop out of the same walk.
        """
        current = time.time() if now is None else now
        self.cooldowns[model] = current + self.cooldown_seconds
        if reason:
            self.hop_history.append({"model": model, "reason": reason})
        # Two things bench a whole layer, and both are evidence the drain
        # belongs to the layer rather than to this hop: a refusal that names
        # when its window refills (Claude's rolling five hours), or one that
        # says the account is out with no time attached (a quota drain). Both
        # arrive tagged as an account-level reason - a 429 is neither, however
        # much its body has to say about retry windows, so it stays a cooldown
        # on the one model and the sibling alias stays in every later walk.
        if not _seat_is_drained(reason):
            return
        reset = reset_at(message, now=current)
        bench_layer(layer_of(model), reset or (current + BOUNDED_BENCH_SECONDS), now=current)

    def record_success(self, model: str) -> None:
        """Record the hop that served the request — where this walk exited."""
        self.hop_history.append({"model": model, "reason": HOP_REASON_SUCCESS})

    def trace(self) -> list[dict[str, str]]:
        """The walk as a reader sees it, with the dropped hops still in place.

        Attempted hops come in the order they were tried; each hop dropped for
        sharing a layer rides directly behind the kept hop it repeated, so a
        chain shorter than the configured one still accounts for every entry the
        operator wrote. A dropped hop is never a failure: nothing was asked of
        it, and it spent none of the fallback budget.
        """
        trail: list[dict[str, str]] = []
        # Only same-layer drops are rendered. A benched hop that had to be put
        # back is a live hop of the chain, so its own hop entry already says what
        # it answered; rendering it again would double-count a hop the walk may
        # well have reached. The bench still shows in `skipped`, which is what
        # says the configured chain was longer than the one on the wire.
        pending = [entry for entry in self.skipped if entry[2] != HOP_REASON_BENCHED]
        for hop in self.hop_history:
            trail.append(hop)
            served = canonical_model(str(hop.get("model") or ""))
            for entry in tuple(pending):
                dropped, keeper, reason = entry
                if canonical_model(keeper) == served:
                    trail.append({"model": bare_alias(dropped), "reason": reason})
                    pending.remove(entry)
        # A dropped hop whose keeper the walk never reached (a stage that failed
        # on hop 1) leads the trail rather than closing it: the last entry must
        # stay the hop the walk actually ended on, which is what the retry
        # policy reads to decide why the stage stopped.
        trail[:0] = [{"model": bare_alias(dropped), "reason": reason} for dropped, _kept, reason in pending]
        return trail

    def primary_if_recovered(self, *, now: float | None = None) -> str | None:
        if self.restore_primary_after_cooldown and not self.in_cooldown(self.original, now):
            return self.original
        return None


# The separator joining hops in a rendered trail. Exported so the renderer
# (orchestrator.status_message) can degrade a too-long trail by dropping whole
# hops on this boundary rather than word-cutting a model name in half.
HOP_ARROW = " → "


def render_hop_trail(hop_history: Sequence[Mapping[str, Any]]) -> str:
    """The whole chain walk, in order, as ``model (reason) → model (reason) → ...``.

    Every hop that was tried rides here, not just the last failed one: a
    cascade is only legible after the fact if the row says which models were
    dropped, why, and which one finally answered. The hop that served is
    spelled ``served`` rather than echoing the internal ``success`` token.

    Empty when the walk never left the primary — a single hop that served the
    request outright says nothing a reader needs — and empty for an empty
    history. A worker whose primary failed with no further hop to try still
    gets its one entry named: that failure *is* the worker's whole story.
    """
    hops = [hop for hop in hop_history if isinstance(hop, dict)]
    if not hops:
        return ""
    if len(hops) == 1 and str(hops[0].get("reason") or "").strip() == HOP_REASON_SUCCESS:
        return ""
    parts: list[str] = []
    for hop in hops:
        reason = str(hop.get("reason") or "").strip()
        if not reason:
            continue
        model = str(hop.get("model") or "").strip()
        label = "served" if reason == HOP_REASON_SUCCESS else reason.replace("_", " ")
        parts.append(f"{model} ({label})" if model else f"({label})")
    return HOP_ARROW.join(parts)


@dataclass
class ChainResolver:
    config: Mapping[str, Any] = field(default_factory=dict)
    # Optional provider probe (orchestrator.health_probe.ProbeTransport), used
    # only when every rung is benched: one pass decides whether the bench still
    # tells the truth. None leaves benches purely expiry-driven.
    probe: ProbeTransport | None = None

    def chain_for(self, name: str, default: Sequence[str]) -> tuple[str, ...]:
        override = (self.config.get("chains") or {}).get(name)
        if override:
            return tuple(str(model) for model in override)
        return tuple(default)

    def category_chain(self, category: str, default: Sequence[str]) -> tuple[str, ...]:
        override = (self.config.get("categories") or {}).get(category)
        if override:
            return tuple(str(model) for model in override)
        return tuple(default)

    def policy(self, name: str, default: Sequence[str]) -> FallbackState:
        runtime = self.config.get("runtime_fallback")
        runtime = runtime if isinstance(runtime, Mapping) else {}

        def knob(key: str, fallback: Any) -> Any:
            if key in runtime:
                return runtime[key]
            return self.config.get(key, fallback)

        # Built per walk, so a bench that has expired is already absent from
        # this chain and the layer returns to it without any scheduler. A hop
        # sharing the previous hop's layer is not a fallback at all - it would
        # meet the same refusal one hop later - so it is collapsed here and
        # named in `skipped` for the trail.
        configured = self.chain_for(name, default)
        # Every rung benched: nothing in the walk could serve, so the bench is
        # the only thing standing between this dispatch and a live provider.
        # One probe pass decides whether it still tells the truth; if none
        # answers, the walk is refused with each rung's verdict rather than
        # paying for hops the probes just called dead.
        if self.probe is not None and configured and all(layer_benched(model) for model in configured):
            _, probes = unbench_healthy(configured, self.probe)
            if not any(probe.healthy for probe in probes):
                return FallbackState(chain=configured, refused_probes=probes)
        live = skip_benched(configured)
        chain, skipped = collapse_same_layer(live)
        # A bench is a last resort, not an erasure. When the bench is what took
        # the chain down to a single hop, the walk has nowhere to go after the
        # first refusal and ends with a healthy provider still configured behind
        # it - the live case was hop 1 refusing on the Claude layer while the
        # DeepSeek Go hop never launched. So the benched hops go back, in their
        # configured order, and the walk may still reach them. They are recorded
        # in `skipped` with `HOP_REASON_BENCHED`, so the trail says the chain was
        # short because of a bench rather than because the operator wrote it short.
        if len(live) < 2 and len(configured) > 1:
            kept = {canonical_model(model) for model in chain}
            restored = tuple(model for model in configured if canonical_model(model) not in kept)
            chain = chain + restored
            skipped = skipped + tuple((model, "", HOP_REASON_BENCHED) for model in restored)
        return FallbackState(
            chain=chain,
            skipped=skipped,
            enabled=bool(knob("enabled", True)),
            retry_on_errors=parse_retry_on_errors(knob("retry_on_errors", None)),
            max_attempts=int(knob("max_fallback_attempts", 3)),
            cooldown_seconds=int(knob("cooldown_seconds", 30)),
            restore_primary_after_cooldown=bool(knob("restore_primary_after_cooldown", True)),
        )

    def state_for(self, name: str, default: Sequence[str]) -> FallbackState:
        return self.policy(name, default)

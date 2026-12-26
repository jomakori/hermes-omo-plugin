"""Admission control: bound the child calls that are actually in flight (SL-9).

Nothing bounded this before. A dispatch reached `launch` immediately, so ten
tasks in flight meant ten concurrent provider calls, and one burst was enough to
earn a wall of 429s - which then read as a provider drain and took the layer out
of every later walk (see `orchestrator.chains`).

The slot is held for the whole call, not just while the request is built: from
`launch` until the child's result is in hand. Queued workers therefore wait on
this gate instead of bursting the provider, and what the cap counts is real
in-flight work rather than queued work.

Three tiers, narrowest last: a default cap that applies to every call, a
per-provider cap, and a per-model cap. A tier that is not configured inherits
the default, so a narrow tier can only ever admit fewer calls, never more.

A "provider" here is the layer `orchestrator.chains.layer_of` assigns: in this
stack two aliases behind one key, one proxy or one quota are one provider, and
that is exactly the grouping a burst needs to be bounded by.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from orchestrator.chains import layer_of

DEFAULT_ADMISSION_CAP = 2

Tier = tuple[str, str]


def _cap(value: Any, fallback: int) -> int:
    """Read a configured cap, falling back rather than raising on junk.

    A cap of zero or less would stop every child call, so it is read as "unset":
    a misconfiguration must not wedge the gateway.
    """
    try:
        number = int(value)
    except (TypeError, ValueError):
        return fallback
    return number if number > 0 else fallback


def _mapping(value: Any) -> dict[str, Any]:
    """Read a tier table from settings, which may hand it back as a mapping or JSON.

    Plugin settings are YAML, so a nested table usually arrives as a mapping; the
    JSON branch is here because a setting flattened to a string must not stop the
    gate from being built.
    """
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return dict(parsed) if isinstance(parsed, Mapping) else {}
    return {}


class AdmissionGate:
    """Bound in-flight child calls across the three tiers at once.

    Acquisition is all-or-nothing under one condition variable, so a call that
    is admitted holds every tier it belongs to. Taking the tiers one lock at a
    time would let two calls each hold half of what they need and deadlock; one
    wait loop cannot.
    """

    def __init__(
        self,
        *,
        default_cap: int = DEFAULT_ADMISSION_CAP,
        per_provider: Mapping[str, Any] | None = None,
        per_model: Mapping[str, Any] | None = None,
    ) -> None:
        self.default_cap = _cap(default_cap, DEFAULT_ADMISSION_CAP)
        self.per_provider = {str(name): _cap(value, self.default_cap) for name, value in _mapping(per_provider).items()}
        self.per_model = {str(name): _cap(value, self.default_cap) for name, value in _mapping(per_model).items()}
        self._condition = threading.Condition()
        self._counts: dict[Tier, int] = {}
        self._in_flight = 0
        self._max_observed = 0
        # Strict arrival-order admission: every ``enter`` takes a ticket and may
        # only proceed once all earlier tickets have been admitted. Without this
        # a wake-up could let a later call on a free tier overtake work that was
        # already waiting for a slot.
        self._next_ticket = 0
        self._serving_ticket = 0
        # Tickets whose waiter was cancelled while queued: skipped at the head
        # so one abandoned call can never block every later arrival behind it.
        self._abandoned_tickets: set[int] = set()

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> AdmissionGate:
        """Build the gate from the plugin settings the engine already reads.

        ``admission_cap`` is the default, ``admission_per_provider`` and
        ``admission_per_model`` are mappings that may narrow it.
        """
        settings = dict(config or {})
        return cls(
            default_cap=_cap(settings.get("admission_cap"), DEFAULT_ADMISSION_CAP),
            per_provider=settings.get("admission_per_provider") or {},
            per_model=settings.get("admission_per_model") or {},
        )

    # -- tiers ---------------------------------------------------------------

    def _limits(self, model: str) -> dict[Tier, int]:
        """The caps one call must fit under, narrowest last."""
        layer = layer_of(model)
        bare = model.split("/", 1)[1] if "/" in model else model
        model_cap = self.per_model.get(model, self.per_model.get(bare, self.default_cap))
        return {
            ("default", ""): self.default_cap,
            ("provider", layer): self.per_provider.get(layer, self.default_cap),
            ("model", model): model_cap,
        }

    # -- admission -----------------------------------------------------------

    def _fits(self, limits: Mapping[Tier, int]) -> bool:
        """Whether every tier in `limits` still has room (caller holds the lock)."""
        return all(self._counts.get(tier, 0) < cap for tier, cap in limits.items())

    def _advance_serving_locked(self) -> None:
        """Skip abandoned tickets at the head of the queue (caller holds lock)."""
        while self._serving_ticket in self._abandoned_tickets:
            self._abandoned_tickets.discard(self._serving_ticket)
            self._serving_ticket += 1

    def notify(self) -> None:
        """Wake waiters so a cancelled predicate can be re-checked immediately."""
        with self._condition:
            self._condition.notify_all()

    def enter(
        self,
        model: str,
        *,
        on_queued: Callable[[int], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> bool:
        """Block until a call for `model` fits under every tier, then count it.

        Waiters are admitted strictly in arrival order. ``on_queued`` (optional)
        is called once with the one-based queue position if this call has to wait;
        it runs outside the condition lock so reporting can never hold the gate,
        and before admission so a queued worker is never reported as running.

        ``cancelled`` (optional) is checked while waiting. A waiter whose
        predicate turns true abandons its ticket without taking a slot, advances
        the queue past that ticket and wakes later waiters; returns False when
        abandoned, True once admitted.
        """

        def is_cancelled() -> bool:
            return bool(cancelled()) if cancelled is not None else False

        with self._condition:
            ticket = self._next_ticket
            self._next_ticket += 1
            limits = self._limits(model)
            if is_cancelled():
                self._abandoned_tickets.add(ticket)
                if ticket == self._serving_ticket:
                    self._advance_serving_locked()
                self._condition.notify_all()
                return False
            if ticket == self._serving_ticket and self._fits(limits):
                self._serving_ticket += 1
                self._advance_serving_locked()
            else:
                position = ticket - self._serving_ticket + 1
                if on_queued is not None:
                    self._condition.release()
                    try:
                        on_queued(position)
                    except Exception:
                        # A reporting hook must never wedge the queue by
                        # abandoning a ticket that later callers wait behind.
                        pass
                    finally:
                        self._condition.acquire()
                while True:
                    if is_cancelled():
                        self._abandoned_tickets.add(ticket)
                        if ticket == self._serving_ticket:
                            self._advance_serving_locked()
                        self._condition.notify_all()
                        return False
                    if ticket == self._serving_ticket and self._fits(limits):
                        self._serving_ticket += 1
                        self._advance_serving_locked()
                        break
                    self._condition.wait()
            for tier in limits:
                self._counts[tier] = self._counts.get(tier, 0) + 1
            self._in_flight += 1
            if self._in_flight > self._max_observed:
                self._max_observed = self._in_flight
            # The next ticket may fit on other tiers without a leave waking it.
            self._condition.notify_all()
            return True

    def leave(self, model: str) -> None:
        """Release the slot `enter` took, waking whoever is queued behind it."""
        limits = self._limits(model)
        with self._condition:
            for tier in limits:
                remaining = self._counts.get(tier, 0) - 1
                if remaining > 0:
                    self._counts[tier] = remaining
                else:
                    self._counts.pop(tier, None)
            if self._in_flight > 0:
                self._in_flight -= 1
            self._condition.notify_all()

    @contextmanager
    def slot(self, model: str) -> Iterator[None]:
        self.enter(model)
        try:
            yield
        finally:
            self.leave(model)

    @property
    def in_flight(self) -> int:
        with self._condition:
            return self._in_flight

    @property
    def max_observed(self) -> int:
        """The largest number of calls ever in flight at once (SL-9's evidence)."""
        with self._condition:
            return self._max_observed

"""The temporal fact graph: the ground truth of the simulated company.

Every fact is a key with a timeline of values. Each value holds from a moment until the next value's moment, so
"what was true at day 9, 14:30?" has exactly one answer. Checks and rendered documents both read from here, which
is what lets a check say "stale" rather than just "wrong".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class FactValue:
    value: Any
    valid_from: datetime
    valid_to: datetime | None  # None: still true at the end of the run
    source: str = ""  # the story or seed that set it


@dataclass
class FactGraph:
    facts: dict[str, list[FactValue]] = field(default_factory=dict)

    def set(self, key: str, value: Any, at: datetime, source: str = "") -> None:
        timeline = self.facts.setdefault(key, [])
        if timeline and at <= timeline[-1].valid_from:
            raise ValueError(f"fact {key}: changes must be added in time order ({at} <= {timeline[-1].valid_from})")
        if timeline:
            last = timeline[-1]
            timeline[-1] = FactValue(last.value, last.valid_from, at, last.source)
        timeline.append(FactValue(value, at, None, source))

    def at(self, key: str, when: datetime) -> Any:
        for fv in self.facts.get(key, ()):
            if fv.valid_from <= when and (fv.valid_to is None or when < fv.valid_to):
                return fv.value
        raise KeyError(f"fact {key} has no value at {when.isoformat()}")

    def has(self, key: str) -> bool:
        return key in self.facts

    def earlier_values(self, key: str, when: datetime) -> list[Any]:
        """Values the fact held before the one valid at `when`: what a stale answer would say."""
        current = self.at(key, when)
        return [fv.value for fv in self.facts.get(key, ()) if fv.valid_from <= when and fv.value != current]

    def snapshot(self, when: datetime) -> dict[str, Any]:
        out = {}
        for key in sorted(self.facts):
            try:
                out[key] = self.at(key, when)
            except KeyError:
                pass
        return out

    def changes(self) -> list[tuple[datetime, str, Any, Any, str]]:
        """(when, key, old, new, source) for every change after a fact's first value, in time order."""
        out = []
        for key, timeline in self.facts.items():
            for prev, cur in zip(timeline, timeline[1:]):
                out.append((cur.valid_from, key, prev.value, cur.value, cur.source))
        return sorted(out, key=lambda c: (c[0], c[1]))

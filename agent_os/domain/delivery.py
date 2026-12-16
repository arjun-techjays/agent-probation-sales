"""Report delivery to where people work: pure rules, no I/O.

A destination is named and configured by the operator in the environment only (DELIVERY_DESTINATIONS), so webhook
URLs and addresses never enter the database. Subscriptions refer to a destination by name. A delivery is an
outbound notification from the agent OS itself, never a write through Helios on a person's accounts.

What leaves the system: the agent name, the run status, the report title (the procedure title), a portal deep link
and, only when the subscription opts in, the report summary capped at SUMMARY_MAX_CHARS. Never sources, memory,
prompts, findings or quotes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum

from agent_os.domain.errors import Invalid
from agent_os.domain.models import RunStatus

SUMMARY_MAX_CHARS = 600
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class DestinationKind(StrEnum):
    SLACK = "slack"  # Slack incoming webhook
    TEAMS = "teams"  # Microsoft Teams incoming webhook (MessageCard)
    WEBHOOK = "webhook"  # generic JSON webhook
    EMAIL = "email"  # SMTP, settings SMTP_*

    @property
    def is_webhook(self) -> bool:
        return self is not DestinationKind.EMAIL


class DeliveryEvent(StrEnum):
    REPORT_RELEASED = "report_released"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    NEEDS_ATTENTION = "needs_attention"  # the run was blocked


EVENT_FOR_STATUS: dict[RunStatus, DeliveryEvent] = {
    RunStatus.COMPLETED: DeliveryEvent.REPORT_RELEASED,
    RunStatus.INSUFFICIENT_EVIDENCE: DeliveryEvent.INSUFFICIENT_EVIDENCE,
    RunStatus.BLOCKED: DeliveryEvent.NEEDS_ATTENTION,
}

EVENT_LABELS: dict[DeliveryEvent, str] = {
    DeliveryEvent.REPORT_RELEASED: "Report released",
    DeliveryEvent.INSUFFICIENT_EVIDENCE: "Insufficient evidence",
    DeliveryEvent.NEEDS_ATTENTION: "Needs attention",
}


class DeliveryStatus(StrEnum):
    PENDING = "pending"  # waiting for its next attempt
    SENT = "sent"
    DEAD = "dead"  # dead-lettered: attempts exhausted or a permanent error


@dataclass(frozen=True)
class Destination:
    """One operator-configured destination. The URL and the recipient list never appear in a repr."""

    name: str
    kind: DestinationKind
    url: str = field(default="", repr=False)
    to: tuple[str, ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class DeliveryMessage:
    """What one delivery says. Built at send time from the run row; never stored."""

    event: DeliveryEvent
    agent_name: str
    run_id: str
    run_status: str
    title: str
    link: str | None = None
    summary: str | None = field(default=None, repr=False)

    @property
    def headline(self) -> str:
        return f"{EVENT_LABELS[self.event]}: {self.agent_name}"


def parse_destinations(raw: object) -> dict[str, Destination]:
    """DELIVERY_DESTINATIONS (already JSON-decoded) -> destinations by name. Errors never echo a URL or address."""
    if raw is None or raw == {}:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("DELIVERY_DESTINATIONS must be a JSON object of name -> destination")  # noqa: TRY004
    out: dict[str, Destination] = {}
    for name, spec in raw.items():
        key = str(name).strip().lower()
        if not NAME_RE.match(key):
            raise ValueError("delivery destination names are 1-64 of a-z, 0-9, '_' and '-'")
        if not isinstance(spec, dict):
            raise ValueError(f"delivery destination {key!r} must be an object")  # noqa: TRY004
        try:
            kind = DestinationKind(str(spec.get("kind", "")).strip().lower())
        except ValueError as exc:
            raise ValueError(f"delivery destination {key!r}: kind must be slack, teams, webhook or email") from exc
        if kind.is_webhook:
            url = str(spec.get("url") or "").strip()
            if not url.lower().startswith("https://"):
                raise ValueError(f"delivery destination {key!r}: an https url is required")
            out[key] = Destination(key, kind, url=url)
        else:
            to = spec.get("to")
            if not isinstance(to, list) or not to:
                raise ValueError(f"delivery destination {key!r}: 'to' must be a non-empty list of addresses")
            addresses = tuple(str(a).strip() for a in to)
            if any(not _looks_like_address(a) for a in addresses):
                raise ValueError(f"delivery destination {key!r}: 'to' holds an invalid address")
            out[key] = Destination(key, kind, to=addresses)
    return out


def _looks_like_address(value: str) -> bool:
    return bool(value) and value.count("@") == 1 and not any(ch in value for ch in " \r\n,;<>") and len(value) <= 320


def parse_events(values: object) -> tuple[DeliveryEvent, ...]:
    """A non-empty list of event names -> events in canonical order."""
    if not isinstance(values, (list, tuple)) or not values:
        raise Invalid("choose at least one event")
    chosen: set[DeliveryEvent] = set()
    for v in values:
        try:
            chosen.add(DeliveryEvent(str(v)))
        except ValueError as exc:
            raise Invalid(f"unknown event {str(v)[:40]!r}") from exc
    return tuple(e for e in DeliveryEvent if e in chosen)


def clean_text(value: str, limit: int) -> str:
    """One line or paragraph of outbound text: no control characters, at most `limit` characters."""
    text = _CONTROL.sub("", value or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def one_line(value: str, limit: int = 200) -> str:
    """Header-safe text (email subjects, titles): CR/LF collapsed to spaces."""
    return clean_text(re.sub(r"[\r\n]+", " ", value or ""), limit)


def backoff_seconds(attempts: int, *, base: int = 30, cap: int = 3600) -> int:
    """Delay before the next attempt after `attempts` failures: 30 s, 60 s, 120 s ... capped at an hour."""
    return int(min(cap, base * (2 ** max(0, attempts - 1))))

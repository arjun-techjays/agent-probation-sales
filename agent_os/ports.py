"""Ports: the interfaces the application depends on. Adapters implement them; tests use fakes.

Nothing here imports an adapter, framework or SDK.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

from agent_os.domain.delivery import DeliveryMessage, Destination
from agent_os.domain.models import (
    GrantState,
    JsonValue,
    MemoryRecord,
    Message,
    ModelReply,
    ToolSpec,
)


class Clock(Protocol):
    def now(self) -> datetime:
        """An aware UTC datetime."""
        ...

    def monotonic(self) -> float: ...


@runtime_checkable
class Connector(Protocol):
    """The only route to enterprise data and memory: hosted Helios, as the run-as person.

    Production: adapters.helios.HeliosConnector (wraps the harness's HeliosReadTools and HeliosMemory, unchanged).
    Tests: the same adapter pointed at testing.helios_sim, or a fake.

    Raises agent_os.domain.errors: ConnectorDenied (refused, never retried), ConnectorUnavailable (retry within
    budget), GrantRequired (missing or revoked grant).
    """

    def list_read_tools(self, person: str, wanted: tuple[str, ...]) -> tuple[ToolSpec, ...]:
        """The tools in `wanted` that Helios currently lists for the person as non-mutating, in `wanted` order."""
        ...

    def read(
        self, person: str, tool: str, arguments: Mapping[str, JsonValue], note: str, timeout_s: float | None = None
    ) -> JsonValue:
        """Run one read tool as the person. `note` is the correlation text Helios records next to the call."""
        ...

    def recall(self, person: str, query: str, limit: int = 5) -> tuple[MemoryRecord, ...]:
        """The person's own memory through Helios. An empty tuple is a successful empty result, not a refusal."""
        ...

    def grant_state(self, person: str) -> GrantState:
        """Whether the person's delegated grant is live right now, without a browser session."""
        ...


class Model(Protocol):
    """One model endpoint. Adapters: scripted (tests), openai_compat (OpenAI-compatible endpoint; the
    default live lane), anthropic (API key), claude_cli (local `claude -p`)."""

    name: str  # the model id used for pricing

    def complete(
        self, system: str, messages: list[Message], tools: list[ToolSpec], max_output_tokens: int, timeout_s: float
    ) -> ModelReply:
        """Raise agent_os.domain.errors.ModelUnavailable on failure or unknown outcome."""
        ...


@dataclass(frozen=True)
class Reservation:
    id: str
    usd: float


class BudgetGate(Protocol):
    """Daily spend reservations for one run, shared across its attempts and every other run of the agent.

    Implemented by services.budget.DbBudgetGate. The runtime reserves the worst-case cost before each model call.
    """

    def reserve(self, usd: float) -> Reservation | None:
        """Reserve `usd` against the lower of the agent's and the organisation's daily cap. None: cap reached."""
        ...

    def settle(self, reservation: Reservation, usd: float, *, confirmed: bool) -> None:
        """Replace the reservation with the measured (estimated) or provider-confirmed charge."""
        ...

    def leave_pending(self, reservation: Reservation) -> None:
        """The call's outcome is unknown: keep the full reservation, marked pending until reconciled."""
        ...


class Delivery(Protocol):
    """Outbound notification from the agent OS itself to an operator-configured destination (Slack, Teams, a
    generic webhook, email). Never a write through Helios on a person's accounts.

    Adapters: adapters.delivery.WebhookDelivery (httpx), EmailDelivery (smtplib), RoutingDelivery (by kind).
    Raises agent_os.domain.errors.DeliveryFailed(code, retryable=...) on failure; the code never holds a secret.
    """

    def send(self, destination: Destination, message: DeliveryMessage) -> None: ...


class SecretVault(Protocol):
    """Where each person's Helios agent token lives. The agent OS database keeps only a reference (path, version,
    fingerprint); the token is written here when the person adds it and read here only when the harness asks for it
    (`grant_for` at the token swap), never cached by the agent OS.

    Adapters: adapters.vault.HashiCorpVault (KV v2 over HTTP; token or AppRole login; also OpenBao) and FileVault
    (an encrypted local file, development only). Raise agent_os.domain.errors.SecretNotFound for a missing secret and
    VaultUnavailable(code) for anything else; no message ever holds a secret value.
    """

    name: str

    def put(self, path: str, value: str) -> str:
        """Store `value` at `path` (a new version when one exists); return the version written."""
        ...

    def get(self, path: str) -> str:
        """The current value at `path`."""
        ...

    def delete(self, path: str) -> None:
        """Remove `path` and every version of it. Idempotent."""
        ...


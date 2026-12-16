"""Errors every layer may raise. The web layer maps them to HTTP status codes."""


class AgentOsError(Exception):
    """Base class."""


class Denied(AgentOsError):
    """The actor may not do this (403). Never says whether the target exists in another tenant."""


class NotFound(AgentOsError):
    """No such object in the actor's tenant (404)."""


class Invalid(AgentOsError):
    """The input or the requested transition is not allowed (422)."""


class Conflict(AgentOsError):
    """A concurrent change, a stale revision or a reused idempotency key with different input (409)."""


class BudgetExhausted(AgentOsError):
    """A reservation would exceed the daily cap."""


class ConnectorDenied(AgentOsError):
    """Helios (or the gate before it) refused the call. Not retried. `code` is a safe reason, never a message body."""

    def __init__(self, message: str, code: str = "denied") -> None:
        super().__init__(message)
        self.code = code


class ConnectorUnavailable(AgentOsError):
    """Helios or the upstream service could not answer now (timeout, 429, 5xx). Safe to retry within budget."""


class GrantRequired(AgentOsError):
    """The run-as person's Helios grant is missing, revoked or refused. The person must reauthorise."""


class ModelUnavailable(AgentOsError):
    """The model call failed or its outcome is unknown."""


class DeliveryFailed(AgentOsError):
    """An outbound delivery did not go through. `code` is a safe, fixed reason (never a URL, address or body);
    `retryable` says whether a later attempt may succeed."""

    def __init__(self, code: str, *, retryable: bool) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable


class VaultUnavailable(AgentOsError):
    """The secrets vault could not answer (outage, timeout, a refused credential). `code` is a fixed, safe reason:
    never a path's value, a token or a response body."""

    def __init__(self, code: str, *, retryable: bool = True) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable


class SecretNotFound(AgentOsError):
    """The vault holds no live secret at that path (never written, deleted or destroyed)."""
